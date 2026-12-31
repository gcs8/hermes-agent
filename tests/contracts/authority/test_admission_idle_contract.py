"""``admit(idle=...)``: the admission commits only while the target is idle and every live job provably belongs elsewhere, decided inside the admission write."""

from __future__ import annotations

import pytest

from persistence import AuthorityRefusal
from persistence.authority.idle import IdleAdmission, IdleEvidence, LiveWork
from persistence.authority.runtime import ProjectMembership, Sidebar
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
    # CONTRACT: no owner, a missing session row and a session no turn was admitted to are unknown, and hold.
    for owner in ("", "deleted-child", "bg-side"):
        evidence = IdleEvidence(work=(LiveWork("job", "process", "running", owner),), inferred={"bg-side": None})
        assert _refused(store, epoch, evidence=evidence) == ("ownership_unknown", "process job")
    # CONTRACT: another conversation of the target's project holds as project work.
    assert _refused(store, epoch, LiveWork("job", "process", "running", SAME_PROJECT))[0] == "project_busy"
    # CONTRACT: another project's conversation and its child do not hold.
    row, created = _send(store, epoch, LiveWork("a", "process", "running", OTHER), LiveWork("b", "delegation", "running", "c-other"))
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
    store.sessions.create(NewSession(session_id="s-folder", source="cli"))
    _turn(store, epoch, "s-folder", "first")
    job = LiveWork("job", "process", "running", "s-folder")
    assert _refused(store, epoch, job)[0] == "ownership_unknown"
    assert _refused(store, epoch, evidence=IdleEvidence(work=(job,), inferred={"s-folder": "p-lead"}))[0] == "project_busy"
    assert _send(store, epoch, evidence=IdleEvidence(work=(job,), inferred={"s-folder": None}))[1]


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
