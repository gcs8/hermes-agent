"""The idle condition of one admission (``admit(idle=...)``): admit only while the target conversation is idle and every live background job provably belongs to other work.

The owner supplies live work as data read from its memory (:class:`IdleEvidence`), at a fixed point inside the admission write. The store resolves whose work each item is on the same transaction, so no turn, job or project change can commit between the check and the admission. The rules here are pure and shared by every backend: a job is unrelated only when its current owner resolves to a conversation that is not the target's and is not in the target's project. A missing session row, a session no turn was ever admitted to, or an unreadable registry is ``unknown``, which holds.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from ..core.errors import AuthorityRefusal
from .coordination import DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_REPLAY_MAX_AGE_SECONDS

__all__ = [
    "ConversationLink",
    "IdleAdmission",
    "IdleEvidence",
    "IdleState",
    "LiveWork",
    "SessionLink",
    "WorkRelation",
    "WorkView",
    "conversation_link",
    "decide_idle",
    "hold_refusal",
    "owed_reports",
    "require_idle",
    "target_project",
]

WorkRelation = Literal["target", "project", "unrelated", "unknown"]

#: Longest parent walk; a longer chain is unresolvable, never a guess.
_MAX_HOPS = 200


@dataclass(frozen=True, slots=True)
class LiveWork:
    """One live job. ``owner_session_id`` is the session that owns it now, ``origin_session_id`` the one that started it; empty when the producer could not prove it. ``handoffs`` is the ownership history, oldest first. Never carries command text, output, goals or notes."""

    work_id: str
    kind: str
    state: str
    owner_session_id: str = ""
    origin_session_id: str = ""
    handoffs: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class IdleEvidence:
    """The owner's memory at the check. ``busy`` names target work the store cannot see (a settling turn, a compaction, a side agent); ``gap`` names a registry whose content is not known to be complete. ``elsewhere`` maps session ids proven to belong to another served profile's conversation to that conversation's stored project. ``inferred`` maps ``(conversation, folder)`` to the project that folder is in (``None``: no project), for conversations with no stored one: a conversation that moved since is unproved. ``ended_workers`` is :attr:`IdleState.ended_workers` as it was before other interpreters' jobs were read."""

    work: tuple[LiveWork, ...] = ()
    busy: str | None = None
    gap: str | None = None
    elsewhere: Mapping[str, str | None] = field(default_factory=dict)
    inferred: Mapping[tuple[str, str | None], str | None] = field(default_factory=dict)
    ended_workers: int | None = None


@dataclass(frozen=True, slots=True)
class IdleAdmission:
    """``admit``'s idle condition. ``evidence`` reads owner memory only: it is called on every attempt inside the write and never touches the store."""

    project_id: str
    after_seq: int
    evidence: Callable[[], IdleEvidence]

    def stored(self) -> dict[str, Any]:
        """The condition as the admission's payload carries it, so a retry must ask the same one."""
        return {"idle_admission_v1": {"project_id": self.project_id, "after_seq": self.after_seq}}


@dataclass(frozen=True, slots=True)
class SessionLink:
    """The cells of one session row that place it in a conversation."""

    session_id: str
    parent_session_id: str | None
    source: str | None
    model_config: Mapping[str, Any]
    end_reason: str | None
    project_id: str | None
    cwd: str | None


@dataclass(frozen=True, slots=True)
class ConversationLink:
    """The conversation a session belongs to: its first row, and that row's stored project (``None``: folder-inferred, ``""``: detached) and folder."""

    root: str
    project_id: str | None
    cwd: str | None


@dataclass(frozen=True, slots=True)
class WorkView:
    """A live job with its resolved owner."""

    work: LiveWork
    relation: WorkRelation
    conversation_id: str | None
    project_id: str | None


@dataclass(frozen=True, slots=True)
class IdleState:
    """What the idle condition reads: ``pending`` when the target has an unfinished admission, ``latest_seq`` its highest ended admission ``seq`` (0: none), ``ended_workers`` how many worker executions have ended."""

    project_id: str | None
    latest_seq: int
    pending: bool
    work: tuple[WorkView, ...]
    evidence: IdleEvidence
    ended_workers: int = 0


def conversation_link(session_id: str, row_of: Callable[[str], SessionLink | None],
                      admitted: Callable[[str], bool]) -> ConversationLink | None:
    """The conversation ``session_id`` belongs to, or ``None`` when any step cannot be proved.

    A delegated child belongs to its delegator and a compression continuation to the session it continues; a branch or a reset is its own conversation. A conversation is proven by an admission: every turn has one, a side agent's private session never does, so its jobs are not mistaken for another chat's."""
    seen: set[str] = set()
    current: str | None = session_id
    while current and current not in seen and len(seen) < _MAX_HOPS:
        seen.add(current)
        row = row_of(current)
        if row is None:
            return None
        parent, config = row.parent_session_id, row.model_config
        if delegator := config.get("_delegate_from"):
            current = delegator if isinstance(delegator, str) else None
        elif row.source == "subagent" or (row.source == "tool" and parent):
            current = parent
        elif parent and parent not in (config.get("_branched_from"), config.get("_reset_from")):
            ended = row_of(parent)
            if ended is None:
                return None
            if ended.end_reason != "compression":
                break
            current = parent
        else:
            break
    else:
        return None
    return ConversationLink(row.session_id, row.project_id, row.cwd) if admitted(row.session_id) else None


