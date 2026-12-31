"""``prompt.submit_if_idle``: an automated prompt is admitted only while its session is idle and no live job is, or may be, its own."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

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
        'wrong_project': 'project_mismatch', 'not_local': 'unsupported_session',
        'wrong_seq': 'sequence_mismatch', 'bad_params': ['invalid_params'] * 5,
        's12': 'admitted', 'replay_while_busy': 'admitted', 'replay_other_condition': 'admission_conflict',
        'plain_same_id': 'admission_conflict', 'plain_while_busy': 'admitted', 'running_turn': 'target_busy',
        'race_own': 'target_busy', 'race_unrelated': 'admitted', 'race_unknown': 'ownership_unknown', 'two_senders': 1}
    # Refused prompts left no row; the replay added none.
    assert ran[:-1] == ['first', 's1', 's2', 's4', 's11', 's12', 'person', 'block', 'race_unrelated'] and ran[-1] in 'ab', ran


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
