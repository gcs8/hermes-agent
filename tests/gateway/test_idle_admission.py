"""``prompt.submit_if_idle``: an automated prompt is admitted only while its session is idle and no live job is, or may be, its own."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env
from tools.user_device.routes import UNANSWERED_PREFIX


def test_submit_if_idle_decides_ownership_at_admission(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir()
    user.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/idle_admission_peer.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=150, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    got = json.loads((home / 'receipt.json').read_text())
    ran = got.pop('ran')
    rows = got.pop('unrelated_rows')
    assert [row[:2] for row in rows] == [['process', 'unrelated']] * 2, rows
    assert got == {
        'before_recovery': 'ownership_unknown', 'idle': 'admitted', 'unrelated_busy': 'admitted',
        'own_job': 'target_busy', 'own_job_exited': 'admitted', 'same_project': 'project_busy',
        'child_running': 'target_busy', 'child_finished': 'target_busy',
        'handoff': ['target', 'child', True, [['child', True]]],
        'child_job_left': 'target_busy', 'row_gone': 'ownership_unknown', 'no_owner': 'ownership_unknown',
        'side_job': 'target_busy', 'undelivered': 'target_busy', 'delivered': 'admitted',
        'watch_queued': 'target_busy', 'watch_routing': [0, 'target_busy'], 'watch_refused': [1, 'target_busy'],
        'watch_gone': 'admitted', 'lost': 'project_busy', 'lost_record_expired': 'project_busy',
        'environment_closed': 'project_busy', 'scope_stopping': 'project_busy', 'worker_job': 'project_busy',
        'worker_sandbox_job': 'project_busy', 'worker_loss': ['project_busy', False], 'no_pid': 'project_busy',
        'checkpoint_torn': 'ownership_unknown', 'proven_ends': 'admitted', 'after_reset': 'project_mismatch',
        'wrong_project': 'project_mismatch', 'not_local': 'unsupported_session',
        'wrong_seq': 'sequence_mismatch', 'bad_params': ['invalid_params'] * 5,
        's12': 'admitted', 'replay_while_busy': 'admitted', 'replay_other_condition': 'admission_conflict',
        'plain_same_id': 'admission_conflict', 'plain_while_busy': 'admitted', 'running_turn': 'target_busy',
        'race_own': 'target_busy', 'race_unrelated': 'admitted', 'race_unknown': 'ownership_unknown', 'two_senders': 1}
    # Refused prompts left no row; the replay added none.
    assert ran[:-1] == ['first', 's1', 's2', 's4', 's11', 's14', 's15', 's12', 'person', 'block', 'race_unrelated'] and ran[-1] in 'ab', ran


def test_a_restart_keeps_a_jobs_owner_and_reports_what_it_lost(tmp_path, monkeypatch):
    """A gateway that crashes after a handoff re-adopts the job under its new owner; a job it cannot re-adopt or
    prove ended is remembered across later restarts, without its command."""
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_SESSION_ID', 'someone-else')  # the process-wide mirror of whichever turn wrote it last
    path = tmp_path / 'processes.json'
    first = module.ProcessRegistry()
    job = first.spawn_local(shlex.quote(sys.executable) + ' -c "import time; time.sleep(60)"', cwd=str(tmp_path),
                            task_id='sa-1', owner_task_id='sa-1')
    try:
        assert (job.origin_session_id, job.owner_session_id) == ('', ''), 'an unbound spawn guessed its owner'
        assert first.transfer_ownership(job.id, from_owner='sa-1', to_owner='lead', to_task_id='lead', to_session_key='lead',
                                        to_session_id='lead', note='secret-note')
        entries = json.loads(path.read_text())
        entries.append({**entries[0], 'session_id': 'proc_sandboxed', 'pid_scope': 'sandbox', 'command': 'secret-command'})
        path.write_text(json.dumps(entries))

        second = module.ProcessRegistry()
        assert second.recover_from_checkpoint() == 1
        adopted = second._running[job.id]
        assert adopted.owner_session_id == 'lead' and [step['to_session_id'] for step in adopted.handoffs] == ['lead']
        assert {gap['owner_session_id'] for gap in second.recovery_gaps.values()} == {'lead'}
        gaps = (tmp_path / 'processes.unrecovered.json').read_text()
        assert 'proc_sandboxed' in gaps and 'secret' not in gaps

        third = module.ProcessRegistry()  # the entry left processes.json at the last write; the gap did not
        third.recover_from_checkpoint()
        assert set(third.recovery_gaps) == {'proc_sandboxed'}
        path.write_text('{"torn')
        fourth = module.ProcessRegistry()
        fourth.recover_from_checkpoint()
        assert set(fourth.recovery_gaps) == {'proc_sandboxed', 'checkpoint'}
        assert os.path.realpath(tmp_path) in {os.path.realpath(home) for home in fourth.recovered_homes}
    finally:
        first.kill_process(job.id)


@pytest.mark.parametrize('name', ['processes.json', 'processes.unrecovered.json'])
@pytest.mark.parametrize('text, whole', [('[]', True), ('{}', False), ('[{}]', False), ('[7]', False),
    ('[{"session_id": "proc_a", "pid": 1, "host_start_time": "x"}]', False), ('{"torn', False)])
def test_a_malformed_process_record_is_unresolved_work_across_restarts(tmp_path, monkeypatch, name, text, whole):
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    (tmp_path / name).write_text(text)
    for _restart in range(2):
        registry = ProcessRegistry()
        assert registry.recover_from_checkpoint() == 0
        assert (not registry.recovery_gaps) is whole, registry.recovery_gaps


def test_a_failed_scope_stop_is_unresolved_until_the_scope_stops(tmp_path, monkeypatch):
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    stops = iter([False, True])
    monkeypatch.setattr(module, '_stop_systemd_unit', lambda unit: next(stops))
    registry = module.ProcessRegistry()
    session = module.ProcessSession(id='proc_scope', command='secret', systemd_unit='u.scope', exited=True, owner_session_id='lead')
    registry._finished[session.id] = session
    registry.kill_process(session.id)
    later = module.ProcessRegistry()
    later.recover_from_checkpoint()
    assert later.recovery_gaps['proc_scope']['owner_session_id'] == 'lead'
    registry.kill_process(session.id)
    assert not registry.recovery_gaps and json.loads((tmp_path / 'processes.unrecovered.json').read_text()) == []


def test_an_older_checkpoint_snapshot_never_overwrites_a_handoff(tmp_path, monkeypatch):
    """A writer about to save waits while a handoff happens; what it then saves names the new owner."""
    from hermes_cli import active_sessions
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry = ProcessRegistry()
    registry._running['proc_a'] = ProcessSession(id='proc_a', command='c', pid=os.getpid(), task_id='sa-1', owner_task_id='sa-1', owner_session_id='child')
    waiting, go, enter = threading.Event(), threading.Event(), active_sessions._FileLock.__enter__

    def slow(self):
        if threading.current_thread().name == 'older':
            waiting.set()
            assert go.wait(10)
        return enter(self)
    monkeypatch.setattr(active_sessions._FileLock, '__enter__', slow)
    older = threading.Thread(target=registry._write_checkpoint, name='older')
    older.start()
    assert waiting.wait(10)
    assert registry.transfer_ownership('proc_a', from_owner='sa-1', to_owner='lead', to_task_id='lead', to_session_key='lead', to_session_id='lead')
    go.set()
    older.join(10)
    assert [entry['owner_session_id'] for entry in json.loads((tmp_path / 'processes.json').read_text())] == ['lead']


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX sandbox shell')
@pytest.mark.parametrize('trap, refusal, status, unresolved', [
    ('', None, 'killed', False), ("trap '' TERM; ", None, 'killed', True), ('', 'refused', 'error', False),
    ('', UNANSWERED_PREFIX, 'error', True)])
def test_a_sandbox_kill_is_proven_or_stays_unresolved(tmp_path, monkeypatch, trap, refusal, status, unresolved):
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))

    class Shell:
        refusal, done = None, False

        def execute(self, script, **_kwargs):
            kill = script.startswith('kill')
            assert not kill or self.done or registry.recovery_gaps, 'signalled before it was unresolved'
            if self.refusal:
                return {'returncode': 126, 'output': self.refusal}
            done = subprocess.run(['sh' if kill else 'bash', '-c', script], capture_output=True, text=True, cwd=tmp_path, check=False)
            return {'returncode': done.returncode, 'output': done.stdout}

        def not_run(self, reply):
            return reply['returncode'] == 126
    registry, env = ProcessRegistry(), Shell()
    os.mkfifo(tmp_path / 'ready')
    session = registry.spawn_via_env(env, trap + 'echo > ready; for _ in {1..300}; do sleep 0.1; done')
    try:
        (tmp_path / 'ready').read_text()  # returns once the trap is installed
        env.refusal = refusal
        assert registry.kill_process(session.id)['status'] == status
        assert (session.id in registry.recovery_gaps) is unresolved
        assert (session.id in registry._running) is bool(refusal)
    finally:
        session.exited = True
        env.refusal, env.done = None, True
        env.execute(f'kill -9 -- -{session.pid}')