def target_project(session_id: str, tip: str, row_of: Callable[[str], SessionLink | None]) -> str | None:
    """The project stored on ``tip``, the segment ``session_id``'s next turn writes to. ``None``, which never matches, once a reset separates them: the caller's project and sequence were read from the conversation before it. A compression continuation is the same conversation."""
    if tip != session_id:
        here, there = (conversation_link(sid, row_of, lambda _root: True) for sid in (session_id, tip))
        if here is None or there is None or here.root != there.root:
            return None
    row = row_of(tip)
    return row.project_id if row is not None else None


def owed_reports(rows: Iterable[tuple[str, str, str | None, float | None, float | None]], seen: Iterable[str], now: float) -> list[LiveWork]:
    """The delegation ledger's ``pending`` rows, ``(id, state, parent session, completed_at, claimed_at)``, that still wake their parent, less the ``seen`` ones the owner reported. A claim is a delivery under way, not a delivered one. A result past the replay age with no live claim is history: the ledger never offers it again."""
    known = set(seen)
    return [LiveWork(work_id, "delegation" if completed_at is None else "notice", state, parent or "", parent or "")
            for work_id, state, parent, completed_at, claimed_at in rows if work_id not in known
            and (completed_at is None or completed_at >= now - DELEGATION_REPLAY_MAX_AGE_SECONDS
                 or (claimed_at or 0) >= now - DELEGATION_CLAIM_STALE_SECONDS)]


def _view(work: LiveWork, link_of: Callable[[str], ConversationLink | None], members: frozenset[str],
          project_id: str | None, evidence: IdleEvidence) -> WorkView:
    def link(session_id: str) -> ConversationLink | None:
        return link_of(session_id) if session_id else None

    def is_target(session_id: str, found: ConversationLink | None) -> bool:
        return bool(session_id) and (session_id in members or (found is not None and found.root in members))

    owner, origin = work.owner_session_id, work.origin_session_id
    found = link(owner)
    if is_target(owner, found) or is_target(origin, link(origin)):
        return WorkView(work, "target", found.root if found else None, project_id)
    if found is not None:
        project = found.project_id or None
        if found.project_id is None:
            if (found.root, found.cwd) not in evidence.inferred:
                return WorkView(work, "unknown", found.root, None)
            project = evidence.inferred[found.root, found.cwd]
        conversation: str | None = found.root
    elif owner in evidence.elsewhere:
        project, conversation = evidence.elsewhere[owner], None
    else:
        return WorkView(work, "unknown", None, None)
    return WorkView(work, "project" if project and project == project_id else "unrelated", conversation, project)


def decide_idle(*, project_id: str | None, latest_seq: int, pending: bool, work: Iterable[LiveWork],
                members: frozenset[str], link_of: Callable[[str], ConversationLink | None],
                evidence: IdleEvidence, ended_workers: int = 0) -> IdleState:
    """The target's state with every live job resolved. ``members``: every session id of the target conversation, its first row included."""
    cache: dict[str, ConversationLink | None] = {}

    def cached(session_id: str) -> ConversationLink | None:
        if session_id not in cache:
            cache[session_id] = link_of(session_id)
        return cache[session_id]

    return IdleState(project_id=project_id, latest_seq=latest_seq, pending=pending, evidence=evidence, ended_workers=ended_workers,
                     work=tuple(_view(item, cached, members, project_id, evidence) for item in work))


def hold_refusal(state: IdleState) -> AuthorityRefusal | None:
    """Why the target may not be given new input now, or ``None`` when it is idle. The detail names a job by kind and id only."""
    if state.pending:
        return AuthorityRefusal("target_busy", field="admission", detail="the session has an unfinished turn")
    if state.evidence.busy:
        return AuthorityRefusal("target_busy", field="session", detail=state.evidence.busy)
    held = {view.relation: view.work for view in reversed(state.work)}  # the first job of each relation
    for relation, reason in (("target", "target_busy"), ("unknown", "ownership_unknown"), ("project", "project_busy")):
        if (job := held.get(relation)) is not None:
            return AuthorityRefusal(reason, field="work", detail=f"{job.kind} {job.work_id}")
    if state.evidence.gap:
        return AuthorityRefusal("ownership_unknown", field="registry", detail=state.evidence.gap)
    if state.evidence.ended_workers not in (None, state.ended_workers):
        return AuthorityRefusal("ownership_unknown", field="registry", detail="a worker ended during the check")
    return None


def require_idle(state: IdleState, idle: IdleAdmission) -> None:
    """``admit``'s idle check: the stored project, then the last ended admission, then live work."""
    if not state.project_id or state.project_id != idle.project_id:
        raise AuthorityRefusal("project_mismatch", field="expected_project_id")
    if state.latest_seq != idle.after_seq:
        raise AuthorityRefusal("sequence_mismatch", field="after_seq", detail=f"latest completed is {state.latest_seq}")
    if (refusal := hold_refusal(state)) is not None:
        raise refusal
