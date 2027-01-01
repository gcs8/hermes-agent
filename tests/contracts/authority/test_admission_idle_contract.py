"""``admit(idle=...)``: the admission commits only while the target is idle and every live job provably belongs elsewhere, decided inside the admission write."""

from __future__ import annotations

import time

import pytest

from persistence import AuthorityRefusal, DelegationId
from persistence.authority.bindings import local_session_id
from persistence.authority.coordination import DELEGATION_REPLAY_MAX_AGE_SECONDS, OwnerStamp
from persistence.authority.idle import IdleAdmission, IdleEvidence, LiveWork
from persistence.authority.runtime import ProjectMembership, Sidebar
from persistence.authority.subagents import SubagentState, SubagentWrite
from persistence.conversation.sessions import NewSession, SessionLineageKind

TARGET, OTHER, SAME_PROJECT = "s-target", "s-other", "s-sibling"


def _seed(store) -> int:
    epoch = store.runtime.begin_epoch(instance_id="instance-idle")
    for sid, project in ((TARGET, "p-lead"), (OTHER, "p-other"), (SAME_PROJECT, "p-lead")):
        store.sessions.create(NewSession(session_id=sid, source="cli"))
        _assign(store, epoch, sid, project)
        _turn(store, epoch, sid, "first")
    return epoch


def _assign(store, epoch, sid, project) -> None:
    row = store.sessions.get(sid)
    store.runtime.mutate(epoch, principal_id="p", session_id=sid, request_id=f"assign-{sid}-{project}", expected_revision=row.runtime_revision,
                         expected_generation=row.runtime_generation, owner=None,
                         command=Sidebar(project_membership=ProjectMembership(state="assigned", project_id=project)))


def _turn(store, epoch, sid, request_id):
    store.admissions.admit(epoch=epoch, principal_id="p", session_id=sid, request_id=request_id, payload={"text": request_id})
    claimed = store.admissions.claim(epoch=epoch, session_id=sid)
    return store.admissions.settle(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome="completed")


def _latest(store, sid=TARGET) -> int:
    return store.admissions.idle_state(session_id=sid, evidence=IdleEvidence()).latest_seq


def _send(store, epoch, *work, request_id="send", project="p-lead", after=None, evidence=None):
    after = _latest(store) if after is None else after
    found = evidence or IdleEvidence(work=tuple(work))
    return store.admissions.admit(epoch=epoch, principal_id="p", session_id=TARGET, request_id=request_id, payload={"text": request_id},
                                  idle=IdleAdmission(project, after, lambda: found))


def _refused(store, epoch, *work, **kwargs) -> tuple[str, str | None]:
    before = store.admissions.list(session_id=TARGET, pending_only=False)
    with pytest.raises(AuthorityRefusal) as refusal:
        _send(store, epoch, *work, **kwargs)
    assert store.admissions.list(session_id=TARGET, pending_only=False) == before
    return refusal.value.reason, refusal.value.detail


def _child(store, sid, parent):
    store.sessions.create(NewSession(session_id=sid, source="subagent", parent_session_id=parent, lineage_kind=SessionLineageKind.DELEGATE))


