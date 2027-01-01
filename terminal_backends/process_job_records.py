"""Which background jobs may still run, and whose they are: one small file per job, ``process-jobs/<id>.json`` in the agent's home.

``prompt.submit_if_idle`` reads these. ``processes.json`` is for re-adopting jobs: every interpreter rewrites it whole,
recovery drops what it cannot adopt and a container boot deletes it, so a job missing there may still run.

* A job's file is written before the job starts and names the sessions that started and own it, never its command.
  A launch whose outcome is unknown leaves it.
* It goes on proof only: the job's exit was read, its stop was confirmed where it ran, or its host PID and scope are
  gone. A lost environment or a missing PID file proves nothing. Removing it by hand states that the job ended.
* ``process-jobs/confirmed`` holds the ``RUN_ID`` of the gateway run in which every job is known to have a file. The
  operator writes it after each start, once no job without a file is left. A job that cannot be recorded removes it first;
  when that fails too it is refused, the only say this module has in what is started, adopted or killed.
"""

from contextlib import contextmanager, nullcontext, suppress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import threading
from typing import Any, Iterator

from gateway.systemd_scope import systemd_user_bus_env
from hermes_constants import assert_named_profile_home_live, get_hermes_home
from hermes_dir_acl import make_user_dir
from utils import atomic_json_write

logger = logging.getLogger("terminal_backends.process_registry")

JOB_RECORDS_DIR = "process-jobs"
CONFIRMED = "confirmed"
RUN_ID = secrets.token_hex(8)  # of this process, so of this gateway start; kept in memory only
_FIELDS = ("pid", "pid_scope", "host_start_time", "systemd_unit", "origin_session_id", "owner_session_id", "handoffs")
_GONE = "__hermes_job_gone__"


def job_gone_command(pid: int | None, exit_path: str, *, tries: int = 1) -> str:
    """Shell that prints ``_GONE`` once neither *pid* nor its group exists. Only "No such process" counts: a process of
    another user refuses the signal too. (A group is ``-pid`` with no ``--`` before it: dash and busybox refuse that.)
    A launch that never answered left no *pid*; there the wrapper's exit file says that the job ran to its end."""
    if pid is None:
        return f"[ -s {shlex.quote(exit_path)} ] && echo {_GONE}"
    return (f"LC_ALL=C; for _ in {' '.join(map(str, range(tries)))}; do case \"$(kill -0 -{pid} 2>&1; kill -0 {pid} 2>&1)\" in "
            f"*'o such process'*'o such process'*) echo {_GONE}; break;; esac; sleep 0.2; done")


def _scope_gone(unit: str) -> bool:
    try:
        shown = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", unit], capture_output=True,
                               text=True, timeout=5, stdin=subprocess.DEVNULL, env=systemd_user_bus_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return shown.returncode == 0 and shown.stdout.strip() in {"inactive", "failed"}


def _read_record(path: Path) -> dict[str, Any] | None:
    """The record at *path*; one that names no owner when it is unreadable or malformed; None when there is none."""
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if (record["session_id"] == path.stem and isinstance(record["handoffs"], list)
                and all(isinstance(record[key], str) for key in ("owner_session_id", "origin_session_id"))
                and all(isinstance(step["at"], (int, float)) and isinstance(step["from_session_id"], str)
                        and isinstance(step["to_session_id"], str) for step in record["handoffs"])):
            return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, LookupError, TypeError):
        pass
    return {"session_id": path.stem}


def withdraw_confirmation(directory: Path) -> None:
    """A job no file names is to start: guarded sends stop, for every interpreter on this home, until confirmed again.
    Raises when a confirmation may still stand: then the job must not start."""
    try:
        (directory / CONFIRMED).lstat()  # a read-only file system refuses to remove even what is not there
        (directory / CONFIRMED).unlink()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise RuntimeError(f"the job can neither be recorded in {directory}, nor can the file {CONFIRMED} there be removed ({exc})") from exc


