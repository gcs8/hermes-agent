"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from agent.redact import redact_sensitive_text
from gateway.systemd_scope import _stop_systemd_unit
from hermes_constants import hermes_home_key
from terminal_backends.process_registry_output_log import recorded_exit_code

logger = logging.getLogger("terminal_backends.process_registry")


def _read_entries(path) -> tuple[list[dict[str, Any]], bool]:
    """``(entries naming a job, whether that is all of the file)``. Only an absent file or a list is a whole one."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return [], True
    except (OSError, ValueError):
        return [], False
    entries = [entry for entry in raw if isinstance(entry, dict) and isinstance(entry.get("session_id"), str)
               and entry["session_id"]] if isinstance(raw, list) else []
    return entries, isinstance(raw, list) and len(entries) == len(raw)


def _gap(entry: dict[str, Any], reason: str) -> dict[str, Any]:
    """A job that was lost and not proven ended: ids only, never its command."""
    return {"session_id": str(entry.get("session_id") or "unnamed"), "reason": reason,
            **{key: str(entry.get(key) or "") for key in ("origin_session_id", "owner_session_id")}}


class ProcessCheckpointMixin:
    # Homes whose checkpoint this process has read, and the jobs lost by recovery or since (``_gap``), by id.
    recovered_homes: set[str]
    recovery_gaps: dict[str, dict[str, Any]]

    def _init_recovery_evidence(self) -> None:
        self.recovered_homes, self.recovery_gaps = set(), {}

    def _finish_recovery(self, checkpoint_path, gaps: list[dict[str, Any]]) -> None:
        """Remember what recovery lost: the next checkpoint write drops those entries, and with them the only
        evidence that work may still run. The file outlives restarts; removing it (then restarting) is the
        operator's statement that none of it runs any more."""
        self.recovery_gaps.update({gap["session_id"]: gap for gap in self._known_gaps(checkpoint_path)})
        if gaps:
            self._save_gaps(checkpoint_path, gaps)
        self.recovered_homes.add(hermes_home_key(checkpoint_path.parent))

    @staticmethod
    def _known_gaps(checkpoint_path) -> list[dict[str, Any]]:
        known, whole = _read_entries(checkpoint_path.with_name("processes.unrecovered.json"))
        return known if whole else [*known, _gap({"session_id": "unrecovered-file"}, "unreadable")]

    def _save_gaps(self, checkpoint_path, gaps: list[dict[str, Any]], ended: str = "") -> None:
        from hermes_cli.active_sessions import _FileLock  # health: allow PLC0415 -- lazy like _write_checkpoint's
        from utils import atomic_json_write  # health: allow PLC0415 -- lazy like _write_checkpoint's (its patch point)
        self.recovery_gaps.update({gap["session_id"]: gap for gap in gaps})
        self.recovery_gaps.pop(ended, None)
        try:
            with _FileLock(checkpoint_path.with_name(checkpoint_path.name + ".lock")):
                merged = {gap["session_id"]: gap for gap in (*self._known_gaps(checkpoint_path), *gaps)}
                merged.pop(ended, None)
                atomic_json_write(checkpoint_path.with_name("processes.unrecovered.json"), list(merged.values()))
        except (OSError, RuntimeError):
            logger.warning("Could not record unrecovered background processes", exc_info=True)

    def _note_unresolved(self, session, reason: str, *, ended: bool = False) -> None:
        """Record a tracked job as lost (``lost``), killed without proof (``stop``) or its scope as not stopped (``scope``)
        before its record can expire. ``ended`` withdraws a scope entry once it did stop; only the operator withdraws the rest."""
        from terminal_backends.process_registry import _checkpoint_path  # health: allow PLC0415 -- process_registry imports this module
        gap = _gap({"session_id": session.id, "origin_session_id": session.origin_session_id,
                    "owner_session_id": session.owner_session_id}, reason)
        if session.sandbox_key and not ended:  # a hosted agent's job is never recorded in this host's home, only in memory
            self.recovery_gaps[session.id] = gap
        elif not ended:
            self._save_gaps(_checkpoint_path(), [gap])
        elif self.recovery_gaps.get(session.id, {}).get("reason") == reason:
            self._save_gaps(_checkpoint_path(), [], ended=session.id)

    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None):
        """Write running process metadata to the checkpoint file atomically."""
        from terminal_backends.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS
        from terminal_backends.hosted_scope import hosted_scope

        # A hosted caller only changes its own agent's records, which are never persisted here, so
        # it has no host change to write: it neither takes the lock nor rewrites this host's file.
        if hosted_scope() is not None:
            return
        from agent.runtime_session_store import is_worker_process
        # Every interpreter on the home writes this file; ``hermes update --force`` sweeps only what
        # the gateway it killed owns (update_cmd_force_stop): a managed worker's jobs are its owner's.
        owner_pid = os.getppid() if is_worker_process() else os.getpid()  # windows-footgun: ok — getppid exists on Windows
        try:
            from hermes_cli.active_sessions import _FileLock  # health: allow PLC0415 -- lazy as before
            from utils import atomic_json_write  # health: allow PLC0415 -- lazy as before
            path = _checkpoint_path()
            # Every interpreter of the profile (owner, each managed worker) rewrites this file from
            # its own table; a worker's output-log handoff is its only path to the next one, so a
            # writer keeps the handoffs it does not track (read-merge-write under one file lock).
            # The snapshot is taken under it too: an older one written last would undo a handoff.
            with _FileLock(path.with_name(path.name + ".lock")):
                with self._lock:
                    entries = []
                    for s in self._running.values():
                        # A hosted agent's process is not this host's to persist: its record (command,
                        # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                        if s.exited or s.sandbox_key:
                            continue
                        # Backfill the start time so recovery can detect PID recycling
                        # even for sessions spawned before this field existed.
                        if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                            s.host_start_time = self._safe_host_start_time(s.pid)
                        entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                        # Redact inline credentials before persisting (~/.hermes/processes.json).
                        # Recovery uses command only for display (adoption re-validates the
                        # PID, never re-runs it), so masking is lossless.
                        # See #77484.
                        entry["command"] = redact_sensitive_text(s.command, code_file=True)
                        entry["owner_task_id"] = s.owner_task_id or s.task_id
                        entry["owner_pid"] = owner_pid
                        entries.append(entry)
                    if extra_entries:
                        tracked_ids = {item.get("session_id") for item in entries}
                        entries.extend(item for item in extra_entries if item.get("session_id") not in tracked_ids)
                    known = {*self._running, *self._finished}
                entries.extend(self._foreign_handoffs(path, known))
                atomic_json_write(path, entries)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _foreign_handoffs(self, path, known) -> list[dict[str, Any]]:
        """On-disk worker handoffs this registry never tracked whose log still decides an outcome:
        the process is alive (same start time) or its recorded exit is waiting to be read."""
        from pathlib import Path
        from terminal_backends.process_registry_output_log import _exit_path, adoptable_log
        return [entry for entry in _read_entries(path)[0] if entry["session_id"] not in known
                and (log := adoptable_log(entry.get("output_log"))) and Path(log).exists()
                and (_exit_path(log).exists() or self._detached_host_fate(
                    entry.get("pid"), entry.get("host_start_time")) == "running")]

    def untracked_jobs(self, home) -> tuple[list[dict[str, Any]], bool]:
        """``(jobs, whole)``: what other interpreters on ``home`` (its managed workers) left in its checkpoint and this
        registry has not adopted, less those that ended with no notice due, and whether the file could be read. Does I/O."""
        registry: Any = self
        entries, whole = _read_entries(home / "processes.json")
        return [entry for entry in entries if entry["session_id"] not in {*registry._running, *registry._finished} and (
            entry.get("notify_on_complete") if entry.get("output_log") and recorded_exit_code(entry["output_log"]) is not None
            else entry.get("pid_scope") != "host" or self._detached_host_fate(
                entry.get("pid"), entry.get("host_start_time")) == "running")], whole

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        from terminal_backends.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path,
            _CHECKPOINT_DEFAULTS, _WATCHER_ROUTE_KEYS,
        )
        from terminal_backends.process_registry_output_log import adoptable_log

        # This host adopts what a crashed predecessor left running, so the jobs it starts must
        # survive its own crash for the next one: they stay out of the owner-death supervisor.
        self._jobs_outlive_host = True
        checkpoint_path = _checkpoint_path()
        entries, whole = _read_entries(checkpoint_path)
        gaps = [] if whole else [_gap({"session_id": "checkpoint"}, "unreadable")]
        if not entries:
            self._finish_recovery(checkpoint_path, gaps)
            return 0
        recovered = 0
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries:
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            if type(pid) is not int or pid <= 0 or not isinstance(entry.get("host_start_time"), (int, float, type(None))):
                gaps.append(_gap(entry, "no pid"))  # nothing here can prove which process it was
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            with self._lock:
                already_tracked = entry.get("session_id") in self._running
            if already_tracked:
                continue
            if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
                logger.info(
                    "Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                    entry.get("command", "unknown")[:60], pid, pid_scope)
                gaps.append(_gap(entry, "sandbox"))
                continue
            # Alive and still ours: re-attach. A start-time probe that cannot
            # be read is not proof the PID was reused — dropping it would leave
            # a live child unsupervised, and marking it exited would invent a
            # completion. A positive mismatch means the number was recycled:
            # do not adopt it and do not signal it.
            fate = self._detached_host_fate(pid, entry.get("host_start_time"))
            # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
            # so its reader decides the outcome (a recycled PID is never signalled: fate != running).
            log = adoptable_log(entry.get("output_log"))
            if log:
                fate = "running"
            if fate == "reused":
                logger.info(
                    "Not recovering session %s: pid %d is alive but its "
                    "start time no longer matches — PID was recycled onto "
                    "an unrelated process; refusing to adopt or signal it.",
                    entry.get("session_id", "?"), pid)
                continue
            if fate != "running":
                systemd_unit = entry.get("systemd_unit", "")
                if systemd_unit and not _stop_systemd_unit(systemd_unit):
                    logger.warning(
                        "Could not reap persisted scope %s for dead wrapper pid %s; "
                        "retaining checkpoint entry for the next startup",
                        systemd_unit, pid)
                    unresolved_scope_entries.append(entry)
                    gaps.append(_gap(entry, "scope"))
                continue
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                started_at=entry.get("started_at", time.time()), sandbox_key=entry.get("sandbox_key", ""))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            if session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}")
            else:
                with self._lock:
                    self._running[session.id] = session
            recovered += 1
            logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], pid)
            # Re-enqueue watcher so gateway can resume notifications
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
        self._finish_recovery(checkpoint_path, gaps)
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        return recovered
