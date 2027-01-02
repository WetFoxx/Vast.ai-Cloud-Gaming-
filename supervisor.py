"""Unified Session Supervisor (SS) for GEM-NEXT R0 lifecycle.

Implements docs/T02-R0-LIFECYCLE.md §2, §3, §4, §5, §7:
- Single owner per session generation; PR_SET_CHILD_SUBREAPER set before first spawn.
- Serialized admission & generation lock preventing launch/restart/timer races at Seal.
- Dual Unix IPC sockets with kernel SO_PEERCRED authentication:
    * control_socket_path (0o600): privileged management operations ONLY (peer_uid == control_uid).
    * socket_path / user_socket_path (0o660): unprivileged user admission ONLY (SSH SCM_RIGHTS,
      SS-gated D-Bus activation verified via descendant walk, unprivileged launch).
      NEVER trusts client-supplied uid/gid/activator_pid/sftp argv.
- Dependency-aware 7-phase graceful shutdown (no SIGKILL, no global /proc scan or global kill).
- Verified pidfd + starttime_ticks identity; scoped /proc/<pid>/task/*/children BFS + ECHILD.
- Crash-safe persistent state journal tracking active prior-generation identities; blocks
  new generation start while prior-generation survivors remain alive!
"""
from __future__ import annotations

import array
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
from pathlib import Path
import pwd
import select
import shutil
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .adapters import (
    DbusSessionAdapter,
    DesktopAdapter,
    SteamAdapter,
    WinePrefixRegistry,
    WineShutdownAdapter,
)
from .model import (
    CoverageManifest,
    LifecycleState,
    ManagedSessionMode,
    ProcessIdentity,
    ShutdownPhase,
    StopProtocol,
    UnitInstance,
    UnitSpec,
    VALID_TRANSITIONS,
    atomic_write_json,
)
from . import windows
from .exit_ledger import ExitLedger, SessionPopen
from .finish_obligations import close_proof, partition_waits
from .topology import open_management_file, guard_management
from .ownership import SessionLease, OwnershipError
from .process_tree import (
    get_child_subreaper,
    get_peer_cred,
    is_verified_descendant,
    list_scoped_descendants,
    open_verified_pidfd,
    read_proc_stat,
    read_scoped_proc_details_batch,
    wait_domain,
    send_signal_verified,
    set_child_subreaper,
    syncfs_roots,
    verify_identity_alive,
)


class AdmissionDeniedError(RuntimeError):
    def __init__(self, reason: str, state: LifecycleState, generation: int) -> None:
        super().__init__(f"Admission denied: {reason} (state={state.value}, gen={generation})")
        self.reason = reason
        self.state = state
        self.generation = generation


class PriorGenerationSurvivorsError(RuntimeError):
    def __init__(self, survivors: list[dict[str, Any]]) -> None:
        super().__init__(f"Cannot start new generation while {len(survivors)} prior-generation process(es) are still alive")
        self.survivors = survivors


def _resolve_verified_sftp_server() -> str:
    for cand in ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", shutil.which("sftp-server")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError("verified sftp-server binary not found on system")