def unrecorded_gap(home: Any) -> str | None:
    """Why a job without a record may run, or None. Ask after reading the records: a job that could not be recorded
    removed the confirmation before it started."""
    with suppress(OSError, ValueError):
        if (Path(home) / JOB_RECORDS_DIR / CONFIRMED).read_text(encoding="utf-8-sig").strip() == RUN_ID:
            return None
    return f"jobs without a record are not ruled out: once none is left, write {RUN_ID} into {JOB_RECORDS_DIR}/{CONFIRMED} in the agent's home"


def _fields(session: Any) -> dict[str, Any]:
    return {"session_id": session.id, **{key: getattr(session, key) for key in _FIELDS}}


class ProcessJobRecordsMixin:
    """The subclass supplies ``get``, ``_kill_process``, ``_detached_host_fate`` and the tables. See ProcessRegistry."""

    _job_records_lock = threading.Lock()
    _open_jobs: dict[str, Any]  # every job started or adopted here and not proven gone, whatever table it is in
    jobs_recovered = False  # until then an exit of the previous run may still owe its notice

    def _record_job(self, session: Any) -> None:
        """Call before *session*'s work starts, and again once its PID is known. Raises only before."""
        path = get_hermes_home() / JOB_RECORDS_DIR / f"{session.id}.json"
        if session.sandbox_key:  # a hosted agent's job is not this host's to record
            withdraw_confirmation(path.parent)
            return
        with self._job_records_lock:
            if not session.detached:
                self._save_job(session, session._job_record or path)
            elif session._job_record is None and re.fullmatch(r"\w+", session.id) and (known := _read_record(path)) is not None:
                # Adopted: its spawner wrote whose it is. Without a file it is of unknown owner, in this memory only.
                session._job_record = path
                for key in ("origin_session_id", "owner_session_id", "handoffs"):
                    setattr(session, key, known.get(key, getattr(session, key)))
            self._open_jobs[session.id] = session

    def _job_starting(self, session: Any, exit_path: str = "") -> None:
        """Record *session* before its work starts. One that has a PID already is a PTY job that failed after it started:
        its pipe job takes the record over, so nothing names the first."""
        if session.pid is not None:
            withdraw_confirmation(get_hermes_home() / JOB_RECORDS_DIR)
            session.pid = session.host_start_time = None
        session._exit_path = exit_path
        self._record_job(session)

    @contextmanager
    def _job_launch(self, session: Any, argv: list[str]) -> Iterator[None]:
        """Record *session* around its ``Popen``. An error that names the program or the folder is Popen's own: nothing was started."""
        self._job_starting(session)
        try:
            yield
        except (OSError, ValueError) as exc:
            if isinstance(exc, ValueError) or exc.filename in (argv[0], session.cwd):
                self._job_over(session)
            raise

    def _save_job(self, session: Any, path: Path) -> None:
        try:
            assert_named_profile_home_live(path)
            make_user_dir(path.parent, mode=0o700, parents=True, exist_ok=True)
            atomic_json_write(path, _fields(session), mode=0o600)
            session._job_record = path
        except Exception:  # health: allow BLE001 -- the job starts all the same; guarded sends stop
            logger.warning("Could not record background process %s", session.id, exc_info=True)
            with suppress(RuntimeError) if session._job_record else nullcontext():  # its earlier record still holds
                withdraw_confirmation(path.parent)

    def _job_changed_hands(self, session: Any) -> None:
        with self._job_records_lock:
            if session.id in self._open_jobs and session._job_record is not None:
                self._save_job(session, session._job_record)

    def _job_over(self, session: Any) -> None:
        """Drop the record of a job proven gone. One that cannot be removed stays open, to be tried again."""
        with self._job_records_lock:
            if session._job_record is not None:
                try:
                    session._job_record.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove the record of background process %s", session.id, exc_info=True)
                    return
            self._open_jobs.pop(session.id, None)

    def _job_exited(self, session: Any) -> None:
        """An exit was published. It is proof unless a stop was sent (the rest of the job can outlive its first process)
        or nobody read it: a sandbox also reports -1 for a job whose PID file is missing."""
        if not session._stop_sent and session.completion_reason != "lost" and (session.pid_scope == "host" or session.exit_code != -1):
            self._job_over(session)

    def _job_gone(self, session: Any, *, tries: int = 1) -> bool:
        """Whether nothing of *session*'s job is left where it ran, apart from its systemd scope."""
        if session.pid_scope == "host":
            return self._host_job_runs(_fields(session)) is False
        from tools.user_device.routes import without_asking_user  # health: allow PLC0415 -- as terminal_backends.device, only when needed
        with suppress(Exception), without_asking_user():  # health: allow BLE001 -- a backend's error proves nothing
            reply = session.env_ref.execute(job_gone_command(session.pid, session._exit_path, tries=tries), cwd="/", timeout=5)
            return _GONE in str(reply.get("output") or "").split()
        return False

    def recover_from_checkpoint(self) -> int:
        """Recovery itself is unchanged. What it adopted without a log gets its owner here."""
        recovered = super().recover_from_checkpoint()  # ty: ignore[unresolved-attribute]  # ProcessCheckpointMixin
        registry: Any = self
        for session in list(registry._running.values()):
            if session.detached and session.id not in self._open_jobs:
                self._record_job(session)
        self.jobs_recovered = True
        return recovered

    def kill_process(self, session_id: str, *, source: str = "process.kill", consume_output: bool = True) -> dict:
        """``_kill_process``, keeping the job's record until the stop is confirmed."""
        registry: Any = self
        session = registry.get(session_id)
        if session is not None and not session.exited:
            session._stop_sent = True
        result = registry._kill_process(session_id, source=source, consume_output=consume_output)
        if session is None:
            return result
        if "scope_stop_failed" in result:
            self._open_jobs[session.id] = session  # an exited job's scope may hold survivors: its record returns
            self._job_changed_hands(session)
        elif session.id in self._open_jobs and result.get("status") in {"killed", "already_exited"}:
            if self._job_gone(session, tries=10 if result["status"] == "killed" else 1):  # its scope, if any, was stopped
                self._job_over(session)
        return result

    def live_jobs(self, home: Any, *, settle: bool = False) -> tuple[list[dict[str, Any]], bool]:
        """``(records of the jobs not proven gone, whether the folder could be read)``. ``lost``: nothing here can tell
        whether it runs. Memory, files and PIDs only; *settle* also asks sandboxes and systemd, and closes gone jobs."""
        registry: Any = self
        directory, whole, names = Path(home) / JOB_RECORDS_DIR, True, set()
        if settle:
            with suppress(OSError):
                make_user_dir(directory, mode=0o700, exist_ok=True)  # where the operator confirms
            for session in list(self._open_jobs.values()):
                cleared = session._job_record is not None and not session._job_record.exists()  # by the operator
                if session.id not in registry._running and (cleared or (session.env_ref is not None and self._job_gone(session))):
                    self._job_over(session)
        mine = {session.id: session for session in list(self._open_jobs.values())}
        try:
            for _ in range(2):  # a file replaced during one listing (its PID, its owner) may be missing from it
                names.update(name for name in os.listdir(directory) if name.endswith(".json") and name[0] != ".")
        except OSError:
            whole = False
        records = {name[:-5]: record for name in sorted(names) if (record := _read_record(directory / name)) is not None}
        records.update((sid, _fields(session)) for sid, session in mine.items())
        found = []
        for sid, record in records.items():
            session, unit = mine.get(sid), record.get("systemd_unit")
            # A followed job runs until its reader publishes the exit. An adopted one without a log is only its PID.
            followed = session is not None and sid in registry._running and (session.output_log or not session.detached)
            running = True if followed else self._host_job_runs(record)
            if running is not False or (unit and not (settle and _scope_gone(str(unit)))):
                found.append({**record, "lost": not running, "file": f"{sid}.json" in names or not whole})
            elif settle and session is not None:
                self._job_over(session)
            elif settle:
                with suppress(OSError):
                    (directory / f"{sid}.json").unlink(missing_ok=True)
        return found, whole

    def _host_job_runs(self, record: dict[str, Any]) -> bool | None:
        """None: no PID check can tell. An in-sandbox PID means nothing here, a malformed one nowhere."""
        pid, start = record.get("pid"), record.get("host_start_time")
        if record.get("pid_scope") != "host" or type(pid) is not int or pid <= 0 or not isinstance(start, (int, float, type(None))):
            return None
        registry: Any = self
        return registry._detached_host_fate(pid, start) == "running"
