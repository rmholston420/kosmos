"""Goal executor — step-by-step execution with permission gating.

Kosmos adaptation of Rigpa-v2 goal_executor.py (Sprint 200+).

Executes a Goal's plan step-by-step, with:
  * EEG biofeedback blocking (fatigued/distracted → block action)
  * MCP server allowlist enforcement
  * Token budget enforcement (max_tokens, warn_at_tokens)
  * Permission tier escalation (via permission_gate)
  * Evidence collection at each step
  * Memory context injection

Design
------
  * Pure Python — no HTTP, no FastAPI coupling. This is the execution engine.
  * Uses GoalRecord from goal_ledger for state management.
  * Step execution is pluggable via RuntimeAdapter interface.
  * Every step is recorded as evidence for the goal ledger.

Adaptation notes
----------------
  * GoalRecord uses frozen dataclass (Kosmos style) instead of Pydantic.
  * RuntimeAdapter is a Protocol for type-safe mockability.
  * Token budget is a simple counter (not LLM-provider-specific).
  * EEG gate checks FocusState before high-tier actions.
"""
from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from plugins.tektos.errors import TektosError
from plugins.tektos.goal_ledger import (
    EvidenceKind,
    EvidenceRecord,
    EvidenceVerdict,
    Goal,
    GoalStatus,
)
from plugins.tektos.permission_gate import (
    FocusState,
    PermissionAuditEntry,
    PermissionRequest,
    PermissionTier,
    check_permission,
    is_eeg_blocked,
)


# ── Domain types ──────────────────────────────────────────────────────────────


class StepKind(StrEnum):
    """Kind of step a goal executor can perform."""

    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    HUMAN_REVIEW = "human_review"
    EVIDENCE_CHECK = "evidence_check"
    BROWSER_ACTION = "browser_action"
    FILE_WRITE = "file_write"
    FILE_READ = "file_read"
    SHELL_RUN = "shell_run"
    MEMORY_WRITE = "memory_write"
    MEMORY_READ = "memory_read"
    DEPLOY = "deploy"


@dataclass(frozen=True, slots=True)
class StepRecord:
    """Immutable snapshot of a Goal's execution state."""

    goal_id: str
    title: str
    description: str
    objective: str
    status: GoalStatus = GoalStatus.PLANNING
    current_step: int = 0
    total_steps: int = 0
    tokens_used: int = 0
    max_tokens: int = 0  # 0 = unlimited
    evidence_requirements: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def progress_pct(self) -> float:
        if self.total_steps == 0:
            return 0.0
        return min(100.0, (self.current_step / self.total_steps) * 100)

    @property
    def tokens_remaining(self) -> int:
        if self.max_tokens == 0:
            return 0  # unlimited
        remaining = self.max_tokens - self.tokens_used
        return max(0, remaining)

    @property
    def tokens_warned(self) -> bool:
        if self.max_tokens == 0:
            return False
        return self.tokens_used >= self.max_tokens * 0.8


class StepResult:
    """Result of executing a single step."""

    def __init__(
        self,
        step_id: str,
        step_kind: StepKind,
        success: bool,
        output: str = "",
        tokens_used: int = 0,
        evidence: EvidenceRecord | None = None,
        error: str = "",
    ):
        self.step_id = step_id
        self.step_kind = step_kind
        self.success = success
        self.output = output
        self.tokens_used = tokens_used
        self.evidence = evidence
        self.error = error

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "step_kind": self.step_kind.value,
            "success": self.success,
            "output": self.output[:500],  # truncate long outputs
            "tokens_used": self.tokens_used,
            "error": self.error,
            "evidence_kind": self.evidence.kind.value if self.evidence else None,
            "evidence_verdict": self.evidence.verdict.value if self.evidence else None,
        }


# ── Runtime adapter protocol ──────────────────────────────────────────────────


