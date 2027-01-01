"""``prompt.submit_if_idle``: an automated prompt is admitted only while its session is idle and no live job is, or may be, its own."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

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
        'before_recovery': 'ownership_unknown', 'unconfirmed': 'ownership_unknown', 'idle': 'admitted', 'unrelated_busy': 'admitted',
        'own_job': 'target_busy', 'own_job_exited': 'admitted', 'same_project': 'project_busy',
        'child_running': 'target_busy', 'child_finished': 'target_busy',
        'handoff': ['target', 'child', True, [['child', True]]],
        'child_job_left': 'target_busy', 'row_gone': 'ownership_unknown', 'no_owner': 'ownership_unknown',
        'side_job': 'target_busy', 'undelivered': 'target_busy', 'delivered': 'admitted', 'undelivered_elsewhere': 'admitted',
        'open_elsewhere': ['target_busy', 'admitted', 'admitted', 'admitted'],
        'watch_queued': 'target_busy', 'watch_routing': [0, 'target_busy'], 'watch_refused': [1, 'target_busy'],
        'watch_gone': 'admitted', 'lost': 'project_busy', 'lost_record_expired': 'project_busy',
        'environment_closed': 'project_busy', 'scope_stopping': 'project_busy',
        'worker_sandbox_job': 'project_busy', 'record_torn': ['ownership_unknown'] * 3,
        'launching': ['project_busy', 'project_busy', 'admitted'], 'no_pid': ['project_busy', 'admitted'], 'several_profiles': 'unsupported_session',
        'reset_elsewhere': 'admitted', 'reset_into_project': ['project_busy', 'project_busy'], 'proven_ends': 'admitted', 'after_reset': 'project_mismatch',
        'wrong_project': 'project_mismatch', 'not_local': 'unsupported_session',
        'wrong_seq': 'sequence_mismatch', 'bad_params': ['invalid_params'] * 5,
        's12': 'admitted', 'replay_while_busy': 'admitted', 'replay_other_condition': 'admission_conflict',
        'plain_same_id': 'admission_conflict', 'plain_while_busy': 'admitted', 'running_turn': 'target_busy',
        'race_own': 'target_busy', 'race_unrelated': 'admitted', 'race_unknown': 'ownership_unknown', 'two_senders': 1}
    # Refused prompts left no row; the replay added none.
    assert ran[:-1] == ['first', 's1', 's2', 's4', 's11', 's21', 's22-1', 's22-2', 's22-3', 's14', 's15', 's19', 's23', 's17', 's12', 'person', 'block', 'race_unrelated'] and ran[-1] in 'ab', ran


def _records(home, registry):
    return {job['session_id']: job for job in registry.live_jobs(home, settle=True)[0]}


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


def _full(*_args, **_kwargs):
    raise OSError(28, 'No space left on device')


def test_a_confirmation_holds_for_one_run_and_until_a_job_has_no_record(tmp_path, monkeypatch):
    """Only the id this process made up counts; a job no file names removes it before it starts."""
    from terminal_backends import process_job_records as records
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry, confirmed = ProcessRegistry(), tmp_path / 'process-jobs' / 'confirmed'
    registry.live_jobs(tmp_path, settle=True)  # makes the folder
    assert f'write {records.RUN_ID} into' in records.unrecorded_gap(tmp_path)
    other = subprocess.run([sys.executable, '-c', 'from terminal_backends.process_job_records import RUN_ID; print(RUN_ID)'],
                           capture_output=True, text=True, check=True, cwd=Path(__file__).resolve().parents[2]).stdout
    assert len(other.strip()) == 16
    for text, holds in ((other, True), ('1', True), ('', True), (f'\ufeff{records.RUN_ID}\r\n', False)):
        confirmed.write_text(text, encoding='utf-8')
        assert bool(records.unrecorded_gap(tmp_path)) is holds

    monkeypatch.setattr(records, 'atomic_json_write', _full)
    seen = []
    monkeypatch.setattr(registry, '_spawn_job', lambda *args, _real=registry._spawn_job, **kwargs: seen.append(confirmed.exists()) or _real(*args, **kwargs))
    job = registry.spawn_local('sleep 60', cwd=str(tmp_path))
    try:
        assert seen == [False] and job.process.poll() is None, 'the job starts, after the confirmation is gone'
        assert list(_records(tmp_path, registry)) == [job.id]
    finally:
        registry.kill_process(job.id)
    assert not _records(tmp_path, registry)


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX sandbox shell and folder modes')
def test_a_job_is_refused_only_while_a_confirmation_stands_that_cannot_be_removed(tmp_path, monkeypatch):
    from terminal_backends import process_job_records as records
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry, folder, ran = ProcessRegistry(), tmp_path / 'process-jobs', tmp_path / 'ran'
    monkeypatch.setattr(records, 'atomic_json_write', _full)
    env = SimpleNamespace(execute=lambda script, **_kwargs: ran.touch() or {'returncode': 0, 'output': '1'})
    held = subprocess.Popen(['sleep', '60'], stdout=subprocess.PIPE, text=True)
    starts = (lambda: registry.spawn_local(f'touch {ran}', cwd=str(tmp_path)), lambda: registry.spawn_local(f'touch {ran}', cwd=str(tmp_path), use_pty=True),
              lambda: registry.spawn_via_env(env, 'x'), lambda: registry.adopt_local(held, command='sleep 60', cwd=str(tmp_path)))
    spawned = []
    monkeypatch.setattr(registry, '_spawn_job', lambda *args, _real=registry._spawn_job, **kwargs: spawned.append(1) or _real(*args, **kwargs))
    folder.mkdir()
    (folder / 'confirmed').write_text(records.RUN_ID)
    unlink = Path.unlink
    monkeypatch.setattr(Path, 'unlink', lambda self, *args, **kwargs: _full() if self.name == 'confirmed' else unlink(self, *args, **kwargs))
    try:
        for start in starts:
            with pytest.raises(RuntimeError, match=str(folder)):
                start()
        assert not spawned and not ran.exists() and not registry._open_jobs and not registry._running and held.poll() is None
        os.unlink(folder / 'confirmed')
        job = registry.spawn_local(f'touch {ran}', cwd=str(tmp_path))
        assert job._completion_event.wait(30) and ran.exists(), 'nothing is confirmed, so the job starts'
    finally:
        held.kill()
        held.communicate()


def test_a_host_job_whose_exit_nobody_read_survives_a_kill_that_did_nothing(tmp_path, monkeypatch):
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry, alive = module.ProcessRegistry(), subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
    session = module.ProcessSession(id='proc_host', command='c', pid=alive.pid, owner_session_id='lead')
    registry._running[session.id] = session
    registry._record_job(session)
    registry._finish_exited(session, -1, reason='lost', source='log')
    assert registry.kill_process(session.id)['status'] == 'already_exited'
    assert list(_records(tmp_path, registry)) == ['proc_host']
    alive.communicate(b'\n')
    assert not _records(tmp_path, registry)


def test_a_lost_job_without_a_file_is_not_to_be_cleared_by_deleting_one(tmp_path, monkeypatch):
    from gateway.session_idle_admission import _processes
    from terminal_backends import process_registry as module
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry = module.ProcessRegistry()
    for key in ('proc_file', 'proc_none'):
        registry._record_job(module.ProcessSession(id=key, command='c', pid=1, pid_scope='sandbox'))
    (tmp_path / 'process-jobs' / 'proc_none.json').unlink()
    assert {work.work_id: work.state for work in _processes(registry.live_jobs(tmp_path)[0])} == {'proc_file': 'unknown', 'proc_none': 'unrecorded'}


def test_a_job_that_cannot_start_leaves_no_record(tmp_path, monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, '_scope_argv', lambda *_args: [str(tmp_path / 'no-such-shell')])
    with pytest.raises(OSError):
        registry.spawn_local('true', cwd=str(tmp_path))
    assert not list((tmp_path / 'process-jobs').iterdir())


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
    assert not registry.live_jobs(tmp_path)[0]
    registry.kill_process(session.id)
    assert [job['owner_session_id'] for job in module.ProcessRegistry().live_jobs(tmp_path)[0]] == ['lead']
    registry.kill_process(session.id)
    assert not registry.live_jobs(tmp_path)[0]

    # A kill never raises, whatever became of the records: this job has none and a confirmation that cannot be removed stands.
    stops = iter([False])
    bare = module.ProcessSession(id='proc_bare', command='c', pid=2 ** 22 + 7, systemd_unit='no-such-hq21.scope', owner_session_id='lead', exited=True)
    registry._finished[bare.id] = bare
    monkeypatch.setattr('terminal_backends.process_job_records.atomic_json_write', _full)
    (tmp_path / 'process-jobs' / 'confirmed').mkdir()
    assert registry.kill_process(bare.id)['scope_stop_failed']
    assert [job['session_id'] for job in registry.live_jobs(tmp_path)[0]] == ['proc_bare']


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
            registry._finished.clear()  # pruned
        finally:
            env.execute(f'kill -9 -{session.pid}')
    assert _ends(tmp_path, registry), 'the job that outlasted its kill has ended since'

    # A job whose PID file is gone is reported as exited while it runs; a kill that fails is followed by its own end.
    monkeypatch.setattr(registry, '_kill_process', lambda *_args, **_kwargs: {'status': 'error'})
    gate = tmp_path / 'gate'
    for lost in (True, False):
        session = registry.spawn_via_env(env, 'for _ in {1..300}; do [ -f gate ] && exit 0; sleep 0.1; done')
        if lost:
            next(path for folder in (tmp_path, Path(tempfile.gettempdir())) for path in folder.glob(f'hermes_bg_{session.id}.pid')).unlink()
            assert session._completion_event.wait(30) and session.exit_code == -1
        else:
            registry.kill_process(session.id)
        assert list(_records(tmp_path, registry)) == [session.id]
        gate.touch()
        assert session._completion_event.wait(30) and _ends(tmp_path, registry)
        gate.unlink()


def _ends(home, registry):
    for _ in range(50):
        if not _records(home, registry):
            return True
        time.sleep(0.1)
    return False
