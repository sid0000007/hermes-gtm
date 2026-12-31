"""The one sales state machine. Every stage change goes through `check_transition`."""
from __future__ import annotations

from enum import StrEnum


class Stage(StrEnum):
    NEW = "new"
    RESEARCHING = "researching"
    QUALIFIED = "qualified"
    PROPOSAL_PREPARED = "proposal_prepared"
    OUTREACH_PENDING_APPROVAL = "outreach_pending_approval"
    CONTACTED = "contacted"
    CONVERSATION_STARTED = "conversation_started"
    INTERESTED = "interested"
    DISCOVERY_MEETING = "discovery_meeting"
    PROPOSAL_DISCUSSION = "proposal_discussion"
    NEGOTIATION = "negotiation"
    WON = "won"
    LOST = "lost"
    NURTURE = "nurture"


S = Stage
# Forward moves a pipeline step may make. LOST and NURTURE are reachable from any open stage,
# and a human may always move a lead anywhere with force=True (recorded in the audit log).
_FORWARD: dict[Stage, set[Stage]] = {
    S.NEW: {S.RESEARCHING, S.QUALIFIED},
    S.RESEARCHING: {S.QUALIFIED},
    S.QUALIFIED: {S.RESEARCHING, S.PROPOSAL_PREPARED, S.OUTREACH_PENDING_APPROVAL},
    S.PROPOSAL_PREPARED: {S.OUTREACH_PENDING_APPROVAL},
    S.OUTREACH_PENDING_APPROVAL: {S.CONTACTED, S.PROPOSAL_PREPARED},
    S.CONTACTED: {S.CONVERSATION_STARTED, S.INTERESTED},
    S.CONVERSATION_STARTED: {S.INTERESTED, S.DISCOVERY_MEETING},
    S.INTERESTED: {S.DISCOVERY_MEETING, S.PROPOSAL_DISCUSSION},
    S.DISCOVERY_MEETING: {S.PROPOSAL_DISCUSSION, S.NEGOTIATION},
    S.PROPOSAL_DISCUSSION: {S.NEGOTIATION, S.WON},
    S.NEGOTIATION: {S.WON},
    S.WON: set(),
    S.LOST: {S.NURTURE},
    S.NURTURE: {S.RESEARCHING, S.QUALIFIED, S.CONVERSATION_STARTED, S.INTERESTED},
}
CLOSED = {S.WON, S.LOST}


class TransitionError(ValueError):
    pass


def allowed_next(stage: Stage) -> set[Stage]:
    nxt = set(_FORWARD[stage])
    if stage not in CLOSED:
        nxt |= {S.LOST, S.NURTURE}
    nxt.discard(stage)
    return nxt


def check_transition(current: Stage | str, target: Stage | str, force: bool = False) -> Stage:
    cur, tgt = Stage(current), Stage(target)
    if cur == tgt:
        return tgt
    if force or tgt in allowed_next(cur):
        return tgt
    raise TransitionError(f"can't move a lead from {cur} to {tgt}; allowed: {sorted(allowed_next(cur))}")