class RuntimeAdapter:
    """Protocol for pluggable execution runtimes.

    Implementations handle the actual execution of steps (LLM calls,
    file writes, shell commands, browser actions, etc.).
    """

    async def execute_step(
        self,
        step_kind: StepKind,
        payload: dict[str, Any],
        goal: Goal,
    ) -> StepResult:
        """Execute a single step and return the result."""
        raise NotImplementedError


class MockAdapter(RuntimeAdapter):
    """Mock runtime for testing — always succeeds."""

    async def execute_step(
        self,
        step_kind: StepKind,
        payload: dict[str, Any],
        goal: Goal,
    ) -> StepResult:
        return StepResult(
            step_id=str(uuid.uuid4()),
            step_kind=step_kind,
            success=True,
            output=f"[mock] {step_kind.value} executed",
            tokens_used=0,
            evidence=EvidenceRecord(
                kind=EvidenceKind.TEST_RESULT,
                content="[mock] Step executed successfully",
                source="mock_adapter",
                verdict=EvidenceVerdict.PASS,
            ),
        )


# ── MCP policy checker ────────────────────────────────────────────────────────


class MCPServerPolicy:
    """Enforce which MCP servers a goal is allowed to use."""

    def __init__(self, allowed: Optional[set[str]] = None):
        self._allowed = allowed or set()

    def is_allowed(self, server_name: str) -> bool:
        """Check if an MCP server is in the allowlist."""
        if not self._allowed:
            return True  # no policy = allow all
        return server_name in self._allowed

    def audit_step(self, tools_invoked: list[str]) -> list[str]:
        """Return list of disallowed tool/server names found in a step."""
        violations = []
        for tool in tools_invoked:
            server = tool.split(".")[0] if "." in tool else tool
            if not self.is_allowed(server):
                violations.append(f"Disallowed MCP server: {server} (tool: {tool})")
        return violations


# ── EEG biofeedback gate ──────────────────────────────────────────────────────


class EEGGate:
    """EEG-derived cognitive state gate for biometric permission enforcement."""

    def __init__(self, enabled: bool = True):
        self._enabled = enabled
        self._current_state: Optional[FocusState] = None

    def inject_state(self, state: FocusState) -> None:
        """Update the current EEG focus state."""
        self._current_state = state

    def get_state(self) -> Optional[FocusState]:
        return self._current_state

    def is_blocked(self, required_tier: PermissionTier) -> bool:
        """Check if current EEG state blocks the requested tier."""
        if not self._enabled or self._current_state is None:
            return False
        return is_eeg_blocked(required_tier, self._current_state)

    def get_block_reason(self, required_tier: PermissionTier) -> Optional[str]:
        """Return reason string if blocked, None if allowed."""
        if not self.is_blocked(required_tier):
            return None
        state = self._current_state or FocusState.NEUTRAL
        tier_name = required_tier.name
        if state == FocusState.FATIGUED:
            return f"Operator fatigued (FocusState={state.value}) — tier {tier_name} blocked"
        if state == FocusState.DISTRACTED:
            return f"Operator distracted (FocusState={state.value}) — tier {tier_name} blocked"
        return f"EEG gate blocks tier {tier_name} in state {state.value}"


# ── Step plan ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StepPlan:
    """A single step in a goal's execution plan."""

    step_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    kind: StepKind = StepKind.LLM_CALL
    description: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    min_tier: PermissionTier = PermissionTier.READ_ONLY
    requires_mcp_server: str = ""
    estimated_tokens: int = 0