class SessionSupervisor:
    """Single Session Supervisor per session generation."""

    def __init__(
        self,
        *,
        runtime_dir: Path,
        state_file: Path,
        coverage_manifest: CoverageManifest,
        durable_dir: Path | None = None,
        management_gate_dir: Path | None = None,
        desktop_adapter: DesktopAdapter | None = None,
        dbus_adapter: DbusSessionAdapter | None = None,
        steam_adapter: SteamAdapter | None = None,
        wine_registry: WinePrefixRegistry | None = None,
        wine_adapter: WineShutdownAdapter | None = None,
        mode: ManagedSessionMode = ManagedSessionMode.MANAGED,
        socket_path: Path | None = None,
        control_socket_path: Path | None = None,
        user_socket_gid: int | None = None,
        user_socket_mode: int = 0o660,
        background_save_pause_hook: Callable[[], dict[str, Any]] | None = None,
        scenario: str = "session",
        pre_spawn_crash_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.state_file = Path(state_file)
        self.coverage_manifest = coverage_manifest
        self.desktop_adapter = desktop_adapter
        self.dbus_adapter = dbus_adapter
        self.steam_adapter = steam_adapter
        self.wine_registry = wine_registry or WinePrefixRegistry()
        self.wine_adapter = wine_adapter or WineShutdownAdapter(self.runtime_dir / "wine-logs")
        self.mode = mode
        # Separate user-facing admission socket vs privileged control socket (0o600)
        self.socket_path = socket_path or (self.runtime_dir / "ss.sock")
        self.control_socket_path = control_socket_path or (self.runtime_dir / "ss-control.sock")
        self._user_socket_gid = user_socket_gid
        self._user_socket_mode = user_socket_mode
        self._control_uid = os.geteuid()
        self.background_save_pause_hook = background_save_pause_hook
        self.pre_spawn_crash_hook = pre_spawn_crash_hook

        self.ss_pid = os.getpid()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._cancel_requested = threading.Event()

        self.state: LifecycleState = LifecycleState.INIT
        self.generation: int = 0
        self.capture_epoch: str | None = None
        self.drain_error: str | None = None
        self.last_snapshot_id: str | None = None

        self._units: dict[str, UnitInstance] = {}
        self.display_plan = None
        self.video = None
        self._pid_to_unit: dict[int, UnitInstance] = {}
        self._historical_identities: list[tuple[str, ProcessIdentity]] = []
        self._prior_generation_identities: list[dict[str, Any]] = []
        self._in_flight_spawns: int = 0
        self._restart_tickets: dict[str, threading.Timer] = {}
        self._user_timers: dict[str, threading.Timer] = {}
        self._admitted_dbus_activations: list[dict[str, Any]] = []
        self._rejected_admissions: list[dict[str, Any]] = []
        self._ssh_waiters: dict[str, tuple[socket.socket, threading.Event]] = {}
        self._events: list[dict[str, Any]] = []

        self._user_server_sock: socket.socket | None = None
        self._control_server_sock: socket.socket | None = None
        self._server_thread: threading.Thread | None = None
        self._reaper_thread: threading.Thread | None = None
        self._reaper_paused = threading.Event()
        self._recovered_from_crash: bool = False
        self._prior_journal: dict[str, Any] | None = None
        self._lost_workload_ownership = False
        stable = durable_dir or Path(coverage_manifest.management_root) / ".ownership"
        if Path(stable).resolve().is_relative_to("/run"):
            raise OwnershipError("durable session marker must survive /run")
        self.lease = SessionLease(stable, self.runtime_dir)
        self.owner = self.lease.owner
        self.management_gate_dir = management_gate_dir
        self._admin_fd = None
        self._drain_thread = None
        self._cancel_done = threading.Event()
        self._save_agent = getattr(background_save_pause_hook, "__self__", None)
        self._control_paths = {}
        self._closed = False
        self._seal_thread = None
        self._seal_active = False
        self._sealed_digest = None
        self._signals = []
        self._windows = {}
        self._cooperative = {}
        self._epochs = set()
        self._resuming = False
        self._exit_failures = {}
        self._finish_plan = None
        self._published_finish_plan = None
        # Recovery is an independent purpose under the *failed* ordinary drain.
        # It is never a normal lifecycle state and is never resumed from a journal.
        self._recovery = None
        self._recovery_plan = None
        self._permitted_term = set()
        self._shutdown_dispatched = False
        self._pending_helpers = {}
        self._stop_obligations = {}
        self._capture_in_progress = False
        self.ledger = ExitLedger(self, scenario)
        self._wine_worker = threading.local()
        self.wine_adapter.command_runner = self.run_command

    def _require_owner(self):
        self.lease.require()
        if self._closed:
            raise OwnershipError("supervisor closed")

    def _require_epoch(self, epoch, state):
        self._require_owner()
        if not epoch or self.capture_epoch != epoch or self.state != state:
            raise RuntimeError(f"stale operation for {self.state.value}")

    def _open_agent(self):
        if self.management_gate_dir and self._admin_fd is None:
            from .ssh_admin_gateway import lock_management
            self._admin_fd = lock_management(self.management_gate_dir)

    def _release_agent(self):
        if self._admin_fd is not None:
            from .ssh_admin_gateway import unlock_management
            unlock_management(self._admin_fd, self.management_gate_dir)
            self._admin_fd = None

    def initialize(self, *, auto_start_generation: bool = True, display: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise OwnershipError("supervisor closed")
            guard_management(self.coverage_manifest, self.runtime_dir, self.state_file, self.lease.home,
                             self.socket_path, self.control_socket_path)
            self.lease.acquire()
            wait_domain.register(self)
            try:
                self._open_agent()
                self._prior_marker = self.lease.read()
                result = self._initialize_owned(auto_start_generation=auto_start_generation, display=display)
                return result
            except BaseException:
                self.shutdown_supervisor()
                raise


    def _owner_identity(self) -> dict[str, Any]:
        return {
            "pid": self.ss_pid,
            "starttime_ticks": read_proc_stat(self.ss_pid)["starttime_ticks"],
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "pid_namespace": os.stat("/proc/self/ns/pid").st_ino,
        }

    # ------------------------------------------------------------------
    # Bootstrap, Crash Recovery & Generation Management
    # ------------------------------------------------------------------

    def _check_prior_generation_survivors_locked(self) -> list[dict[str, Any]]:
        """Check ONLY persisted prior-generation identities (never global /proc scan)."""
        alive: list[dict[str, Any]] = []
        for rec in self._prior_generation_identities:
            ident = ProcessIdentity(
                pid=int(rec["pid"]),
                starttime_ticks=int(rec["starttime_ticks"]),
                uid=int(rec.get("uid", -1)),
                comm=str(rec.get("comm", "")),
            )
            if verify_identity_alive(ident):
                st = read_proc_stat(ident.pid)
                alive.append({**rec, "current_ppid": st["ppid"] if st else None, "current_state": st["state"] if st else None})
        return alive

    def _initialize_owned(self, *, auto_start_generation: bool = True, display: str | None = None) -> dict[str, Any]:
        """Become child subreaper BEFORE any spawn, inspect persisted journal, start IPC.

        Crash recovery contract (§3 & L6):
        - Never auto-resumes into RUNNING after unclean shutdown.
        - Checks persisted prior-generation unit identities for surviving old-gen processes.
        """
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        set_child_subreaper()
        if not get_child_subreaper():
            raise RuntimeError("PR_GET_CHILD_SUBREAPER returned False after setting subreaper")

        with self._lock:
            if self.state_file.is_symlink():
                raise OwnershipError("aliased journal")
            if self._prior_marker is not None and not self.state_file.exists():
                self._lost_workload_ownership = self._recovered_from_crash = True
                self.state = LifecycleState.DRAIN_FAILED
                self.generation = int(self._prior_marker["generation"])
                self.drain_error = "missing_runtime_journal"
                self._persist_state_locked()
            elif self.state_file.exists():
                self._prior_journal = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._stop_obligations = dict(self._prior_journal.get("stop_obligations", {}))
                self._exit_failures = dict(self._prior_journal.get("failed_instances", {}))
                self._shutdown_dispatched = bool(self._prior_journal.get("shutdown_dispatched"))
                self.ledger.recover(self._prior_journal.get("wait_ledger", {}), self._prior_journal.get("ss_pid"))
                prior_state = self._prior_journal.get("state", "INIT")
                prior_gen = int(self._prior_journal.get("generation", 0))
                if not self._prior_marker or any(self._prior_marker.get(k) != self._prior_journal.get(k)
                                                 for k in ("owner", "environment", "generation")):
                    self._lost_workload_ownership = True
                prior_inflight = int(self._prior_journal.get("in_flight_spawns", 0))
                # An abrupt supervisor exit can reparent a child born after the
                # last journal write. A complete journal is not a kernel barrier.
                prior_owner = self._prior_journal.get("owner_identity")
                if (
                    self._prior_journal.get("lost_workload_ownership")
                    or (prior_owner != self._owner_identity()
                        and prior_state not in (LifecycleState.INIT.value, LifecycleState.CAPTURED.value))
                ):
                    self._lost_workload_ownership = True
                # Merge BOTH registered active units AND live scoped double-fork descendants!
                seen_prior: set[tuple[int, int]] = set()
                merged_prior: list[dict[str, Any]] = []
                for rec in (
                    list(self._prior_journal.get("active_unit_identities", []))
                    + list(self._prior_journal.get("scoped_descendant_identities", []))
                ):
                    key = (int(rec["pid"]), int(rec["starttime_ticks"]))
                    if key not in seen_prior:
                        seen_prior.add(key)
                        merged_prior.append(rec)
                self._prior_generation_identities = merged_prior
                self.generation = prior_gen
                survivors = self._check_prior_generation_survivors_locked()
                if (
                    prior_state in (
                        LifecycleState.DRAINING.value,
                        LifecycleState.CAPTURING.value,
                        LifecycleState.QUIESCENT.value,
                        LifecycleState.DRAIN_FAILED.value,
                        LifecycleState.RUNNING.value,
                    )
                    or prior_inflight > 0
                    or bool(survivors)
                    or self._lost_workload_ownership
                ):
                    self._recovered_from_crash = True
                    self.state = LifecycleState.DRAIN_FAILED
                    self.drain_error = (
                        f"recovered_after_unclean_stop:prior_state={prior_state},"
                        f"prior_gen={prior_gen},in_flight={prior_inflight},"
                        f"prior_survivors={len(survivors)}"
                    )
                    self._record_event("crash_recovery_halted", {
                        "prior_state": prior_state,
                        "prior_generation": prior_gen,
                        "prior_in_flight_spawns": prior_inflight,
                        "prior_generation_survivors": survivors,
                    })
                    self._persist_state_locked()
            if not self._recovered_from_crash and auto_start_generation:
                self.start_new_generation(reason="initial_boot")
                if display is not None:
                    # Exclusive owner, clean journal, subreaper set, sockets and reaper not started yet.
                    from .desktop_video import prepare_display
                    self.display_plan = prepare_display(self, display)

        self._start_ipc_servers()
        self._start_reaper_loop()
        return self.status()

    def start_new_generation(self, *, reason: str = "explicit_start") -> dict[str, Any]:
        with self._lock:
            self._require_owner()
            if self._drain_thread or self.state not in (LifecycleState.INIT, LifecycleState.DRAIN_FAILED,
                                                       LifecycleState.CAPTURED, LifecycleState.MAINTENANCE):
                raise RuntimeError("generation change not allowed")
            if self._capture_in_progress or self._recovery_pending() or self._in_flight_spawns or self.ledger.active_commands:
                raise RuntimeError("operation in progress")
            survivors = self._check_prior_generation_survivors_locked()
            if survivors:
                raise PriorGenerationSurvivorsError(survivors)
            if self._lost_workload_ownership:
                raise RuntimeError("prior_workload_ownership_lost: preserve source and re-establish process ownership")
            if self.mode != ManagedSessionMode.MANAGED:
                raise RuntimeError("maintenance must be requalified first")
            self._check_handover_locked()
            self._open_agent()
            return self._advance_locked(reason)

    def _owe_ack(self, instance, protocol):
        # Record *before* dispatch. Only witnessed success or owner recovery
        # can settle this obligation. Thread completion and ECHILD cannot.
        with self._lock:
            self._effect_allowed()
            if instance in self._stop_obligations:
                raise RuntimeError("duplicate stop request")
            self._shutdown_dispatched = True
            self._stop_obligations[instance] = dict(owner=self.owner, generation=self.generation,
                                                    epoch=self.capture_epoch, protocol=protocol)
            self._persist_state_locked()

    def _settle_ack(self, instance, rc):
        with self._lock:
            row = self._stop_obligations[instance]
            if ((row["owner"], row["generation"], row["epoch"]) !=
                    (self.owner, self.generation, self.capture_epoch)):
                raise RuntimeError("stale stop acknowledgement")
            row["request_rc"] = rc
            if type(rc) is int and rc == 0:
                del self._stop_obligations[instance]
            self._record_event("stop_result", dict(row, instance=instance))
            self._persist_state_locked()

    def _check_handover_locked(self, approved=None):
        # A returned stop request is not a join. Even if the helper exited,
        # its children may still be writing after a fork, setsid or exec.
        self.ledger.require()
        for u in list(self._pid_to_unit.values()):
            self._poll_unit_locked(u)
        # A promoted window is no longer in the direct polling table.
        # Handover runs after any WM_DELETE transaction has released the drain.
        for pid, window in self._windows.items():
            if window.process is not None and pid in self.ledger.launches:
                if self.ledger.take(pid) != "consumed":
                    raise RuntimeError("registered_window_still_active")
        if self.ledger.parent_wait:
            # An adopted, non-window child may already be a zombie. Settle
            # it in the old generation before checking outstanding failures.
            for pid in list(self.ledger.parent_wait.pins):
                self.ledger.take(pid)
        if self._shutdown_dispatched:
            for pid, (proc, instance) in list(self._pending_helpers.items()):
                rc = proc.poll()
                if rc is None:
                    raise RuntimeError("stop_helper_still_active")
                self._settle_ack(instance, rc)
                del self._pending_helpers[pid]
            if not self.ledger.bulk(time.monotonic() + 1):
                raise RuntimeError("shutdown_descendants_still_active")
        if approved is not None:
            if approved != (self._exit_failures, self._stop_obligations):
                raise RuntimeError("recovery_obligations_changed")
        elif self._unresolved_exit_failures() or self._stop_obligations:
            raise RuntimeError("failed_instances_require_recovery")
        if self.ledger.parent_wait:
            self.ledger.parent_wait.check_handover()

    def resume_after_recovery(self, owner, generation, resolved_instances):
        """Trusted operator attests repair. No automatic retry or public IPC path."""
        with self._lock:
            self._require_owner()
            if (self.state != LifecycleState.DRAIN_FAILED or (owner, generation) != (self.owner, self.generation)
                    or self._lost_workload_ownership or self._capture_in_progress or self._recovery_pending() or self._drain_thread
                    or self._seal_active or self._in_flight_spawns or self._pending_helpers
                    or not (self._exit_failures or self._stop_obligations)
                    or sorted(self._exit_failures.keys() | self._stop_obligations.keys()) != sorted(resolved_instances)):
                raise RuntimeError("unmatched recovery")
            # A late child can force a journal commit while handover is
            # proving ECHILD. Never persist forgiveness before this barrier.
            prior = self._exit_failures.copy(), self._stop_obligations.copy()
            self._shutdown_dispatched = True
            self._check_handover_locked(approved=prior)
            survivors = self._check_prior_generation_survivors_locked()
            if survivors:
                raise PriorGenerationSurvivorsError(survivors)
            if self.mode != ManagedSessionMode.MANAGED or self.ledger.active_commands:
                raise RuntimeError("recovery unavailable")
            self._open_agent()
            self.ledger.event("operator_recovered", instances=sorted(resolved_instances),
                              observer=self.ledger.context())
            self._exit_failures, self._stop_obligations = {}, {}
            try:
                return self._advance_locked("owner_confirmed_repair")
            except BaseException:
                self._exit_failures.update(prior[0])
                self._stop_obligations.update(prior[1])
                self._persist_state_locked()
                raise

    def _advance_locked(self, reason):
        self._require_owner()
        if LifecycleState.RUNNING not in VALID_TRANSITIONS[self.state]:
            raise RuntimeError("invalid generation transition")
        if self._published_finish_plan is not None:
            # Successful handover permits these exact raw events to leave the
            # debt map, not the durable wait journal. Other debts stay sticky.
            self._exit_failures = self._unresolved_exit_failures()
            self._published_finish_plan = None
        if self._recovery_pending():
            raise RuntimeError("recovery capture not settled")
        self._recovery = self._recovery_plan = None
        self._prior_generation_identities = []
        self._cancel_all_timers_locked()
        if self.ledger.parent_wait:
            self.ledger.parent_wait.advance()
        self.generation += 1
        self.lease.stamp(self.generation)
        self.capture_epoch = None
        self.ledger.stage = "prepare"
        self.drain_error = None
        self.last_snapshot_id = None
        self._cancel_requested.clear()
        self._shutdown_dispatched = False
        self._permitted_term.clear()
        self._signals.clear()
        self._sealed_digest = None
        self._admitted_dbus_activations.clear()
        self._transition_locked(LifecycleState.RUNNING, allow_new_gen=True)
        self._resuming = True
        try:
            # Keep surviving instances, identities and handles across cancellation.
            # Removed instances cannot receive later exits or restart tickets.
            exited = []
            for name, u in list(self._units.items()):
                if self.is_unit_alive(name):
                    u.generation = self.generation
                    u.stop_ack = False
                    u.stop_requested_at = u.stop_error = None
                else:
                    exited.append(u)
                    del self._units[name]
            for item in (*self._windows.values(), *self._cooperative.values()):
                if not verify_identity_alive(item.identity, item.pidfd):
                    item.close_pidfd()
            self._windows = {k:v for k,v in self._windows.items() if verify_identity_alive(v.identity)}
            self._cooperative = {k:v for k,v in self._cooperative.items() if verify_identity_alive(v.identity)}
            for record in [*self._windows.values(), *self._cooperative.values()]:
                record.generation = self.generation
            if self.dbus_adapter and self.dbus_adapter._sealed and self.is_unit_alive(self.dbus_adapter.unit_id):
                self.dbus_adapter.reopen(self)
            if self.desktop_adapter:
                self.desktop_adapter._inhibited = False
            for u in reversed(self._reverse_dependency_order(exited)):
                if u.spec.kind == "dbus" and self.dbus_adapter:
                    self.dbus_adapter.start(self)
                elif u.spec.kind == "desktop" and self.desktop_adapter:
                    self.desktop_adapter.start(self)
                elif u.spec.phase in (ShutdownPhase.GRAPHICAL_INFRA, ShutdownPhase.STEAM_PROTON):
                    self.admit_and_spawn(u.spec, expected_generation=self.generation, source="resume")
            if self.management_gate_dir:
                from .ssh_admin_gateway import resume_management
                resume_management(self.management_gate_dir)
            if self._save_agent is not None:
                self._save_agent.resume_background_saves()
            self._record_event("generation_started", {"generation": self.generation, "reason": reason})
            self._persist_state_locked()
        except BaseException:
            self.state = LifecycleState.DRAIN_FAILED
            self.drain_error = "session_reopen_failed"
            self._persist_state_locked()
            raise
        finally:
            self._resuming = False
        return self.status()

    def enter_maintenance_mode(self, reason: str = "operator_maintenance") -> dict[str, Any]:
        with self._lock:
            self._require_owner()
            if self._recovery_pending() or self._drain_thread or self._stop_obligations or self._exit_failures or LifecycleState.MAINTENANCE not in VALID_TRANSITIONS[self.state]:
                raise RuntimeError("maintenance unavailable in active epoch")
            self._transition_locked(LifecycleState.MAINTENANCE)
            self._cancel_all_timers_locked()
            self.mode = ManagedSessionMode.MAINTENANCE
            self.capture_epoch = None
            self._record_event("maintenance_mode_entered", {"reason": reason})
            self._persist_state_locked()
            return self.status()

    def exit_maintenance_mode(self) -> dict[str, Any]:
        with self._lock:
            self._require_owner()
            if self.state != LifecycleState.MAINTENANCE:
                raise RuntimeError("not in maintenance")
            self.mode = ManagedSessionMode.MANAGED
            try:
                return self.start_new_generation(reason="exit_maintenance_requalified")
            except Exception:
                self.mode = ManagedSessionMode.MAINTENANCE
                raise

    def fail_desktop_start(self):
        """Close admission on a partial boot. Keep pidfds, lease and reaper until protective STOP."""
        with self._lock:
            self._require_owner()
            if (self.display_plan is None or self.state != LifecycleState.RUNNING
                    or self._drain_thread or self._capture_in_progress or self._seal_active):
                raise RuntimeError("not a live desktop startup")
            self._cancel_all_timers_locked()
            self.video = None
            self.drain_error = "desktop_start_failed"
            self._transition_locked(LifecycleState.DRAIN_FAILED)
            self._persist_state_locked()

    def hold_failed_desktop(self):
        """No GUI, writes via the gateways or capture. The detached SS remains the process owner."""
        if self.state != LifecycleState.DRAIN_FAILED or self.drain_error != "desktop_start_failed":
            raise RuntimeError("no failed desktop to supervise")
        self._stop_event.wait()

    def shutdown_supervisor(self) -> None:
        with self._lock:
            if self._closed or not self.lease.handles:
                return
            self._require_owner()
            if self.ledger.active_commands or self._seal_active or self._drain_thread or self._capture_in_progress:
                raise RuntimeError("cannot release ownership during a live operation")
            if self._recovery_pending():
                # Releasing this owner permanently abandons the in-memory fence.
                # A replacement supervisor never accepts the old proof/token.
                self._recovery["state"] = "RECOVERY_RETAINED"
                self._persist_state_locked()
            # Keep administrative writes sealed through after-inventory and observation.
            if self.state == LifecycleState.CAPTURED:
                self._release_agent()
            self._closed = True
            self._stop_event.set()
            self._cancel_all_timers_locked()
            for u in (*self._units.values(), *self._windows.values(), *self._cooperative.values()):
                u.close_pidfd()
            for sock in (self._user_server_sock, self._control_server_sock):
                if sock is not None:
                    sock.close()
            for path, saved in self._control_paths.items():
                try:
                    if os.path.samestat(saved, path.lstat()):
                        path.unlink()
                except FileNotFoundError:
                    pass
            if self._admin_fd is not None:
                # Leave the unclean marker in place after a failed session.
                os.close(self._admin_fd)
                self._admin_fd = None
        for thread in (self._server_thread, self._reaper_thread):
            if thread and thread.is_alive():
                thread.join(timeout=2.0)
        self.ledger.close()
        wait_domain.unregister(self)
        self.lease.release()

    # ------------------------------------------------------------------
    # Serialized Admission, Spawn, Restart Tickets & User Timers (§3)
    # ------------------------------------------------------------------

    def admit_and_spawn(
        self,
        spec: UnitSpec,
        *,
        expected_generation: int | None = None,
        stdin_fd: int | None = None,
        stdout_fd: int | None = None,
        stderr_fd: int | None = None,
        source: str = "direct_api",
    ) -> UnitInstance:
        """Atomically verify state + generation AND spawn the unit inside ONE serialized lock."""
        with self._lock:
            if self.mode != ManagedSessionMode.MANAGED:
                self._record_rejection(spec.unit_id, source, "maintenance_mode")
                raise AdmissionDeniedError("maintenance_mode", self.state, self.generation)
            if self.state != LifecycleState.RUNNING:
                self._record_rejection(spec.unit_id, source, f"state_not_running:{self.state.value}")
                raise AdmissionDeniedError(f"state_not_running:{self.state.value}", self.state, self.generation)
            if expected_generation is not None and expected_generation != self.generation:
                self._record_rejection(spec.unit_id, source, f"stale_generation:{expected_generation}!={self.generation}")
                raise AdmissionDeniedError(
                    f"stale_generation:{expected_generation}!={self.generation}",
                    self.state,
                    self.generation,
                )

            self.ledger.require()
            if self._drain_thread and not self._resuming:
                raise AdmissionDeniedError("drain_in_progress", self.state, self.generation)
            current = self._units.get(spec.unit_id)
            if any(w.unit_id == spec.unit_id for w in self._windows.values()):
                raise AdmissionDeniedError("reserved_window_unit", self.state, self.generation)
            if current is not None and current.exited_at is None:
                self._poll_unit_locked(current)
                if current.exited_at is None:
                    raise AdmissionDeniedError("duplicate_live_unit", self.state, self.generation)
            gen = self.generation
            instance_id = uuid.uuid4().hex
            self._in_flight_spawns += 1
            self._persist_state_locked()
            opened_files: list[Any] = []
            try:
                if self.pre_spawn_crash_hook is not None:
                    self.pre_spawn_crash_hook(spec.unit_id)

                env = {} if spec.clean_env else os.environ.copy()
                env.update(spec.env)
                env["GEM_SS_GENERATION"] = str(gen)
                env["GEM_SS_UNIT_ID"] = spec.unit_id
                env["GEM_SS_INSTANCE"] = instance_id

                drop_privs = os.geteuid() == 0 and (spec.uid != 0 or spec.gid != 0)

                def _preexec() -> None:
                    if spec.start_new_session:
                        os.setsid()
                    if drop_privs:
                        os.setgroups([])
                        os.setgid(spec.gid)
                        os.setuid(spec.uid)

                p_stdin: Any = stdin_fd if stdin_fd is not None else subprocess.DEVNULL
                if stdout_fd is not None:
                    p_stdout: Any = stdout_fd
                elif spec.stdout_path:
                    guard_management(self.coverage_manifest, Path(spec.stdout_path))
                    Path(spec.stdout_path).parent.mkdir(parents=True, exist_ok=True)
                    f_out = open_management_file(self.coverage_manifest, Path(spec.stdout_path), "a")
                    opened_files.append(f_out)
                    p_stdout = f_out
                else:
                    p_stdout = subprocess.DEVNULL

                if stderr_fd is not None:
                    p_stderr: Any = stderr_fd
                elif spec.stderr_path:
                    guard_management(self.coverage_manifest, Path(spec.stderr_path))
                    Path(spec.stderr_path).parent.mkdir(parents=True, exist_ok=True)
                    f_err = open_management_file(self.coverage_manifest, Path(spec.stderr_path), "a")
                    opened_files.append(f_err)
                    p_stderr = f_err
                else:
                    p_stderr = subprocess.DEVNULL

                proc = SessionPopen(
                    spec.argv,
                    env=env,
                    cwd=spec.cwd,
                    stdin=p_stdin,
                    stdout=p_stdout,
                    stderr=p_stderr,
                    close_fds=True,
                    preexec_fn=_preexec if (spec.start_new_session or drop_privs) else None,
                )
                # Open verified pidfd FIRST, then read starttime_ticks, then re-verify pidfd!
                pfd, identity = open_verified_pidfd(proc.pid)
                if identity is None:
                    identity = ProcessIdentity(
                        pid=proc.pid, starttime_ticks=0, uid=spec.uid, comm=Path(spec.argv[0]).name
                    )
                inst = UnitInstance(
                    unit_id=spec.unit_id,
                    generation=gen,
                    spec=spec,
                    identity=identity,
                    pidfd=pfd,
                    process=proc, instance=instance_id,
                )
                self._units[spec.unit_id] = inst
                self._pid_to_unit[proc.pid] = inst
                self._historical_identities.append((spec.unit_id, identity))
                self.ledger.launch(proc, unit=inst, runner=spec.runner, prefix=spec.env.get("WINEPREFIX")
                                   or (str(Path(spec.env["HOME"]) / ".wine")
                                       if spec.kind == "wine" and "HOME" in spec.env else None))
                self._record_event("unit_spawned", {
                    "unit_id": spec.unit_id,
                    "pid": proc.pid,
                    "uid": spec.uid,
                    "gid": spec.gid,
                    "generation": gen,
                    "source": source,
                    "kind": spec.kind,
                })
                return inst
            finally:
                for f in opened_files:
                    try:
                        f.close()
                    except OSError:
                        pass
                self._in_flight_spawns -= 1
                self._persist_state_locked()

    def schedule_user_timer(self, timer_id: str, delay_s: float, spec: UnitSpec) -> str:
        """Schedule an SS-owned user timer bound to the current generation."""
        with self._lock:
            if self.state != LifecycleState.RUNNING:
                raise AdmissionDeniedError("cannot_schedule_timer_when_not_running", self.state, self.generation)
            self._require_owner()
            if timer_id in self._user_timers:
                raise AdmissionDeniedError("duplicate_timer", self.state, self.generation)
            bound_gen = self.generation

            def _fire() -> None:
                try:
                    with self._lock:
                        if self._user_timers.get(timer_id) is t:
                            self.admit_and_spawn(spec, expected_generation=bound_gen, source=f"timer:{timer_id}")
                except AdmissionDeniedError:
                    pass
                finally:
                    with self._lock:
                        if self._user_timers.get(timer_id) is t:
                            self._user_timers.pop(timer_id, None)

            t = threading.Timer(delay_s, _fire)
            t.daemon = True
            self._user_timers[timer_id] = t
            t.start()
            return f"{timer_id}@gen{bound_gen}"

    def _schedule_restart_locked(self, unit: UnitInstance) -> None:
        if self.state != LifecycleState.RUNNING:
            return
        if unit.spec.restart_policy != "on-failure":
            return
        bound_gen = unit.generation
        if bound_gen != self.generation:
            return
        ticket_id = f"restart:{unit.unit_id}:gen{bound_gen}:{uuid.uuid4().hex[:6]}"

        def _do_restart() -> None:
            try:
                with self._lock:
                    if self._restart_tickets.get(ticket_id) is t and self._units.get(unit.unit_id) is unit:
                        self.admit_and_spawn(unit.spec, expected_generation=bound_gen, source=ticket_id)
            except AdmissionDeniedError:
                pass
            finally:
                with self._lock:
                    self._restart_tickets.pop(ticket_id, None)

        t = threading.Timer(unit.spec.restart_delay_s, _do_restart)
        t.daemon = True
        self._restart_tickets[ticket_id] = t
        t.start()
        self._record_event("restart_ticket_scheduled", {"ticket_id": ticket_id, "generation": bound_gen})

    def _cancel_all_timers_locked(self) -> int:
        canceled = 0
        for tid, t in list(self._restart_tickets.items()):
            t.cancel()
            canceled += 1
        self._restart_tickets.clear()
        for tid, t in list(self._user_timers.items()):
            t.cancel()
            canceled += 1
        self._user_timers.clear()
        return canceled

    def is_unit_alive(self, unit_id: str) -> bool:
        with self._lock:
            u = self._units.get(unit_id)
            if u is not None and not self._reaper_paused.is_set():
                self._poll_unit_locked(u)
            if u is None:
                u = next((w for w in self._windows.values()
                          if w.unit_id == unit_id and w.process is not None), None)
            if u is None or u.exited_at is not None:
                return False
            return verify_identity_alive(u.identity, u.pidfd)

    def _effect_allowed(self):
        self._require_owner()
        if self._cancel_requested.is_set() and not self._resuming:
            raise RuntimeError("finish_revoked")

    def _send_locked(self, u, sig):
        self._effect_allowed()
        if (self.state == LifecycleState.DRAINING and
                threading.get_ident() not in (self._drain_thread, self._seal_thread)):
            raise RuntimeError("signal_outside_operation")
        if u.generation != self.generation or u.exited_at is not None:
            return False
        if self.state == LifecycleState.DRAINING:
            if u.spec.kind not in ("dbus", "desktop", "service", "dbus_service", "ssh_service"):
                raise RuntimeError("no_proven_signal_protocol")
            if sig not in ((1, 15) if u.spec.kind == "dbus" else (15,)):
                raise RuntimeError("unsupported_service_signal")
        elif self.state != LifecycleState.RUNNING:
            raise RuntimeError("signal_outside_session")
        ok = send_signal_verified(u.identity, sig, u.pidfd)
        if ok and sig == signal.SIGTERM:
            self._permitted_term.add(u.instance)
            if self.state == LifecycleState.DRAINING:
                self._shutdown_dispatched = True
        if self.state == LifecycleState.DRAINING:
            self._signals.append(dict(**self._instance_row(u), signal=int(sig), ok=ok))
        return ok

    def signal_unit(self, unit_id: str, sig: int) -> bool:
        with self._lock:
            u = self._units.get(unit_id)
            return self._send_locked(u, sig) if u else False

    @staticmethod
    def _instance_row(u):
        return dict(instance=u.instance, pid=u.identity.pid, starttime=u.identity.starttime_ticks,
                    role=u.spec.kind, protocol=u.spec.stop_protocol.value, phase=int(u.spec.phase),
                    generation=u.generation)

    def bind_agent(self, agent):
        with self._lock:
            self._require_owner()
            if self.state != LifecycleState.RUNNING or self._drain_thread:
                raise RuntimeError("agent_binding_outside_running")
            if self._save_agent is not None and self._save_agent is not agent:
                raise RuntimeError("different_save_owner")
            if agent.coverage_manifest is not self.coverage_manifest:
                raise RuntimeError("different_capture_scope")
            self._save_agent = agent
            if self.background_save_pause_hook is None:
                self.background_save_pause_hook = agent.pause_and_drain_background_saves

    def cancel_finish(self, reason: str = "owner_cancelled", *, epoch=None) -> dict[str, Any]:
        with self._lock:
            self._require_owner()
            if self.state not in (LifecycleState.DRAINING, LifecycleState.QUIESCENT) or (
                epoch is not None and self.capture_epoch != epoch
            ):
                raise RuntimeError(f"Cannot cancel stale Finish in state {self.state.value}")
            self._cancel_requested.set()
            self._record_event("cancel_requested", {"epoch": self.capture_epoch, "reason": reason})
            if self._drain_thread or self._seal_active:
                # The last in-flight effect still owns this generation. Its returning
                # thread is the only one allowed to finish the handover.
                return {**self.status(), "cancel_pending": True}
            return self._finish_cancellation_locked()

    def _finish_cancellation_locked(self):
        old = self.generation
        try:
            if self.state == LifecycleState.DRAIN_FAILED:
                return self.status()
            try:
                self._check_handover_locked()
            except RuntimeError as err:
                self._transition_locked(LifecycleState.DRAIN_FAILED)
                self.drain_error = str(err)
                self._persist_state_locked()
                return self.status()
            result = self._advance_locked("cancel_finish")
            self._record_event("finish_cancelled", {"old_generation": old, "new_generation": self.generation})
            return result
        finally:
            self._cancel_done.set()

    def begin_finish_seal(self, *, epoch_id: str | None = None, expected_identity=None) -> dict[str, Any]:
        with self._lock:
            self._require_owner()
            if expected_identity is not None and (self.owner, self.generation) != expected_identity:
                raise RuntimeError("stale_control_identity")
            if self.ledger.active_commands or self._seal_active or self._drain_thread not in (None, threading.get_ident()):
                raise RuntimeError("seal_already_in_progress")
            if self.state != LifecycleState.RUNNING or self.mode != ManagedSessionMode.MANAGED:
                raise RuntimeError("not a running managed session")
            if epoch_id is not None and (not isinstance(epoch_id, str) or not epoch_id or epoch_id in self._epochs):
                raise RuntimeError("duplicate_epoch")
            self._seal_active = True
            self._seal_thread = threading.get_ident()
        try:
            return self._seal(epoch_id=epoch_id)
        finally:
            with self._lock:
                self._seal_active = False
                self._seal_thread = None
                if not self._drain_thread and self._cancel_requested.is_set():
                    self._finish_cancellation_locked()

    def _seal(self, *, epoch_id: str | None = None) -> dict[str, Any]:
        """Phase 1 (Atomic Seal): close admission, cancel restart/timers, drain active SAVE, persist DRAINING."""
        with self._lock:
            if self.mode != ManagedSessionMode.MANAGED:
                raise RuntimeError("Cannot start Finish in maintenance_external_writer_mode")
            if self.state != LifecycleState.RUNNING:
                raise RuntimeError(f"Cannot begin Finish from state {self.state.value}")
            self._require_owner()
            self._sealed_digest = self._topology()
            if self.management_gate_dir:
                from .ssh_admin_gateway import seal_management
                seal_management(self.management_gate_dir)
            self._expected_devices = sorted({os.stat(r).st_dev for r in self.coverage_manifest.included_roots})
            if self._save_agent is None:
                self._save_agent = getattr(self.background_save_pause_hook, "__self__", None)
            if self._save_agent is not None:
                self._save_agent.close_save_admission()
            self._cancel_requested.clear()
            self._cancel_done.clear()
            self.capture_epoch = epoch_id or f"{self.owner}-{self.generation}-{uuid.uuid4().hex}"
            self._epochs.add(self.capture_epoch)
            self.drain_error = None
            canceled_tickets = self._cancel_all_timers_locked()
            self._transition_locked(LifecycleState.DRAINING)
            self._persist_state_locked()
            self._record_event("phase1_seal_committed", {
                "epoch": self.capture_epoch,
                "generation": self.generation,
                "canceled_tickets": canceled_tickets,
            })

        seal_details: dict[str, Any] = {
            "epoch": self.capture_epoch,
            "generation": self.generation,
            "canceled_tickets": canceled_tickets,
            "admission_closed": True,
            "restart_closed": True,
            "save_closed": True,
            "topology_sha256": self._sealed_digest,
            "passed": True,
        }
        if self.background_save_pause_hook is not None:
            bg_res = self.background_save_pause_hook()
            seal_details["background_save"] = bg_res
            if not isinstance(bg_res, dict):
                raise RuntimeError("missing_save_evidence")
            if (bg_res.get("passed") is not True or bg_res.get("paused") is not True
                    or bg_res.get("active_remaining") != 0):
                seal_details["passed"] = False
                seal_details["error"] = bg_res.get("error", "background_save_pause_failed")
        if self._cancel_requested.is_set():
            return seal_details
        if self.desktop_adapter is not None:
            seal_details["desktop_inhibit"] = self.desktop_adapter.inhibit_new_session(self)
        if self.dbus_adapter is not None:
            seal_details["dbus_seal"] = self.dbus_adapter.seal_activation(self)
            if not seal_details["dbus_seal"].get("sighup_reload_sent"):
                raise RuntimeError("dbus_seal_failed")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self._lock:
                if self._in_flight_spawns == 0:
                    break
            time.sleep(0.01)
        return seal_details

    def _topology(self):
        from .topology import topology_sha256
        return topology_sha256(self.coverage_manifest)

    def verify_topology(self):
        if not self._sealed_digest or self._sealed_digest != self._topology():
            raise RuntimeError("capture_topology_changed")
        return self._sealed_digest

    def _finish_instances(self):
        return [self._instance_row(u) for u in
                (*self._units.values(), *self._windows.values(), *self._cooperative.values())]

    def _unresolved_exit_failures(self):
        plan = self._published_finish_plan
        if plan is None or not plan.publication_binds(self):
            return self._exit_failures.copy()
        finished = plan.approved_waits
        return {key: row for key, row in self._exit_failures.items() if finished.get(key) != row}

    def run_graceful_drain(self, *, finish_plan=None, **kwargs):
        with self._lock:
            self._require_owner()
            if self.ledger.active_commands or self._drain_thread or self._seal_active or self.state != LifecycleState.RUNNING:
                raise RuntimeError("drain unavailable")
            if finish_plan is not None:
                from .finish_v2 import FinishPlan
                if not isinstance(finish_plan, FinishPlan) or not finish_plan.authorizes(self):
                    raise RuntimeError("unapproved_finish_plan")
            self._finish_plan = finish_plan
            self._drain_thread = threading.get_ident()
            self.ledger.stage = "drain"
            self._signals.clear()
            instances = self._finish_instances()
        try:
            result = self._run_drain(**kwargs)
            with self._lock:
                if self._cancel_requested.is_set():
                    result.update(cancelled=True, passed=False)
                elif result.get("exception") and self.state == LifecycleState.DRAINING and not kwargs.get("crash_after_phase"):
                    self._fail_drain(result, result["exception"])
                result.update(owner=self.owner, instances=instances, phase_order=list(result["phases"]),
                              expected_devices=getattr(self, "_expected_devices", []))
                if (not self._cancel_requested.is_set() and result["phases"].get("7_drain_flush", {}).get("recovery_candidate") is True
                        and self.state == LifecycleState.DRAIN_FAILED
                        and result.get("ordinary_blocker") == result.get("error")):
                    try:
                        self._seal_recovery_ready(result)
                    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
                        # Keep original normal failure in the primary report.
                        result["recovery_refused"] = type(exc).__name__ + ":" + str(exc)
                        result.pop("recovery_ready", None)
                        result.pop("recovery_proof", None)
                        if self._recovery_pending():
                            self._recovery["state"] = "RECOVERY_RETAINED"
                            self._persist_state_locked()
                return result
        finally:
            with self._lock:
                self._drain_thread = None
                self._finish_plan = None
                if self._cancel_requested.is_set():
                    self._finish_cancellation_locked()
                    if "result" in locals():
                        result.update(final_state=self.state.value, cancelled=True, passed=False)

    def _run_drain(
        self,
        *,
        epoch_id: str | None = None,
        phase_timeout_s: float = 10.0,
        echild_timeout_s: float = 10.0,
        crash_after_phase: int | None = None,
        on_phase_hook: Callable[[int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Execute Phases 1..7 of T02-R0-LIFECYCLE.md §4 to reach QUIESCENT (or DRAIN_FAILED)."""
        report: dict[str, Any] = {
            "phases": {},
            "passed": False,
            "final_state": None,
            "generation_at_start": self.generation,
        }
        start_gen = self.generation
        def phase(key, data):
            data.update(owner=self.owner, generation=start_gen, epoch=self.capture_epoch,
                        seq=int(key[0]), signals=list(self._signals))
            self._signals.clear()
            report["phases"][key] = data
        try:
            # Phase 1: Seal
            p1 = self.begin_finish_seal(epoch_id=epoch_id)
            session = getattr(self._finish_plan, "session", None)
            from .finish_session import SessionBoundary
            boundary = isinstance(session, SessionBoundary)
            if session and p1.get("passed", True):
                p1["session_boundary" if boundary else "runner_bindings"] = session.at_seal(self)
                if not boundary:
                    p1["pending_writers"] = session.pending.claims()
            elif self.ledger.parent_wait and p1.get("passed", True):
                with self._lock:
                    scope = getattr(self._finish_plan, "local_wait", None)
                    if self.ledger.parent_wait.targets() != (scope["wait_targets"] if scope else []):
                        raise RuntimeError("wait target changed at Seal")
            if (session or self._windows) and p1.get("passed", True):
                p1["window_bindings"] = self._window_bindings()
                if session and p1["window_bindings"] != session.intent["window_bindings"]:
                    raise RuntimeError("window membership changed at Seal")
            phase("1_seal", p1)
            report["epoch"] = self.capture_epoch
            if on_phase_hook:
                on_phase_hook(1, "seal")
            if crash_after_phase == 1:
                raise RuntimeError("simulated_crash_after_phase_1_seal")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p1.get("passed", True):
                return self._fail_drain(report, f"phase1_seal_failed:{p1.get('error')}")

            # Phase 2: Applications (X11, desktop, D-Bus, Sunshine stay LIVE!)
            p2 = self._drain_phase_units(ShutdownPhase.APPLICATIONS, timeout_s=phase_timeout_s, start_gen=start_gen)
            phase("2_applications", p2)
            if on_phase_hook:
                on_phase_hook(2, "applications")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p2["passed"]:
                reason = f"phase2_applications_failed:{p2.get('error')}"
                if p2.get("recovery_continuation") is not True:
                    return self._fail_drain(report, reason)
                report["ordinary_blocker"] = reason
            if crash_after_phase == 2:
                raise RuntimeError("simulated_crash_after_phase_2_applications")

            # Phase 3: Steam / Proton
            p3: dict[str, Any] = {"passed": True}
            if self.steam_adapter is not None:
                steam = self._units[self.steam_adapter.unit_id]
                with self._lock:
                    self._poll_unit_locked(steam)
                    closed = boundary and steam.exited_at is not None
                if closed:
                    # Do not relaunch a client just to request its shutdown.
                    # Its direct wait is reconciled again after all descendants leave.
                    p3["steam_adapter"] = dict(instance=steam.instance, stopped=True,
                                               already_stopped=True, shutdown_rc=None)
                else:
                    self._owe_ack(steam.instance, "steam_shutdown")
                    ack = self.steam_adapter.request_shutdown(self, timeout_s=phase_timeout_s)
                    ack["instance"] = steam.instance
                    p3["steam_adapter"] = ack
                    if not ack.get("stopped") or ack.get("shutdown_rc") != 0:
                        p3["passed"] = False
                        p3["error"] = ack.get("error", "steam_did_not_stop")
            if p3["passed"]:
                p3["units"] = self._drain_phase_units(ShutdownPhase.STEAM_PROTON, timeout_s=phase_timeout_s, start_gen=start_gen)
                if not p3["units"]["passed"]:
                    p3["passed"] = False
                    p3["error"] = p3["units"].get("error")
            if p3["passed"] and self.steam_adapter and not closed:
                self._settle_ack(steam.instance, 0)
            phase("3_steam_proton", p3)
            if on_phase_hook:
                on_phase_hook(3, "steam_proton")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p3["passed"]:
                return self._fail_drain(report, f"phase3_steam_failed:{p3.get('error')}")

            # Phase 4: Wine prefixes (exact proven per-prefix runner handshake, NO simultaneous SIGTERM)
            p4 = (session.handoff(self, p1) if boundary else
                  self._drain_wine_prefixes(timeout_s=max(phase_timeout_s, 15.0)))
            phase("4_wine_prefixes", p4)
            if on_phase_hook:
                on_phase_hook(4, "wine_prefixes")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p4["passed"]:
                return self._fail_drain(report, f"phase4_wine_failed:{p4.get('error')}")

            # Phase 5: Desktop / session services -> logout & settings flush -> stop D-Bus -> drain activated descendants
            p5 = self._drain_desktop_and_dbus(timeout_s=phase_timeout_s, start_gen=start_gen)
            phase("5_desktop_services", p5)
            if on_phase_hook:
                on_phase_hook(5, "desktop_services")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p5["passed"]:
                return self._fail_drain(report, f"phase5_desktop_services_failed:{p5.get('error')}")

            # Phase 6: Graphical infrastructure (Sunshine/input -> audio -> Xorg in reverse dependency order)
            p6 = self._drain_phase_units(ShutdownPhase.GRAPHICAL_INFRA, timeout_s=phase_timeout_s, start_gen=start_gen)
            phase("6_graphical_infra", p6)
            if on_phase_hook:
                on_phase_hook(6, "graphical_infra")
            if self._was_cancelled(start_gen):
                report["cancelled"] = True
                report["final_state"] = self.state.value
                return report
            if not p6["passed"]:
                return self._fail_drain(report, f"phase6_graphical_infra_failed:{p6.get('error')}")

            # Phase 7: Drain to ECHILD, verify zero tickets/orphans, syncfs every included root
            p7 = (self._phase7_drain_and_syncfs(timeout_s=echild_timeout_s) if self._finish_plan is None else
                  self._phase7_drain_and_syncfs(timeout_s=echild_timeout_s, prior_phases=report["phases"]))
            phase("7_drain_flush", p7)
            if on_phase_hook:
                on_phase_hook(7, "drain_flush")
            if not p7["passed"]:
                reason = f"phase7_drain_flush_failed:{p7.get('error')}"
                if p7.get("recovery_candidate") is True:
                    reason = report.setdefault("ordinary_blocker", reason)
                return self._fail_drain(report, reason)

            with self._lock:
                if self.generation != start_gen or self.state != LifecycleState.DRAINING:
                    report["cancelled"] = True
                    report["final_state"] = self.state.value
                    return report
                self._transition_locked(LifecycleState.QUIESCENT)
                self._persist_state_locked()
                self._record_event("quiescent_reached", {"epoch": self.capture_epoch, "generation": self.generation})

            report["passed"] = True
            report["final_state"] = self.state.value
            return report
        except Exception as exc:
            report["exception"] = f"{type(exc).__name__}: {exc}"
            report["final_state"] = self.state.value
            return report

    def _was_cancelled(self, start_gen: int) -> bool:
        with self._lock:
            return self._cancel_requested.is_set() or self.generation != start_gen

    def _fail_drain(self, report: dict[str, Any], reason: str) -> dict[str, Any]:
        with self._lock:
            if self._cancel_requested.is_set() or self.generation != report.get("generation_at_start"):
                report.update(cancelled=True, passed=False)
                return report
            self.drain_error = reason
            if self.state != LifecycleState.DRAIN_FAILED:
                self._transition_locked(LifecycleState.DRAIN_FAILED)
                self._persist_state_locked()
            self._record_event("drain_failed", {"reason": reason, "epoch": self.capture_epoch})
        report["passed"] = False
        report["error"] = reason
        report["final_state"] = self.state.value
        return report

    def _stage_member(self, pid, role, phase, protocol, *, expected=None):
        """Trusted owner only. A peer can never opt someone else into a signal protocol."""
        self._require_owner()
        ok, ident = is_verified_descendant(pid, self.ss_pid)
        if (not ok or not ident or self.state != LifecycleState.RUNNING or self._drain_thread
                or (expected is not None and ident != expected)
                or pid in self._pid_to_unit or pid in self._windows or pid in self._cooperative):
            raise RuntimeError("unverified_session_member")
        fd, pinned = open_verified_pidfd(pid)
        if (expected is not None and fd is None) or pinned != ident or not verify_identity_alive(ident, fd):
            if fd is not None:
                os.close(fd)
            raise RuntimeError("stale_session_member")
        spec = UnitSpec(f"{role}-{pid}", [], kind=role, phase=phase, uid=ident.uid, stop_protocol=protocol)
        return UnitInstance(spec.unit_id, self.generation, spec, ident, fd)

    def _enroll(self, pid, role, phase, protocol, table):
        u = self._stage_member(pid, role, phase, protocol)
        table[pid] = u
        self._record_event("member_enrolled", self._instance_row(u))
        return u

    def track_cooperative_service(self, pid, role):
        if role not in ("dbus_service", "ssh_service"):
            raise ValueError("unrecognized service protocol")
        with self._lock:
            return self._enroll(pid, role, ShutdownPhase.DESKTOP_SERVICES,
                                StopProtocol.UNIT_SIGTERM, self._cooperative)

    def _display(self):
        return getattr(self.desktop_adapter, "display", ":0")

    def _game_window_target(self, owned, *, deadline=None, snapshot=None):
        candidates = {(p["pid"], p["starttime_ticks"]) for p in owned}
        # A single saved identity is fixed even if it currently has only a prompt.
        # Check its windows together with the other applications, under pinned pidfds.
        if len(candidates) == 1:
            return ("game", *next(iter(candidates)))
        clients = windows.clients(self._display(), deadline=deadline) if snapshot is None else snapshot
        pids = {client.pid for client in clients.values() if client.ordinary}
        matches = [(pid, start) for pid, start in candidates if pid in pids]
        if len(matches) != 1:
            raise windows.WindowAttention(["game_count"], "game", message="ambiguous game process")
        return ("game", *matches[0])

    def register_game_window(self, owned):
        role, pid, start = self._game_window_target(owned)
        self.register_window_target(pid, role, start)
        return pid

    def _terminal_target(self):
        owned = [p for p in list_scoped_descendants(self.ss_pid)
                 if p["comm"] in ("xterm", "xfce4-terminal") and p["state"] not in ("Z", "X")]
        if len(owned) != 1:
            raise windows.WindowAttention(["terminal_count"], "terminal")
        target, = owned
        return "terminal", target["pid"], target["starttime_ticks"]

    def register_interactive_terminal(self):
        role, pid, start = self._terminal_target()
        self.register_window_target(pid, role, start)
        return pid

    @staticmethod
    def _target_graph(snapshot, pid, role):
        try:
            ids, parents = windows.graph_binding(snapshot, pid)
        except windows.WindowAttention as exc:
            raise windows.WindowAttention(exc.reasons, role) from None
        if not ids:
            raise windows.WindowAttention(["no_window"], role)
        return ids, parents

    def register_window_target(self, pid, role, starttime=None):
        if starttime is None:
            current = read_proc_stat(pid)
            if not current:
                raise RuntimeError("stale window registration")
            starttime = current["starttime_ticks"]
        self.register_window_group([(role, pid, starttime)], generation=self.generation)

    def register_window_group(self, requests, *, generation, deadline=None, select=None,
                              direct_instances=None):
        """Enroll a trusted, explicit batch or none. X11 metadata never grants ownership.

        A direct card may own the window itself. Stage with a duplicate of
        its already pinned descriptor. Only the final locked commit moves
        the original launch to window ownership, preserving its ledger ID.
        """
        from dataclasses import replace
        requests = tuple(requests)
        direct = dict(direct_instances or {})
        if not direct.keys() <= {p for _, p, _ in requests}:
            raise RuntimeError("foreign direct window")
        originals = {}
        staged = {}
        try:
            with self._lock:
                self._effect_allowed()
                if generation != self.generation or self._seal_active:
                    raise RuntimeError("stale window generation")
                for role, pid, start in requests:
                    if role not in ("game", "application", "terminal") or pid in staged:
                        raise RuntimeError("invalid application group")
                    ok, ident = is_verified_descendant(pid, self.ss_pid)
                    if (not ok or not ident or ident.starttime_ticks != start
                            or ident.uid != getattr(self.desktop_adapter, "uid", ident.uid)):
                        raise RuntimeError("stale window registration")
                    if pid in direct:
                        u = self._pid_to_unit.get(pid)
                        if (not u or self._units.get(u.unit_id) is not u or u.instance != direct[pid]
                                or u.generation != generation or u.exited_at is not None
                                # exec changes comm, never the pinned pid, start time or uid.
                                or replace(ident, comm=u.identity.comm) != u.identity
                                or u.spec.phase != ShutdownPhase.APPLICATIONS or u.spec.kind != role
                                or u.spec.stop_protocol != StopProtocol.WM_DELETE or u.spec.restart_policy != "never"
                                or pid in self._windows or pid in self._cooperative or u.pidfd is None
                                or not verify_identity_alive(ident, u.pidfd)):
                            raise RuntimeError("wrong direct application")
                        originals[pid] = u
                        staged[pid] = replace(u, identity=ident, spec=replace(u.spec, metadata=dict(u.spec.metadata)),
                                              pidfd=os.dup(u.pidfd))
                    else:
                        staged[pid] = self._stage_member(pid, role, ShutdownPhase.APPLICATIONS,
                                                         StopProtocol.WM_DELETE, expected=ident)
            if not staged:
                raise RuntimeError("empty application group")
            # No blocking X requests under the admission lock. Pin all original
            # processes across both observations. No partial role or event on error.
            before = windows.clients(self._display(), deadline=deadline)
            for pid, member in staged.items():
                ids, parents = self._target_graph(before, pid, member.spec.kind)
                member.spec.metadata.update(xids=ids, window_parents=parents)
            after = windows.clients(self._display(), deadline=deadline, bindings={
                xid: pid for pid, m in staged.items() for xid in m.spec.metadata["xids"]})
            for pid, member in staged.items():
                ids, parents = self._target_graph(after, pid, member.spec.kind)
                if (ids, parents) != (member.spec.metadata["xids"], member.spec.metadata["window_parents"]):
                    raise windows.WindowAttention(["unstable"], member.spec.kind)
                if parents:
                    from .x11_graph import Guard
                    try:
                        member.window_guard = Guard(self._display(), pid, ids, parents,
                                                    time.monotonic() + 3 if deadline is None else deadline)
                    except (windows.WindowError, OSError, AttributeError) as err:
                        raise windows.WindowAttention(["unstable"], member.spec.kind) from err
            with self._lock:
                self._effect_allowed()
                if (self.state != LifecycleState.RUNNING or self._drain_thread or self._seal_active
                        or generation != self.generation):
                    raise RuntimeError("window admission revoked")
                for pid, member in staged.items():
                    ok, current = is_verified_descendant(pid, self.ss_pid)
                    if (not ok or current != member.identity or self._pid_to_unit.get(pid) is not originals.get(pid)
                            or (pid in originals and (self._units.get(member.unit_id) is not originals[pid]
                                                     or originals[pid].pidfd is None))
                            or pid in self._cooperative or pid in self._windows
                            or not verify_identity_alive(member.identity, member.pidfd)):
                        raise RuntimeError("window ownership changed")
                if select is not None and select(after) != requests:
                    raise RuntimeError("application selection changed")
                if deadline is not None and time.monotonic() >= deadline:
                    raise RuntimeError("window admission revoked")
                # From here the direct child keeps its original pidfd until
                # WM_DELETE. With parent_wait the ledger may consume at confirmation;
                # otherwise the non-consuming probe is followed by the phase-7 wait.
                for pid, unit in originals.items():
                    candidate = staged[pid]
                    unit.spec.metadata = candidate.spec.metadata
                    unit.window_guard, candidate.window_guard = candidate.window_guard, None
                    candidate.close_pidfd()
                    staged[pid] = unit
                    del self._pid_to_unit[pid]
                    del self._units[unit.unit_id]
                self._windows.update(staged)
                committed, staged = staged, {}
                for member in committed.values():
                    self._record_event("member_enrolled", self._instance_row(member))
        finally:
            for member in staged.values():
                member.close_pidfd()

    def _window_bindings(self):
        bound = {xid: pid for pid, m in self._windows.items() for xid in m.spec.metadata["xids"]}
        snapshot = windows.clients(self._display(), required=bound) if self._windows else {}
        bindings = {}
        for pid, u in self._windows.items():
            xids = u.spec.metadata["xids"]
            parents = u.spec.metadata.get("window_parents", ())
            if (u.generation != self.generation or not verify_identity_alive(u.identity, u.pidfd)
                    or windows.targets(snapshot, pid, xids, parents=parents) != xids):
                raise RuntimeError("window registration changed at Seal")
            if parents:
                if u.window_guard is None:
                    raise RuntimeError("missing X window continuity at Seal")
                u.window_guard.check(xids, time.monotonic() + 3)
            bindings[u.instance] = windows.serial_binding(xids, parents)
        return bindings

    def _session_boundary(self):
        from .finish_session import SessionBoundary
        scope = getattr(self._finish_plan, "session", None)
        return scope if isinstance(scope, SessionBoundary) else None

    def _member_exit(self, u, evidence):
        if self.ledger.parent_wait:
            return self.ledger.parent_wait.result(u.identity.pid, u.identity.starttime_ticks, evidence)
        return windows.exit_status(u.pidfd, diagnostic=evidence)

    def _close_window(self, u, timeout):
        # One process, one persistent obligation, one deadline and one original pidfd.
        # A WM_DELETE may retire several windows. Never target a disappeared XID again.
        deadline = time.monotonic() + timeout
        row = dict(**self._instance_row(u), window_ids=list(u.spec.metadata["xids"]), kind=u.spec.kind,
                   window_requests=[], acknowledged=False, request_rc=None, exited=False, exit_code=None)
        try:
            return self._close_window_group(u, row, deadline)
        except (windows.WindowError, OSError, subprocess.SubprocessError) as exc:
            # Keep partial dispatch evidence on a stale group, transport error or timeout.
            row["error"] = str(exc) if isinstance(exc, windows.WindowError) else type(exc).__name__
            return row

    def _close_window_group(self, u, row, deadline):
        pid = u.identity.pid
        enrolled = remaining = u.spec.metadata["xids"]
        parents = u.spec.metadata.get("window_parents", ())
        guard = getattr(u, "window_guard", None)
        if parents and guard is None:
            raise windows.WindowError("missing X window continuity before close")
        requests = row["window_requests"]
        owed = False
        display = self._display()
        required = {xid: peer for peer, member in self._windows.items()
                    if peer != pid and member.exited_at is None
                    and not member.spec.metadata.get("windows_closed") for xid in member.spec.metadata["xids"]}

        def can_send():
            # Called under the same lock again after the last X11 observation.
            self._effect_allowed()
            return (u.generation == self.generation and self._windows.get(pid) is u
                    and verify_identity_alive(u.identity, u.pidfd))

        while time.monotonic() < deadline:
            snapshot = windows.clients(display, deadline=deadline, required=required,
                                       bindings={x: pid if x in remaining else None for x in enrolled},
                                       on_churn=self._effect_allowed if requests else None)
            if windows.pending_dialog(snapshot, pid, enrolled, parents=parents):
                # Let the owner resolve a prompt in the still-live desktop.
                # Never resend, switch targets or reset the original deadline.
                with self._lock:
                    self._effect_allowed()
                    if u.generation != self.generation or self._windows.get(pid) is not u:
                        return row
                visible = tuple(x for x in enrolled if x in snapshot)
                # Before the first dispatch even a temporary loss revokes the
                # binding. A reused XID with the same PID is not proof of continuity.
                if (not requests and visible != enrolled) or not set(visible) <= set(remaining):
                    return row
                remaining = visible
                time.sleep(.04)
                continue
            current = windows.targets(snapshot, pid, enrolled, parents=parents)
            if not requests:
                if current != enrolled:
                    return row
            elif not set(current) <= set(remaining):
                return row
            elif requests[-1]["target"] in current:
                remaining = current
                time.sleep(.04)
                continue
            else:
                requests[-1]["remaining"] = list(current)

            if current:
                remaining = current
                with self._lock:
                    if time.monotonic() >= deadline or not can_send():
                        return row
                    if not owed:
                        self._owe_ack(u.instance, "wm_delete")
                        owed = True
                    xid = windows.next_target(current, parents)
                    request = dict(target=xid, before=list(current), rc=None)
                    requests.append(request)
                    row["request_rc"] = None
                    try:
                        request["rc"] = windows.request_close(
                            display, xid, pid, deadline=deadline, enrolled=enrolled,
                            expected=current, can_send=can_send, required=required,
                            **({"graph_guard": guard} if parents else {}))
                    except windows.PromptBeforeDispatch:
                        # Only this exception proves that no event left the client.
                        # Keep the durable obligation, discard the unsent request.
                        requests.pop()
                        row["request_rc"] = requests[-1]["rc"] if requests else None
                        continue
                    row["request_rc"] = request["rc"]
                if type(request["rc"]) is not int or request["rc"] != 0:
                    return row
                continue

            if self._session_boundary():
                # WM_DELETE quiesces the UI. A game may keep a background client
                # until Steam -shutdown. Confirm its departure only at ECHILD.
                if guard is not None:
                    guard.check((), deadline)
                with self._lock:
                    self._effect_allowed()
                    if not owed or not requests or self._windows.get(pid) is not u:
                        return row
                    u.spec.metadata["windows_closed"] = True
                    row["acknowledged"] = True
                    self._settle_ack(u.instance, 0)
                return row

            # Disappearance alone is insufficient. A real parent may already have reaped the process.
            remaining = ()
            if not verify_identity_alive(u.identity, u.pidfd):
                evidence = {}
                code, witness = self._member_exit(u, evidence)
                row["exit_diagnostic"] = evidence
                if witness == "pending":
                    time.sleep(.02)
                    continue
                final = windows.clients(display, deadline=deadline, required=required, bindings=dict.fromkeys(enrolled),
                                        on_churn=self._effect_allowed)
                if windows.targets(final, pid, enrolled, parents=parents):
                    return row
                if guard is not None:
                    guard.check((), deadline)
                row.update(exited=True, exit_code=code, exit_witness=witness)
                row["acknowledged"] = (type(code) is int and code == 0
                                       and witness in ("waitid", "pidfd_info_exit", "delegate_waitid"))
                with self._lock:
                    u.exited_at, u.exit_code = time.time(), code
                    if row["acknowledged"]:
                        self._settle_ack(u.instance, 0)
                    else:
                        self._exit_failures[u.instance] = dict(row)
                break
            time.sleep(.04)
        return row

    def _drain_phase_units(self, phase: ShutdownPhase, *, timeout_s: float, start_gen: int) -> dict[str, Any]:
        with self._lock:
            units = [u for u in self._units.values() if u.spec.phase == phase and u.generation == start_gen
                     and u.spec.kind not in ("desktop", "dbus")]
        out = {"passed": False, "units": []}
        if phase == ShutdownPhase.APPLICATIONS:
            out["applications"] = []
            for client in self._windows.values():
                event = self._close_window(client, timeout_s)
                out["applications"].append(event)
                if not event["acknowledged"]:
                    return dict(out, error="application_close_unconfirmed")
        for u in self._reverse_dependency_order(units):
            with self._lock:
                self._effect_allowed()
                if self.generation != start_gen or self._units.get(u.unit_id) is not u:
                    return dict(out, error="stale_unit")
                alive = self.is_unit_alive(u.unit_id)
                row = dict(**self._instance_row(u), unit_id=u.unit_id, already_stopped=not alive,
                           stopped=False, request_rc=None)
                out["units"].append(row)
                u.stop_requested_at = time.time()
            signalled = False
            if alive and u.spec.stop_protocol == StopProtocol.CUSTOM_CMD:
                if not u.spec.stop_cmd:
                    return dict(out, error="missing_stop_command")
                with self._lock:
                    self._effect_allowed()
                    self._owe_ack(u.instance, "custom_cmd")
                    cmd = self.ledger.spawn_command(u.spec.stop_cmd, command="custom_stop", stage="shutdown",
                                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                    stderr=subprocess.DEVNULL)
                    self._pending_helpers[cmd.pid] = cmd, u.instance
                row["request_rc"] = cmd.wait(timeout=timeout_s)
                with self._lock:
                    self._settle_ack(u.instance, row["request_rc"])
                    del self._pending_helpers[cmd.pid]
                if row["request_rc"] != 0:
                    return dict(out, error="stop_command_refused")
            elif alive and u.spec.kind == "service" and u.spec.stop_protocol == StopProtocol.UNIT_SIGTERM:
                with self._lock:
                    signalled = self._send_locked(u, signal.SIGTERM)
                if not signalled:
                    return dict(out, error="service_signal_failed")
            # No implicit TERM for user commands, shells, games or unknown writers.
            deadline = time.monotonic() + min(u.spec.stop_timeout_s, timeout_s)
            # A thread-group leader can be a zombie while another thread
            # is still writing. Only the original launch's wait is decisive.
            code = self._recorded_stop(u, deadline)
            with self._lock:
                if self._was_cancelled(start_gen):
                    return dict(out, cancelled=True)
                if self._units.get(u.unit_id) is not u or u.generation != start_gen:
                    return dict(out, error="stale_unit")
                u.stop_ack = code is not None and (
                    self._session_boundary() is not None or code == 0 or (signalled and code == -signal.SIGTERM))
                row.update(exit_code=code, stopped=u.stop_ack)
            if not u.stop_ack:
                reason = "unit_stop_timeout" if code is None else "unit_exit_failed"
                return dict(out, error=f"{reason}:{u.unit_id}")
        if phase == ShutdownPhase.APPLICATIONS:
            with self._lock:
                blocking = self._exit_failures
                if self._finish_plan is not None:
                    # At applications phase the remaining positive evidence is
                    # not collected yet. No operation is discharged here.
                    _, blocking = self._partition_finish_failures()
                if blocking:
                    if not self._recovery_signal_failures(blocking):
                        return dict(out, error="unresolved_instance_exit", exits=list(blocking.values()))
                    # Record the failed ordinary criterion exactly; only the
                    # remaining already-authorized physical shutdown may continue.
                    out.update(error="unresolved_instance_exit", exits=list(blocking.values()))
            # Positive inheritance keeps known writers with the launcher after
            # reparenting. A missing marker NEVER authorizes a signal or capture.
            groups = {u.instance for u in units if u.spec.kind in ("application", "ssh_worker", "game")}
            groups.update(u.instance for u in self._windows.values()
                          if u.generation == start_gen and u.process is not None)
            from .finish_session import SessionBoundary
            if groups and not isinstance(getattr(self._finish_plan, "session", None), SessionBoundary):
                known = {(u.identity.pid, u.identity.starttime_ticks) for u in self._cooperative.values()}
                until = time.monotonic() + timeout_s
                out["adopted_writers"] = []
                while True:
                    self._effect_allowed()
                    pairs = [(p["pid"], p["starttime_ticks"]) for p in list_scoped_descendants(self.ss_pid)
                             if p["state"] not in ("Z", "X") and (p["pid"], p["starttime_ticks"]) not in known]
                    active = [p for p in read_scoped_proc_details_batch(pairs)
                              if p["env"].get("GEM_SS_INSTANCE") in groups]
                    if not active:
                        break
                    for p in active:
                        st = p["stat"]
                        writer = dict(pid=st["pid"], starttime=st["starttime_ticks"],
                                      launcher=p["env"]["GEM_SS_INSTANCE"])
                        if writer not in out["adopted_writers"]:
                            out["adopted_writers"].append(writer)
                    if time.monotonic() >= until:
                        return dict(out, error="application_writers_still_active")
                    time.sleep(.025)
        if phase == ShutdownPhase.APPLICATIONS and out.get("error") == "unresolved_instance_exit":
            return dict(out, recovery_continuation=True)
        return dict(out, passed=True)

    @staticmethod
    def _reverse_dependency_order(units: list[UnitInstance]) -> list[UnitInstance]:
        by_id = {u.unit_id: u for u in units}
        visited: set[str] = set()
        post: list[UnitInstance] = []

        def _dfs(uid: str) -> None:
            if uid in visited or uid not in by_id:
                return
            visited.add(uid)
            for dep in by_id[uid].spec.depends_on:
                _dfs(dep)
            post.append(by_id[uid])

        for u in units:
            _dfs(u.unit_id)
        return list(reversed(post))

    def _drain_wine_prefixes(self, *, timeout_s: float) -> dict[str, Any]:
        try:
            from .finish_session import active
            session = getattr(self._finish_plan, "session", None)
            pending = session.pending if session else None
            prefixes = active(self, pending)
            if session:
                session.before_shutdown(prefixes)
            # A persistent server can wait a minute after its last client exits.
            # Do not let that wait prevent the other live prefixes receiving shutdown.
            if prefixes:
                for prefix in prefixes:
                    self.wine_adapter.preflight(prefix)
                obligations = {p.prefix_path: uuid.uuid4().hex for p in prefixes}
                for p in prefixes:
                    self._owe_ack(obligations[p.prefix_path], "wine_prefix")

                def bound(prefix, operation, *args, **kwargs):
                    self._wine_worker.prefix = prefix
                    try:
                        return operation(*args, **kwargs)
                    finally:
                        del self._wine_worker.prefix

                # Every scan sees the entire scope. During fd-based exec a sibling's
                # own wineserver -w can have a numeric comm. Keep those commands
                # between scans, without exempting any PID or serializing the waits.
                with ThreadPoolExecutor(max_workers=min(4, len(prefixes))) as pool:
                    jobs = [pool.submit(bound, p, self.wine_adapter.prepare_shutdown,
                                        p, self.ss_pid, timeout_s=timeout_s, pending=pending) for p in prefixes]
                    prepared = [job.result() for job in jobs]
                    ready = [(p, res, wait) for p, (res, wait) in zip(prefixes, prepared)
                             if wait is not None]
                    waits = [pool.submit(bound, p, wait) for p, _, wait in ready]
                    completed = [job.result() for job in waits]
                    if all(completed):
                        checks = [pool.submit(self.wine_adapter.verify_shutdown, p, self.ss_pid, res, pending=pending)
                                  for p, res, _ in ready]
                        for job in checks:
                            job.result()
                    else:
                        # A timed-out command may still be alive. No scan or ACK for any prefix.
                        for _, res, _ in ready:
                            res.setdefault("error", "incomplete_peer_wait")
                results = [res for res, _ in prepared]
                for result in results:
                    if result.get("passed") is True:
                        self._settle_ack(obligations[result["prefix_path"]], 0)
            else:
                results = []
        except RuntimeError as exc:
            return {"passed": False, "error": str(exc)}
        all_ok = all(r.get("passed") for r in results)
        return {
            "passed": all_ok,
            "prefix_count": len(prefixes),
            **({"session_close": session.confirm(self)} if session and all_ok else {}),
            "prefixes": results,
            "error": None if all_ok else "one_or_more_wine_prefixes_failed_shutdown",
        }

    def _recorded_stop(self, unit, deadline):
        """A missing live process can precede its waitable status.

        Join the original launch through the ledger under its existing
        deadline. Never infer exit zero from a pidfd event or a successful
        logout command. No extra signal or second logout is issued.
        """
        while True:
            with self._lock:
                self._effect_allowed()
                if self._units.get(unit.unit_id) is not unit or self.generation != unit.generation:
                    return None
                if unit.exited_at is None:
                    self._poll_unit_locked(unit)
                if unit.exited_at is not None:
                    return unit.exit_code
                if self._pid_to_unit.get(unit.identity.pid) is not unit:
                    return None
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            time.sleep(min(.01, left))

    def _drain_desktop_and_dbus(self, *, timeout_s: float, start_gen: int) -> dict[str, Any]:
        out = self._drain_phase_units(ShutdownPhase.DESKTOP_SERVICES, timeout_s=timeout_s, start_gen=start_gen)
        out["activated_descendants_signaled"] = []
        if not out["passed"]:
            return out
        desk = self.desktop_adapter
        if desk:
            self._effect_allowed()
            instance = self._units[desk._unit_id]
            self._owe_ack(instance.instance, "desktop_logout")
            deadline = time.monotonic() + timeout_s
            logout = desk.request_logout(self, timeout_s)
            detail = out["desktop_adapter"] = dict(instance=instance.instance, logout=logout,
                         stopped=desk.stopped(self), settings_flushed=False)
            detail["exit_code"] = (self._recorded_stop(instance, deadline)
                                   if logout.get("stopped") and detail["stopped"] else instance.exit_code)
            if (not logout.get("stopped") or logout.get("rc") != 0 or not detail["stopped"]
                    or instance.exited_at is None or
                    (not self._session_boundary() and detail["exit_code"] != 0)):
                return dict(out, passed=False, error="desktop_logout_failed")
        if self.dbus_adapter:
            self._effect_allowed()
            unit = self._units[self.dbus_adapter.unit_id]
            self._owe_ack(unit.instance, "dbus_stop")
            deadline = time.monotonic() + timeout_s
            bus = out["dbus_stop"] = self.dbus_adapter.stop_bus(self, timeout_s)
            bus["instance"] = unit.instance
            bus["exit_code"] = self._recorded_stop(unit, deadline) if bus["bus_stopped"] else unit.exit_code
            if (not bus["bus_stopped"] or unit.exited_at is None
                    or (not self._session_boundary() and bus["exit_code"] not in (0, -signal.SIGTERM))):
                return dict(out, passed=False, error="dbus_stop_failed")
            self._settle_ack(unit.instance, 0)
        # Only explicitly registered cooperative services. Never infer service
        # membership from ancestry after a launcher or D-Bus daemon exits.
        for u in self._cooperative.values():
            with self._lock:
                alive = verify_identity_alive(u.identity, u.pidfd)
                if alive and not self._send_locked(u, signal.SIGTERM):
                    return dict(out, passed=False, error="service_identity_changed")
            if alive:
                out["activated_descendants_signaled"].append(u.identity.pid)
            deadline = time.monotonic() + timeout_s
            while verify_identity_alive(u.identity, u.pidfd) and time.monotonic() < deadline:
                if self._was_cancelled(start_gen):
                    return dict(out, passed=False, cancelled=True)
                time.sleep(.03)
            evidence = {}
            if self._session_boundary():
                from .finish_pending import departed
                stopped = departed(u.pidfd)
                code, witness = u.exit_code, "pidfd_pollin"
            else:
                code, witness = self._member_exit(u, evidence)
                if u.exited_at is not None and not self.ledger.parent_wait:
                    code, witness = u.exit_code, "waitpid"
                stopped = not verify_identity_alive(u.identity, u.pidfd) and (code == 0 or (alive and code == -15))
            out["units"].append(dict(**self._instance_row(u), already_stopped=not alive, stopped=stopped,
                                     request_rc=None, exit_code=code, exit_witness=witness,
                                     pidfd_diagnostic=evidence))
            if not stopped:
                return dict(out, passed=False, error="cooperative_service_stop_failed")
        if desk:
            detail["settings_flushed"] = desk.settings_flushed(self)
            detail["settings_proof"] = getattr(desk, "settings_proof", {})
            if not detail["settings_flushed"]:
                return dict(out, passed=False, error="desktop_settings_not_flushed")
            self._settle_ack(instance.instance, 0)
        return out

    def run_command(self, argv, *, stage, runner, prefix, timeout=None, check=False, **kwargs):
        """Own phase 4 and L3 clients too. No Popen.wait or timeout kill."""
        if any(kwargs.get(k) == subprocess.PIPE for k in ("stdin", "stdout", "stderr")):
            raise ValueError("use a file for supervised command output")
        with self._lock:
            self.ledger.require()
            if self.ledger.boundary is not None:
                raise RuntimeError("case already closed")
            if stage == "phase4":
                self._effect_allowed()
                selected = getattr(self._wine_worker, "prefix", None)
                if (not selected or (prefix, runner) != (selected.prefix_path, selected.runner_kind)
                        or not self._drain_thread or self.state != LifecycleState.DRAINING):
                    raise RuntimeError("unbound Wine worker")
            elif (self.ledger.scenario not in ("l3_c1", "l3_c2") or self._drain_thread
                  or self._seal_active or self._capture_in_progress or
                  (self.state, stage) not in ((LifecycleState.RUNNING, "prepare"),
                                               (LifecycleState.CAPTURED, "restore"))):
                raise RuntimeError("command outside session phase")
            if stage == "restore":
                self.ledger.stage = stage
            cmd = self.ledger.spawn_command(argv, runner=runner, prefix=prefix,
                                            command=Path(argv[0]).name, stage=stage, **kwargs)
            self.ledger.active_commands.add(cmd.pid)
        try:
            code = cmd.wait(timeout=timeout)
            result = subprocess.CompletedProcess(argv, code)
            if check:
                result.check_returncode()
            return result
        finally:
            with self._lock:
                self.ledger.active_commands.discard(cmd.pid)
                if cmd.returncode is None:
                    self.ledger.error = "command_wait_incomplete"
                    self.ledger.commit()

    def finish_case(self, timeout=5.0):
        """L3 only. Flush restore clients/adoptees before releasing this subreaper."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._drain_thread or self._capture_in_progress or self._recovery_pending() or self.ledger.active_commands:
                    raise RuntimeError("busy case")
                empty = self.ledger.bulk(deadline)
                if empty or time.monotonic() >= deadline:
                    remaining = self._unresolved_exit_failures()
                    boundary = dict(**self.ledger.context(), **self.ledger.checkpoint(), echild=empty,
                                    unresolved_exits=list(remaining.values()),
                                    passed=empty is True and not remaining and not self._stop_obligations)
                    self.ledger.boundary = boundary
                    self.ledger.commit()
                    return boundary
            time.sleep(.02)

    def _partition_finish_failures(self):
        if self._session_boundary():
            # Until the final fence these are observations, not proof of closure.
            return self._exit_failures.copy(), {}
        return partition_waits(self._exit_failures, self.ledger.entries, self._finish_instances(),
                               self.owner, self.generation, self.capture_epoch)

    def _phase7_drain_and_syncfs(self, *, timeout_s: float, prior_phases=None) -> dict[str, Any]:
        self._reaper_paused.set()
        try:
            return (self._phase7_drain_and_syncfs_inner(timeout_s=timeout_s) if prior_phases is None else
                    self._phase7_drain_and_syncfs_inner(timeout_s=timeout_s, prior_phases=prior_phases))
        finally:
            self._reaper_paused.clear()

    def _phase7_drain_and_syncfs_inner(self, *, timeout_s: float, prior_phases=None) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        recovery_candidate = False
        out = dict(passed=False, echild=None, live_descendants=None, live_seen=None,
                   unresolved_exits=None, pending_stops=None, syncfs_started=False,
                   syncfs=None, syncfs_passed=None, signaled_stragglers=[])
        try:
            while time.monotonic() < deadline:
                with self._lock:
                    self._effect_allowed()
                    empty = self.ledger.bulk(deadline)
                    if empty is not None:
                        out["echild"] = empty
                    live = [d for d in list_scoped_descendants(self.ss_pid)
                            if d["state"] not in ("Z", "X")]
                    out.update(live_seen=bool(out["live_seen"] or live), live_descendants=live)
                if empty and not live:
                    break
                time.sleep(.05)
            else:
                return dict(out, error="echild_not_reached", survivors=out["live_descendants"],
                            unresolved_exits=list(self._exit_failures.values()),
                            pending_stops=list(self._stop_obligations))

            with self._lock:
                orphans = []
                for unit_id, ident in self._historical_identities:
                    st = read_proc_stat(ident.pid)
                    if (st and st["starttime_ticks"] == ident.starttime_ticks and
                            st["state"] not in ("Z", "X") and st["ppid"] == 1):
                        orphans.append({"unit_id": unit_id, "stat": st})
                out.update(pending_spawns=self._in_flight_spawns,
                           pending_tickets=len(self._restart_tickets) + len(self._user_timers),
                           pid1_orphans=orphans, unresolved_exits=list(self._exit_failures.values()),
                           pending_stops=list(self._stop_obligations),
                           **self.ledger.checkpoint())
                if out["pending_spawns"] or out["pending_tickets"]:
                    return dict(out, error="pending_tickets_or_spawns_nonzero")
                if orphans:
                    return dict(out, error="unexpected_pid1_orphan_detected")
                if prior_phases is None and self._exit_failures:
                    return dict(out, error="unresolved_instance_exit", exits=out["unresolved_exits"])
                if self._stop_obligations:
                    return dict(out, error="unconfirmed_request", pending=self._stop_obligations.copy())
                self.ledger.require()
                self._effect_allowed()
                if prior_phases is not None:
                    from .finish_obligations import Unproved
                    potential, blocking = self._partition_finish_failures()
                    session = self._finish_plan.session
                    if self._session_boundary():
                        out["closed_session"] = session.drained(self, prior_phases)
                    elif session:
                        out["writer_exits"] = session.pending.receipts()
                    phases_for_scope = {**prior_phases, "7_drain_flush": out}
                    if blocking:
                        if not self._recovery_signal_failures(blocking):
                            return dict(out, error="unresolved_instance_exit", exits=list(blocking.values()))
                        recovery_candidate = True
                        self._require_recovery_runtime_closed(self._finish_plan)
                        out.update(error="unresolved_instance_exit", exits=list(blocking.values()))
                    elif prior_phases["2_applications"].get("recovery_continuation") is True:
                        return dict(out, error="recovery_wait_evidence_changed")
                    try:
                        if self.ledger.parent_wait:
                            self._finish_plan.check_parent_wait(self, prior_phases)
                        if recovery_candidate:
                            proof = self._recovery_scope_proof(prior_phases, self._finish_plan, potential, blocking, out)
                        else:
                            proof = close_proof(phases_for_scope, self._finish_plan.runners, self.ledger.entries,
                                                self._finish_instances(), self.generation, require_positive=bool(potential),
                                                session=self._finish_plan.session.intent if self._finish_plan.session else None)
                    except Unproved as exc:
                        return dict(out, error="unresolved_instance_exit" if potential or recovery_candidate else "finish_scope_unproven",
                                    scope_error=str(exc))
                    if recovery_candidate:
                        out["recovery_shutdown_proof"] = dict(**proof, unbound_waits=potential,
                                                              blocking_waits=blocking)
                    else:
                        if self._session_boundary():
                            from .finish_obligations import verify_session_diagnostics
                            verify_session_diagnostics(self.ledger.entries, phases_for_scope, potential)
                            out["managed_finish_proof"] = dict(**proof, exit_diagnostics=potential)
                        else:
                            out["managed_finish_proof"] = dict(**proof, unbound_waits=potential)
                        out["unresolved_exits"] = []
            self.verify_topology()
            out["syncfs_started"] = True
            sync = out["syncfs"] = syncfs_roots(self.coverage_manifest.included_roots)
            out["syncfs_passed"] = (sorted(x["st_dev"] for x in sync) == self._expected_devices
                                    and all(x["syncfs_ok"] is True for x in sync))
            if not out["syncfs_passed"]:
                return dict(out, error="syncfs_incomplete")
            self.verify_topology()
            if recovery_candidate:
                with self._lock:
                    self._require_recovery_runtime_closed(self._finish_plan)
                    if self.ledger.checkpoint() != {k: out[k] for k in ("ledger_events", "ledger_sha256")}:
                        raise RuntimeError("recovery_wait_journal_changed")
                return dict(out, recovery_candidate=True, topology_sha256=self._sealed_digest)
            return dict(out, passed=True, topology_sha256=self._sealed_digest)
        except Exception as exc:
            if out["syncfs_started"] and out["syncfs_passed"] is None:
                out["syncfs_passed"] = False
            return dict(out, error=f"{type(exc).__name__}:{exc}",
                        unresolved_exits=list(self._exit_failures.values()))

    # ------------------------------------------------------------------
    # Verified-recovery fence (never grants ordinary QUIESCENT or CAPTURED)
    # ------------------------------------------------------------------

    def _recovery_pending(self):
        return self._recovery is not None and self._recovery["state"] in (
            "SEALED_RECOVERY_READY", "RECOVERY_CAPTURING")

    def _recovery_signal_failures(self, blocking, *, plan=None):
        """Only witnessed, well-formed same-scope adopted signals may proceed.

        The status is not interpreted as benign, and no origin is invented.
        Malformed, enrolled, contradictory or stale waits do not qualify for
        this narrowly scoped recovery path.
        """
        plan = self._finish_plan if plan is None else plan
        if plan is None or getattr(plan, "recovery_requested", False) is not True or not blocking:
            return False
        try:
            events = self.ledger.entries
            if (not events or any(type(row.get("seq")) is not int or row["seq"] != i
                                  or type(row.get("at_ns")) is not int
                                  for i, row in enumerate(events, 1))
                    or any(a["at_ns"] > b["at_ns"] for a, b in zip(events, events[1:]))):
                return False
            rows = {e["seq"]: e for e in events}
            protected = {(e["identity"]["pid"], e["identity"]["starttime"]) for e in events if e["kind"] == "launch"}
            protected.update((r["pid"], r["starttime"]) for r in self._finish_instances())
            if len({debt["wait_event"] for debt in blocking.values()}) != len(blocking):
                return False
            for debt in blocking.values():
                if type(debt["wait_event"]) is not int:
                    return False
                event = rows[debt["wait_event"]]
                if event["kind"] != "exit" or event["source"] != "waitid_wnowait":
                    return False
                ident, ctx = event["identity"], event["observer"]
                key = ident["pid"], ident["starttime"]
                status, raw = event["si_status"], event["raw_status"]
                ref = event["origin_ref"]
                if not (
                    debt.get("obligation") == "not_enrolled" and debt.get("generation") is None
                    and debt.get("identity") == ident and debt.get("origin_ref") == ref
                    and debt.get("observer") == ctx and debt.get("pid") == key[0]
                    and all(type(i) is int and i > 0 for i in key)
                    and ident["observed_ppid"] == self.ss_pid and ident["state"] in ("Z", "X")
                    and ctx["owner"] == self.owner and type(ctx["generation"]) is int and ctx["generation"] == self.generation
                    and ctx["scenario"] == self.ledger.scenario
                    and ctx["stage"] in ("prepare", "drain", "phase4") and ctx["epoch"] in (None, self.capture_epoch)
                    and key not in protected and type(status) is int and 0 < status <= 64
                    and type(raw) is int and type(event["si_code"]) is int
                    and event["si_code"] in (os.CLD_KILLED, os.CLD_DUMPED)
                    and type(event["exit_code"]) is int and type(debt["exit_code"]) is int
                    and raw == status | (128 if event["si_code"] == os.CLD_DUMPED else 0)
                    and os.waitstatus_to_exitcode(raw) == event["exit_code"] == debt["exit_code"] == -status
                ):
                    return False
                if ref is not None:
                    origin = rows[ref]
                    if (type(ref) is not int or ref >= event["seq"] or origin["kind"] != "observed"
                            or (origin["identity"]["pid"], origin["identity"]["starttime"]) != key
                            or origin["observer"]["owner"] != self.owner
                            or origin["observer"]["generation"] != self.generation
                            or origin["observer"]["scenario"] != self.ledger.scenario
                            or origin["observer"]["epoch"] not in (None, self.capture_epoch)):
                        return False
            return True
        except (KeyError, TypeError, ValueError, AttributeError):
            return False

    def _recovery_scope_proof(self, phases, plan, potential, blocking, flush):
        from .finish_obligations import Unproved
        keys = ["1_seal", "2_applications", "3_steam_proton",
                "4_wine_prefixes", "5_desktop_services", "6_graphical_infra"]
        if list(phases) != keys:
            raise Unproved("recovery_phase_scope_changed")
        p2 = phases["2_applications"]
        checked = phases
        if p2.get("passed") is not True:
            # Positive shutdown protocol facts can be replayed independently
            # from the single failed semantic checkpoint. Never mutate the
            # original failed phase or admit other errors into this projection.
            early = p2.get("exits")
            if (p2.get("passed") is not False or p2.get("recovery_continuation") is not True
                    or p2.get("error") != "unresolved_instance_exit"
                    or not isinstance(early, list) or not early
                    or not all(row in blocking.values() for row in early)):
                raise Unproved("recovery_scope_changed")
            checked = dict(phases)
            checked["2_applications"] = dict(p2, passed=True)
        return close_proof({**checked, "7_drain_flush": flush}, plan.runners, self.ledger.entries,
                           self._finish_instances(), self.generation,
                           require_positive=True,
                           session=plan.session.intent if plan.session else None)

    def _require_recovery_runtime_closed(self, plan):
        """Recheck the controlled profile while the exact original owner remains active.

        The platform witness has the same pre-enrolled trust boundary as Finish.
        This does not claim protection against external root/provider bypasses.
        During verification helpers must have ended before this check.
        """
        self._effect_allowed()
        self.ledger.require()
        if (self.state not in (LifecycleState.DRAINING, LifecycleState.DRAIN_FAILED)
                or self.mode != ManagedSessionMode.MANAGED or plan is None
                or getattr(plan, "recovery_requested", False) is not True
                or self._lost_workload_ownership or not get_child_subreaper()
                or not self.capture_epoch or self.capture_epoch not in self._epochs
                or self._in_flight_spawns or self._restart_tickets or self._user_timers
                or self._stop_obligations or self._pending_helpers or self.ledger.active_commands
                or self._pid_to_unit or self.ledger.launches
                or self._check_prior_generation_survivors_locked()):
            raise RuntimeError("recovery_writer_boundary_unproved")
        expected_marker = dict(environment=self.lease.environment, owner=self.owner, generation=self.generation)
        if self.lease.read() != expected_marker:
            raise RuntimeError("recovery_owner_changed")
        if not plan.authorizes(self) or plan.platform(self) != self.verify_topology():
            raise RuntimeError("recovery_platform_changed")
        if self.management_gate_dir and not (self.management_gate_dir / "sealed").is_file():
            raise RuntimeError("recovery_administrative_gate_not_sealed")
        if self._save_agent is None:
            raise RuntimeError("recovery_save_owner_missing")
        with self._save_agent._bg_save_lock:
            if self._save_agent._bg_save_paused is not True or self._save_agent._active_bg_saves:
                raise RuntimeError("recovery_save_boundary_unproved")
        if (list_scoped_descendants(self.ss_pid)
                or any(verify_identity_alive(ident) for _, ident in self._historical_identities)
                or any(verify_identity_alive(member.identity)
                       for member in (*self._windows.values(), *self._cooperative.values()))):
            raise RuntimeError("recovery_live_writer_or_child")
        # No arbitrary quiet-window heuristic: require an actual empty wait
        # domain; a second private Popen wait or owner refuses this observation.
        if self.ledger.bulk(time.monotonic() + 1.0) is not True:
            raise RuntimeError("recovery_echild_unproved")
        if list_scoped_descendants(self.ss_pid):
            raise RuntimeError("recovery_child_after_echild")
        if sorted({os.stat(r).st_dev for r in self.coverage_manifest.included_roots}) != self._expected_devices:
            raise RuntimeError("recovery_syncfs_devices_changed")

    def _seal_recovery_ready(self, report):
        """Caller holds the lock while the failed drain thread still owns the fence."""
        from .finish_verify import digest
        plan = self._finish_plan
        phase = report["phases"]["7_drain_flush"]
        seal = report["phases"]["1_seal"]
        potential, blocking = self._partition_finish_failures()
        # Positive physical proofs; do not launder a false normal report.
        if (self.state != LifecycleState.DRAIN_FAILED or self._recovery is not None
                or report.get("passed") is not False or report.get("error") != self.drain_error
                or report["epoch"] != self.capture_epoch or report["generation_at_start"] != self.generation
                or phase.get("passed") is not False or phase.get("recovery_candidate") is not True
                or phase.get("echild") is not True or phase["syncfs_started"] is not True
                or phase["syncfs_passed"] is not True or not self._expected_devices
                or not all(type(x["st_dev"]) is int and x["syncfs_ok"] is True
                           and x["path"] in self.coverage_manifest.included_roots
                           and os.stat(x["path"]).st_dev == x["st_dev"] for x in phase["syncfs"])
                or sorted(x["st_dev"] for x in phase["syncfs"]) != self._expected_devices
                or phase["live_descendants"] != [] or phase["pid1_orphans"] != [] or phase["pending_stops"] != []
                or phase["pending_spawns"] != 0 or phase["pending_tickets"] != 0
                or phase["topology_sha256"] != seal["topology_sha256"] or seal["topology_sha256"] != self._sealed_digest
                or not self._recovery_signal_failures(blocking, plan=plan)
                or phase["recovery_shutdown_proof"]["blocking_waits"] != blocking):
            raise RuntimeError("recovery_physical_or_wait_proof_unconfirmed")
        self._require_recovery_runtime_closed(plan)
        prior = {k:v for k,v in report["phases"].items() if k != "7_drain_flush"}
        expected_shutdown = self._recovery_scope_proof(prior, plan, potential, blocking, phase)
        if phase["recovery_shutdown_proof"] != dict(**expected_shutdown, unbound_waits=potential,
                                                  blocking_waits=blocking):
            raise RuntimeError("recovery_shutdown_proof_changed")
        checkpoint = self.ledger.checkpoint()
        if any(phase[k] != v for k, v in checkpoint.items()):
            raise RuntimeError("recovery_wait_journal_changed")
        proof = dict(version="r0-physical-recovery-1", purpose="recovery_only",
                     environment=self.lease.environment, owner=self.owner, owner_identity=self._owner_identity(),
                     generation=self.generation, failed_epoch=self.capture_epoch,
                     finish_token=plan.token, topology_sha256=self._sealed_digest,
                     devices=list(self._expected_devices), checkpoint=checkpoint,
                     failed_instances_sha256=digest(self._exit_failures),
                     syncfs_sha256=digest(phase["syncfs"]), ordinary_blocker=self.drain_error)
        report["recovery_proof"] = proof
        report["recovery_ready"] = True
        self._recovery_plan = plan
        self._recovery = dict(state="SEALED_RECOVERY_READY", proof_sha256=digest(proof),
                              report_sha256=digest(report), token=None, purpose="recovery_only",
                              environment=proof["environment"], owner=proof["owner"],
                              generation=proof["generation"], failed_epoch=proof["failed_epoch"])
        self._persist_state_locked()
        self._record_event("sealed_recovery_ready", self._recovery.copy())

    def _verify_recovery_fence(self, report, *, starting=False):
        from .finish_verify import digest
        want = "SEALED_RECOVERY_READY" if starting else "RECOVERY_CAPTURING"
        current = self._recovery
        plan = self._recovery_plan
        proof = report["recovery_proof"]
        if (current is None or current["state"] != want or report.get("recovery_ready") is not True
                or digest(report) != current["report_sha256"] or digest(proof) != current["proof_sha256"]
                or self.state != LifecycleState.DRAIN_FAILED or self._drain_thread or self._seal_active
                or self.capture_epoch != proof["failed_epoch"] or self.generation != proof["generation"]
                or self.owner != proof["owner"] or self._owner_identity() != proof["owner_identity"]
                or self.lease.environment != proof["environment"] or self.drain_error != proof["ordinary_blocker"]
                or self.ledger.checkpoint() != proof["checkpoint"]
                or digest(self._exit_failures) != proof["failed_instances_sha256"]
                or self._sealed_digest != proof["topology_sha256"] or self._expected_devices != proof["devices"]
                or self.state_file.is_symlink()):
            raise RuntimeError("stale_or_substituted_recovery_fence")
        disk = json.loads(self.state_file.read_bytes())
        if (disk.get("recovery") != current or disk.get("owner") != self.owner
                or disk.get("generation") != self.generation or disk.get("capture_epoch") != self.capture_epoch
                or disk.get("owner_identity") != proof["owner_identity"] or disk.get("state") != self.state.value
                or disk.get("lost_workload_ownership") is not False or disk.get("stop_obligations") != {}
                or disk.get("active_unit_identities") != [] or disk.get("scoped_descendant_identities") != []
                or digest(disk["wait_ledger"]) != digest(self.ledger.state())
                or digest(disk["failed_instances"]) != proof["failed_instances_sha256"]):
            raise RuntimeError("recovery_durable_fence_changed")
        self._require_recovery_runtime_closed(plan)
        if self.ledger.checkpoint() != proof["checkpoint"]:
            raise RuntimeError("recovery_late_wait")

    def begin_recovery_capture(self, drain_report, recovery_token):
        """Spend one fresh recovery-only token; never resurrect a failed drain."""
        with self._lock:
            self._require_owner()
            if (self._capture_in_progress or not isinstance(recovery_token, str)
                    or not re.fullmatch(r"[a-f0-9]{32}", recovery_token)
                    or self._recovery_plan is None or recovery_token == self._recovery_plan.token
                    or recovery_token in self._epochs):
                raise RuntimeError("invalid_recovery_token")
            self._verify_recovery_fence(drain_report, starting=True)
            self._epochs.add(recovery_token)
            self._capture_in_progress = threading.get_ident()
            self._recovery.update(state="RECOVERY_CAPTURING", token=recovery_token)
            try:
                self._persist_state_locked()
            except BaseException:
                # The token is spent even if the durable write is uncertain.
                self._recovery["state"] = "RECOVERY_RETAINED"
                self._capture_in_progress = None
                raise
            self._record_event("recovery_capture_started", self._recovery.copy())
            return self.status()

    def assert_recovery_capture(self, drain_report, recovery_token):
        with self._lock:
            if (self._capture_in_progress != threading.get_ident() or self._recovery is None
                    or self._recovery["token"] != recovery_token):
                raise RuntimeError("foreign_recovery_capture")
            self._verify_recovery_fence(drain_report)

    def finish_recovery_capture(self, drain_report, recovery_token, *, verified, receipt_sha256=None):
        """Finalize only the distinct recovery proof; retain all ordinary debts."""
        from .finish_verify import digest
        with self._lock:
            self._require_owner()
            current = self._recovery
            if (type(verified) is not bool or not current or digest(drain_report) != current["report_sha256"]
                    or current["state"] not in ("SEALED_RECOVERY_READY", "RECOVERY_CAPTURING")
                    or current["state"] == "SEALED_RECOVERY_READY" and
                    (verified or recovery_token is not None or self._capture_in_progress)
                    or current["state"] == "RECOVERY_CAPTURING" and
                    (self._capture_in_progress != threading.get_ident() or current["token"] != recovery_token)
                    or not verified and receipt_sha256 is not None
                    or verified and not (isinstance(receipt_sha256, str) and re.fullmatch(r"[a-f0-9]{64}", receipt_sha256))):
                raise RuntimeError("invalid_recovery_finalization")
            if verified:
                self.assert_recovery_capture(drain_report, recovery_token)
            # Bytes have been verified, but a separate durable commit marker is
            # authoritative for availability. A crash here must never advertise
            # a recovery point merely because SS had staged it.
            current["state"] = "RECOVERY_STAGED" if verified else "RECOVERY_RETAINED"
            if verified:
                current["receipt_sha256"] = receipt_sha256
            try:
                self._persist_state_locked()
            except BaseException:
                current["state"] = "RECOVERY_RETAINED"
                current.pop("receipt_sha256", None)
                raise
            finally:
                self._capture_in_progress = None
            self._record_event("recovery_capture_finalized", current.copy())
            return self.status()

    # ------------------------------------------------------------------
    # Capture State Transitions (called by GEM Agent after QUIESCENT)
    # ------------------------------------------------------------------

    def begin_capture(self, epoch: str) -> dict[str, Any]:
        with self._lock:
            self.ledger.require()
            self._require_epoch(epoch, LifecycleState.QUIESCENT)
            if self._drain_thread or self._cancel_requested.is_set():
                raise RuntimeError("drain_not_committed")
            self.verify_topology()
            if self.mode != ManagedSessionMode.MANAGED:
                raise RuntimeError("Capture forbidden in maintenance mode")
            if self.state != LifecycleState.QUIESCENT or self.capture_epoch != epoch:
                raise RuntimeError(
                    f"Capture requires QUIESCENT matching epoch (state={self.state.value}, epoch={self.capture_epoch} vs {epoch})"
                )
            self._transition_locked(LifecycleState.CAPTURING)
            self._persist_state_locked()
            self._record_event("capture_started", {"epoch": epoch, "generation": self.generation})
            return self.status()

    def complete_capture(self, epoch: str, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            if not self._capture_in_progress or not snapshot_id:
                raise RuntimeError("capture_not_owned_by_agent")
            if self.state != LifecycleState.CAPTURING or self.capture_epoch != epoch:
                raise RuntimeError(f"Cannot complete capture (state={self.state.value}, epoch={self.capture_epoch})")
            if self._capture_in_progress and self._capture_in_progress != threading.get_ident():
                raise RuntimeError("foreign_capture_thread")
            self._require_epoch(epoch, LifecycleState.CAPTURING)
            self.verify_topology()
            self.last_snapshot_id = snapshot_id
            self._transition_locked(LifecycleState.CAPTURED)
            self._persist_state_locked()
            self._record_event("capture_completed", {"epoch": epoch, "snapshot_id": snapshot_id})
            return self.status()

    def fail_capture(self, epoch: str, reason: str) -> dict[str, Any]:
        with self._lock:
            if self._capture_in_progress and self._capture_in_progress != threading.get_ident():
                raise RuntimeError("foreign_capture_thread")
            self._require_epoch(epoch, LifecycleState.CAPTURING)
            self.drain_error = f"capture_failed:{reason}"
            if self.state in (LifecycleState.CAPTURING, LifecycleState.QUIESCENT):
                self._transition_locked(LifecycleState.DRAIN_FAILED)
                self._persist_state_locked()
            self._record_event("capture_failed", {"epoch": epoch, "reason": reason})
            return self.status()

    # ------------------------------------------------------------------
    # Dual Unix Socket IPC Servers (SO_PEERCRED enforced on every connection!)
    # ------------------------------------------------------------------

    def _start_ipc_servers(self) -> None:
        # 1. Privileged control socket (0o600, owned strictly by SS/control UID)
        if self.control_socket_path.exists():
            self.control_socket_path.unlink()
        ctrl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ctrl.bind(str(self.control_socket_path))
        self._control_paths[self.control_socket_path] = self.control_socket_path.lstat()
        os.chmod(self.control_socket_path, 0o600)
        ctrl.listen(32)
        ctrl.setblocking(False)
        self._control_server_sock = ctrl

        # 2. Unprivileged user admission socket (SSH gateway, D-Bus activator, user launches)
        if self.socket_path.exists():
            self.socket_path.unlink()
        usr = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        usr.bind(str(self.socket_path))
        self._control_paths[self.socket_path] = self.socket_path.lstat()
        if os.geteuid() == 0 and self._user_socket_gid is not None:
            os.chown(self.socket_path, 0, self._user_socket_gid)
        os.chmod(self.socket_path, self._user_socket_mode)
        usr.listen(64)
        usr.setblocking(False)
        self._user_server_sock = usr

        self._server_thread = threading.Thread(target=self._ipc_loop, name="ss-ipc", daemon=True)
        self._server_thread.start()

    def _ipc_loop(self) -> None:
        while not self._stop_event.is_set():
            sockets: list[tuple[socket.socket, bool]] = []
            if self._control_server_sock is not None:
                sockets.append((self._control_server_sock, True))
            if self._user_server_sock is not None:
                sockets.append((self._user_server_sock, False))
            if not sockets:
                break
            try:
                ready, _, _ = select.select([s for s, _ in sockets], [], [], 0.1)
            except (OSError, ValueError):
                break
            for s in ready:
                is_control = (s is self._control_server_sock)
                try:
                    conn, _ = s.accept()
                except OSError:
                    continue
                t = threading.Thread(target=self._handle_ipc_client, args=(conn, is_control), daemon=True)
                t.start()

    def _handle_ipc_client(self, conn: socket.socket, is_control_socket: bool) -> None:
        received_fds: list[int] = []
        try:
            conn.settimeout(5.0)
            peer_pid, peer_uid, peer_gid = get_peer_cred(conn)

            # Enforce strict SO_PEERCRED on control socket
            if is_control_socket and peer_uid != self._control_uid:
                conn.sendall((json.dumps({"admitted": False, "reason": "control_socket_peercred_denied"}) + "\n").encode("utf-8"))
                return

            msg_bytes, ancdata, _, _ = conn.recvmsg(65536, socket.CMSG_SPACE(3 * array.array("i").itemsize))
            for cmsg_level, cmsg_type, cmsg_data in ancdata:
                if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                    arr = array.array("i")
                    arr.frombytes(cmsg_data[: len(cmsg_data) - (len(cmsg_data) % arr.itemsize)])
                    received_fds.extend(arr)
            if not msg_bytes:
                return
            req = json.loads(msg_bytes.decode("utf-8").strip())
            op = req.get("op")

            if op == "status":
                st = self.status()
                if not is_control_socket:
                    # Redact internal unit/event details on unprivileged user socket
                    st = {
                        "state": st["state"],
                        "mode": st["mode"],
                        "generation": st["generation"],
                        "capture_epoch": st["capture_epoch"],
                    }
                if self.display_plan is not None:
                    from .desktop_video import video_status
                    with self._lock:
                        st["video"] = video_status(self)
                conn.sendall((json.dumps(st) + "\n").encode("utf-8"))
                return

            # Privileged control-plane operations strictly FORBIDDEN on user socket!
            if op in ("begin_finish_seal", "cancel_finish", "enter_maintenance", "start_new_generation"):
                if not is_control_socket:
                    self._record_rejection(f"ctrl:{op}", f"user_sock:uid={peer_uid}", "permission_denied_user_socket")
                    conn.sendall((json.dumps({"admitted": False, "reason": "permission_denied_user_socket"}) + "\n").encode("utf-8"))
                    return
                return self._control_command(req, op, conn)

            if op == "admit_desktop_exec" and not is_control_socket:
                reply = self._admit_desktop_exec(req, peer_pid=peer_pid, peer_uid=peer_uid)
                conn.sendall((json.dumps(reply) + "\n").encode())
                return

            if op == "admit_dbus_activation":
                resp = self._handle_dbus_activation(req, peer_pid=peer_pid, peer_uid=peer_uid)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            if op == "admit_ssh_channel":
                self._handle_ssh_channel(conn, req, received_fds, peer_pid=peer_pid, peer_uid=peer_uid, peer_gid=peer_gid)
                return

            if op == "admit_launch":
                resp = self._handle_admit_launch(req, is_control_socket=is_control_socket, peer_pid=peer_pid, peer_uid=peer_uid, peer_gid=peer_gid)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            conn.sendall((json.dumps({"admitted": False, "reason": f"unknown_op:{op}"}) + "\n").encode("utf-8"))
        except Exception as exc:
            try:
                conn.sendall((json.dumps({"admitted": False, "error": f"{type(exc).__name__}: {exc}"}) + "\n").encode("utf-8"))
            except OSError:
                pass
        finally:
            for fd in received_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def _control_command(self, req, op, conn):
        with self._lock:
            self._require_owner()
            if req.get("owner") != self.owner or req.get("generation") != self.generation:
                raise RuntimeError("stale_control_identity")
            if op == "begin_finish_seal":
                if not req.get("epoch_id"):
                    raise ValueError("missing_epoch")
                expected = (self.owner, self.generation)
            elif op == "cancel_finish":
                if not req.get("epoch_id"):
                    raise ValueError("missing_epoch")
                resp = self.cancel_finish(reason="ipc_cancel", epoch=req["epoch_id"])
            elif op == "enter_maintenance":
                resp = self.enter_maintenance_mode()
            else:
                resp = self.start_new_generation(reason="ipc_new_gen")
        if op == "begin_finish_seal":
            # Never keep the admission lock while draining an already started SAVE.
            resp = self.begin_finish_seal(epoch_id=req["epoch_id"], expected_identity=expected)
        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def _handle_admit_launch(
        self,
        req: dict[str, Any],
        *,
        is_control_socket: bool,
        peer_pid: int,
        peer_uid: int,
        peer_gid: int,
    ) -> dict[str, Any]:
        spec_d = req.get("spec")
        if not isinstance(spec_d, dict) or not spec_d.get("unit_id") or not isinstance(spec_d.get("argv"), list) or not spec_d["argv"]:
            return {"admitted": False, "reason": "invalid_launch_spec"}

        if is_control_socket:
            if req.get("owner") != self.owner or req.get("expected_generation") != self.generation:
                return {"admitted": False, "reason": "stale_control_identity"}
            uid = int(spec_d.get("uid", peer_uid))
            gid = int(spec_d.get("gid", peer_gid))
            phase = ShutdownPhase[spec_d.get("phase", "APPLICATIONS")]
            restart_policy = str(spec_d.get("restart_policy", "never"))
            kind = str(spec_d.get("kind", "application"))
        else:
            # UNPRIVILEGED USER SOCKET: NEVER trust client-supplied uid/gid/phase/restart_policy!
            req_uid = spec_d.get("uid")
            req_gid = spec_d.get("gid")
            if (req_uid is not None and int(req_uid) != peer_uid) or (req_gid is not None and int(req_gid) != peer_gid):
                self._record_rejection(str(spec_d["unit_id"]), f"user_sock:uid={peer_uid}", "privilege_escalation_denied")
                return {"admitted": False, "reason": "privilege_escalation_denied", "peer_uid": peer_uid, "peer_gid": peer_gid}
            if os.geteuid() == 0 and peer_uid == 0:
                # Even root shouldn't use user socket for privileged unit launches
                return {"admitted": False, "reason": "use_control_socket_for_root"}
            uid = peer_uid
            gid = peer_gid
            phase = ShutdownPhase.APPLICATIONS
            restart_policy = "never"
            kind = "application"

        spec = UnitSpec(
            unit_id=str(spec_d["unit_id"]),
            argv=[str(a) for a in spec_d["argv"]],
            uid=uid,
            gid=gid,
            phase=phase,
            restart_policy=restart_policy,
            env={str(k): str(v) for k, v in (spec_d.get("env") or {}).items()},
            cwd=spec_d.get("cwd"),
            kind=kind,
            start_new_session=bool(spec_d.get("start_new_session", False)),
        )
        try:
            inst = self.admit_and_spawn(
                spec,
                expected_generation=req.get("expected_generation"),
                source=f"{'ctrl' if is_control_socket else 'user'}_ipc:pid={peer_pid},uid={peer_uid}",
            )
            return {"admitted": True, "unit_id": inst.unit_id, "pid": inst.identity.pid, "uid": uid, "gid": gid, "generation": inst.generation}
        except AdmissionDeniedError as exc:
            return {"admitted": False, "reason": exc.reason, "state": exc.state.value, "generation": exc.generation}

    def _admit_desktop_exec(self, req, *, peer_pid, peer_uid):
        """Like D-Bus activation, authorize an existing descendant's in-place exec.
        No arguments, descriptors, credentials or new process cross this boundary.
        """
        with self._lock:
            desk = self.desktop_adapter
            gen = req.get("expected_generation")
            if (self.mode != ManagedSessionMode.MANAGED or self.state != LifecycleState.RUNNING
                    or self._seal_active or self._drain_thread or not getattr(desk, "desktop_exec", False)
                    or type(gen) is not int or gen != self.generation
                    or peer_uid != desk.uid or peer_uid == 0 or not self.is_unit_alive(desk._unit_id)):
                return {"admitted": False, "reason": "desktop_exec_closed"}
            ok, peer = is_verified_descendant(peer_pid, self.ss_pid)
            if not ok or not peer or peer.uid != peer_uid:
                return {"admitted": False, "reason": "foreign_desktop_exec"}
            self._effect_allowed()
            self._record_event("desktop_exec_admitted", dict(pid=peer_pid,
                               starttime=peer.starttime_ticks, generation=gen))
            return {"admitted": True, "peer_pid": peer_pid, "generation": gen}

    def _handle_dbus_activation(self, req: dict[str, Any], *, peer_pid: int, peer_uid: int) -> dict[str, Any]:
        service_name = str(req.get("service_name", ""))
        if not service_name:
            return {"admitted": False, "reason": "missing_service_name"}
        if self.dbus_adapter is None:
            self._record_rejection(f"dbus:{service_name}", f"dbus_spoof:pid={peer_pid},uid={peer_uid}", "dbus_adapter_not_configured")
            return {"admitted": False, "reason": "dbus_adapter_not_configured", "peer_pid": peer_pid}

        with self._lock:
            dbus_unit = self._units.get(self.dbus_adapter.unit_id)
            dbus_pid = dbus_unit.identity.pid if dbus_unit is not None else -1

        # NEVER trust client-supplied activator_pid! Authenticate kernel peer_pid is a genuine
        # descendant of the SS-owned dbus-daemon itself (and therefore of SS)!
        if dbus_pid <= 0:
            self._record_rejection(f"dbus:{service_name}", f"dbus_spoof:pid={peer_pid}", "dbus_daemon_not_running")
            return {"admitted": False, "reason": "dbus_daemon_not_running", "peer_pid": peer_pid}

        is_dbus_desc, desc_ident = is_verified_descendant(peer_pid, dbus_pid)
        if not is_dbus_desc or desc_ident is None:
            self._record_rejection(f"dbus:{service_name}", f"dbus_spoof:pid={peer_pid},uid={peer_uid}", "peer_not_dbus_descendant")
            return {"admitted": False, "reason": "peer_not_dbus_descendant", "peer_pid": peer_pid}

        if not self.dbus_adapter.is_registered_service(service_name):
            self._record_rejection(f"dbus:{service_name}", f"dbus_unregistered:pid={peer_pid}", "unregistered_dbus_service")
            return {"admitted": False, "reason": "unregistered_dbus_service"}

        with self._lock:
            if self.mode != ManagedSessionMode.MANAGED or self.state != LifecycleState.RUNNING:
                reason = f"dbus_activation_sealed:{self.state.value}"
                self._record_rejection(f"dbus:{service_name}", f"dbus_activator:pid={peer_pid}", reason)
                return {"admitted": False, "reason": reason, "state": self.state.value, "generation": self.generation}
            rec = {
                "service_name": service_name,
                "peer_pid": peer_pid,
                "peer_uid": peer_uid,
                "starttime_ticks": desc_ident.starttime_ticks,
                "generation": self.generation,
                "at": time.time(),
            }
            self._admitted_dbus_activations.append(rec)
            self._record_event("dbus_activation_admitted", rec)
            return {"admitted": True, "generation": self.generation, "peer_pid": peer_pid}

    def _handle_ssh_channel(
        self,
        conn: socket.socket,
        req: dict[str, Any],
        fds: list[int],
        *,
        peer_pid: int,
        peer_uid: int,
        peer_gid: int,
    ) -> None:
        # NEVER trust client-supplied uid/gid/argv! Enforce kernel SO_PEERCRED & server-side argv construction!
        req_uid = req.get("uid")
        req_gid = req.get("gid")
        if (req_uid is not None and int(req_uid) != peer_uid) or (req_gid is not None and int(req_gid) != peer_gid):
            self._record_rejection("ssh-spoof", f"ssh:uid={peer_uid}", "ssh_privilege_escalation_denied")
            conn.sendall((json.dumps({"admitted": False, "reason": "ssh_privilege_escalation_denied"}) + "\n").encode("utf-8"))
            return
        if os.geteuid() == 0 and peer_uid == 0:
            self._record_rejection("ssh-root-denied", "ssh:uid=0", "root_ssh_channel_forbidden_in_managed_mode")
            conn.sendall((json.dumps({"admitted": False, "reason": "root_ssh_channel_forbidden_in_managed_mode"}) + "\n").encode("utf-8"))
            return
        if len(fds) < 3:
            conn.sendall((json.dumps({"admitted": False, "reason": "missing_scm_rights_fds"}) + "\n").encode("utf-8"))
            return

        mode = str(req.get("mode", ""))
        command = str(req.get("command", ""))
        if mode == "sftp":
            argv = [_resolve_verified_sftp_server()]
        elif mode == "shell":
            try:
                shell = pwd.getpwuid(peer_uid).pw_shell or "/bin/bash"
            except KeyError:
                shell = "/bin/bash"
            argv = [shell, "-i"]
        elif mode == "scp":
            if not command.startswith("scp "):
                conn.sendall((json.dumps({"admitted": False, "reason": "invalid_scp_command"}) + "\n").encode("utf-8"))
                return
            argv = ["/bin/sh", "-c", command]
        elif mode == "exec":
            if not command:
                conn.sendall((json.dumps({"admitted": False, "reason": "empty_exec_command"}) + "\n").encode("utf-8"))
                return
            argv = ["/bin/sh", "-c", command]
        else:
            conn.sendall((json.dumps({"admitted": False, "reason": f"invalid_ssh_mode:{mode}"}) + "\n").encode("utf-8"))
            return

        # Allowlist safe environment variables from gateway
        allowed_env = ("HOME", "USER", "LOGNAME", "PATH", "TERM", "LANG", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
        raw_env = req.get("env") or {}
        clean_env = {k: str(raw_env[k]) for k in allowed_env if k in raw_env}

        unit_id = f"ssh-{mode}-{uuid.uuid4().hex[:8]}"
        spec = UnitSpec(
            unit_id=unit_id,
            argv=argv,
            uid=peer_uid,
            gid=peer_gid,
            phase=ShutdownPhase.APPLICATIONS,
            stop_protocol=StopProtocol.UNIT_SIGTERM,
            env=clean_env,
            cwd=req.get("cwd"),
            kind="ssh_worker",
            start_new_session=False,
            metadata={"ssh_mode": mode, "peer_pid": peer_pid, "peer_uid": peer_uid},
        )
        try:
            inst = self.admit_and_spawn(
                spec,
                stdin_fd=fds[0],
                stdout_fd=fds[1],
                stderr_fd=fds[2],
                source=f"ssh_gateway:{mode}:uid={peer_uid}",
            )
        except AdmissionDeniedError as exc:
            conn.sendall((json.dumps({
                "admitted": False,
                "reason": exc.reason,
                "state": exc.state.value,
                "generation": exc.generation,
            }) + "\n").encode("utf-8"))
            return

        done_ev = threading.Event()
        with self._lock:
            self._ssh_waiters[unit_id] = (conn, done_ev)
        conn.sendall((json.dumps({
            "admitted": True,
            "unit_id": unit_id,
            "worker_pid": inst.identity.pid,
            "uid": peer_uid,
            "gid": peer_gid,
            "generation": inst.generation,
        }) + "\n").encode("utf-8"))

        while not done_ev.wait(timeout=0.1):
            if self._stop_event.is_set():
                break
            if not self.is_unit_alive(unit_id):
                break
        with self._lock:
            self._ssh_waiters.pop(unit_id, None)
            self._poll_unit_locked(inst)
            rc = inst.exit_code if inst.exit_code is not None else 255
        try:
            conn.sendall((json.dumps({"event": "exited", "unit_id": unit_id, "exit_code": rc}) + "\n").encode("utf-8"))
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Background Reaper Loop (tracked units only; barriers own waitid(P_ALL))
    # ------------------------------------------------------------------

    def _start_reaper_loop(self) -> None:
        self._reaper_thread = threading.Thread(target=self._reaper_loop, name="ss-reaper", daemon=True)
        self._reaper_thread.start()

    def _reaper_loop(self) -> None:
        next_sample = time.monotonic()
        while not self._stop_event.wait(.02):
            with self._lock:
                if self._closed or self._reaper_paused.is_set() or self.ledger.error or self.ledger.boundary:
                    continue
                try:
                    for unit in list(self._pid_to_unit.values()):
                        self._poll_unit_locked(unit)
                    if time.monotonic() >= next_sample and (
                            self.state in (LifecycleState.RUNNING, LifecycleState.DRAINING)
                            or self.ledger.stage == "restore"):
                        self.ledger.sample()
                        next_sample = time.monotonic() + (.02 if self.ledger.active_commands else .1)
                except Exception as exc:
                    self.ledger.error = self.ledger.error or type(exc).__name__
                    self._lost_workload_ownership = True
                    self._record_event("wait_journal_failed", dict(reason=self.ledger.error))
                    self._persist_state_locked()
                    return

    def _poll_unit_locked(self, unit):
        pid = unit.identity.pid
        if self._pid_to_unit.get(pid) is unit:
            self.ledger.take(pid)

    def _mark_reaped_locked(self, event, launch):
        pid, exit_code = event["identity"]["pid"], event["exit_code"]
        u = self._pid_to_unit.pop(pid, None)
        if u is None:
            enrolled = self._cooperative.get(pid) or self._windows.get(pid)
            if enrolled:
                enrolled.exited_at, enrolled.exit_code = time.time(), exit_code
            if exit_code and not (enrolled and exit_code == -15 and enrolled.instance in self._permitted_term):
                failure = dict(pid=pid, exit_code=exit_code,
                               generation=launch["generation"] if launch else None,
                               wait_event=event["seq"], identity=event["identity"],
                               origin_ref=event["origin_ref"], observer=event["observer"])
                # A custom stop has an existing, durable per-instance obligation.
                instance = (self._pending_helpers[pid][1] if pid in self._pending_helpers else
                            enrolled.instance if enrolled else launch["instance"] if launch else uuid.uuid4().hex)
                if launch is None and enrolled is None and pid not in self._pending_helpers:
                    failure["obligation"] = "not_enrolled"
                self._exit_failures[instance] = failure
            return
        unit_id = u.unit_id
        if exit_code != 0 and not (exit_code == -15 and u.instance in self._permitted_term):
            self._exit_failures[u.instance] = dict(self._instance_row(u), exit_code=exit_code,
                                                  generation=launch["generation"], wait_event=event["seq"],
                                                  origin_ref=event["origin_ref"], observer=event["observer"])
        if self._units.get(unit_id) is not u:
            u.close_pidfd()
            return
        u.exited_at = time.time()
        u.exit_code = exit_code
        u.close_pidfd()
        self._record_event("unit_exited", {"instance": u.instance, "unit_id": unit_id, "pid": pid, "exit_code": exit_code, "generation": u.generation})
        waiter = self._ssh_waiters.get(unit_id)
        if waiter is not None:
            waiter[1].set()
        if exit_code != 0 and self.state == LifecycleState.RUNNING and u.generation == self.generation:
            self._schedule_restart_locked(u)

    # ------------------------------------------------------------------
    # Internal Helpers & Status
    # ------------------------------------------------------------------

    def _transition_locked(self, target: LifecycleState, *, allow_new_gen: bool = False) -> None:
        if self.state == target:
            return
        allowed = VALID_TRANSITIONS.get(self.state, set())
        if target not in allowed:
            raise RuntimeError(f"Illegal lifecycle transition {self.state.value} -> {target.value}")
        if target == LifecycleState.RUNNING and self.state in (
            LifecycleState.DRAINING,
            LifecycleState.QUIESCENT,
            LifecycleState.CAPTURED,
            LifecycleState.DRAIN_FAILED,
            LifecycleState.MAINTENANCE,
        ) and not allow_new_gen:
            raise RuntimeError("Transition back to RUNNING requires incrementing generation")
        self.state = target

    def _record_rejection(self, unit_id: str, source: str, reason: str) -> None:
        rec = {
            "unit_id": unit_id,
            "source": source,
            "reason": reason,
            "state": self.state.value,
            "generation": self.generation,
            "at": time.time(),
        }
        self._rejected_admissions.append(rec)
        self._record_event("admission_rejected", rec)

    def _record_event(self, kind: str, data: dict[str, Any]) -> None:
        self._events.append({"at": round(time.time(), 4), "kind": kind, **data})

    def _persist_state_locked(self) -> None:
        active_identities = [
            {
                "unit_id": u.unit_id,
                "generation": u.generation,
                "pid": u.identity.pid,
                "starttime_ticks": u.identity.starttime_ticks,
                "uid": u.identity.uid,
                "comm": u.identity.comm,
            }
            for u in self._units.values()
            if u.exited_at is None
        ]
        # Also snapshot live scoped descendants (e.g. double-fork daemons whose registered
        # parent already exited!) using /proc/<ss_pid>/task/*/children (NO global /proc scan).
        scoped_desc_identities = [
            {
                "unit_id": f"descendant:{d['comm']}:{d['pid']}",
                "generation": None,
                "pid": d["pid"],
                "starttime_ticks": d["starttime_ticks"],
                "uid": d["uid"],
                "comm": d["comm"],
            }
            for d in list_scoped_descendants(self.ss_pid)
            if d["state"] not in ("Z", "X")
        ]
        # Retain any still-tracked prior-generation identities until they exit
        if self._prior_generation_identities:
            active_identities = list(self._prior_generation_identities) + active_identities
        self._require_owner()
        payload = {
            "owner": self.owner,
            "environment": self.lease.environment,
            "ss_pid": self.ss_pid,
            "owner_identity": self._owner_identity(),
            "lost_workload_ownership": self._lost_workload_ownership,
            "failed_instances": self._exit_failures,
            "wait_ledger": self.ledger.state(),
            "shutdown_dispatched": self._shutdown_dispatched,
            "stop_obligations": self._stop_obligations,
            "state": self.state.value,
            "mode": self.mode.value,
            "generation": self.generation,
            "capture_epoch": self.capture_epoch,
            "drain_error": self.drain_error,
            "last_snapshot_id": self.last_snapshot_id,
            "in_flight_spawns": self._in_flight_spawns,
            "active_unit_identities": active_identities,
            "scoped_descendant_identities": scoped_desc_identities,
            "updated_at": time.time(),
        }
        if self._recovery is not None:
            payload["recovery"] = self._recovery
        # A durable snapshot is written both before and after each wait.
        # Avoid pretty-printing the growing ledger while holding the lock.
        atomic_write_json(self.state_file, payload, compact=True)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "owner": self.owner,
                "ss_pid": self.ss_pid,
                "is_subreaper": get_child_subreaper(),
                "state": self.state.value,
                "mode": self.mode.value,
                "generation": self.generation,
                "capture_epoch": self.capture_epoch,
                "drain_error": self.drain_error,
                "last_snapshot_id": self.last_snapshot_id,
                **({"recovery": dict(self._recovery)} if self._recovery is not None else {}),
                "failed_instances": sorted(self._exit_failures.keys() | self._stop_obligations.keys()),
                "recovered_from_crash": self._recovered_from_crash,
                "prior_generation_survivors": self._check_prior_generation_survivors_locked(),
                "in_flight_spawns": self._in_flight_spawns,
                "active_restart_tickets": len(self._restart_tickets),
                "active_user_timers": len(self._user_timers),
                "control_socket": str(self.control_socket_path),
                "user_socket": str(self.socket_path),
                "units": {uid: u.to_dict() for uid, u in self._units.items()},
                "admitted_dbus_activations": list(self._admitted_dbus_activations),
                "rejected_admissions": list(self._rejected_admissions),
                "desktop_adapter": self.desktop_adapter.manifest_info() if self.desktop_adapter else None,
                "coverage_manifest": self.coverage_manifest.to_dict(),
                "events": list(self._events[-100:]),
            }
