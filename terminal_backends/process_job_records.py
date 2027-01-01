"""Who a live background job belongs to: one small file per job, ``process-jobs/<id>.json`` in the agent's home.

``processes.json`` is for re-adopting jobs: every interpreter rewrites it whole, recovery drops what it cannot adopt
and a container boot deletes it. None of that says a job ended, so ``prompt.submit_if_idle`` never reads it. A job's
own file is written before anything can observe its end, names the sessions that started and own it (never its
command), and goes only once the job is proven gone: its exit was collected, a stop was confirmed, or its host PID
and scope no longer exist. Whoever started the job, and whoever restarts since, the file stays until then; removing
it by hand is the operator's statement that the job no longer runs. Nothing here decides what is adopted or killed.
"""

from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Any, Iterable

from gateway.systemd_scope import systemd_user_bus_env
from hermes_constants import assert_named_profile_home_live, get_hermes_home, hermes_home_key
from hermes_dir_acl import make_user_dir
from utils import atomic_json_write

logger = logging.getLogger("terminal_backends.process_registry")

JOB_RECORDS_DIR = "process-jobs"
_FIELDS = ("pid", "pid_scope", "host_start_time", "systemd_unit", "origin_session_id", "owner_session_id", "handoffs")
_STOPPED = "__hermes_stopped__"


def confirm_stop_command(pid: int, *, tries: int = 10) -> str:
    """Shell that prints ``_STOPPED`` once neither *pid* nor its group is left (a group is ``-pid`` with no ``--``
    before it: dash and busybox refuse that)."""
    return (f"for _ in {' '.join(map(str, range(tries)))}; do kill -0 -{pid} 2>/dev/null || kill -0 {pid} 2>/dev/null || "
            f"{{ echo {_STOPPED}; break; }}; sleep 0.2; done")


def stop_confirmed(reply: Any) -> bool:
    return isinstance(reply, dict) and _STOPPED in str(reply.get("output") or "").split()


def _scope_gone(unit: str) -> bool:
    try:
        shown = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", unit], capture_output=True,
                               text=True, timeout=5, stdin=subprocess.DEVNULL, env=systemd_user_bus_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return shown.returncode == 0 and shown.stdout.strip() in {"inactive", "failed"}


def _record_ids(directory: Path) -> list[str]:
    try:
        return sorted(name[:-5] for name in os.listdir(directory) if name.endswith(".json") and name[0] != ".")
    except FileNotFoundError:
        return []