def build_steps_for_goal(goal: Goal, objective: str) -> list[StepPlan]:
    """Build a default step plan from a goal's objective.

    Generates a simple 3-step plan:
      1. LLM_CALL — plan the approach
      2. TOOL_CALL — execute the work
      3. EVIDENCE_CHECK — verify and collect evidence
    """
    steps = [
        StepPlan(
            kind=StepKind.LLM_CALL,
            description=f"Plan approach for: {objective[:100]}",
            payload={"objective": objective},
            min_tier=PermissionTier.READ_ONLY,
        ),
        StepPlan(
            kind=StepKind.TOOL_CALL,
            description=f"Execute: {objective[:100]}",
            payload={"objective": objective, "mode": "auto"},
            min_tier=PermissionTier.LOCAL_WRITE,
        ),
        StepPlan(
            kind=StepKind.EVIDENCE_CHECK,
            description=f"Verify evidence for: {objective[:100]}",
            payload={"objective": objective},
            min_tier=PermissionTier.LOCAL_EXECUTE,
        ),
    ]
    return steps


# ── Core executor ─────────────────────────────────────────────────────────────


class GoalExecutor:
    """Step-by-step goal execution engine with EEG gating and token budgets.

    Parameters
    ----------
    runtime:
        The RuntimeAdapter used to execute individual steps.
    eeg_gate:
        Optional EEG gate for biometric permission enforcement.
    mcp_policy:
        Optional MCP server allowlist policy.
    max_tokens:
        Total token budget for the goal (0 = unlimited).
    max_steps:
        Maximum number of steps before forced termination.
    warn_at_tokens:
        Emit a warning when token usage reaches this threshold.
    """

    def __init__(
        self,
        runtime: Optional[RuntimeAdapter] = None,
        eeg_gate: Optional[EEGGate] = None,
        mcp_policy: Optional[MCPServerPolicy] = None,
        max_tokens: int = 0,
        max_steps: int = 0,
        warn_at_tokens: int = 0,
    ):
        self._runtime = runtime or MockAdapter()
        self._eeg_gate = eeg_gate or EEGGate()
        self._mcp_policy = mcp_policy or MCPServerPolicy()
        self._max_tokens = max_tokens
        self._max_steps = max_steps
        self._warn_at_tokens = warn_at_tokens
        self._steps: list[StepResult] = []
        self._current_tokens = 0
        self._current_step = 0
        self._current_goal: Optional[Goal] = None

    @property
    def steps(self) -> list[StepResult]:
        return list(self._steps)

    @property
    def current_tokens_used(self) -> int:
        return self._current_tokens

    async def execute(
        self,
        goal: Goal,
        steps: Optional[list[StepPlan]] = None,
    ) -> list[StepResult]:
        """Execute a goal's plan step-by-step.

        Parameters
        ----------
        goal:
            The Goal to execute.
        steps:
            Optional list of StepPlan objects. If None, built from goal's objective.

        Returns
        -------
        list[StepResult] — one per step, in execution order.
        """
        self._current_goal = goal
        self._steps = []
        self._current_tokens = 0
        self._current_step = 0

        if steps is None:
            steps = build_steps_for_goal(goal, goal.objective or goal.description)

        goal.status = GoalStatus.RUNNING
        goal.updated_at = datetime.now(timezone.utc).isoformat()

        for i, step_plan in enumerate(steps):
            # Enforce max steps
            if self._max_steps > 0 and self._current_step >= self._max_steps:
                result = StepResult(
                    step_id=step_plan.step_id,
                    step_kind=step_plan.kind,
                    success=False,
                    error=f"Max steps ({self._max_steps}) exceeded",
                )
                self._steps.append(result)
                break

            # Enforce token budget
            if self._max_tokens > 0 and self._current_tokens >= self._max_tokens:
                result = StepResult(
                    step_id=step_plan.step_id,
                    step_kind=step_plan.kind,
                    success=False,
                    error=f"Token budget ({self._max_tokens}) exhausted",
                )
                self._steps.append(result)
                break

            # Warn about token budget
            if self._warn_at_tokens > 0 and self._current_tokens >= self._warn_at_tokens:
                if goal.metadata is None:
                    goal.metadata = {}
                goal.metadata.setdefault("token_warnings", []).append(
                    f"Token usage {self._current_tokens} >= {self._warn_at_tokens}"
                )

            # Execute the step
            result = await self._execute_step(step_plan, goal)
            self._steps.append(result)

            # Track tokens
            self._current_tokens += result.tokens_used

            # Track progress
            self._current_step += 1

            # Stop on first failure (unless step is an evidence check)
            if not result.success and step_plan.kind != StepKind.EVIDENCE_CHECK:
                goal.status = GoalStatus.FAILED
                goal.updated_at = datetime.now(timezone.utc).isoformat()
                return self._steps

        # Mark complete if all steps succeeded
        if self._steps and all(s.success for s in self._steps):
            goal.mark_complete()

        return self._steps

    async def _execute_step(
        self,
        step: StepPlan,
        goal: Goal,
    ) -> StepResult:
        """Execute a single step with all gating checks."""
        # 1. EEG gate check
        if self._eeg_gate.is_blocked(step.min_tier):
            reason = self._eeg_gate.get_block_reason(step.min_tier) or ""
            return StepResult(
                step_id=step.step_id,
                step_kind=step.kind,
                success=False,
                error=f"EEG gate blocked: {reason}",
            )

        # 2. Permission check
        approved, audit = check_permission(
            goal_id=goal.goal_id,
            current_tier=PermissionTier.READ_ONLY,
            requested_tier=step.min_tier,
            reason=f"Step {self._current_step}: {step.kind.value}",
            eeg_state=self._eeg_gate.get_state(),
        )
        if not approved:
            return StepResult(
                step_id=step.step_id,
                step_kind=step.kind,
                success=False,
                error=f"Permission denied: {audit.reason}",
                evidence=EvidenceRecord(
                    kind=EvidenceKind.TRACE,
                    content=f"Permission denied: {audit.reason}",
                    source="goal_executor",
                    verdict=EvidenceVerdict.NEEDS_REVIEW,
                ),
            )

        # 3. MCP policy check
        if step.requires_mcp_server:
            if not self._mcp_policy.is_allowed(step.requires_mcp_server):
                return StepResult(
                    step_id=step.step_id,
                    step_kind=step.kind,
                    success=False,
                    error=f"MCP server '{step.requires_mcp_server}' not in allowlist",
                )

        # 4. Execute via runtime adapter
        result = await self._runtime.execute_step(step.kind, step.payload, goal)

        # 5. Record evidence
        if result.evidence:
            result.evidence.goal_id = goal.goal_id
            goal._evidence.append(result.evidence)
            goal.updated_at = datetime.now(timezone.utc).isoformat()

        return result

    async def cancel(self) -> None:
        """Cancel the current goal execution."""
        if self._current_goal:
            self._current_goal.status = GoalStatus.CANCELLED
            self._current_goal.updated_at = datetime.now(timezone.utc).isoformat()

    def get_status(self) -> dict[str, Any]:
        """Get current executor status."""
        return {
            "steps_executed": len(self._steps),
            "steps_succeeded": sum(1 for s in self._steps if s.success),
            "steps_failed": sum(1 for s in self._steps if not s.success),
            "tokens_used": self._current_tokens,
            "current_goal": self._current_goal.goal_id if self._current_goal else None,
            "eeg_state": self._eeg_gate.get_state().value if self._eeg_gate.get_state() else None,
        }


# ── Module-level convenience ──────────────────────────────────────────────────


async def execute_goal(
    goal: Goal,
    steps: Optional[list[StepPlan]] = None,
    runtime: Optional[RuntimeAdapter] = None,
    eeg_gate: Optional[EEGGate] = None,
    max_tokens: int = 0,
    max_steps: int = 0,
) -> list[StepResult]:
    """Convenience wrapper for single-step goal execution."""
    executor = GoalExecutor(
        runtime=runtime,
        eeg_gate=eeg_gate,
        max_tokens=max_tokens,
        max_steps=max_steps,
    )
    return await executor.execute(goal, steps=steps)
