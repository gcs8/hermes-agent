"""``prompt.submit_if_idle`` / ``prompt.idle_state``: give a session input only while it is idle and no live
background job is, or may be, its own.

An automated sender cannot decide this from outside: a job can start, finish or change hands between its last
read and the admission. The decision runs inside the admission's own write (``AdmissionRepository.admit(idle=...)``,
rules in ``persistence/authority/idle.py``), over the rows of that transaction and :func:`live_work`, read there.

Lock order: the write lock is held while the registries are read, and registry code writes the store under its own
locks (``ProcessRegistry._move_to_finished``). So nothing here takes a registry lock: each table is copied in one
step, and tables are read in the direction work moves (running, then queued notices, then lost jobs). What leaves
memory leaves by committing an admission, which waits for this write. ``prompt.submit`` is unchanged and never calls any of this.
"""
import asyncio
import logging
import sys
from dataclasses import asdict, replace
from functools import partial

from gateway.session_contract import SUBSCRIPTION_REQUIRED
from gateway.session_persistence import authority_persistence
from persistence.authority.idle import IdleAdmission, IdleEvidence, LiveWork, hold_refusal
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

# Completions and delegation results have their own rules; an overflow summary is addressed to no session.
_OTHER_NOTICES = frozenset({'completion', 'async_delegation', 'watch_overflow_tripped', 'watch_overflow_released'})
_SUBMIT_KEYS = frozenset({'session_id', 'text', 'submission_id', 'queued', 'expected_project_id', 'after_seq'})


def handlers(connection):
    return {'prompt.submit_if_idle': partial(submit_if_idle, connection),
            'prompt.idle_state': partial(idle_state, connection)}


def _delegations():
    """Live background delegations: they report to, and are owned by, the session that dispatched them."""
    module = sys.modules.get('agent.subagents.background')
    if module is None:
        return
    for record in list(module._records.values()):
        if record.get('status') in module._LIVE_STATES:
            session = str(record.get('parent_session_id') or '')
            yield LiveWork(str(record.get('delegation_id') or ''), 'delegation', str(record['status']), session, session)


def _subagents():
    module = sys.modules.get('agent.subagents.registry')
    for record in list(module._active_subagents.values()) if module is not None else ():
        session = str(record.get('owner_agent_session_id') or '')
        yield LiveWork(str(record.get('subagent_id') or ''), 'subagent', str(record.get('status') or ''), session, session)


def _side_agents(runner):
    from gateway.session_authorities import all_authorities
    for authority in all_authorities(runner):
        for thread in list(getattr(authority, '_side_agents', None) or ()):
            session = getattr(thread, 'parent_session_id', '')
            yield LiveWork(thread.name, 'side_agent', 'running', session, session)


def _process(session, *, kind='process'):
    return LiveWork(session.id, kind, 'exited' if session.exited else 'running', session.owner_session_id,
                    session.origin_session_id, tuple(session.handoffs))


def _lost(registry, seen):
    """Jobs never proven ended, delivered notice or not: lost by their backend, left in a scope that did not stop,
    or recorded as unresolved, which outlives the job's record and a restart."""
    for session in list(registry._finished.values()):
        if session._scope_stop_pending or session.completion_reason == 'lost':
            seen = seen | {session.id}
            yield replace(_process(session, kind='lost_process'), state='unknown')
    for gap in list(registry.recovery_gaps.values()):
        if gap['session_id'] not in seen:
            yield LiveWork(gap['session_id'], 'lost_process', 'unknown', str(gap.get('owner_session_id') or ''),
                           str(gap.get('origin_session_id') or ''))


def _notices(runner, registry):
    """Wakes whose turn is not admitted yet: queued, taken off the queue by a consumer that still holds them,
    or an exit its watcher has not delivered."""
    from agent.completion_notices.awaiting import _in_flight_lock, held_events
    background = sys.modules.get('agent.subagents.background')
    records = background._records if background is not None else {}
    queue = registry.completion_queue
    with queue.mutex, _in_flight_lock:  # memory only, as every holder of it; a consumer marks what it takes under it
        events = [evt for evt in (*queue.queue, *held_events) if isinstance(evt, dict)]
        held = list(background._held_copies) if background is not None else []
    for evt in events:
        if evt.get('type') == 'async_delegation' and not evt.get('_no_transport'):
            session = str(evt.get('parent_session_id') or '')
            yield LiveWork(str(evt.get('delegation_id') or ''), 'notice', 'queued', session, session)
        elif evt.get('type', 'completion') not in _OTHER_NOTICES:
            # A watch match, heartbeat or hook wake outlives its process, whatever that process's own notice setting.
            work_id, session = str(evt.get('session_id') or ''), str(evt.get('parent_session_id') or '')
            process = registry._running.get(work_id) or registry._finished.get(work_id)
            yield LiveWork(work_id, 'notice', 'queued', process.owner_session_id if process else session, session)
    for delegation_id in held:
        session = str((records.get(delegation_id) or {}).get('parent_session_id') or '')
        yield LiveWork(delegation_id, 'notice', 'delivering', session, session)
    exits = [str(evt.get('session_id') or '') for evt in events if evt.get('type', 'completion') == 'completion']
    exits += [str(watcher.get('session_id') or '') for watcher in list(registry.pending_watchers)]
    exits += list(getattr(runner, '_live_process_watchers', None) or ())
    exits += [session.id for session in list(registry._finished.values())  # exited, notice not queued yet
              if session.notify_on_complete and session._finish_claimed and not session._completion_event.is_set()]
    for process_id in dict.fromkeys(filter(None, exits)):
        session = registry._running.get(process_id) or registry._finished.get(process_id)
        if session is None:
            yield LiveWork(process_id, 'notice', 'unread')
        elif session.exited and session.notify_on_complete and process_id not in registry._completion_consumed:
            yield _process(session, kind='notice')


