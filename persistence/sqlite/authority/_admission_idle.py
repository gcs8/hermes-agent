"""The idle condition of an admission on the store's own transaction: which conversation each live job belongs to and
whether the target has unfinished work (``persistence.authority.idle`` holds the rules)."""

from __future__ import annotations

import json
import time
from typing import Any, Mapping, Sequence

from persistence.authority.idle import (
    ConversationLink, IdleAdmission, IdleEvidence, IdleState, LiveWork, SessionLink, conversation_link, decide_idle,
    owed_reports, require_idle, target_project)

from ..conversation._store.local import local_lineage_owner
from ._local import local_physical_target
from ._runtime import _session
from .subagents import OWED_SQL, UNIT_SQL

__all__ = ["check_idle", "conversation_links", "read_idle_state"]


def _config(raw: Any) -> Mapping[str, Any]:
    """The row's stored config; an unreadable one hides a fork marker, so it answers one no session matches."""
    try:
        config = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        config = None
    return config if isinstance(config, dict) else {"_delegate_from": True}


def _row(conn, sid: str) -> SessionLink | None:
    row = conn.execute("SELECT id, parent_session_id, source, model_config, end_reason, project_id, cwd "
                       "FROM sessions WHERE id=?", (sid,)).fetchone()
    return None if row is None else SessionLink(
        row["id"], row["parent_session_id"], row["source"], _config(row["model_config"]), row["end_reason"],
        row["project_id"], row["cwd"])


def _link(conn, session_id: str) -> ConversationLink | None:
    def admitted(sid: str) -> bool:
        return conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id IN (?,?) LIMIT 1",
                            (sid, local_lineage_owner(conn, sid))).fetchone() is not None
    return conversation_link(session_id, lambda sid: _row(conn, sid), admitted)


def _owed(conn, seen) -> list[LiveWork]:
    """Child results and promised automatic resumes the ledger still owes, on this transaction."""
    reports = conn.execute("SELECT delegation_id, state, COALESCE(NULLIF(parent_session_id,''), origin_session_id), "
                           "completed_at, delivery_claimed_at FROM async_delegations WHERE delivery_state='pending'")
    resumes = conn.execute(  # through its unit's parent, else its own session, which names its delegator
        "SELECT subagent_id, state, COALESCE((SELECT NULLIF(parent_session_id,'') FROM async_delegations "
        f"WHERE delegation_id={UNIT_SQL}), json_extract(record_json, '$.session_id')) AS owner FROM resumable_subagents "
        f"WHERE state IN ('claimed','resumable','expired') AND {OWED_SQL}")
    return [*owed_reports((tuple(row) for row in reports), seen, time.time()),
            *(LiveWork(row[0], "subagent", row[1], row[2] or "", row[2] or "") for row in resumes)]


def _state(conn, session_id: str, evidence: IdleEvidence) -> IdleState:
    from ..workers._runtime_workers import runtime_lineage
    _session(conn, session_id)
    tip = local_physical_target(conn, session_id)
    members = frozenset(runtime_lineage(conn, session_id))
    latest = conn.execute("SELECT MAX(seq) FROM session_admissions WHERE target_session_id=? AND status='terminal'",
                          (session_id,)).fetchone()[0]
    pending = conn.execute("SELECT 1 FROM session_admissions WHERE status IN ('queued','started','unknown') "
                           "AND target_session_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                           (json.dumps(sorted(members)),)).fetchone() is not None
    # A worker is registered under the chat's id and works for the conversation now behind it.
    workers = [LiveWork(row["execution_id"], "worker", row["status"], *(local_physical_target(conn, row["session_id"]),) * 2)
               for row in conn.execute("SELECT execution_id, session_id, status FROM worker_executions "
                                       "WHERE status IN ('registered','running','unknown')")]
    owed = _owed(conn, {item.work_id for item in evidence.work})
    return decide_idle(project_id=target_project(session_id, tip, lambda sid: _row(conn, sid)), latest_seq=latest or 0,
                       pending=pending, work=(*workers, *evidence.work, *owed), members=members,
                       link_of=lambda sid: _link(conn, sid), evidence=evidence)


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
