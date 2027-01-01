"""Authenticated WS fixture: ``prompt.submit_if_idle`` on a real runner, store and process registry; no inference."""
import asyncio
import contextlib
from functools import partial
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import threading
import traceback
from types import SimpleNamespace

SECRET = 'idle-secret-marker'
SERVER = """import sys
from hermes_cli.active_sessions import try_acquire_active_session
sid, marked = sys.argv[1:]
lease, refusal = try_acquire_active_session(session_id=sid, surface='tui', config={}, metadata={'live_session_id': 'x', **({'authority': 1} if marked else {})})
print(refusal is None, flush=True)
input()
lease.release()"""
SLEEP = shlex.quote(sys.executable) + ' -c ' + shlex.quote(f'import time; time.sleep(120)  # {SECRET}')


async def while_open_elsewhere(sid, marked, send):
    server = await asyncio.create_subprocess_exec(sys.executable, '-c', SERVER, sid, marked, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert await server.stdout.readline() == b'True\n'
    try:
        return await send()
    finally:
        await server.communicate(b'\n')


async def probe():
    from agent.subagents import registry as subagents
    from gateway import session_finite, session_tui_side
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authorities import SessionAuthorities
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionRef
    from gateway.session_context import clear_session_vars, scoped_work_session, set_session_vars
    from hermes_cli import projects_db, web_server
    from hermes_cli.container_boot import reconcile_profile_gateways
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from persistence.conversation.sessions import NewSession, SessionLineageKind
    from terminal_backends import process_job_records, process_registry as module
    from terminal_backends.process_job_records import RUN_ID
    from terminal_backends.process_registry import ProcessSession, process_registry
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from tools.process_registry_handoff import handoff_process
    from tests.waiting import async_wait_until
    from websockets.asyncio.client import connect

    home = Path(os.environ['HERMES_HOME'])
    (home / 'config.yaml').write_text('gateway:\n  multiplex_profiles: false\nmodel:\n  provider: custom\n  default: no-inference\n  base_url: http://127.0.0.1:1/v1\nauxiliary:\n  title_generation:\n    enabled: false\n')
    blocked, release = asyncio.Event(), asyncio.Event()

    async def execute(authority, ref, row):
        if row['payload']['text'] == 'BLOCK':
            blocked.set()
            await release.wait()
        authority.pending_results[row['admission_id']] = {'result': {'final_response': 'done', 'messages': []}, 'usage': {}}
        return 'done'
    session_finite.execute_finite_admission = execute
    with projects_db.connect_closing() as conn:
        lead, elsewhere = (projects_db.create_project(conn, name=name) for name in ('lead', 'elsewhere'))
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='idle-admission')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    out, jobs = {}, []

    def job(session_id, *, owner=None, **kwargs):
        tokens = set_session_vars(session_id=session_id)
        try:
            jobs.append(process_registry.spawn_local(SLEEP, cwd=str(home), task_id=owner or session_id,
                                                     owner_task_id=owner or session_id, session_key='route', **kwargs))
        finally:
            clear_session_vars(tokens)
        return jobs[-1]

    async def end(process):
        await asyncio.to_thread(process_registry.kill_process, process.id)
        await asyncio.to_thread(process._completion_event.wait, 10)

    try:
        ticket = mint_ticket(user_id='owner', provider='fixture')
        async with connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket, max_queue=None) as ws:
            async def create(name, project):
                reply = await rpc(ws, 'session.create', request_id=name, source='gui', toolsets=[], cwd=str(home),
                                  **({'project_id': project} if project else {}))
                sid = reply['result']['session_id']
                await rpc(ws, 'prompt.submit', session_id=sid, submission_id='first', text='first')
                await settled(sid)
                return sid

            async def settled(sid):
                task = authority.sessions[sid].task
                if task is not None:
                    await asyncio.wait_for(asyncio.shield(task), 30)

            async def state(sid=None):
                return (await rpc(ws, 'prompt.idle_state', session_id=sid or target))['result']

            async def send(submission_id, **params):
                after = params.pop('after_seq', None)
                after = (await state())['latest_completed_seq'] if after is None else after
                reply = await rpc(ws, 'prompt.submit_if_idle', **{
                    'session_id': target, 'submission_id': submission_id, 'text': submission_id,
                    'expected_project_id': lead, 'after_seq': after, **params})
                assert SECRET not in json.dumps(reply), reply
                if 'result' in reply:
                    await settled(target)
                    return 'admitted'
                return reply['error']['message']

            target, other = await create('target', lead), await create('other', elsewhere)
            sibling, folder = await create('sibling', lead), await create('folder', None)
            store = authority.persistence

            # Nothing is known of the previous run's jobs until its checkpoint is read.
            out['before_recovery'] = await send('s0')
            process_registry.recover_from_checkpoint()
            # Nor of jobs an older version left without a record, until the operator says there are none.
            out['unconfirmed'] = await send('s1')
            (home / 'process-jobs' / 'confirmed').write_text(RUN_ID)
            out['idle'] = await send('s1')

            unrelated = job(other)
            job(folder)
            out['unrelated_busy'] = await send('s2')
            shown = await state()
            assert SECRET not in json.dumps(shown), shown
            out['unrelated_rows'] = sorted((row['kind'], row['relation'], row['owner_session_id']) for row in shown['work'])

            own = job(target)
            out['own_job'] = await send('s3')
            await end(own)
            out['own_job_exited'] = await send('s4')
            near = job(sibling)
            out['same_project'] = await send('s5')
            await end(near)

            # A child starts a job, hands it to its parent and finishes; then one that finishes without a handoff.
            store.sessions.create(NewSession(session_id='child', source='subagent', parent_session_id=target,
                                             lineage_kind=SessionLineageKind.DELEGATE))
            parent = SimpleNamespace(session_id=target, _current_task_id=target)
            child = SimpleNamespace(session_id='child', _delegate_parent_ref=lambda: parent)
            subagents._register_subagent({'subagent_id': 'sa-1', 'agent': child, 'status': 'running',
                                          'owner_agent_session_id': target})
            out['child_running'] = await send('s6')
            handed, kept = job('child', owner='sa-1'), job('child', owner='sa-1')
            assert handoff_process(handed.id, {'data': 'finish the build'}, 'sa-1')['status'] == 'handed_off'
            subagents._unregister_subagent('sa-1', agent=child)
            out['child_finished'] = await send('s7')
            view = next(row for row in (await state())['work'] if row['id'] == handed.id)
            out['handoff'] = [view['relation'], view['origin_session_id'], view['owner_session_id'] == target,
                              [(step['from_session_id'], step['to_session_id'] == target) for step in view['handoffs']]]
            await end(handed)
            out['child_job_left'] = await send('s8')
            await end(kept)

            # No row, no owner, and a side agent's private session.
            for name, owner in (('row_gone', 'deleted-child'), ('no_owner', '')):
                lost = job(owner, owner='lost')
                out[name] = await send('s-' + name)
                await end(lost)
            with scoped_work_session(target):
                side = job('bg_private')
            out['side_job'] = await send('s9')
            await end(side)

            # An exit whose result has not been delivered still wakes the chat.
            waking = job(target)
            process_registry.arm_completion_notice(waking)
            runner._live_process_watchers = {waking.id}
            await end(waking)
            process_registry._completion_consumed.discard(waking.id)
            out['undelivered'] = await send('s10')
            runner._live_process_watchers.clear()
            process_registry.completion_queue.queue.clear()
            out['delivered'] = await send('s11')
            waking.owner_session_id = waking.origin_session_id = sibling  # a result owed to another chat is that chat's affair
            runner._live_process_watchers = {waking.id}
            out['undelivered_elsewhere'] = await send('s21')
            runner._live_process_watchers.clear()

            # A standalone server runs chats in its own process and keeps a chat's lease until its results are delivered.
            out['open_elsewhere'] = [await while_open_elsewhere(sid, marked, partial(send, f's22-{index}')) for index, (sid, marked) in enumerate(
                ((target, '1'), (sibling, '1'), ('served-only', '1'), (target, '')))]

            # A watch match outlives its process, and holds while the gateway's watcher is still routing it.
            watched = job(target)
            await end(watched)
            queue, routing, answer = process_registry.completion_queue, asyncio.Event(), asyncio.Event()
            queue.put({**process_registry._watch_event_base(watched), 'type': 'watch_match', 'pattern': 'READY', 'output': SECRET})
            out['watch_queued'] = await send('s14')

            async def refuse(text, evt, **kwargs):
                routing.set()
                await answer.wait()
                return False
            runner._inject_watch_notification = refuse
            drain = asyncio.create_task(runner._drain_watch_notifications(queue))
            await asyncio.wait_for(routing.wait(), 30)
            out['watch_routing'] = [queue.qsize(), await send('s14')]
            answer.set()
            await asyncio.wait_for(drain, 30)
            out['watch_refused'] = [queue.qsize(), await send('s14')]
            del runner._inject_watch_notification
            queue.queue.clear()
            out['watch_gone'] = await send('s14')

            # A job's own record decides, whoever started it and whatever its process table or checkpoint says.
            def tracked(key, registry=process_registry, **fields):  # a record only: nothing runs
                registry._running[key] = ProcessSession(id=key, command=SECRET, owner_session_id=sibling, origin_session_id=sibling, **fields)
                registry._record_job(registry._running[key])
                return registry._running[key]

            def reconcile(key):  # the operator's statement that it no longer runs
                (home / 'process-jobs' / f'{key}.json').unlink()

            lost = tracked('proc_lost', pid_scope='sandbox')
            process_registry._finish_exited(lost, -1, reason='lost', source='backend_lost')
            out['lost'] = await send('s15')
            process_registry._finished.pop(lost.id)
            out['lost_record_expired'] = await send('s15')
            reconcile(lost.id)
            # A closed environment is no proof of exit: a persistent container keeps its processes.
            closed = tracked('proc_closed', env_ref=SimpleNamespace(), pid_scope='sandbox')
            process_registry.settle_env_closed(closed.env_ref)
            out['environment_closed'] = await send('s15')
            reconcile(closed.id)

            # Its reader finishes a scoped job on the first signal, before the scope has stopped.
            first = await asyncio.to_thread(subprocess.Popen, [sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
            scoped, loop = tracked('proc_scoped', systemd_unit='u.scope', pid=first.pid), asyncio.get_running_loop()
            originals = process_registry._signal_kill, module._stop_systemd_unit, process_job_records._scope_gone

            def signalled(session, consume_output):
                first.communicate(b'\n')
                process_registry._finish_exited(session, 0)
                out['scope_stopping'] = asyncio.run_coroutine_threadsafe(send('s15'), loop).result(30)
            process_registry._signal_kill, module._stop_systemd_unit = signalled, lambda unit: True
            process_job_records._scope_gone = lambda unit: False  # a real systemd would say that this unit doesn't exist
            await asyncio.to_thread(process_registry.kill_process, scoped.id)
            process_registry._signal_kill, module._stop_systemd_unit, process_job_records._scope_gone = originals

            # Another live interpreter's sandbox job: a container boot, a second recovery and this gateway's own
            # checkpoint writes change nothing, and its ordinary exit there frees the project.
            worker = module.ProcessRegistry()
            boxed = tracked('proc_boxed', worker, pid=os.getpid(), pid_scope='sandbox')
            worker._write_checkpoint()
            reconcile_profile_gateways(hermes_home=home, scandir=home / 'scan', container_argv=[])
            (home / 'processes.json').write_text('{')  # nor does a torn one
            process_registry.recover_from_checkpoint()
            process_registry._write_checkpoint()
            out['worker_sandbox_job'] = await send('s15')
            worker._finish_exited(boxed, 0)
            out['proven_ends'] = await send('s15')
            out['record_torn'] = []
            whose = {'session_id': 'proc_torn', 'owner_session_id': other, 'origin_session_id': other}
            for text in ('{', *(json.dumps({**whose, 'handoffs': steps}) for steps in (123, [{}]))):
                (home / 'process-jobs' / 'proc_torn.json').write_text(text)
                out['record_torn'].append(await send('s17'))
            reconcile('proc_torn')

            # A sandbox job runs while its launch call has not answered, and after that answer is lost.
            launched, lose = threading.Event(), threading.Event()

            def execute(script, **_kwargs):
                if 'nohup' in script:
                    launched.set()
                    lose.wait(30)
                    raise TimeoutError
                return {'returncode': 0, 'output': '__hermes_job_gone__' if ended else ''}
            ended = False
            with scoped_work_session(sibling):
                launch = asyncio.create_task(asyncio.to_thread(
                    process_registry.spawn_via_env, SimpleNamespace(execute=execute), 'x', task_id=sibling, owner_task_id=sibling))
            await asyncio.to_thread(launched.wait, 30)
            out['launching'] = [await send('s19')]
            lose.set()
            await asyncio.gather(launch, return_exceptions=True)
            out['launching'].append(await send('s19'))
            ended = True
            out['launching'].append(await send('s19'))

            # A launch that answers without a PID, 126 included, may have started the job all the same.
            ended = False
            silent = SimpleNamespace(execute=lambda script, **kw: {'returncode': 126, 'output': ''} if 'nohup' in script else execute(script))
            with scoped_work_session(sibling), contextlib.suppress(RuntimeError):
                process_registry.spawn_via_env(silent, 'x', task_id=sibling, owner_task_id=sibling)
            out['no_pid'] = [await send('s23')]
            ended = True
            out['no_pid'].append(await send('s23'))

            # A gateway that serves several profiles refuses, rather than prove a job of one unrelated to another.
            runner.session_authorities = SessionAuthorities(home, multiplexed=True)
            runner.session_authorities.add(home, authority)
            runner.session_authorities.add(home / 'profiles' / 'second', None, name='second')
            out['several_profiles'] = await send('s20', after_seq=0)
            del runner.session_authorities

            # A reset conversation is filed under its new segment, where its jobs run, and its turns are admitted to the old id.
            async def reset(sid, project):
                row = (await rpc(ws, 'session.resume', session_id=sid))['result']
                tip = (await rpc(ws, 'session.mutate', session_id=sid, request_id='reset', operation='reset', payload={}, expected_revision=row['revision'],
                                 expected_generation=store.sessions.get(sid).runtime_generation))['result']['target_session_id']
                filed = await rpc(ws, 'session.mutate', session_id=tip, request_id='file', operation='sidebar', expected_revision=store.sessions.get(tip).runtime_revision,
                                  payload={'project_membership': {'state': 'assigned', 'project_id': project}})
                assert 'result' in filed, filed
                return tip
            moved = await create('moved', elsewhere)
            far = job(await reset(await create('far', elsewhere), elsewhere))
            out['reset_elsewhere'] = await send('s17')
            await end(far)
            await reset(moved, lead)
            started, stop = asyncio.Event(), threading.Event()

            def side():
                jobs.append(process_registry.spawn_local(SLEEP, cwd=str(home), task_id='bg', owner_task_id='bg', session_key='route'))
                loop.call_soon_threadsafe(started.set)
                return str(stop.wait(30))
            session_tui_side._spawn(authority, SessionRef(authority.profile_id, moved), 'bg_moved', 'background.complete', side)
            await asyncio.wait_for(started.wait(), 30)
            held = [await send('s18')]
            stop.set()
            await async_wait_until(lambda: not authority._side_agents, timeout=30)
            out['reset_into_project'] = [*held, await send('s18')]
            await end(jobs[-1])

            # Conditions, identity and ordinary input.
            read = (await state())['latest_completed_seq']
            out['wrong_project'] = await send('s12', expected_project_id=elsewhere)
            route = authority.sessions[target]
            local, route.source = route.source, SimpleNamespace(platform='telegram', user_id=route.source.user_id)
            out['not_local'] = await send('s12', after_seq=read)
            route.source = local
            out['wrong_seq'] = await send('s12', after_seq=read - 1)
            out['bad_params'] = [await send('s12', **extra) for extra in (
                {'queued': True}, {'after_seq': True}, {'after_seq': -1}, {'expected_project_id': ''}, {'surface': 'desktop'})]
            out['s12'] = await send('s12', after_seq=read)
            blocker = job(target)
            out['replay_while_busy'] = await send('s12', after_seq=read)
            out['replay_other_condition'] = await send('s12', after_seq=read + 1)
            plain = await rpc(ws, 'prompt.submit', session_id=target, submission_id='s12', text='s12')
            out['plain_same_id'] = plain['error']['message']
            plain = await rpc(ws, 'prompt.submit', session_id=target, submission_id='person', text='person')
            out['plain_while_busy'] = 'admitted' if 'result' in plain else plain
            await settled(target)
            await end(blocker)
            await rpc(ws, 'prompt.submit', session_id=target, submission_id='block', text='BLOCK')
            await asyncio.wait_for(blocked.wait(), 30)
            out['running_turn'] = await send('s13')
            release.set()
            await settled(target)

            # The race: a job starts once the admission is at the store, waiting for its writer. Only a check inside
            # the write sees it.
            writing, repository = asyncio.Event(), type(store.admissions)
            loop, admit = asyncio.get_running_loop(), repository.admit

            def admitting(self, **kwargs):
                loop.call_soon_threadsafe(writing.set)
                return admit(self, **kwargs)
            repository.admit = admitting
            for name, late in (('race_own', target), ('race_unrelated', other), ('race_unknown', 'never-seen')):
                seq = (await state())['latest_completed_seq']
                writing.clear()
                writer = sqlite3.connect(home / 'state.db', isolation_level=None)
                writer.execute('BEGIN IMMEDIATE')
                racing = asyncio.create_task(send(name, after_seq=seq))
                await asyncio.wait_for(writing.wait(), 30)
                started = job(late)
                writer.execute('ROLLBACK')
                writer.close()
                out[name] = await racing
                await end(started)
            repository.admit = admit

            # Two senders with the same reading: one is admitted.
            seq = (await state())['latest_completed_seq']
            async with connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket='
                               + mint_ticket(user_id='owner', provider='fixture'), max_queue=None) as second:
                await rpc(second, 'session.resume', session_id=target)
                fields = {'session_id': target, 'expected_project_id': lead, 'after_seq': seq}
                both = await asyncio.gather(
                    rpc(ws, 'prompt.submit_if_idle', submission_id='a', text='a', **fields),
                    rpc(second, 'prompt.submit_if_idle', submission_id='b', text='b', **fields))
            out['two_senders'] = sum('result' in reply for reply in both)
            await settled(target)
            await end(unrelated)

            # A reset puts a new conversation behind the same id; what the caller read is the old one.
            seq = (await state())['latest_completed_seq']
            current = (await rpc(ws, 'session.resume', session_id=target))['result']
            reset = await rpc(ws, 'session.mutate', session_id=target, request_id='reset', operation='reset', payload={},
                              expected_revision=current['revision'],
                              expected_generation=store.sessions.get(target).runtime_generation)
            assert reset['result']['target_session_id'] != target, reset
            out['after_reset'] = await send('s16', after_seq=seq)
            out['ran'] = [row.request_id for row in store.admissions.list(session_id=target, pending_only=False)]
    finally:
        for process in jobs:
            if not process.exited:
                process_registry.kill_process(process.id)
        await stop_gateway_api(api)
    (home / 'receipt.json').write_text(json.dumps(out))


if __name__ == '__main__':
    status = 0
    try:
        asyncio.run(probe())
    except BaseException:
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
