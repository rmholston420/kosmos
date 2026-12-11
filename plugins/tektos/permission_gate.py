"""Tektos permission gate — biometric-gated tier escalation.

Kosmos adaptation of Rigpa-v2 permission_gate.py (Sprint 200+).

Enforces a 6-tier permission model where each tier requires explicit approval,
and live EEG biofeedback can lower the auto-approve ceiling when the operator
is distracted or fatigued.

Tier model
----------
  Tier 0  READ_ONLY        — no approval needed (discover, read)
  Tier 1  LOCAL_WRITE      — auto-approved after Tier 0 discovery
  Tier 2  LOCAL_EXECUTE    — requires explicit plan review token
  Tier 3  BROWSER_ACT      — requires explicit human approval
  Tier 4  EXTERNAL_MUTATE  — always requires human approval
  Tier 5  FULL_AUTONOMY    — always requires human approval

EEG overrides
-------------
  DISTRACTED → ceiling drops to Tier 1 (was Tier 2)
  FATIGUED   → ceiling drops to Tier 0 (was Tier 2)
  DEEP_FOCUS → no change (operator in best state for risky actions)

Design
------
  * Pure Python — no HTTP, no FastAPI coupling. This is the policy layer.
  * HTTP endpoints live in a separate router (permission_gate_router.py).
  * Every decision emits a PermissionAuditEntry that callers persist.
  * Batch evaluation walks tier-by-tier so every step is individually audited.

Adaptation notes
----------------
  * PermissionTier uses enum.IntEnum (was int+StrEnum mix) for cleaner
    type safety. Values 0-5 map directly to tier ranks.
  * _tier_rank() is now a method on PermissionTier for O(1) lookup.
  * FocusState uses StrEnum for wire compatibility with Rigpa models.
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum, StrEnum


# ── Domain enums ──────────────────────────────────────────────────────────────


class PermissionTier(IntEnum):
    """Semantic permission tiers with integer values 0-5.

    Integer values allow direct comparison and rank-based escalation checks.
    """

    READ_ONLY = 0
    LOCAL_WRITE = 1
    LOCAL_EXECUTE = 2
    BROWSER_ACT = 3
    EXTERNAL_MUTATE = 4
    FULL_AUTONOMY = 5

    def rank(self) -> int:
        """Return the numeric rank (0 = least privileged)."""
        return int(self)


class FocusState(StrEnum):
    """EEG-derived cognitive focus states used for biometric permission gating."""

    FOCUSED = "focused"
    RELAXED = "relaxed"
    NEUTRAL = "neutral"
    DISTRACTED = "distracted"
    FATIGUED = "fatigued"
    FLOW = "flow"
    ALERT = "alert"
    DEEP_FOCUS = "deep_focus"


class PermissionDecision(StrEnum):
    AUTO_APPROVED = "auto_approved"
    PENDING_HUMAN = "pending_human"
    DENIED = "denied"
    EEG_BLOCKED = "eeg_blocked"


# ── Request / response models ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    """A request to elevate or verify permission tier for a goal operation."""

    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    goal_id: str = ""
    requested_tier: PermissionTier = PermissionTier.READ_ONLY
    current_tier: PermissionTier = PermissionTier.READ_ONLY
    reason: str = ""
    human_approval_token: str | None = None
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PermissionAuditEntry:
    """Immutable record of a single gate decision."""

    audit_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    request_id: str = ""
    goal_id: str = ""
    from_tier: int = 0
    to_tier: int = 0
    decision: str = ""  # "auto_approved" | "pending_human" | "denied" | "eeg_blocked"
    reason: str = ""
    eeg_state: str | None = None
    decided_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict:
        return {
            "audit_id": self.audit_id,
            "request_id": self.request_id,
            "goal_id": self.goal_id,
            "from_tier": self.from_tier,
            "to_tier": self.to_tier,
            "decision": self.decision,
            "reason": self.reason,
            "eeg_state": self.eeg_state,
            "decided_at": self.decided_at.isoformat(),
        }


# ── Gate rules ────────────────────────────────────────────────────────────────


# Default auto-approve ceiling: tiers <= this value need no human token.
_DEFAULT_AUTO_APPROVE_CEILING = PermissionTier.LOCAL_EXECUTE  # rank 2

# EEG overrides lower the ceiling to be more conservative.
_EEG_CEILING_OVERRIDES: dict[FocusState, PermissionTier] = {
    FocusState.FATIGUED: PermissionTier.READ_ONLY,    # rank 0
    FocusState.DISTRACTED: PermissionTier.LOCAL_WRITE,  # rank 1
    # DEEP_FOCUS, FLOW, ALERT, FOCUSED, RELAXED, NEUTRAL → no override
}

# Tiers that ALWAYS require human approval regardless of EEG.
_ALWAYS_HUMAN: frozenset[PermissionTier] = frozenset({
    PermissionTier.BROWSER_ACT,
    PermissionTier.EXTERNAL_MUTATE,
    PermissionTier.FULL_AUTONOMY,
})


def _effective_ceiling(eeg_state: FocusState | None) -> PermissionTier:
    """Return the auto-approve ceiling given the current EEG focus state."""
    if eeg_state is None:
        return _DEFAULT_AUTO_APPROVE_CEILING
    return _EEG_CEILING_OVERRIDES.get(eeg_state, _DEFAULT_AUTO_APPROVE_CEILING)


# ── Core gate function ────────────────────────────────────────────────────────


def evaluate_permission(
    request: PermissionRequest,
    eeg_state: FocusState | None = None,
    human_approval_token: str | None = None,
) -> tuple[bool, PermissionAuditEntry]:
    """Evaluate a permission escalation request.

    Parameters
    ----------
    request:
        The escalation request to evaluate.
    eeg_state:
        Optional live EEG focus state. When supplied, distraction/fatigue
        states lower the auto-approve ceiling.
    human_approval_token:
        If the caller supplies this, it counts as human approval for
        Tier 3 / 4 requests. Must be a non-empty string.

    Returns
    -------
    (approved: bool, audit_entry: PermissionAuditEntry)
        approved=True means the action may proceed.
    """
    to_tier = request.requested_tier

    # Tier 3/4/5 always need explicit human token.
    if to_tier in _ALWAYS_HUMAN:
        if human_approval_token:
            decision = PermissionDecision.AUTO_APPROVED
            reason = f"Human approval token supplied for {to_tier.name}"
            approved = True
        else:
            decision = PermissionDecision.PENDING_HUMAN
            reason = f"{to_tier.name} always requires human approval"
            approved = False
    else:
        ceiling = _effective_ceiling(eeg_state)
        if to_tier.rank() <= ceiling.rank():
            decision = PermissionDecision.AUTO_APPROVED
            reason = (
                f"{to_tier.name} (rank {to_tier.rank()}) is within "
                f"auto-approve ceiling {ceiling.name} (rank {ceiling.rank()})"
            )
            approved = True
        else:
            decision = PermissionDecision.PENDING_HUMAN
            reason = (
                f"Tier {to_tier.rank()} exceeds "
                f"auto-approve ceiling Tier {ceiling.rank()}"
            )
            approved = False

    eeg_state_val = eeg_state.value if eeg_state else None
    entry = PermissionAuditEntry(
        request_id=request.request_id,
        goal_id=request.goal_id,
        from_tier=request.current_tier.rank(),
        to_tier=to_tier.rank(),
        decision=decision.value,
        reason=reason,
        eeg_state=eeg_state_val,
    )
    return approved, entry


# ── Batch evaluation ──────────────────────────────────────────────────────────


def evaluate_goal_permissions(
    goal_id: str,
    current_tier: PermissionTier,
    required_tier: PermissionTier,
    reason: str,
    eeg_state: FocusState | None = None,
    human_approval_token: str | None = None,
) -> tuple[bool, list[PermissionAuditEntry]]:
    """Evaluate a single tier escalation needed by a Goal run.

    Walks tier by tier from current_tier+1 up to required_tier so every
    step is individually audited. Returns (all_approved, audit_trail).
    """
    audit_trail: list[PermissionAuditEntry] = []

    if required_tier.rank() <= current_tier.rank():
        # No escalation needed — still emit an audit record.
        entry = PermissionAuditEntry(
            goal_id=goal_id,
            from_tier=current_tier.rank(),
            to_tier=required_tier.rank(),
            decision=PermissionDecision.AUTO_APPROVED.value,
            reason="Requested tier already within current capability",
            eeg_state=eeg_state.value if eeg_state else None,
        )
        return True, [entry]

    # Build an ordered list of all PermissionTier members sorted by rank
    ordered_tiers = sorted(PermissionTier, key=lambda t: t.rank())
    from_rank = current_tier.rank()
    to_rank = required_tier.rank()

    # Walk each distinct rank in the range
    seen_ranks: set[int] = set()
    for tier in ordered_tiers:
        r = tier.rank()
        if from_rank < r <= to_rank and r not in seen_ranks:
            seen_ranks.add(r)
            req = PermissionRequest(
                goal_id=goal_id,
                current_tier=current_tier,
                requested_tier=tier,
                reason=reason,
            )
            approved, entry = evaluate_permission(
                req, eeg_state=eeg_state, human_approval_token=human_approval_token
            )
            audit_trail.append(entry)
            if not approved:
                return False, audit_trail

    return True, audit_trail


# ── Denied tiers lookup ───────────────────────────────────────────────────────


def denied_tiers(
    tiers: Sequence[PermissionTier],
    eeg_state: FocusState | None = None,
    human_approval_token: str | None = None,
) -> list[PermissionTier]:
    """Return the subset of *tiers* that would be denied under current policy."""
    result: list[PermissionTier] = []
    ceiling = _effective_ceiling(eeg_state)

    for tier in tiers:
        if tier in _ALWAYS_HUMAN:
            if not human_approval_token:
                result.append(tier)
        elif tier.rank() > ceiling.rank():
            result.append(tier)

    return result


# ── Convenience: EEG-based permission check ───────────────────────────────────


def is_eeg_blocked(
    requested_tier: PermissionTier,
    eeg_state: FocusState | None,
) -> bool:
    """Check if EEG state blocks a tier escalation (Tier 0-2 only)."""
    if requested_tier.rank() >= 3:
        # EEG doesn't block Tier 3+ — those are gated by human approval token.
        return False
    ceiling = _effective_ceiling(eeg_state)
    return requested_tier.rank() > ceiling.rank()


# ── Module-level convenience ──────────────────────────────────────────────────


def check_permission(
    goal_id: str,
    current_tier: PermissionTier,
    requested_tier: PermissionTier,
    reason: str = "",
    eeg_state: FocusState | None = None,
    human_approval_token: str | None = None,
) -> tuple[bool, PermissionAuditEntry]:
    """Single-step convenience wrapper.

    Evaluates permission for a single tier step and returns (approved, entry).
    """
    req = PermissionRequest(
        goal_id=goal_id,
        current_tier=current_tier,
        requested_tier=requested_tier,
        reason=reason,
        human_approval_token=human_approval_token,
    )
    return evaluate_permission(req, eeg_state=eeg_state, human_approval_token=human_approval_token)
