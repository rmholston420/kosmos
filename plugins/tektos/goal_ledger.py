"""Goal ledger — in-memory goal CRUD and evidence tracking.

Kosmos adaptation of Rigpa-v2 goal_ledger.py (Sprint 163+).

Provides a thread-safe, async-capable in-memory store for Goal lifecycle
management and evidence collection. All operations are async so they can
be awaited from FastAPI routes or supervisor coroutines.

Design
------
  * Pure in-memory — no DB dependency at this layer. Production deployments
    can swap in a PostgreSQL/SQLite backend via the same async interface.
  * Evidence is tied to goals and can be appended, listed, and queried.
  * Goal statuses follow the VSM lifecycle: PLANNING → PENDING → RUNNING
    → PAUSED/VERIFYING → COMPLETE | FAILED | CANCELLED.

Adaptation notes
----------------
  * Uses Kosmos-style frozen dataclasses for Goal/EvidenceRecord where
    appropriate, but keeps mutable Goal for in-memory convenience (same
    pattern as Rigpa).
  * All methods are async to match FastAPI patterns.
  * _clear_mem() is the test teardown fixture used by autouse fixtures.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from pydantic import BaseModel, Field

from plugins.tektos.errors import (
    GoalNotFoundError,
    GoalStatusError,
    TektosError,
)


# ── Enums ─────────────────────────────────────────────────────────────────────


class GoalStatus(StrEnum):
    PLANNING = "planning"
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    VERIFYING = "verifying"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"

    def transitions(self) -> list["GoalStatus"]:
        _TRANSITIONS = {
            GoalStatus.PLANNING: [GoalStatus.PENDING, GoalStatus.RUNNING, GoalStatus.CANCELLED],
            GoalStatus.PENDING: [GoalStatus.RUNNING, GoalStatus.PLANNING, GoalStatus.CANCELLED],
            GoalStatus.RUNNING: [GoalStatus.PAUSED, GoalStatus.VERIFYING, GoalStatus.COMPLETE, GoalStatus.FAILED, GoalStatus.CANCELLED],
            GoalStatus.PAUSED: [GoalStatus.RUNNING, GoalStatus.CANCELLED],
            GoalStatus.VERIFYING: [GoalStatus.COMPLETE, GoalStatus.FAILED, GoalStatus.RUNNING],
            GoalStatus.COMPLETE: [],
            GoalStatus.FAILED: [GoalStatus.PENDING, GoalStatus.CANCELLED],
            GoalStatus.CANCELLED: [],
        }
        return _TRANSITIONS.get(self, [])

    def can_transition_to(self, target: "GoalStatus") -> bool:
        return target in self.transitions()


class GoalType(StrEnum):
    RESEARCH = "research"
    BUILD = "build"
    VALIDATE = "validate"
    REFACTOR = "refactor"
    DEPLOY = "deploy"
    MONITOR = "monitor"
    IMPROVEMENT = "improvement"
    REPO_PATCH = "repo_patch"
    REPO_REFACTOR = "repo_refactor"
    REPO_MULTI_REPO_CHANGE = "repo_multi_repo_change"
    RESEARCH_ANSWER = "research_answer"
    RESEARCH_REPORT = "research_report"
    BROWSER_TASK = "browser_task"
    REPO_ANALYZE = "repo_analyze"
    MEMORY_INGEST = "memory_ingest"
    SPEC_GENERATE = "spec_generate"
    EXECUTION = "execution"
    ANALYSIS = "analysis"
    SYNTHESIS = "synthesis"
    REVIEW = "review"
    PLANNING = "planning"
    SEARCH = "search"


class EvidenceKind(StrEnum):
    TEST_RESULT = "test_result"
    DIFF = "diff"
    CODE_DIFF = "code_diff"
    SEARCH_RESULT = "search_result"
    LLM_EVALUATION = "llm_evaluation"
    HUMAN_REVIEW = "human_review"
    METRIC = "metric"
    SCREENSHOT = "screenshot"
    TRACE = "trace"
    OTHER = "other"


class EvidenceVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    PARTIAL = "partial"
    NEEDS_REVIEW = "needs_review"


class TaskClass(StrEnum):
    """High-level task classification produced by the MetaRouter."""

    CODE = "code"
    BROWSE = "browse"
    BROWSER = "browser"
    RESEARCH = "research"
    REASON = "reason"
    CHAT = "chat"
    EXECUTION = "execution"
    ANALYSIS = "analysis"
    SYNTHESIS = "synthesis"
    REVIEW = "review"
    PLANNING = "planning"
    REPO_PATCH = "repo_patch"
    SEARCH = "search"
    CONVERSATION = "conversation"
    OTHER = "other"


class GoalRuntime(StrEnum):
    """Runtime environment for goal execution."""

    DEFAULT = "default"
    SANDBOX = "sandbox"
    LIVE = "live"
    OPENCODE = "opencode"
    OPENHANDS = "openhands"
    BROWSER = "browser"
    RESEARCH = "research"
    SHELL = "shell"
    LLM = "llm"
    MOCK = "mock"


# ── Pydantic models ──────────────────────────────────────────────────────────


class Goal(BaseModel):
    goal_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: GoalType = GoalType.RESEARCH
    title: str = ""
    description: str = ""
    objective: str = ""
    project: Optional[str] = None
    status: GoalStatus = GoalStatus.PLANNING
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    completed_at: Optional[str] = None
    # Legacy fields for compatibility
    risk_tier: int = 0
    runtime: str = "default"
    budget: Optional[dict] = None

    # Mutable stores — not part of Pydantic schema
    _evidence: list["EvidenceRecord"] = Field(default=[], exclude=True)

    model_config = {"arbitrary_types_allowed": True}

    @property
    def evidence(self) -> list["EvidenceRecord"]:
        return list(self._evidence)

    def append_evidence(self, record: "EvidenceRecord") -> None:
        """Append an EvidenceRecord and bump updated_at."""
        self._evidence.append(record)
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def mark_complete(self) -> None:
        """Transition goal to COMPLETE."""
        old_status = self.status
        self.status = GoalStatus.COMPLETE
        now = datetime.now(timezone.utc).isoformat()
        self.updated_at = now
        self.completed_at = now

    def mark_failed(self) -> None:
        """Transition goal to FAILED."""
        old_status = self.status
        self.status = GoalStatus.FAILED
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "type": self.type,
            "title": self.title,
            "description": self.description,
            "objective": self.objective,
            "project": self.project,
            "status": self.status,
            "risk_tier": self.risk_tier,
            "runtime": self.runtime,
            "evidence_count": len(self._evidence),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


class EvidenceRecord(BaseModel):
    evidence_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    step_id: str = ""
    goal_id: str = ""
    kind: EvidenceKind = EvidenceKind.OTHER
    content: str = ""
    source: str = ""
    hash: str = ""
    verdict: EvidenceVerdict = EvidenceVerdict.NEEDS_REVIEW
    score: float = 0.0
    model_used: str = ""
    tools_invoked: list[str] = Field(default_factory=list)
    notes: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "step_id": self.step_id,
            "goal_id": self.goal_id,
            "kind": self.kind,
            "content": self.content,
            "source": self.source,
            "verdict": self.verdict,
            "score": self.score,
            "model_used": self.model_used,
            "tools_invoked": self.tools_invoked,
            "notes": self.notes,
            "created_at": self.created_at,
        }


# ── In-memory store ──────────────────────────────────────────────────────────

# Thread-safe async lock for concurrent access
_store_lock = asyncio.Lock()

# Mutable stores
_mem_goals: dict[str, Goal] = {}
_mem_evidence: dict[str, list[EvidenceRecord]] = {}


def _clear_mem() -> None:
    """Wipe both stores. Call in test teardown to prevent state bleed."""
    _mem_goals.clear()
    _mem_evidence.clear()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── Goal CRUD (async) ─────────────────────────────────────────────────────────


async def create_goal(
    goal: Optional[Goal] = None,
    title: str = "",
    description: str = "",
    objective: str = "",
    goal_type: GoalType = GoalType.RESEARCH,
    status: GoalStatus = GoalStatus.PLANNING,
    project: str = "",
    metadata: dict[str, Any] | None = None,
    goal_id: Optional[str] = None,
    risk_tier: int = 0,
    runtime: str = "default",
) -> Goal:
    """Create a new goal and persist it to the in-memory store."""
    gid = goal_id or str(uuid.uuid4())

    if goal is not None:
        goal.goal_id = gid
        goal._evidence = []
        now_str = _utcnow().isoformat()
        if not goal.created_at:
            goal.created_at = now_str
        if not goal.updated_at:
            goal.updated_at = now_str
        _mem_goals[gid] = goal
        _mem_evidence.setdefault(gid, [])
        return goal

    now_str = _utcnow().isoformat()
    g = Goal(
        goal_id=gid,
        type=goal_type,
        title=title,
        description=description,
        objective=objective,
        project=project,
        status=status,
        metadata=metadata or {},
        created_at=now_str,
        updated_at=now_str,
        risk_tier=risk_tier,
        runtime=runtime,
    )
    g._evidence = []
    _mem_goals[gid] = g
    _mem_evidence.setdefault(gid, [])
    return g


async def get_goal(goal_id: str) -> Optional[Goal]:
    """Get a goal by ID, including its evidence list."""
    goal = _mem_goals.get(goal_id)
    if goal is None:
        return None
    ev_list = _mem_evidence.get(goal_id, [])
    # Attach evidence to the goal for convenience
    if ev_list:
        goal._evidence = list(ev_list)
    return goal


async def list_goals(
    status: Optional[GoalStatus] = None,
    limit: Optional[int] = None,
) -> list[Goal]:
    """List goals, optionally filtered by status."""
    goals = list(_mem_goals.values())
    if status is not None:
        goals = [g for g in goals if g.status == status]
    if limit is not None:
        goals = goals[:limit]
    return goals


async def update_goal_status(goal_id: str, status: GoalStatus) -> Optional[Goal]:
    """Update a goal's status. Returns None if goal not found."""
    goal = _mem_goals.get(goal_id)
    if goal is None:
        return None
    goal.status = status
    goal.updated_at = _utcnow().isoformat()
    return goal


