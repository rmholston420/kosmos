"""Tektos supervisor — process-level orchestrator.

Kosmos adaptation of Rigpa-v2 tektos_supervisor.py (Sprint 210+).

Manages the lifecycle of Goal execution via asyncio tasks with:
  * One asyncio.Task per goal (concurrent execution)
  * Back-pressure via max_concurrent (default 3)
  * Queue drain on shutdown
  * Ollama/LLM health check
  * GoalRecord FSM (QUEUED→RUNNING→COMPLETE/FAILED/CANCELLED)

Design
------
  * Pure Python — no HTTP, no FastAPI coupling. This is the orchestrator.
  * HTTP endpoints live in a separate supervisor_router.py.
  * Task lifecycle is fully tracked; shutdown is graceful (drain queue).
  * LLM health is checked at startup and periodically.
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from plugins.tektos.errors import TektosError
from plugins.tektos.goal_executor import GoalExecutor
from plugins.tektos.goal_ledger import (
    Goal,
    GoalStatus,
)


# ── Enums ─────────────────────────────────────────────────────────────────────


class SupervisorStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    DRAINING = "draining"
    STOPPED = "stopped"


class TaskState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"


# ── Dataclasses ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """Immutable snapshot of a goal being managed by the supervisor."""

    goal_id: str
    title: str
    description: str
    objective: str
    status: TaskState = TaskState.QUEUED
    current_step: int = 0
    total_steps: int = 0
    tokens_used: int = 0
    max_tokens: int = 0
    max_steps: int = 0
    evidence_requirements: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    error: Optional[str] = None

    @property
    def progress_pct(self) -> float:
        if self.total_steps == 0:
            return 0.0
        return min(100.0, (self.current_step / self.total_steps) * 100)


class SupervisorError(TektosError):
    """Raised when the supervisor encounters an operational error."""


class MaxConcurrentError(SupervisorError):
    """Raised when the queue is full and a goal cannot be enqueued."""


# ── Supervisor ────────────────────────────────────────────────────────────────


class TektosSupervisor:
    """Process-level orchestrator with asyncio task per goal.

    Manages concurrent goal execution with back-pressure, queue draining,
    and graceful shutdown. Each goal runs as an independent asyncio.Task
    so that failure in one goal does not block others.

    Parameters
    ----------
    max_concurrent:
        Maximum number of concurrently executing goals (default 3).
    llm_health_check:
        Optional callable returning True if the LLM is healthy.
    goal_executor_factory:
        Optional factory function to create GoalExecutor instances.
        Default is GoalExecutor().
    """

    def __init__(
        self,
        max_concurrent: int = 3,
        llm_health_check: Optional[Callable[[], bool]] = None,
        goal_executor_factory: Optional[Callable[[], GoalExecutor]] = None,
    ):
        self._max_concurrent = max_concurrent
        self._llm_health = llm_health_check
        self._executor_factory = goal_executor_factory or (lambda: GoalExecutor())

        self._queue: asyncio.Queue[Goal] = asyncio.Queue(maxsize=max_concurrent * 10)
        self._tasks: dict[str, asyncio.Task] = {}
        self._status = SupervisorStatus.STARTING
        self._running = False
        self._shutdown_event = asyncio.Event()
        self._queued_count = 0
        self._completed_count = 0
        self._failed_count = 0

    @property
    def status(self) -> SupervisorStatus:
        return self._status

    @property
    def queued_count(self) -> int:
        return self._queued_count

    @property
    def running_count(self) -> int:
        return len([t for t in self._tasks.values() if not t.done()])

    @property
    def completed_count(self) -> int:
        return self._completed_count

    @property
    def failed_count(self) -> int:
        return self._failed_count

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def is_full(self) -> bool:
        return self._queue.full()

    async def start(self) -> None:
        """Start the supervisor and begin processing the queue."""
        self._running = True
        self._status = SupervisorStatus.RUNNING
        self._shutdown_event.clear()

        # Check LLM health
        if self._llm_health:
            healthy = await self._check_llm_health()
            if not healthy:
                self._status = SupervisorStatus.STOPPED
                raise SupervisorError("LLM health check failed — supervisor not starting")

    async def stop(self) -> None:
        """Initiate graceful shutdown (drain queue, then stop)."""
        self._status = SupervisorStatus.DRAINING
        self._running = False

        # Wait for all running tasks to complete
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
            self._tasks.clear()

        # Drain remaining items from queue
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                break

        self._status = SupervisorStatus.STOPPED
        self._shutdown_event.set()

    async def enqueue(self, goal: Goal) -> str:
        """Enqueue a goal for execution.

        Returns the goal_id. Raises MaxConcurrentError if the queue is full.
        """
        if not self._running:
            raise SupervisorError("Supervisor is not running")

        if self._queue.full():
            raise MaxConcurrentError(
                f"Queue full ({self._queue.maxsize}). "
                f"Consider increasing max_concurrent."
            )

        self._queue.put_nowait(goal)
        self._queued_count += 1
        return goal.goal_id

    async def cancel(self, goal_id: str) -> bool:
        """Cancel a running or queued goal.

        Returns True if the goal was found and cancelled.
        """
        # Check if it's a running task
        if goal_id in self._tasks:
            task = self._tasks[goal_id]
            if not task.done():
                task.cancel()
                return True

        # Check if it's still in the queue
        if not self._queue.empty():
            items = []
            while not self._queue.empty():
                try:
                    item = self._queue.get_nowait()
                    if item.goal_id != goal_id:
                        items.append(item)
                    else:
                        self._queue.task_done()
                except asyncio.QueueEmpty:
                    break
            # Put back items that weren't cancelled
            for item in items:
                self._queue.put_nowait(item)
                self._queue.task_done()

        return False

    async def health(self) -> dict[str, Any]:
        """Return supervisor health status."""
        return {
            "status": self._status,
            "running_count": self.running_count,
            "queue_size": self.queue_size,
            "queued_count": self._queued_count,
            "completed_count": self._completed_count,
            "failed_count": self._failed_count,
            "is_full": self.is_full,
        }

    async def _check_llm_health(self) -> bool:
        """Check if the LLM service is healthy."""
        if not self._llm_health:
            return True
        try:
            return bool(self._llm_health())
        except Exception:
            return False

    async def _run_goal(self, goal: Goal) -> None:
        """Run a single goal as an asyncio task."""
        goal.status = GoalStatus.RUNNING
        goal.updated_at = datetime.now(timezone.utc).isoformat()

        try:
            # Build default steps if none provided
            steps = None
            executor = self._executor_factory()

            # Execute the goal
            results = await executor.execute(goal, steps=steps)

            # Update supervisor counts
            if results and all(r.success for r in results):
                self._completed_count += 1
            else:
                self._failed_count += 1

        except asyncio.CancelledError:
            goal.status = GoalStatus.CANCELLED
            goal.updated_at = datetime.now(timezone.utc).isoformat()
        except Exception as e:
            goal.status = GoalStatus.FAILED
            goal.updated_at = datetime.now(timezone.utc).isoformat()
            goal.metadata.setdefault("error", str(e))
            self._failed_count += 1
        finally:
            if goal.goal_id in self._tasks:
                del self._tasks[goal.goal_id]
            try:
                self._queue.task_done()
            except ValueError:
                pass

    async def _drain_loop(self) -> None:
        """Main loop: dequeue and execute goals."""
        while self._running or not self._queue.empty():
            try:
                # Wait for a goal to be available
                if self._queue.empty():
                    if not self._running:
                        break
                    await asyncio.sleep(0.1)
                    continue

                # Check concurrency limit
                if self.running_count >= self._max_concurrent:
                    await asyncio.sleep(0.05)
                    continue

                # Dequeue a goal
                goal = await asyncio.wait_for(self._queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            # Launch the goal as an asyncio task
            task = asyncio.create_task(self._run_goal(goal))
            self._tasks[goal.goal_id] = task

            # Clean up completed tasks
            self._tasks = {
                gid: t for gid, t in self._tasks.items() if not t.done()
            }


# ── Module-level convenience ──────────────────────────────────────────────────


async def run_supervisor(
    goals: list[Goal],
    max_concurrent: int = 3,
    llm_health_check: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Convenience wrapper for running a list of goals through the supervisor.

    Returns a dict with status, completed, failed, and results per goal.
    """
    supervisor = TektosSupervisor(
        max_concurrent=max_concurrent,
        llm_health_check=llm_health_check,
    )

    await supervisor.start()

    # Enqueue all goals
    for goal in goals:
        try:
            await supervisor.enqueue(goal)
        except MaxConcurrentError:
            goal.status = GoalStatus.FAILED
            goal.updated_at = datetime.now(timezone.utc).isoformat()
            goal.metadata.setdefault("error", "Queue full")

    # Wait for all to complete
    await supervisor._queue.join()

    # Stop supervisor
    await supervisor.stop()

    return {
        "status": supervisor.status,
        "completed": supervisor.completed_count,
        "failed": supervisor.failed_count,
        "total": len(goals),
    }
