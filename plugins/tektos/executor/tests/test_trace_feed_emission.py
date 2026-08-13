"""ADR-080 TraceFeedPort emission contract tests for TektosExecutorLoop.

Proves:
- Every task attempt emits two ``TraceEvent``s (``in_progress`` on start,
  ``succeeded``/``failed`` on completion).
- Skipped tasks emit a single ``succeeded`` event.
- When ``trace_feed`` is ``None``, all emissions are no-ops (backward compat).

Follows the existing test_loop.py pattern: FakeLLM, FakeMemory, FakePatcher,
and monkey-patches ``loop_module.Patcher`` so the real executor code runs.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any

sys.path.insert(0, "/home/rmholston/dev/kosmos")

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from plugins.tektos.executor.loop import (
    PlanExecutionResult,
    TektosExecutorLoop,
)
from plugins.tektos.executor.patcher import PatchApplied, PatchRejected
from plugins.tektos.executor.policy import (
    TEKTOS_EXECUTOR_CONFIDENCE_ATTEMPT_1,
    TEKTOS_EXECUTOR_MAX_ATTEMPTS,
    PlanResult,
    TaskResult,
)
from plugins.tektos.executor.resource_guard import (
    ColossusResourceGuard,
    GuardResult,
    GuardVerdict,
)
from plugins.tektos.openspec.models import (
    Artifact,
    ArtifactKind,
    Plan,
    TaskItem,
)
from ports.sandbox import SandboxHandle
from ports.trace_feed import InMemoryTraceFeedAdapter, TraceEvent


# ── Fakes ───────────────────────────────────────────────────────────


class FakeLLM:
    """Scripted LLMPort."""

    def __init__(self, responses: list[str] | None = None) -> None:
        self.responses = responses or []
        self.calls: list[dict[str, Any]] = []
        self._idx = 0

    async def generate_text(
        self,
        *,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        **options: Any,
    ) -> str:
        self.calls.append(
            {"prompt": prompt, "model": model, "system": system}
        )
        if self._idx >= len(self.responses):
            raise AssertionError(f"FakeLLM exhausted (called {self._idx} times)")
        result = self.responses[self._idx]
        self._idx += 1
        return result

    async def generate(self, **_: Any) -> dict[str, Any]:
        raise NotImplementedError
    async def chat(self, **_: Any) -> dict[str, Any]:
        raise NotImplementedError
    def generate_stream(self, **_: Any):
        raise NotImplementedError
    def is_healthy(self) -> bool:
        return True
    async def list_models(self) -> list[dict[str, Any]]:
        return []
    async def pull_model(self, **_: Any) -> None:
        return None
    async def delete_model(self, **_: Any) -> None:
        return None


class FakeMemory:
    """Records every write_event call verbatim."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def write_event(
        self,
        subject: str,
        predicate: str,
        object: str,
        *,
        provenance: str,
        confidence: float,
        source_citation: str | None = None,
        pii_tier: str = "Public",
        attributes: dict[str, Any] | None = None,
    ) -> str:
        self.events.append({
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "provenance": provenance,
            "confidence": confidence,
            "attributes": attributes or {},
        })
        return f"evt-{len(self.events)}"


@dataclass
class _PatcherOutcomeScript:
    """One scripted patcher.try_apply outcome."""
    kind: str  # "applied" | "rejected"
    commit_sha: str = ""
    files_changed: tuple[str, ...] = ()
    reject_stderr: str = ""
    exit_code: int = 0