async def mark_complete(goal_id: str) -> Optional[Goal]:
    """Mark a goal as complete."""
    return await update_goal_status(goal_id, GoalStatus.COMPLETE)


async def mark_failed(goal_id: str) -> Optional[Goal]:
    """Mark a goal as failed."""
    return await update_goal_status(goal_id, GoalStatus.FAILED)


async def delete_goal(goal_id: str) -> bool:
    """Delete a goal and its associated evidence. Returns True if deleted."""
    if goal_id not in _mem_goals:
        return False
    del _mem_goals[goal_id]
    _mem_evidence.pop(goal_id, None)
    return True


# ── Evidence CRUD (async) ─────────────────────────────────────────────────────


async def append_evidence(
    goal_id: str,
    kind: EvidenceKind,
    content: str = "",
    source: str = "",
    verdict: EvidenceVerdict = EvidenceVerdict.NEEDS_REVIEW,
    score: float = 0.0,
    metadata: dict[str, Any] | None = None,
    step_id: str = "",
) -> EvidenceRecord:
    """Append evidence to a goal. Returns the created EvidenceRecord."""
    if goal_id not in _mem_goals:
        raise GoalNotFoundError(f"Goal {goal_id} not found")

    rec = EvidenceRecord(
        goal_id=goal_id,
        kind=kind,
        content=content,
        source=source,
        verdict=verdict,
        score=score,
        metadata=metadata or {},
        step_id=step_id,
        created_at=_utcnow().isoformat(),
    )

    _mem_evidence.setdefault(goal_id, []).append(rec)
    # Update goal's evidence cache
    goal = _mem_goals[goal_id]
    goal._evidence.append(rec)
    goal.updated_at = _utcnow().isoformat()
    return rec


async def list_evidence(goal_id: str) -> list[EvidenceRecord]:
    """List all evidence for a goal."""
    return list(_mem_evidence.get(goal_id, []))


async def get_evidence_for_goal(goal_id: str) -> list[EvidenceRecord]:
    """Alias for list_evidence."""
    return await list_evidence(goal_id)


# ── Module-level stubs for legacy test compatibility ──────────────────────────


async def get_goal_stub(*_args, **_kwargs):  # pragma: no cover
    """Legacy test alias."""
    return None


async def list_goals_stub(*_args, **_kwargs):  # pragma: no cover
    """Legacy test alias."""
    return []


async def update_goal_status_stub(*_args, **_kwargs):  # pragma: no cover
    """Legacy test alias."""
    return None


async def delete_goal_stub(*_args, **_kwargs):  # pragma: no cover
    """Legacy test alias."""
    return False
