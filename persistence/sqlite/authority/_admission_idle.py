"""The idle condition of an admission on the store's own transaction: which conversation each live job belongs to and
whether the target has unfinished work (``persistence.authority.idle`` holds the rules)."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from persistence.authority.idle import (
    ConversationLink, IdleAdmission, IdleEvidence, IdleState, LiveWork, SessionLink, conversation_link, decide_idle,
    require_idle)

from ._runtime import _session

__all__ = ["check_idle", "conversation_links", "read_idle_state"]


def _config(raw: Any) -> Mapping[str, Any]:
    """The row's stored config; an unreadable one hides a fork marker, so it answers one no session matches."""
    try:
        config = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        config = None
    return config if isinstance(config, dict) else {"_delegate_from": True}


def _link(conn, session_id: str) -> ConversationLink | None:
    def row_of(sid: str) -> SessionLink | None:
        row = conn.execute("SELECT id, parent_session_id, source, model_config, end_reason, project_id, cwd "
                           "FROM sessions WHERE id=?", (sid,)).fetchone()
        return None if row is None else SessionLink(
            row["id"], row["parent_session_id"], row["source"], _config(row["model_config"]), row["end_reason"],
            row["project_id"], row["cwd"])

    def admitted(sid: str) -> bool:
        return conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? LIMIT 1", (sid,)).fetchone() is not None
    return conversation_link(session_id, row_of, admitted)


def _state(conn, session_id: str, evidence: IdleEvidence) -> IdleState:
    from ..workers._runtime_workers import runtime_lineage
    session = _session(conn, session_id)
    members = frozenset(runtime_lineage(conn, session_id))
    latest = conn.execute("SELECT MAX(seq) FROM session_admissions WHERE target_session_id=? AND status='terminal'",
                          (session_id,)).fetchone()[0]
    pending = conn.execute("SELECT 1 FROM session_admissions WHERE status IN ('queued','started','unknown') "
                           "AND target_session_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                           (json.dumps(sorted(members)),)).fetchone() is not None
    workers = [LiveWork(row["execution_id"], "worker", row["status"], row["session_id"], row["session_id"])
               for row in conn.execute("SELECT execution_id, session_id, status FROM worker_executions "
                                       "WHERE status IN ('registered','running','unknown')")]
    return decide_idle(project_id=session["project_id"], latest_seq=latest or 0, pending=pending,
                       work=(*workers, *evidence.work), members=members, link_of=lambda sid: _link(conn, sid),
                       evidence=evidence)


def check_idle(conn, session_id: str, idle: IdleAdmission) -> None:
    """Refuse the admission this transaction is about to insert unless ``idle`` holds in it. The write lock is held, so
    a turn, notice or project change either committed before (seen here) or waits until this commits."""
    require_idle(_state(conn, session_id, idle.evidence()), idle)


def read_idle_state(holder, *, session_id: str, evidence: IdleEvidence) -> IdleState:
    with holder._read_ctx() as conn:
        return _state(conn, session_id, evidence)


def conversation_links(holder, session_ids: Sequence[str]) -> dict[str, ConversationLink | None]:
    with holder._read_ctx() as conn:
        return {sid: _link(conn, sid) for sid in dict.fromkeys(session_ids)}