def live_work(authority):
    """``(work, gap)``: every live background job this process tracks, and the registry that is not known to be
    complete (None: all are). Memory only; safe from any thread."""
    from hermes_constants import hermes_home_key
    from terminal_backends.process_registry import process_registry
    runner = authority.runner
    work = [*_delegations(), *_subagents(), *_side_agents(runner)]
    # Running before notices: an exit leaves the first table for the second.
    work += [_process(session) for session in list(process_registry._running.values())]
    work += _notices(runner, process_registry)
    work += _lost(process_registry, {item.work_id for item in work if item.kind == 'process'})
    home = hermes_home_key(authority_persistence(authority).scope.profile_dir)
    unread = home not in process_registry.recovered_homes
    return work, 'background processes of the previous run are not recovered yet' if unread else None


def _busy(authority, ref):
    """Target work with no pending row: a turn between its commit and its viewers' completion, a compaction or
    policy change that holds the FIFO, a worker awaiting recovery, a turn this FIFO did not claim."""
    sid = ref.session_id
    live = authority.sessions.get(sid)
    if live is None:
        raise AuthorityRefusal('not_found')
    if sid in authority.executing or live.settling or live.shown:
        return 'its last turn is still settling'
    if sid in authority.detached_resume_slots or sid in authority.detached_hold_slots:
        return 'a turn of the previous run awaits recovery'
    if live.claim_gate.locked():
        return 'its queue is held (compaction or a settings change)'
    running = getattr(authority.runner, '_is_session_running', None)
    return 'a turn is running on its route' if running is not None and running(live.route) else None


def _unsupported(authority, ref):
    """Why this session is not one whose live work this process can see, or None. On the loop: it reads
    adapter maps only the loop changes."""
    from gateway.config import Platform
    from gateway.session_policy import policy_for_source
    from gateway.session_managed_worker import policy_if_managed
    source = authority.sessions[ref.session_id].source
    if source is None or source.platform != Platform.LOCAL:
        return 'not a local session'
    policy = policy_for_source(authority.runner, source)
    if policy is None or policy.source == 'cron':
        return 'not an interactive session'
    try:
        return 'its turns run in a worker process' if policy_if_managed(policy) is not None else None
    except AuthorityRefusal as exc:
        return exc.reason


def _folder_project(cwd, profile):
    """``(known, project id or None)`` of the project *cwd* is in, by the sidebar's rule (``project_for_path``)."""
    if not str(cwd or '').strip():
        return True, None
    from hermes_cli import projects_db
    try:
        with projects_db.connect_closing(profile=profile) as conn:
            project = projects_db.project_for_path(conn, cwd, profile=profile)
    except Exception:  # health: allow BLE001 -- an unreadable projects.db proves nothing: the job stays unknown
        logger.debug('project lookup for a live job failed', exc_info=True)
        return False, None
    return True, None if project is None else project.id


def _profile(authority):
    registry = getattr(authority.runner, 'session_authorities', None)
    return registry.profile_name(authority) if registry is not None else None


def _read(authority, ref, unsupported, elsewhere=None, inferred=None, *, untracked=(), torn=False, ended=None):
    if unsupported:
        raise AuthorityRefusal('unsupported_session', detail=unsupported)
    work, gap = live_work(authority)
    if torn:
        gap = 'the background process checkpoint is unreadable'
    return IdleEvidence(work=(*work, *untracked), busy=_busy(authority, ref), gap=gap, elsewhere=elsewhere or {},
                        inferred=inferred or {}, ended_workers=ended)