class FakePatcher:
    """A Patcher stand-in that returns pre-scripted results."""

    def __init__(self, outcomes: list[_PatcherOutcomeScript]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.resets = 0

    async def try_apply(
        self, *, patch: str, commit_message: str
    ) -> PatchApplied | PatchRejected:
        self.calls.append({"patch": patch, "commit_message": commit_message})
        if not self._outcomes:
            raise AssertionError("FakePatcher exhausted")
        o = self._outcomes.pop(0)
        if o.kind == "applied":
            return PatchApplied(
                commit_sha=o.commit_sha,
                files_changed=o.files_changed,
            )
        return PatchRejected(
            reject_stderr=o.reject_stderr,
            exit_code=o.exit_code,
        )

    async def reset_worktree(self) -> None:
        self.resets += 1


# ── Helpers ─────────────────────────────────────────────────────────


def _artifact(kind: ArtifactKind, name: str) -> Artifact:
    return Artifact(
        kind=kind,
        relative_path=name,
        byte_count=1,
        section_headers=(),
        non_empty_section_count=1,
        completeness_confidence=1.0,
    )


def _plan(*, change_id: str, tasks: list[TaskItem]) -> Plan:
    proposal = _artifact(ArtifactKind.PROPOSAL, "proposal.md")
    return Plan(
        change_id=change_id,
        change_dir=f"/tmp/{change_id}",
        proposal=proposal,
        design=None,
        tasks_artifact=_artifact(ArtifactKind.TASKS, "tasks.md"),
        tasks=tuple(tasks),
        delta_specs=(),
        artifact_count=2,
        mean_completeness=1.0,
        rendered_summary=f"{change_id}: {len(tasks)} tasks",
    )


def _handle(change_id: str = "add-feature") -> SandboxHandle:
    from pathlib import Path
    from ports.sandbox import SandboxHandle
    return SandboxHandle(
        change_id=change_id,
        worktree_path=Path(f"/tmp/wt-{change_id}"),
        branch=f"tektos/{change_id}",
        base_ref="deadbeef" * 5,
        enforce_boundary=True,
    )


def _ok_guard() -> ColossusResourceGuard:
    class _OkGuard:
        def check(self) -> GuardResult:
            return GuardResult(
                verdict=GuardVerdict.OK,
                vram_free_mib=25000,
                ram_available_mib=100000,
                reason="",
            )
    return _OkGuard()  # type: ignore[return-value]


def _make_loop(
    *,
    llm: FakeLLM,
    memory: FakeMemory,
    patcher: FakePatcher,
    trace_feed: InMemoryTraceFeedAdapter | None = None,
    guard: ColossusResourceGuard | None = None,
) -> TektosExecutorLoop:
    """Build a loop with monkey-patched Patcher class."""
    loop = TektosExecutorLoop(
        llm=llm,  # type: ignore[arg-type]
        memory=memory,  # type: ignore[arg-type]
        sandbox=MagicMock(),
        resource_guard=guard or _ok_guard(),
        trace_feed=trace_feed,
    )
    import plugins.tektos.executor.loop as loop_module
    loop_module.Patcher = lambda *a, **kw: patcher
    return loop


# ── Tests ───────────────────────────────────────────────────────────


class TestTraceFeedInProgress:
    """Every task attempt emits ``in_progress`` at the start."""

    @pytest.mark.asyncio
    async def test_single_task_emits_in_progress(self):
        """Attempt 1 emits ``in_progress`` before any LLM call."""
        memory = FakeMemory()
        llm = FakeLLM(["--- diff attempt 1 ---\n"])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="applied",
                commit_sha="abc123",
                files_changed=("src/x.py",),
            )
        ])
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        # Subscribe to capture events
        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="test-change-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.SUCCEEDED

        # Must have emitted in_progress for task 0, attempt 1
        in_progress_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "in_progress"
        ]
        assert len(in_progress_events) == 1
        assert in_progress_events[0].attributes["task_index"] == 0
        assert in_progress_events[0].attributes["attempt_index"] == 1
        assert "test-change-001" in in_progress_events[0].trace_id

        await trace_feed.unsubscribe(sub)

    @pytest.mark.asyncio
    async def test_trace_event_has_required_fields(self):
        """Every TraceEvent has plugin, tool_name, trace_id, span_id, attributes."""
        memory = FakeMemory()
        llm = FakeLLM(["--- diff attempt 1 ---\n"])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="applied",
                commit_sha="abc123",
                files_changed=("src/x.py",),
            )
        ])
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="struct-test-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert len(captured) >= 1
        event = captured[0]

        assert event.plugin == "tektos"
        assert event.tool_name == "executor_loop"
        assert event.trace_id is not None and len(event.trace_id) > 0
        assert event.span_id is not None and len(event.span_id) > 0
        assert event.event_id is not None and len(event.event_id) > 0
        assert isinstance(event.occurred_at, datetime)
        assert event.occurred_at.tzinfo is not None
        assert "task_index" in event.attributes
        assert "attempt_index" in event.attributes
        assert "status" in event.attributes

        await trace_feed.unsubscribe(sub)


class TestTraceFeedSuccess:
    """Succeeded tasks emit ``succeeded`` on clean apply."""

    @pytest.mark.asyncio
    async def test_succeeded_emits_succeeded_event(self):
        """Attempt 1 apply success → ``succeeded`` event."""
        memory = FakeMemory()
        llm = FakeLLM(["--- diff attempt 1 ---\n"])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="applied",
                commit_sha="abc123",
                files_changed=("src/x.py",),
            )
        ])
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="success-test-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.SUCCEEDED

        succeeded_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "succeeded"
        ]
        assert len(succeeded_events) == 1
        assert succeeded_events[0].attributes["task_index"] == 0
        assert succeeded_events[0].attributes["attempt_index"] == 1

        await trace_feed.unsubscribe(sub)