class ProcessJobRecordsMixin:
    """The subclass supplies ``get``, ``_kill_process``, ``_detached_host_fate`` and the tables. See ProcessRegistry."""

    _job_records_lock = threading.Lock()
    unrecorded: dict[str, dict[str, Any]]  # records no file holds: a hosted agent's job, a failed write
    recovered_homes: set[str]  # before recovery, an exit of the previous run may still owe its notice

    def _record_job(self, session: Any) -> None:
        """Start *session*'s record. An adopted job takes its owner from the one its spawner wrote."""
        with self._job_records_lock:
            if not session.sandbox_key and re.fullmatch(r"\w+", session.id):
                session._job_record = get_hermes_home() / JOB_RECORDS_DIR / f"{session.id}.json"
                if session.detached and session._job_record.exists():
                    with suppress(OSError, ValueError, LookupError, TypeError):
                        known = json.loads(session._job_record.read_text(encoding="utf-8-sig"))
                        session.origin_session_id, session.owner_session_id, session.handoffs = (
                            known[key] for key in ("origin_session_id", "owner_session_id", "handoffs"))
                    return
            self._save_job(session)

    def _save_job(self, session: Any) -> None:
        record = {"session_id": session.id, **{key: getattr(session, key) for key in _FIELDS}}
        self.unrecorded[session.id] = record
        if session._job_record is None:
            return
        try:
            assert_named_profile_home_live(session._job_record)
            make_user_dir(session._job_record.parent, mode=0o700, parents=True, exist_ok=True)
            atomic_json_write(session._job_record, record, mode=0o600)
        except OSError:
            logger.warning("Could not record background process %s", session.id, exc_info=True)
        else:
            self.unrecorded.pop(session.id, None)

    def _job_changed_hands(self, session: Any) -> None:
        with self._job_records_lock:
            if not session._job_ended:
                self._save_job(session)

    def _job_over(self, session: Any, *, confirmed: bool = False) -> None:
        """Drop the record of a job whose exit was collected. Not after a stop was sent, which must be *confirmed*:
        the job's own process can end while the rest of it still runs. Nor for a lost one."""
        if not confirmed and (session._stop_sent or session.completion_reason == "lost"):
            return
        with self._job_records_lock:
            session._job_ended = True
            self.unrecorded.pop(session.id, None)
            if session._job_record is not None:
                try:
                    session._job_record.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove the record of background process %s", session.id, exc_info=True)

    def recover_from_checkpoint(self) -> int:
        """Recovery itself is unchanged. It drops a row it cannot adopt and may adopt one no record names (a job started
        before there were records, a failed write): those get a record here, of unknown owner."""
        from terminal_backends.process_registry import ProcessSession, _checkpoint_path  # health: allow PLC0415 -- it imports this module
        registry: Any = self
        known: set[str] = set()
        with suppress(OSError):
            known.update(_record_ids(get_hermes_home() / JOB_RECORDS_DIR))  # first: one of these that ends meanwhile is not recorded again
        try:
            rows = json.loads(_checkpoint_path().read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            rows = []
        recovered = super().recover_from_checkpoint()  # ty: ignore[unresolved-attribute]  # ProcessCheckpointMixin
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or not isinstance(row.get("session_id"), str):
                continue
            session = registry._running.get(row["session_id"])
            scope, unit = row.get("pid_scope", "host"), str(row.get("systemd_unit") or "")
            if session is None and (scope != "host" or unit) and row["session_id"] not in known:
                session = ProcessSession(id=row["session_id"], command="", pid=row.get("pid"), pid_scope=scope, systemd_unit=unit,
                                         host_start_time=row.get("host_start_time"), detached=True)
            if session is not None and session._job_record is None:
                self._record_job(session)
        self.recovered_homes.add(hermes_home_key(get_hermes_home()))
        return recovered

    def _confirm_late_stops(self) -> None:
        """Ask again for the sandbox jobs that took longer to end than their kill waited."""
        from tools.user_device.routes import without_asking_user  # health: allow PLC0415 -- as terminal_backends.device, only when needed
        registry: Any = self
        for session in list(registry._finished.values()):
            if (session._stop_confirmed is False and session.completion_reason == "killed" and not session._job_ended
                    and session.env_ref is not None and not session.sandbox_key):
                with suppress(Exception), without_asking_user():  # health: allow BLE001 -- a backend's error confirms nothing: the record stays
                    if stop_confirmed(session.env_ref.execute(confirm_stop_command(session.pid, tries=1), cwd="/", timeout=5)):
                        self._job_over(session, confirmed=True)

    def kill_process(self, session_id: str, *, source: str = "process.kill", consume_output: bool = True) -> dict:
        """``_kill_process``, keeping the job's record until the stop is confirmed."""
        registry: Any = self
        session = registry.get(session_id)
        if session is not None and not session.exited:
            session._stop_sent = True
        result = registry._kill_process(session_id, source=source, consume_output=consume_output)
        if session is None:
            return result
        session._stop_confirmed = bool(session._stop_confirmed)  # None until a kill has returned
        if "scope_stop_failed" in result:
            with self._job_records_lock:  # an exited job's scope may hold survivors: its record returns
                session._job_ended = False
                self._save_job(session)
        elif result.get("status") in {"killed", "already_exited"} and (session.env_ref is None or session._stop_confirmed):
            self._job_over(session, confirmed=True)
        return result

    def live_jobs(self, homes: Iterable[Any], *, settle: bool = False) -> tuple[list[dict[str, Any]], bool]:
        """``(records of the jobs not proven gone, whether every directory could be read)``. ``lost`` marks one that
        nothing shows running. Files and PIDs only; *settle* also asks systemd and sandboxes, and removes the records of gone jobs."""
        if settle:
            self._confirm_late_stops()
        records: list[tuple[dict[str, Any], Path | None]] = [(record, None) for record in list(self.unrecorded.values())]
        whole = True
        for directory in (Path(home) / JOB_RECORDS_DIR for home in homes):
            try:
                names = _record_ids(directory)
            except OSError:
                whole = False
                continue
            for path in (directory / f"{name}.json" for name in names):
                try:
                    record = json.loads(path.read_text(encoding="utf-8-sig"))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    record = None
                if not isinstance(record, dict) or record.get("session_id") != path.stem:
                    record = {"session_id": path.stem}  # unreadable: a job of unknown owner
                records.append((record, path))
        found = []
        for record, file in records:
            running, unit = self._host_job_runs(record), record.get("systemd_unit")
            if running is not False or (unit and not (settle and _scope_gone(str(unit)))):
                found.append({**record, "lost": not running})
            elif settle and file is not None:
                with suppress(OSError):
                    file.unlink(missing_ok=True)
        return found, whole

    def _host_job_runs(self, record: dict[str, Any]) -> bool | None:
        """None: no PID check can tell. An in-sandbox PID means nothing here, a malformed one nowhere."""
        pid, start = record.get("pid"), record.get("host_start_time")
        if record.get("pid_scope") != "host" or type(pid) is not int or pid <= 0 or not isinstance(start, (int, float, type(None))):
            return None
        registry: Any = self
        return registry._detached_host_fate(pid, start) == "running"