def _prove(authority, ref, unsupported):
    """The slow half, before the write: re-check adopted processes, and look up what the write may not (folders of
    conversations with no stored project, the other served profiles' stores). A job that appears later and needs
    one of these answers stays unknown, so it holds. Returns the evidence reader the write calls."""
    from gateway.session_authorities import all_authorities
    from terminal_backends.process_registry import process_registry
    read = partial(_read, authority, ref, unsupported)
    if unsupported:
        return read
    process_registry._any_running(lambda session: False)  # an adopted process that ended unseen is not live work
    elsewhere, inferred = {}, {}
    store = authority_persistence(authority)
    # Counted before the read: a worker that ends later may leave a job this read missed, and the write refuses.
    ended = store.admissions.idle_state(session_id=ref.session_id, evidence=IdleEvidence()).ended_workers
    found, whole = process_registry.untracked_jobs(store.scope.profile_dir)
    read = partial(read, torn=not whole, ended=ended, untracked=[
        LiveWork(job['session_id'], *(('lost_process', 'unknown') if 'reason' in job else ('process', 'running')),
                 str(job.get('owner_session_id') or ''),
                 str(job.get('origin_session_id') or ''), tuple(job.get('handoffs') or ())) for job in found])
    state = store.admissions.idle_state(session_id=ref.session_id, evidence=read())
    unknown = {view.work.owner_session_id for view in state.work if view.relation == 'unknown'} - {''}
    for link in store.admissions.conversation_links(sorted(unknown)).values():
        if link is not None and link.project_id is None and (link.root, link.cwd) not in inferred:
            known, project = _folder_project(link.cwd, _profile(authority))
            if known:
                inferred[link.root, link.cwd] = project
    for other in all_authorities(authority.runner):
        if other is authority or not unknown:
            continue
        for sid, link in authority_persistence(other).admissions.conversation_links(sorted(unknown)).items():
            # A folder's project is not provable here: this write cannot see that chat move, so its job stays unknown.
            if link is not None and link.project_id is not None:
                elsewhere[sid] = link.project_id or None
    return partial(read, elsewhere, inferred)


async def submit_if_idle(connection, ref, params):
    """One new prompt, admitted only when nothing is, or may be, running for its session. Every refusal admitted
    nothing; an exact retry replays the original receipt whatever runs by then."""
    project_id, after_seq, text = (params.get(key) for key in ('expected_project_id', 'after_seq', 'text'))
    if (set(params) - _SUBMIT_KEYS or params.get('queued', False) is not False
            or not isinstance(project_id, str) or not project_id.strip() or len(project_id) > 256
            or type(after_seq) is not int or not 0 <= after_seq < 2 ** 63
            or not isinstance(text, str) or not text.strip()):
        raise AuthorityRefusal('invalid_params')
    # Never this connection's staged images: an automated prompt is exactly its text.
    submission = connection.submission(ref, {key: params.get(key) for key in ('session_id', 'text', 'submission_id')},
                                       use_staged_images=False)
    authority = connection.authority
    authority.authorize(connection.actor, ref, 'session:submit')
    evidence = await asyncio.to_thread(_prove, authority, ref, _unsupported(authority, ref))
    # Not a person's hand: it never resumes a queue their Stop held, and waits out a restart.
    receipt = await authority.submit(connection.actor, submission, idle=IdleAdmission(project_id, after_seq, evidence))
    return asdict(receipt)


async def idle_state(connection, ref, params):
    """What ``prompt.submit_if_idle`` would read now, for a client to show and to take ``after_seq`` from. Never
    commands, output, folders, goals or handoff notes."""
    if set(params) - {'session_id'}:
        raise AuthorityRefusal('invalid_params')
    authority = connection.authority
    authority.authorize(connection.actor, ref, 'session:read')
    if ref.session_id not in connection.subscriptions:
        raise AuthorityRefusal('permission_denied', **SUBSCRIPTION_REQUIRED)
    unsupported = _unsupported(authority, ref)

    def read():
        evidence = _prove(authority, ref, unsupported)()
        return authority_persistence(authority).admissions.idle_state(session_id=ref.session_id, evidence=evidence)
    state = await asyncio.to_thread(read)
    refusal = hold_refusal(state)
    # Another conversation's ids are shown to the gateway's own operator only.
    full = connection.native_owner or connection._operator is True

    def row(view):
        shown = full or view.relation == 'target'
        return {'id': view.work.work_id, 'kind': view.work.kind, 'state': view.work.state, 'relation': view.relation,
                'origin_session_id': view.work.origin_session_id or None if shown else None,
                'owner_session_id': view.work.owner_session_id or None if shown else None,
                'conversation_id': view.conversation_id if shown else None,
                'project_id': view.project_id if shown else None,
                'handoffs': [{key: step.get(key) for key in ('at', 'from_session_id', 'to_session_id')}
                             for step in view.work.handoffs] if shown else []}
    return {'project_id': state.project_id or None, 'latest_completed_seq': state.latest_seq, 'idle': refusal is None,
            'hold_reason': refusal.reason if refusal is not None else None, 'work': [row(view) for view in state.work]}
