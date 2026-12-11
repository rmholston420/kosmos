"""Meta-Router — task classification with heuristic + LLM fallback.

Kosmos adaptation of Rigpa-v2 meta_router.py (Sprint 210+).

Classifies incoming tasks into:
  * CODE     — fix, refactor, implement, add, remove, patch
  * BROWSE   — click, fill, submit, navigate, screenshot, web
  * RESEARCH — search, find, research, summarize, explain, compare
  * REASON   — reason, think, plan, design, architect, decide
  * CHAT     — everything else

Uses keyword heuristics as the fast offline path, with optional LLM
fallback for ambiguous tasks. Produces a full MetaRouterResult with:
  * task_class (CODE, BROWSE, RESEARCH, REASON, CHAT)
  * goal_type (e.g., REPO_PATCH, BROWSER_TASK, RESEARCH_ANSWER)
  * recommended_runtime (e.g., OPENCODE, BROWSER, RESEARCH)
  * risk_tier (PermissionTier 0-5)
  * counterfactual plans (minimal vs comprehensive paths)

Design
------
  * Pure Python — no HTTP, no FastAPI coupling.
  * LLM fallback is optional and only used if explicitly enabled.
  * Keyword heuristics handle 95% of tasks offline.
  * Counterfactual plans give operators alternative execution paths.

Adaptation notes
----------------
  * TaskClass, GoalType, GoalRuntime, PermissionTier come from
    goal_ledger.py (StrEnum) and permission_gate.py.
  * CounterfactualPlan and MetaRouterResult are pure dataclasses.
  * LLM path is disabled by default (RIGPA_LLM_MOCK env or explicit
    llm_callable parameter).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from plugins.tektos.goal_ledger import GoalType, TaskClass
from plugins.tektos.permission_gate import GoalRuntime, PermissionTier


# ── Heuristics ────────────────────────────────────────────────────────────────

_CODE_KEYWORDS: set[str] = {
    "fix", "refactor", "implement", "add", "remove", "patch",
    "debug", "test", "write", "create", "update", "migrate",
}

_BROWSE_KEYWORDS: set[str] = {
    "click", "fill", "submit", "navigate", "screenshot",
    "login", "download", "web", "browser", "page", "form",
}

_RESEARCH_KEYWORDS: set[str] = {
    "search", "find", "research", "summarise", "summarize",
    "explain", "compare", "analyse", "analyze", "review",
    "report", "cite", "crawl", "fetch",
}

_REASON_KEYWORDS: set[str] = {
    "reason", "think", "plan", "design", "architect",
    "decide", "evaluate", "assess", "strategy",
}

_CLASS_TO_GOAL_TYPE: dict[TaskClass, GoalType] = {
    TaskClass.CODE: GoalType.REPO_PATCH,
    TaskClass.BROWSE: GoalType.BROWSER_TASK,
    TaskClass.BROWSER: GoalType.BROWSER_TASK,
    TaskClass.RESEARCH: GoalType.RESEARCH_ANSWER,
    TaskClass.REASON: GoalType.SPEC_GENERATE,
    TaskClass.CHAT: GoalType.RESEARCH_ANSWER,
    TaskClass.EXECUTION: GoalType.EXECUTION,
    TaskClass.ANALYSIS: GoalType.ANALYSIS,
    TaskClass.SYNTHESIS: GoalType.SYNTHESIS,
    TaskClass.REVIEW: GoalType.REVIEW,
    TaskClass.PLANNING: GoalType.PLANNING,
    TaskClass.REPO_PATCH: GoalType.REPO_PATCH,
    TaskClass.SEARCH: GoalType.SEARCH,
    TaskClass.CONVERSATION: GoalType.RESEARCH_ANSWER,
    TaskClass.OTHER: GoalType.RESEARCH_ANSWER,
}

_CLASS_TO_RUNTIME: dict[TaskClass, GoalRuntime] = {
    TaskClass.CODE: GoalRuntime.OPENCODE,
    TaskClass.BROWSE: GoalRuntime.BROWSER,
    TaskClass.BROWSER: GoalRuntime.BROWSER,
    TaskClass.RESEARCH: GoalRuntime.RESEARCH,
    TaskClass.REASON: GoalRuntime.OPENCODE,
    TaskClass.CHAT: GoalRuntime.RESEARCH,
    TaskClass.EXECUTION: GoalRuntime.SHELL,
    TaskClass.ANALYSIS: GoalRuntime.RESEARCH,
    TaskClass.SYNTHESIS: GoalRuntime.LLM,
    TaskClass.REVIEW: GoalRuntime.RESEARCH,
    TaskClass.PLANNING: GoalRuntime.OPENCODE,
    TaskClass.REPO_PATCH: GoalRuntime.OPENCODE,
    TaskClass.SEARCH: GoalRuntime.RESEARCH,
    TaskClass.CONVERSATION: GoalRuntime.RESEARCH,
    TaskClass.OTHER: GoalRuntime.RESEARCH,
}

_CLASS_TO_TIER: dict[TaskClass, PermissionTier] = {
    TaskClass.CODE: PermissionTier.LOCAL_WRITE,
    TaskClass.BROWSE: PermissionTier.BROWSER_ACT,
    TaskClass.BROWSER: PermissionTier.BROWSER_ACT,
    TaskClass.RESEARCH: PermissionTier.READ_ONLY,
    TaskClass.REASON: PermissionTier.READ_ONLY,
    TaskClass.CHAT: PermissionTier.READ_ONLY,
    TaskClass.EXECUTION: PermissionTier.LOCAL_EXECUTE,
    TaskClass.ANALYSIS: PermissionTier.READ_ONLY,
    TaskClass.SYNTHESIS: PermissionTier.READ_ONLY,
    TaskClass.REVIEW: PermissionTier.READ_ONLY,
    TaskClass.PLANNING: PermissionTier.READ_ONLY,
    TaskClass.REPO_PATCH: PermissionTier.LOCAL_WRITE,
    TaskClass.SEARCH: PermissionTier.READ_ONLY,
    TaskClass.CONVERSATION: PermissionTier.READ_ONLY,
    TaskClass.OTHER: PermissionTier.READ_ONLY,
}


def _heuristic_classify(task: str) -> TaskClass:
    """Classify a task using keyword heuristics."""
    words = set(task.lower().split())
    scores: dict[TaskClass, int] = {
        TaskClass.CODE: len(words & _CODE_KEYWORDS),
        TaskClass.BROWSE: len(words & _BROWSE_KEYWORDS),
        TaskClass.RESEARCH: len(words & _RESEARCH_KEYWORDS),
        TaskClass.REASON: len(words & _REASON_KEYWORDS),
        TaskClass.CHAT: 0,
    }
    best = max(scores, key=lambda k: scores[k])
    return best if scores[best] > 0 else TaskClass.CHAT


# ── Counterfactual plans ─────────────────────────────────────────────────────


def _tier_plus_one(tier: PermissionTier) -> PermissionTier:
    """Return the next-higher PermissionTier, capped at FULL_AUTONOMY."""
    _TIER_BY_RANK = list(PermissionTier)
    rank = tier.value if tier.value < 6 else 5
    next_rank = min(rank + 1, len(_TIER_BY_RANK) - 1)
    return _TIER_BY_RANK[next_rank]


def _default_counterfactuals(
    task_class: TaskClass,
    goal_type: GoalType,
    runtime: GoalRuntime,
    risk_tier: PermissionTier,
) -> list[CounterfactualPlan]:
    """Generate default counterfactual plans."""
    return [
        CounterfactualPlan(
            plan_index=0,
            label="Minimal path",
            description=f"Run {task_class.value} task using {runtime.value} with minimum scope.",
            runtime=runtime,
            risk_tier=risk_tier,
            estimated_steps=3,
            pros=["Fast", "Low risk"],
            cons=["May miss edge cases"],
        ),
        CounterfactualPlan(
            plan_index=1,
            label="Comprehensive path",
            description=f"Run {task_class.value} task using {runtime.value} with full context gather.",
            runtime=runtime,
            risk_tier=_tier_plus_one(risk_tier),
            estimated_steps=6,
            pros=["Thorough", "Higher confidence"],
            cons=["More tokens", "Slower"],
        ),
    ]


# ── Data models ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CounterfactualPlan:
    """One alternative execution path for a classified task."""

    plan_index: int = 0
    label: str = ""
    description: str = ""
    runtime: GoalRuntime = GoalRuntime.DEFAULT
    risk_tier: PermissionTier = PermissionTier.READ_ONLY
    estimated_steps: int = 0
    pros: list[str] = field(default_factory=list)
    cons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_index": self.plan_index,
            "label": self.label,
            "runtime": self.runtime.value,
            "risk_tier": self.risk_tier.value,
            "estimated_steps": self.estimated_steps,
            "pros": self.pros,
            "cons": self.cons,
        }


@dataclass(frozen=True, slots=True)
class MetaRouterResult:
    """Complete classification result."""

    task_class: TaskClass = TaskClass.OTHER
    goal_type: GoalType = GoalType.RESEARCH_ANSWER
    recommended_runtime: GoalRuntime = GoalRuntime.RESEARCH
    risk_tier: PermissionTier = PermissionTier.READ_ONLY
    counterfactuals: list[CounterfactualPlan] = field(default_factory=list)
    reasoning: str = ""
    model_used: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_class": self.task_class.value,
            "goal_type": self.goal_type.value,
            "recommended_runtime": self.recommended_runtime.value,
            "risk_tier": self.risk_tier.value,
            "counterfactuals": [cf.to_dict() for cf in self.counterfactuals],
            "reasoning": self.reasoning,
            "model_used": self.model_used,
        }


# ── Classification ────────────────────────────────────────────────────────────


def classify_task(
    task: str,
    llm_callable: Optional[Callable[[str], dict[str, Any]]] = None,
) -> MetaRouterResult:
    """Classify a task using heuristics, optionally with LLM fallback.

    Parameters
    ----------
    task:
        The natural language task to classify.
    llm_callable:
        Optional async callable that takes a task string and returns a dict
        with keys: task_class, goal_type, runtime, risk_tier, reasoning,
        counterfactuals. If None, only heuristics are used.

    Returns
    -------
    MetaRouterResult with classification, recommended runtime/tier,
    and counterfactual plans.
    """
    task_class = _heuristic_classify(task)
    goal_type = _CLASS_TO_GOAL_TYPE.get(task_class, GoalType.RESEARCH_ANSWER)
    runtime = _CLASS_TO_RUNTIME.get(task_class, GoalRuntime.RESEARCH)
    risk_tier = _CLASS_TO_TIER.get(task_class, PermissionTier.READ_ONLY)

    if llm_callable is None:
        # No LLM — return heuristic result
        return MetaRouterResult(
            task_class=task_class,
            goal_type=goal_type,
            recommended_runtime=runtime,
            risk_tier=risk_tier,
            counterfactuals=_default_counterfactuals(
                task_class, goal_type, runtime, risk_tier
            ),
            reasoning=f"Heuristic classification → {task_class.value}",
            model_used="heuristic",
        )

    # Try LLM
    try:
        raw = llm_callable(task)
        return _parse_llm_result(raw, task_class)
    except Exception:
        # LLM failed — fall back to heuristic
        return MetaRouterResult(
            task_class=task_class,
            goal_type=goal_type,
            recommended_runtime=runtime,
            risk_tier=risk_tier,
            counterfactuals=_default_counterfactuals(
                task_class, goal_type, runtime, risk_tier
            ),
            reasoning=f"Heuristic fallback (LLM unavailable)",
            model_used="heuristic",
        )


def _parse_llm_result(
    raw: dict[str, Any],
    fallback_class: TaskClass,
) -> MetaRouterResult:
    """Parse an LLM classification result into MetaRouterResult."""
    raw_tc = raw.get("task_class", fallback_class.value)
    if isinstance(raw_tc, str):
        try:
            task_class = TaskClass(raw_tc.lower())
        except ValueError:
            task_class = fallback_class
    else:
        task_class = fallback_class

    raw_gt = raw.get("goal_type", _CLASS_TO_GOAL_TYPE.get(task_class, GoalType.RESEARCH_ANSWER).value)
    try:
        goal_type = GoalType(str(raw_gt).replace(".", "_"))
    except ValueError:
        goal_type = _CLASS_TO_GOAL_TYPE.get(task_class, GoalType.RESEARCH_ANSWER)

    raw_rt = raw.get("runtime", _CLASS_TO_RUNTIME.get(task_class, GoalRuntime.RESEARCH).value)
    try:
        runtime = GoalRuntime(raw_rt)
    except ValueError:
        runtime = _CLASS_TO_RUNTIME.get(task_class, GoalRuntime.RESEARCH)

    raw_risk = raw.get("risk_tier", _CLASS_TO_TIER.get(task_class, PermissionTier.READ_ONLY).value)
    try:
        risk_tier = PermissionTier(int(raw_risk))
    except (ValueError, TypeError):
        risk_tier = _CLASS_TO_TIER.get(task_class, PermissionTier.READ_ONLY)

    # Parse counterfactuals
    raw_cfs = raw.get("counterfactuals", [])
    counterfactuals = []
    for cf in raw_cfs[:4]:
        try:
            cf_risk = cf.get("risk_tier", risk_tier.value)
            counterfactuals.append(CounterfactualPlan(
                plan_index=cf.get("plan_index", len(counterfactuals)),
                label=cf.get("label", ""),
                description=cf.get("description", ""),
                runtime=GoalRuntime(cf.get("runtime", runtime.value)),
                risk_tier=PermissionTier(int(cf_risk)),
                estimated_steps=cf.get("estimated_steps", 0),
                pros=cf.get("pros", []),
                cons=cf.get("cons", []),
            ))
        except (KeyError, ValueError, TypeError):
            continue

    if not counterfactuals:
        counterfactuals = _default_counterfactuals(
            task_class, goal_type, runtime, risk_tier
        )

    return MetaRouterResult(
        task_class=task_class,
        goal_type=goal_type,
        recommended_runtime=runtime,
        risk_tier=risk_tier,
        counterfactuals=counterfactuals,
        reasoning=raw.get("reasoning", ""),
        model_used=raw.get("model", "llm"),
    )


class MetaRouter:
    """Class-based interface for task classification."""

    def __init__(self, llm_callable: Optional[Callable[[str], dict[str, Any]]] = None):
        self._llm = llm_callable

    def classify(self, task: str) -> MetaRouterResult:
        """Classify a task synchronously."""
        return classify_task(task, llm_callable=self._llm)

    def classify_async(self, task: str) -> MetaRouterResult:
        """Alias for classify (synchronous)."""
        return self.classify(task)
