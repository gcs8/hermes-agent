"""``prompt.submit_if_idle``: an automated prompt is admitted only while its session is idle and no live job is, or may be, its own."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env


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
        'environment_closed': 'project_busy', 'scope_stopping': 'project_busy',
        'worker_sandbox_job': 'project_busy', 'record_torn': 'ownership_unknown',
        'reset_elsewhere': 'admitted', 'reset_into_project': ['project_busy', 'project_busy'], 'proven_ends': 'admitted', 'after_reset': 'project_mismatch',
        'wrong_project': 'project_mismatch', 'not_local': 'unsupported_session',
        'wrong_seq': 'sequence_mismatch', 'bad_params': ['invalid_params'] * 5,
        's12': 'admitted', 'replay_while_busy': 'admitted', 'replay_other_condition': 'admission_conflict',
        'plain_same_id': 'admission_conflict', 'plain_while_busy': 'admitted', 'running_turn': 'target_busy',
        'race_own': 'target_busy', 'race_unrelated': 'admitted', 'race_unknown': 'ownership_unknown', 'two_senders': 1}
    # Refused prompts left no row; the replay added none.
    assert ran[:-1] == ['first', 's1', 's2', 's4', 's11', 's14', 's15', 's17', 's12', 'person', 'block', 'race_unrelated'] and ran[-1] in 'ab', ran


def _records(home, registry):
    return {job['session_id']: job for job in registry.live_jobs([home], settle=True)[0]}


def test_a_jobs_record_outlives_its_table_and_checkpoint_until_it_is_gone(tmp_path, monkeypatch):
    """A handed-over host job and a sandbox job across a crash, a lost checkpoint and two recoveries."""
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_SESSION_ID', 'someone-else')  # the process-wide mirror of whichever turn wrote it last
    first = module.ProcessRegistry()
    job = first.spawn_local(shlex.quote(sys.executable) + ' -c "import time; time.sleep(60)"', cwd=str(tmp_path),
                            task_id='sa-1', owner_task_id='sa-1')
    try:
        assert (job.origin_session_id, job.owner_session_id) == ('', ''), 'an unbound spawn guessed its owner'
        assert first.transfer_ownership(job.id, from_owner='sa-1', to_owner='lead', to_task_id='lead', to_session_key='lead',
                                        to_session_id='lead', note='secret-note')
        boxed = module.ProcessSession(id='proc_boxed', command='secret-command', pid=os.getpid(), pid_scope='sandbox', owner_session_id='lead')
        first._running[boxed.id] = boxed
        first._record_job(boxed)
        first._write_checkpoint()
        for restart in range(3):
            second = module.ProcessRegistry()
            assert second.recover_from_checkpoint() == (restart < 2)
            assert {sid: (row['owner_session_id'], row['lost']) for sid, row in _records(tmp_path, second).items()} == {
                job.id: ('lead', False), 'proc_boxed': ('lead', True)}
            if restart < 2:
                assert [step['to_session_id'] for step in second._running[job.id].handoffs] == ['lead']
            if restart == 1:
                (tmp_path / 'processes.json').unlink()  # what a container boot does
        assert not any('secret' in path.read_text() for path in (tmp_path / 'process-jobs').iterdir())
    finally:
        first.kill_process(job.id)
    assert set(_records(tmp_path, second)) == {'proc_boxed'}


@pytest.mark.parametrize('scope', ['sandbox', 'host'])
def test_a_job_started_before_there_were_records_is_of_unknown_owner(tmp_path, monkeypatch, scope):
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    (tmp_path / 'processes.json').write_text(json.dumps([{'session_id': 'proc_old', 'pid': os.getpid(), 'pid_scope': scope}]))
    registry = ProcessRegistry()
    registry.recover_from_checkpoint()
    assert _records(tmp_path, registry)['proc_old']['owner_session_id'] == ''


def test_a_failed_scope_stop_holds_until_the_scope_stops(tmp_path, monkeypatch):
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    stops = iter([False, True])
    monkeypatch.setattr(module, '_stop_systemd_unit', lambda unit: next(stops))
    registry = module.ProcessRegistry()
    session = module.ProcessSession(id='proc_scope', command='c', pid=2 ** 22 + 7, systemd_unit='no-such-hq21.scope', owner_session_id='lead')
    registry._running[session.id] = session
    registry._record_job(session)
    registry._finish_exited(session, 0)
    assert not registry.live_jobs([tmp_path])[0]
    registry.kill_process(session.id)
    assert [job['owner_session_id'] for job in module.ProcessRegistry().live_jobs([tmp_path])[0]] == ['lead']
    registry.kill_process(session.id)
    assert not registry.live_jobs([tmp_path])[0]


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX sandbox shell')
def test_a_sandbox_stop_is_proven_or_the_job_still_holds(tmp_path, monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))

    class Shell:
        def execute(self, script, **_kwargs):
            done = subprocess.run(['bash' if 'nohup' in script else 'sh', '-c', script], capture_output=True, text=True, cwd=tmp_path, check=False)
            return {'returncode': done.returncode, 'output': done.stdout}
    registry, env = ProcessRegistry(), Shell()
    for name, trap in (('plain', ''), ('deaf', "trap '' TERM; ")):
        os.mkfifo(tmp_path / name)
        session = registry.spawn_via_env(env, trap + f'echo > {name}; for _ in {{1..300}}; do sleep 0.1; done')
        try:
            (tmp_path / name).read_text()  # returns once the trap is installed
            assert registry.kill_process(session.id)['status'] == 'killed'
            assert list(_records(tmp_path, registry)) == ([session.id] if trap else [])
        finally:
            env.execute(f'kill -9 -{session.pid}')
    # The job that outlasted its kill has ended since.
    for _ in range(50):
        if not _records(tmp_path, registry):
            break
        time.sleep(0.1)
    assert not _records(tmp_path, registry)