def test_a_job_holds_only_the_conversation_it_belongs_to(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _seed(store)
    _child(store, "c-target", TARGET)
    _child(store, "c-nested", "c-target")
    _child(store, "c-other", OTHER)
    store.sessions.create(NewSession(session_id="bg-side", source="cli"))
    # CONTRACT: the target's own job, its child's and its grandchild's hold; the detail names the job, never what it runs.
    for owner in (TARGET, "c-target", "c-nested"):
        assert _refused(store, epoch, LiveWork("job", "process", "running", owner)) == ("target_busy", "process job")
    # CONTRACT: a job handed away still holds when the target started it.
    assert _refused(store, epoch, LiveWork("job", "process", "running", OTHER, TARGET))[0] == "target_busy"
    # CONTRACT: a lost job names its remedy: the file to delete, or a restart when it has none.
    for state, remedy in (("unknown", "delete process-jobs/job.json"), ("unrecorded", "restart the gateway")):
        detail = _refused(store, epoch, LiveWork("job", "lost_process", state, TARGET))[1]
        assert detail is not None and f"once it has ended, {remedy}" in detail
    # CONTRACT: no owner, a missing session row and a session no turn was admitted to are unknown, and hold.
    for owner in ("", "deleted-child", "bg-side"):
        evidence = IdleEvidence(work=(LiveWork("job", "process", "running", owner),), inferred={("bg-side", None): None})
        assert _refused(store, epoch, evidence=evidence) == ("ownership_unknown", "process job")
    # CONTRACT: another conversation of the target's project holds as project work.
    assert _refused(store, epoch, LiveWork("job", "process", "running", SAME_PROJECT))[0] == "project_busy"
    # CONTRACT: an undelivered result holds its own chat, or any when its owner is unknown.
    assert _refused(store, epoch, LiveWork("job", "notice", "queued", TARGET)) == ("target_busy", "notice job")
    assert _refused(store, epoch, LiveWork("job", "notice", "queued"))[0] == "ownership_unknown"
    # CONTRACT: a chat another server has open holds itself only, its compressed and delegated segments included.
    assert _refused(store, epoch, LiveWork("c-target", "open_chat", "open", "c-target")) == ("target_busy", "open_chat c-target")
    # CONTRACT: another project's conversation and its child do not hold, nor does a sibling's undelivered result.
    row, created = _send(store, epoch, LiveWork("a", "process", "running", OTHER), LiveWork("b", "delegation", "running", "c-other"),
                         LiveWork("c", "notice", "queued", SAME_PROJECT), LiveWork("s", "open_chat", "open", SAME_PROJECT),
                         LiveWork("x", "open_chat", "open", "no-such-row"))
    assert created and row.status == "queued"


def test_a_missing_child_row_holds_until_its_job_is_handed_to_a_known_session(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _seed(store)
    assert _refused(store, epoch, LiveWork("job", "process", "running", "gone", "gone"))[0] == "ownership_unknown"
    # CONTRACT: the current owner decides once it is proven; the lost starter does not hold an unrelated job.
    assert _send(store, epoch, LiveWork("job", "process", "running", OTHER, "gone"))[1]


def test_a_conversation_with_no_stored_project_needs_its_folder_answer(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _seed(store)
    store.sessions.create(NewSession(session_id="s-folder", source="cli", cwd="/old"))
    _turn(store, epoch, "s-folder", "first")
    job = LiveWork("job", "process", "running", "s-folder")
    assert _refused(store, epoch, job)[0] == "ownership_unknown"
    assert _refused(store, epoch, evidence=IdleEvidence(work=(job,), inferred={("s-folder", "/old"): "p-lead"}))[0] == "project_busy"
    elsewhere = IdleEvidence(work=(job,), inferred={("s-folder", "/old"): None})
    # CONTRACT: the answer is about a folder; a conversation that moved after it was looked up is unproved again.
    store.sessions.update_cwd("s-folder", "/lead")
    assert _refused(store, epoch, evidence=elsewhere)[0] == "ownership_unknown"
    store.sessions.update_cwd("s-folder", "/old")
    assert _send(store, epoch, evidence=elsewhere)[1]


def test_project_sequence_and_memory_evidence_are_checked_in_the_write(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _seed(store)
    read = _latest(store)
    assert _refused(store, epoch, project="p-other")[0] == "project_mismatch"
    assert _refused(store, epoch, after=read + 1)[0] == "sequence_mismatch"
    assert _refused(store, epoch, evidence=IdleEvidence(busy="compacting")) == ("target_busy", "compacting")
    assert _refused(store, epoch, evidence=IdleEvidence(gap="unread")) == ("ownership_unknown", "unread")
    _turn(store, epoch, TARGET, "second")
    assert _refused(store, epoch, after=read)[0] == "sequence_mismatch"
    # CONTRACT: an unfinished turn holds; a refused gate is answered before the evidence is read.
    store.admissions.admit(epoch=epoch, principal_id="p", session_id=TARGET, request_id="queued", payload={"text": "queued"})
    assert _refused(store, epoch)[0] == "target_busy"
    # CONTRACT: other projects' foreground turns are not background jobs and never hold.
    store.admissions.cancel(epoch=epoch, admission_id=store.admissions.list(session_id=TARGET)[0].admission_id)
    store.admissions.admit(epoch=epoch, principal_id="p", session_id=OTHER, request_id="running", payload={"text": "running"})
    assert _send(store, epoch)[1]


def test_an_exact_replay_answers_the_original_without_reading_the_evidence(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _seed(store)
    row, _created = _send(store, epoch)

    def never() -> IdleEvidence:
        raise AssertionError("a replay read the evidence")
    assert store.admissions.admit(epoch=epoch, principal_id="p", session_id=TARGET, request_id="send", payload={"text": "send"},
                                  idle=IdleAdmission("p-lead", 0, never)) == (row, False)


def _report(store, unit, parent, *, completed_at) -> None:
    unit_id = DelegationId(unit)
    store.coordination.record_delegation_dispatch(delegation_id=unit_id, origin_session="route", origin_ui_session_id="", parent_session_id=parent,
                                                  dispatched_at=completed_at - 1, owner=OwnerStamp(pid=1, started_at=1), task={"goal": "g"})
    store.coordination.record_delegation_completion(delegation_id=unit_id, state="completed", completed_at=completed_at,
                                                    event={"type": "async_delegation", "delegation_id": unit}, result={})


def test_a_child_result_or_resume_the_ledger_still_owes_holds_its_parent(backend, scope_a):
    store = backend.open(scope_a)
    epoch, now, coord = _seed(store), time.time(), store.coordination
    _report(store, "d-other", OTHER, completed_at=now)
    _report(store, "d-history", TARGET, completed_at=now - DELEGATION_REPLAY_MAX_AGE_SECONDS - 60)
    # CONTRACT: another project's report and one too old to be offered again do not hold.
    assert _send(store, epoch, request_id="free")[1]
    store.admissions.cancel(epoch=epoch, admission_id=store.admissions.list(session_id=TARGET)[0].admission_id)
    _report(store, "d-1", TARGET, completed_at=now)
    assert _refused(store, epoch) == ("target_busy", "notice d-1")
    # CONTRACT: a claim is a delivery under way, not a delivered one.
    assert coord.claim_delivery(delegation_id=DelegationId("d-1"), claim_id="c")
    assert _refused(store, epoch) == ("target_busy", "notice d-1")
    assert coord.complete_delivery(delegation_id=DelegationId("d-1"), claim_id="c")
    # CONTRACT: a child promised an automatic resume holds the parent of its unit until the debt is settled.
    write = SubagentWrite(state=SubagentState.RESUMABLE, pinned=False, stop_cause=None, owner_pid=1, owner_started_at=1,
                          document={"unit_id": "d-1", "auto_promised": True}, expires_at=None)
    assert coord.put_subagent(subagent_id="sa-1", write=write, expected=None)
    assert _refused(store, epoch) == ("target_busy", "subagent sa-1")
    assert coord.supersede_subagents_for_session(parent_session_id=TARGET, note="stopped") == 1
    assert _send(store, epoch)[1]


@pytest.mark.parametrize("ended, kind, admitted", [("compression", SessionLineageKind.NONE, True), ("session_reset", SessionLineageKind.RESET, False)])
def test_the_project_is_read_from_the_segment_the_turn_writes_to(backend, scope_a, ended, kind, admitted):
    store = backend.open(scope_a)
    epoch = store.runtime.begin_epoch(instance_id="instance-idle")
    sid = str(local_session_id(store.owner_profile, "p", "create"))
    store.sessions.create(NewSession(session_id=sid, source="tui"))
    _assign(store, epoch, sid, "p-lead")
    _turn(store, epoch, sid, "first")
    store.sessions.end(sid, ended)
    store.sessions.create(NewSession(session_id="s-tip", source="tui", parent_session_id=sid, lineage_kind=kind))
    route = "agent:main:local:" + sid
    entry = {"session_key": route, "session_id": "s-tip", "created_at": "2026-10-27T09:00:00", "updated_at": "2026-10-27T09:00:00"}
    store.runtime.seed_local_receipt(sid, {"session_id": sid, "profile_id": store.owner_profile, "principal_id": "p", "request_id": "create", "route": route,
                                           "entry": entry, "lineage": [sid, "s-tip"], "policy": {"source": "tui", "model": "m", "config_json": "{}", "cwd": "/w"}})
    # Even a fresh chat given the same project: the caller read the conversation before the reset.
    _assign(store, epoch, "s-tip", "p-lead")
    idle = IdleAdmission("p-lead", _latest(store, sid), IdleEvidence)
    send = dict(epoch=epoch, principal_id="p", session_id=sid, request_id="send", payload={"text": "send"}, idle=idle)
    if admitted:
        assert store.admissions.admit(**send)[1]
    else:
        with pytest.raises(AuthorityRefusal, match="^project_mismatch$"):
            store.admissions.admit(**send)


def test_a_reset_conversation_is_known_by_the_id_its_turns_are_admitted_to(backend, scope_a):
    """Its turns keep the first id, its jobs run under the new segment, and the two can be in different projects."""
    store = backend.open(scope_a)
    epoch = _seed(store)
    sid = str(local_session_id(store.owner_profile, "p", "create"))
    store.sessions.create(NewSession(session_id=sid, source="tui"))
    _assign(store, epoch, sid, "p-other")
    _turn(store, epoch, sid, "first")
    store.sessions.end(sid, "session_reset")
    store.sessions.create(NewSession(session_id="s-tip", source="tui", chat_id=sid, parent_session_id=sid, lineage_kind=SessionLineageKind.RESET))
    route = "agent:main:local:" + sid
    entry = {"session_key": route, "session_id": "s-tip", "created_at": "2026-10-27T09:00:00", "updated_at": "2026-10-27T09:00:00"}
    store.runtime.seed_local_receipt(sid, {"session_id": sid, "profile_id": store.owner_profile, "principal_id": "p", "request_id": "create", "route": route,
                                           "entry": entry, "lineage": [sid, "s-tip"], "policy": {"source": "tui", "model": "m", "config_json": "{}", "cwd": "/w"}})
    _assign(store, epoch, "s-tip", "p-lead")
    assert _refused(store, epoch, LiveWork("job", "process", "running", "s-tip"))[0] == "project_busy"
    # CONTRACT: a worker is registered under the first id and works for the conversation now behind it.
    worker = dict(epoch=epoch, execution_id="w-1", session_id=sid, generation=store.sessions.get(sid).runtime_generation)
    store.worker_executions.register(**worker, kind="child", adoption_secret="sec")
    assert _refused(store, epoch) == ("project_busy", "worker w-1")
    store.worker_executions.finish(**worker, sequence=1)
    _assign(store, epoch, "s-tip", "p-other")
    assert _send(store, epoch, LiveWork("job", "process", "running", "s-tip"))[1]