class TestTraceFeedRetry:
    """Task that retries emits in_progress for each attempt."""

    @pytest.mark.asyncio
    async def test_retry_emits_in_progress_per_attempt(self):
        """Attempt 1 rejected, attempt 2 succeeded → 2 in_progress + 1 succeeded."""
        memory = FakeMemory()
        llm = FakeLLM([
            "--- broken diff attempt 1 ---\n",
            "--- fixed diff attempt 2 ---\n",
        ])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="rejected",
                reject_stderr="error: patch does not apply to foo.py:42",
                exit_code=1,
            ),
            _PatcherOutcomeScript(
                kind="applied",
                commit_sha="def456",
                files_changed=("src/y.py",),
            ),
        ])
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="retry-test-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.SUCCEEDED

        # Must have 2 in_progress events (one per attempt)
        in_progress_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "in_progress"
        ]
        assert len(in_progress_events) == 2
        assert in_progress_events[0].attributes["attempt_index"] == 1
        assert in_progress_events[1].attributes["attempt_index"] == 2

        # Must have 1 succeeded event (from attempt 2)
        succeeded_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "succeeded"
        ]
        assert len(succeeded_events) == 1
        assert succeeded_events[0].attributes["attempt_index"] == 2

        await trace_feed.unsubscribe(sub)


class TestTraceFeedFailed:
    """Exhausted retry budget emits ``failed``."""

    @pytest.mark.asyncio
    async def test_retry_exhaustion_emits_failed(self):
        """Both attempts rejected → 2 in_progress + 1 failed."""
        memory = FakeMemory()
        llm = FakeLLM([
            "--- bad diff attempt 1 ---\n",
            "--- bad diff attempt 2 ---\n",
        ])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="rejected",
                reject_stderr="error: patch does not apply",
                exit_code=1,
            ),
            _PatcherOutcomeScript(
                kind="rejected",
                reject_stderr="error: patch does not apply",
                exit_code=1,
            ),
        ])
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="fail-test-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.FAILED

        in_progress_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "in_progress"
        ]
        assert len(in_progress_events) == 2

        failed_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "failed"
        ]
        assert len(failed_events) == 1
        assert failed_events[0].attributes["attempt_index"] == 2

        await trace_feed.unsubscribe(sub)


class TestTraceFeedSkipped:
    """Skipped tasks emit a single ``succeeded`` event."""

    @pytest.mark.asyncio
    async def test_skipped_task_emits_succeeded(self):
        """Task with done=True emits succeeded, no in_progress."""
        memory = FakeMemory()
        llm = FakeLLM([])  # Should not be called
        patcher = FakePatcher([])  # Should not be called
        trace_feed = InMemoryTraceFeedAdapter()

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=trace_feed,
        )

        captured: list[TraceEvent] = []
        async def captor(event: TraceEvent) -> None:
            captured.append(event)
        sub = await trace_feed.subscribe(captor)

        plan = _plan(change_id="skip-test-001", tasks=[
            TaskItem(text="Already done", done=True),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.SUCCEEDED

        succeeded_events = [
            e for e in captured
            if e.plugin == "tektos" and e.attributes.get("status") == "succeeded"
        ]
        assert len(succeeded_events) == 1

        in_progress_events = [
            e for e in captured
            if e.attributes.get("status") == "in_progress"
        ]
        assert len(in_progress_events) == 0

        await trace_feed.unsubscribe(sub)


class TestTraceFeedNoOp:
    """When trace_feed is None, trace emission is a no-op."""

    @pytest.mark.asyncio
    async def test_no_trace_feed_no_crash(self):
        """Executor without trace_feed runs normally."""
        memory = FakeMemory()
        llm = FakeLLM(["--- diff attempt 1 ---\n"])
        patcher = FakePatcher([
            _PatcherOutcomeScript(
                kind="applied",
                commit_sha="abc123",
                files_changed=("src/x.py",),
            )
        ])

        loop = _make_loop(
            llm=llm, memory=memory, patcher=patcher,
            trace_feed=None,
        )

        plan = _plan(change_id="no-trace-001", tasks=[
            TaskItem(text="Fix README.md", done=False),
        ])

        result = await loop.run_plan(
            plan=plan,
            approval_id="approval-001",
            handle=_handle(),
        )

        assert result.result is PlanResult.SUCCEEDED
