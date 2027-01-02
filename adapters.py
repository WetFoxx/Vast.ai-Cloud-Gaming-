"""Pluggable adapters for Desktop, D-Bus activation, Steam/Proton, and Wine prefixes.

Strictly adheres to docs/T02-R0-LIFECYCLE.md §2, §3, §4, §8:
- DesktopAdapter decouples Session Supervisor from Xfce vs the optional KDE Plasma 5.27 X11.
- WinePrefixRegistry tracks exact per-prefix runners; NEVER substitutes system Wine on Proton.
- Wine shutdown uses end-session, the native L3-qualified device-service stop, and wineserver wait.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from configparser import ConfigParser, Error as ConfigError
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import re
import shlex
import select
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Callable, TYPE_CHECKING

from .wine_scm import scm_receipt
from .runner_binding import (LOADERS, SERVER_NAMES, RunnerConflict, check_observation, family, observation_error,
                             process_prefix, proof, run_pinned, server_image, wine_role)
from .model import PrefixRecord, ShutdownPhase, StopProtocol, UnitSpec
from .process_tree import (
    list_scoped_descendants, wait_domain,
    read_process_fds_and_maps,
    read_scoped_proc_details_batch,
    read_proc_stat,
)

if TYPE_CHECKING:
    from .supervisor import SessionSupervisor


# ---------------------------------------------------------------------------
# Desktop Adapter Interface (§8 — Xfce or KDE Plasma 5.27 X11)
# ---------------------------------------------------------------------------

class DesktopAdapter(ABC):
    """Desktop-agnostic lifecycle contract required by Session Supervisor."""

    name: str = "abstract"
    version: str = "0.0"

    @abstractmethod
    def start(self, supervisor: "SessionSupervisor") -> list[str]:
        """Register and start desktop units under SS. Returns started unit_ids."""

    @abstractmethod
    def inhibit_new_session(self, supervisor: "SessionSupervisor") -> dict[str, Any]:
        """Prevent new GUI/desktop session launches during Seal."""

    @abstractmethod
    def request_logout(self, supervisor: "SessionSupervisor", timeout_s: float) -> dict[str, Any]:
        """Request graceful desktop logout and settings save (no SIGKILL)."""

    @abstractmethod
    def settings_flushed(self, supervisor: "SessionSupervisor") -> bool:
        """Verify desktop settings flush acknowledgment."""

    @abstractmethod
    def stopped(self, supervisor: "SessionSupervisor") -> bool:
        """Return True when all desktop-owned units have exited."""

    def manifest_info(self) -> dict[str, Any]:
        return {
            "adapter": self.name,
            "version": self.version,
            "topology": self.topology_description(),
        }

    def topology_description(self) -> list[str]:
        return []


class XfceDesktopAdapter(DesktopAdapter):
    """Adapter for existing Xfce4 X11 desktop in VastGame qualification image."""

    name = "xfce4-x11"
    version = "1.0-r0"

    def __init__(
        self,
        *,
        uid: int,
        gid: int,
        user_home: str,
        display: str = ":0",
        dbus_address: str = "",
        xdg_runtime_dir: str = "/run/user/1000",
    ) -> None:
        self.uid = uid
        self.gid = gid
        self.user_home = user_home
        self.display = display
        self.dbus_address = dbus_address
        self.xdg_runtime_dir = xdg_runtime_dir
        self._unit_id = "desktop-xfce4"
        self._inhibited = False
        self._logout_ack = False

    def _base_env(self) -> dict[str, str]:
        return {
            "HOME": self.user_home,
            "USER": "user",
            "LOGNAME": "user",
            "LANG": "C.UTF-8",
            "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/games",
            "DISPLAY": self.display,
            "XDG_RUNTIME_DIR": self.xdg_runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": self.dbus_address,
        }

    def topology_description(self) -> list[str]:
        return [self._unit_id]

    def start(self, supervisor: "SessionSupervisor") -> list[str]:
        self._inhibited = False
        self._logout_ack = False
        spec = UnitSpec(
            unit_id=self._unit_id,
            argv=["startxfce4"],
            uid=self.uid,
            gid=self.gid,
            phase=ShutdownPhase.DESKTOP_SERVICES,
            stop_protocol=StopProtocol.DESKTOP_ADAPTER,
            depends_on=["xorg", "dbus-session"],
            env=self._base_env(),
            restart_policy="never",  # Restart authority stays exclusively with SS if ever configured
            kind="desktop",
            start_new_session=True,
            stdout_path="/var/log/gem-r0-xfce.log",
            stderr_path="/var/log/gem-r0-xfce.log",
        )
        supervisor.admit_and_spawn(spec)
        return [self._unit_id]

    def inhibit_new_session(self, supervisor: "SessionSupervisor") -> dict[str, Any]:
        self._inhibited = True
        return {"inhibited": True, "adapter": self.name}

    def request_logout(self, supervisor: "SessionSupervisor", timeout_s: float) -> dict[str, Any]:
        env = self._base_env()
        # Exercise the live settings daemon, then require a fresh XML value on disk
        # after logout. Merely seeing startxfce4 disappear is insufficient.
        self.settings_proof = {}
        as_user = (dict(user=self.uid, group=self.gid, extra_groups=()) if os.geteuid() == 0 else {})
        marker = wait_domain.run(["/usr/bin/xfconf-query", "-c", "gem-r0", "-p", "/finish",
                                 "--create", "-t", "string", "-s", supervisor.capture_epoch],
                                env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, **as_user)
        if marker.returncode:
            return dict(rc=marker.returncode, stopped=False, error="settings_request_failed")
        rc = -1
        stderr = ""
        logout_bin = shutil.which("xfce4-session-logout")
        if logout_bin:
            def _drop() -> None:
                if os.geteuid() == 0:
                    os.setgid(self.gid)
                    os.setuid(self.uid)
            try:
                cp = wait_domain.run(
                    [logout_bin, "--logout", "--fast"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=min(timeout_s, 10.0),
                    preexec_fn=_drop if os.geteuid() == 0 else None,
                )
                rc = cp.returncode
                stderr = cp.stderr.strip()
            except Exception as exc:
                stderr = f"{type(exc).__name__}: {exc}"
        if rc == 0:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if self.stopped(supervisor):
                    self._logout_ack = True
                    return {"rc": rc, "stderr": stderr, "stopped": True}
                time.sleep(0.1)
        return {"rc": rc, "stderr": stderr, "stopped": False}

    def settings_flushed(self, supervisor: "SessionSupervisor") -> bool:
        if not (self._logout_ack and self.stopped(supervisor)):
            return False
        path = Path(self.user_home) / ".config/xfce4/xfconf/xfce-perchannel-xml/gem-r0.xml"
        data = path.read_bytes()
        doc = ET.fromstring(data)
        values = [p.get("value") for p in doc.findall("property") if p.get("name") == "finish"]
        if doc.get("name") != "gem-r0" or values != [supervisor.capture_epoch]:
            return False
        self.settings_proof = dict(channel="gem-r0", key="finish", value=values[0],
                                   file_sha256=hashlib.sha256(data).hexdigest())
        return True

    def stopped(self, supervisor: "SessionSupervisor") -> bool:
        return not supervisor.is_unit_alive(self._unit_id)


class SyntheticDesktopAdapter(DesktopAdapter):
    """Deterministic desktop adapter for local Linux qualification (L1/L2/L5/L6)."""

    name = "synthetic-desktop-r0"
    version = "1.0-local"

    def __init__(
        self,
        *,
        settings_file: Path,
        worker_script: Path,
        uid: int | None = None,
        gid: int | None = None,
        refuse_logout: bool = False,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.settings_file = settings_file
        self.worker_script = worker_script
        self.uid = os.getuid() if uid is None else uid
        self.gid = os.getgid() if gid is None else gid
        self.refuse_logout = refuse_logout
        self.env_extra = env_extra or {}
        self._unit_id = "desktop-synthetic"
        self._inhibited = False
        self._flushed = False

    def topology_description(self) -> list[str]:
        return [self._unit_id]

    def start(self, supervisor: "SessionSupervisor") -> list[str]:
        self._inhibited = False
        self._flushed = False
        env = os.environ.copy()
        env.update(self.env_extra)
        env["GEM_DESKTOP_SETTINGS_FILE"] = str(self.settings_file)
        env["GEM_DESKTOP_REFUSE"] = "1" if self.refuse_logout else "0"
        spec = UnitSpec(
            unit_id=self._unit_id,
            argv=["python3", str(self.worker_script)],
            uid=self.uid,
            gid=self.gid,
            phase=ShutdownPhase.DESKTOP_SERVICES,
            stop_protocol=StopProtocol.DESKTOP_ADAPTER,
            depends_on=[],
            env=env,
            restart_policy="never",
            kind="desktop",
        )
        supervisor.admit_and_spawn(spec)
        return [self._unit_id]

    def inhibit_new_session(self, supervisor: "SessionSupervisor") -> dict[str, Any]:
        self._inhibited = True
        return {"inhibited": True, "adapter": self.name}

    def request_logout(self, supervisor: "SessionSupervisor", timeout_s: float) -> dict[str, Any]:
        if self.refuse_logout:
            return {"stopped": False, "reason": "desktop_refused_logout"}
        supervisor.signal_unit(self._unit_id, 15)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.stopped(supervisor):
                self._flushed = self.settings_file.exists() and "SETTINGS_FLUSHED" in self.settings_file.read_text(errors="replace")
                return {"stopped": True, "settings_flushed": self._flushed, "rc": 0}
            time.sleep(0.03)
        return {"stopped": False, "reason": "desktop_logout_timeout"}

    def settings_flushed(self, supervisor: "SessionSupervisor") -> bool:
        return self._flushed and self.stopped(supervisor)

    def stopped(self, supervisor: "SessionSupervisor") -> bool:
        return not supervisor.is_unit_alive(self._unit_id)


# ---------------------------------------------------------------------------
# D-Bus Session + Activation Gate Adapter (§3, §4)
# ---------------------------------------------------------------------------

class DbusStartError(RuntimeError):
    """The supervisor did not observe a usable session bus."""


class DbusSessionAdapter:
    """SS-owned dbus-daemon --session with SS-gated explicit & implicit activation.

    During RUNNING:
      - dbus-daemon runs as an SS unit using a generated config whose <servicedir>
        routes service Exec= through `gem_r0_lifecycle.dbus_activator`.
      - Every explicit StartServiceByName AND implicit auto-activation calls SS
        over ss.sock BEFORE exec'ing the service binary.
    During DRAINING (Phase 1 Seal -> Phase 5):
      - Existing bus RPCs remain LIVE so desktop/portals can flush settings!
      - Any new explicit or implicit activation is atomically REJECTED by SS's
        serialized admission gate (and defense-in-depth SIGHUP config reload
        clears the active servicedir after Phase 5 seal).
      - In Phase 5, stopping dbus-daemon is NEVER treated as terminating its
        activated children: SS explicitly drains all activated descendants.
    """

    def __init__(
        self,
        *,
        runtime_dir: Path,
        ss_socket_path: Path,
        uid: int | None = None,
        gid: int | None = None,
        unit_id: str = "dbus-session",
        python_path: str | None = None,
        session_env: dict[str, str] | None = None,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.ss_socket_path = ss_socket_path
        self.uid = os.getuid() if uid is None else uid
        self.gid = os.getgid() if gid is None else gid
        self.unit_id = unit_id
        self.python_path = python_path or str(Path(__file__).resolve().parents[1])
        self.session_env = dict(session_env or {})
        self.socket_dir = runtime_dir / "socket"
        self.bus_socket = self.socket_dir / "session-bus.sock"
        self.bus_address = f"unix:path={self.bus_socket}"
        self.conf_path = runtime_dir / "dbus-session.conf"
        self.service_dir = runtime_dir / "dbus-services"
        self.empty_service_dir = runtime_dir / "dbus-services-sealed"
        self._services: dict[str, list[str]] = {}
        self._sealed = False

    def register_service_files(self, directories: list[Path], *, skip_wait_proxies=False) -> None:
        """Route eligible installed session services through the supervisor gate."""
        for directory in directories:
            for path in sorted(directory.glob("*.service")):
                try:
                    config = ConfigParser(interpolation=None)
                    config.read(path, encoding="utf-8")
                    service = config["D-BUS Service"]
                    name = service["Name"]
                    if name in self._services or not re.fullmatch(r"[A-Za-z_][\w.-]*\.[\w.-]+", name):
                        continue
                    argv = shlex.split(service["Exec"])
                    # These optional KDE bus proxies only wait for a future owner.
                    # In a headless profile the splash can remain disabled forever.
                    if skip_wait_proxies and argv[:1] == ["/usr/bin/plasma_waitforname"]:
                        continue
                except (ConfigError, KeyError, OSError, UnicodeError, ValueError):
                    continue
                # A bad installed entry is optional. Failure to publish a
                # valid one must not silently disable activation for the user.
                if argv:
                    self.register_service(name, argv)

    def _session_access(self, fd: int, mode: int) -> None:
        # The library agent keeps umask 077. Only the session group needs
        # access to these supervisor-owned inputs, never to the log or control.
        if self.uid != os.geteuid():
            os.fchown(fd, -1, self.gid)
        else:
            mode &= 0o700
        os.fchmod(fd, mode)

    def _service_dirs(self) -> None:
        for directory, mode in ((self.runtime_dir, 0o710), (self.service_dir, 0o750),
                                (self.empty_service_dir, 0o750)):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if st.st_uid != os.geteuid() or st.st_mode & 0o022:
                    raise PermissionError("unsafe D-Bus service directory")
                self._session_access(fd, mode)
            finally:
                os.close(fd)

    def _publish(self, path: Path, text: str, mode: int = 0o640) -> None:
        # Publish only a complete file, including on SIGHUP (Seal/reopen).
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
            try:
                pending.write(text.encode("utf-8"))
                pending.flush()
                self._session_access(pending.fileno(), mode)
                os.replace(pending.name, path)
            finally:
                Path(pending.name).unlink(missing_ok=True)

    def register_service(self, bus_name: str, real_argv: list[str]) -> Path:
        """Install an SS-gated .service file covering both explicit and implicit activation."""
        if not re.fullmatch(r"[A-Za-z_][\w.-]*\.[\w.-]+", bus_name):
            raise ValueError("invalid D-Bus service name")
        self._service_dirs()
        wrapper = self.runtime_dir / f"activate-{bus_name}.sh"
        quoted_args = " ".join(_sh_quote(a) for a in real_argv)
        self._publish(
            wrapper,
            "#!/bin/sh\n"
            f"export PYTHONPATH={_sh_quote(self.python_path)}\n"
            f"exec python3 -m gem_r0_lifecycle.dbus_activator "
            f"--ss-sock {_sh_quote(str(self.ss_socket_path))} "
            f"--service-name {_sh_quote(bus_name)} -- {quoted_args}\n",
            mode=0o750,
        )
        svc_file = self.service_dir / f"{bus_name}.service"
        self._publish(
            svc_file,
            "[D-BUS Service]\n"
            f"Name={bus_name}\n"
            f"Exec={wrapper}\n",
        )
        self._services[bus_name] = list(real_argv)
        return svc_file

    def is_registered_service(self, bus_name: str) -> bool:
        return bus_name in self._services

    def _write_conf(self, *, sealed: bool) -> None:
        self._service_dirs()
        sdir = self.empty_service_dir if sealed else self.service_dir
        conf = f"""<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>{self.bus_address}</listen>
  <servicedir>{sdir}</servicedir>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""
        self._publish(self.conf_path, conf)

    def start(self, supervisor: "SessionSupervisor") -> str:
        self._sealed = False
        self._write_conf(sealed=False)
        self.socket_dir.mkdir(exist_ok=True, mode=0o700)
        fd = os.open(self.socket_dir, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if os.geteuid() == 0:
                os.fchown(fd, self.uid, self.gid)
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
        if self.bus_socket.exists():
            self.bus_socket.unlink()
        dbus_bin = shutil.which("dbus-daemon") or "/usr/bin/dbus-daemon"
        spec = UnitSpec(
            unit_id=self.unit_id,
            argv=[dbus_bin, f"--config-file={self.conf_path}", "--nofork", "--nopidfile"],
            uid=self.uid,
            gid=self.gid,
            phase=ShutdownPhase.DESKTOP_SERVICES,
            stop_protocol=StopProtocol.DBUS_ADAPTER,
            depends_on=[],
            env={
                "HOME": os.environ.get("HOME", "/tmp"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                **self.session_env,
                "DBUS_SESSION_BUS_ADDRESS": self.bus_address,
            },
            restart_policy="never",
            kind="dbus",
            stdout_path=str(self.runtime_dir / "dbus-daemon.log"),
            stderr_path=str(self.runtime_dir / "dbus-daemon.log"),
        )
        supervisor.admit_and_spawn(spec)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.bus_socket.exists():
                return self.bus_address
            if not supervisor.is_unit_alive(self.unit_id):
                break
            time.sleep(0.02)
        raise DbusStartError(f"dbus-daemon socket unavailable at {self.bus_socket}; see {spec.stderr_path}")

    def seal_activation(self, supervisor: "SessionSupervisor") -> dict[str, Any]:
        """Seal new D-Bus activations while keeping existing RPCs live (Phase 1)."""
        self._sealed = True
        self._write_conf(sealed=True)
        # Reload dbus-daemon config via SIGHUP so dbus-daemon drops servicedir too
        reloaded = supervisor.signal_unit(self.unit_id, 1)  # SIGHUP
        return {"sealed": True, "sighup_reload_sent": reloaded}

    def reopen(self, supervisor):
        self._write_conf(sealed=False)
        if not supervisor.signal_unit(self.unit_id, 1):
            raise RuntimeError("bus_reopen_failed")
        self._sealed = False

    def stop_bus(self, supervisor: "SessionSupervisor", timeout_s: float = 5.0) -> dict[str, Any]:
        """Stop dbus-daemon in Phase 5 (after desktop logout & settings flush)."""
        if not supervisor.signal_unit(self.unit_id, 15):
            return {"bus_stopped": False}
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not supervisor.is_unit_alive(self.unit_id):
                return {"bus_stopped": True}
            time.sleep(0.03)
        return {"bus_stopped": False}


# ---------------------------------------------------------------------------
# Wine / Proton Prefix Registry & Shutdown Adapter (§2, §4)
# ---------------------------------------------------------------------------

def _wine_observations(supervisor_pid, pending):
    """Keep admission and parallel shutdown on the same scoped reader policy."""
    snapshot = {(d["pid"], d["starttime_ticks"]): d for d in list_scoped_descendants(supervisor_pid)
                if d["state"] not in ("Z", "X")}
    seen = set()
    for row in read_scoped_proc_details_batch(list(snapshot)):
        st = row["stat"]
        key = st["pid"], st["starttime_ticks"]
        if pending is not None:
            previous = snapshot[key].get("comm")
            if previous:
                row = dict(row, comm_samples=[previous, *row.get("comm_samples", ())])
            seen.add(key)
        role = wine_role(row)
        if pending is None or not pending.observe(row, role):
            yield row, role
    if pending is not None:
        pending.check_presence(seen)


class WinePrefixRegistry:
    """Tracks active Wine & Proton prefixes and their exact runners.

    Discovery combines:
      1. Explicit launch contracts registered via SS.
      2. Steam/Proton compatdata manifests (never substituting system Wine on Proton!).
      3. Scoped inspection of verified SS descendants (/proc/<pid>/environ & exe).
    """

    def __init__(self, default_user_home: str = "/home/user") -> None:
        self.default_user_home = default_user_home
        self._registered: dict[str, PrefixRecord] = {}

    def register(self, record: PrefixRecord) -> None:
        key = str(Path(record.prefix_path).resolve())
        previous = self._registered.get(key)
        if previous and (previous.runner_kind != record.runner_kind or
                         (previous.app_id and record.app_id and previous.app_id != record.app_id) or
                         previous.runner_binding_proven and record.runner_binding_proven and
                         family(previous.runner_bin_dir) != family(record.runner_bin_dir)):
            raise RunnerConflict("conflicting prefix registrations")
        if not (previous and previous.runner_binding_proven and not record.runner_binding_proven):
            self._registered[key] = record

    def clear(self) -> None:
        self._registered.clear()

    def list_registered(self) -> list[PrefixRecord]:
        return list(self._registered.values())

    def register_steam_compatdata(self, steam_root: Path, *,
                                  active_prefixes: set[str] | None = None) -> list[PrefixRecord]:
        """Scan Steam compatdata manifests & match each prefix ONLY to a PROVEN Proton runner.

        NEVER guesses an arbitrary Proton* folder when config_info does not prove
        the exact runner for that compatdata prefix: unproven bindings are recorded
        with runner_binding_proven=False so shutdown fails closed instead of running
        the wrong runner!
        """
        found: list[PrefixRecord] = []
        compat = steam_root / "steamapps" / "compatdata"
        if not compat.is_dir():
            return found
        for app_dir in sorted(compat.iterdir()):
            pfx = app_dir / "pfx"
            if not pfx.is_dir():
                continue
            if active_prefixes is not None and str(pfx.resolve()) not in active_prefixes:
                continue
            cfg_info = app_dir / "config_info"
            runner_bin_dir = self._resolve_proton_bin_dir(cfg_info)
            if runner_bin_dir is None:
                rec = PrefixRecord(
                    prefix_path=str(pfx.resolve()),
                    runner_kind="proton",
                    runner_bin_dir="",
                    wineboot_bin="",
                    wineserver_bin="",
                    wine_bin="",
                    source="steam_compatdata",
                    runner_binding_proven=False,
                    app_id=app_dir.name,
                    env_overrides={"STEAM_COMPAT_DATA_PATH": str(app_dir.resolve())},
                )
            else:
                rec = PrefixRecord(
                    prefix_path=str(pfx.resolve()),
                    runner_kind="proton",
                    runner_bin_dir=str(runner_bin_dir),
                    wineboot_bin=str(runner_bin_dir / "wineboot"),
                    wineserver_bin=str(runner_bin_dir / "wineserver"),
                    wine_bin=str(runner_bin_dir / "wine"),
                    source="steam_compatdata",
                    runner_binding_proven=True,
                    app_id=app_dir.name,
                    env_overrides={
                        "STEAM_COMPAT_DATA_PATH": str(app_dir.resolve()),
                        "STEAM_COMPAT_CLIENT_INSTALL_PATH": str(steam_root.resolve()),
                    },
                )
            self.register(rec)
            found.append(rec)
        return found

    @staticmethod
    def _resolve_proton_bin_dir(config_info: Path) -> Path | None:
        """Resolve exact Proton bin dir ONLY from explicit paths inside compatdata/<id>/config_info.

        No arbitrary globbing over steamapps/common/Proton*!
        """
        if not config_info.is_file():
            return None
        matches = set()
        for line in config_info.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or not line.startswith("/"):
                continue
            p = Path(line)
            for cand in (p, p.parent, p / "bin", p.parent / "bin", p / "files" / "bin", p / "dist" / "bin"):
                if (cand / "wineserver").exists():
                    matches.add(cand.resolve())
        if len(matches) > 1:
            raise RunnerConflict("ambiguous Steam runner metadata")
        return next(iter(matches), None)

    @staticmethod
    def _extract_runtime_env(env: dict[str, str]) -> dict[str, str]:
        """Preserve exact Wine/Proton runtime environment variables from active descendant."""
        keep_keys = (
            "HOME",
            "LD_LIBRARY_PATH",
            "STEAM_COMPAT_DATA_PATH",
            "STEAM_COMPAT_CLIENT_INSTALL_PATH",
            "STEAM_COMPAT_INSTALL_PATH",
            "STEAM_COMPAT_TOOL_PATHS",
            "WINEARCH",
            "WINEESYNC",
            "WINEFSYNC",
            "WINEDLLOVERRIDES",
            "WINELOADER",
            "WINESERVER",
            "WINE",
            "DXVK_STATE_CACHE_PATH",
            "VKD3D_SHADER_CACHE_PATH",
        )
        preserved = {k: env[k] for k in keep_keys if k in env}
        for k, v in env.items():
            if k.startswith("PROTON_"):
                preserved[k] = v
        return preserved

    def discover_from_ss_descendants(self, supervisor_pid: int, *, active_only: bool = False,
                                     steam_root: Path | None = None, pending=None) -> list[PrefixRecord]:
        """Resolve active prefixes and metadata from the same scoped process sample."""
        witnesses, hints = [], []
        for details, role in _wine_observations(supervisor_pid, pending):
            if role is None:
                continue
            if not details["env_read"]:
                if details.get("reader_timeout"):
                    raise observation_error("scoped process reader timed out", details, role)
                raise observation_error("unreadable prefix environment", details, role)
            prefix = process_prefix(details["env"], self.default_user_home)
            (hints if role == "hint" else witnesses).append((prefix, role, details))

        active = {prefix for prefix, _, _ in witnesses}
        if steam_root is not None and active:
            self.register_steam_compatdata(steam_root, active_prefixes=active)
        discovered = {key: replace(rec, env_overrides=dict(rec.env_overrides))
                      for key, rec in self._registered.items()}
        # Use the live server's environment first. Never merge helper variables
        # into the shutdown command, even when the helper was observed first.
        witnesses.sort(key=lambda item: item[1] != "server")
        app_ids = {}
        for norm_prefix, role, details in witnesses + hints:
            if norm_prefix not in active:
                continue
            desc, exe, env = details["stat"], details["exe"], details["env"]
            registered = discovered.get(norm_prefix)
            is_server = role == "server"
            if is_server:
                exe, env = server_image(details, registered)
            steam = ("STEAM_COMPAT_DATA_PATH" in env or "STEAM_COMPAT_TOOL_PATHS" in env
                     or (registered and registered.runner_kind == "proton"))
            runner_kind = "proton" if steam or (role != "hint" and "proton" in exe.lower()) else "wine"
            runner_bin_dir, proven = (("", False) if role == "hint"
                                      else self._detect_runner_bin_dir(exe, env, runner_kind))
            app_id = check_observation(registered, norm_prefix, runner_kind, runner_bin_dir,
                                       proven, env, exe, desc)
            # Even a server without an AppID must not hide contradictory clients.
            if app_id and app_ids.setdefault(norm_prefix, app_id) != app_id:
                raise RunnerConflict("conflicting app identity")
            if role == "hint":
                continue
            runtime_env = self._extract_runtime_env(env)

            if norm_prefix not in discovered:
                discovered[norm_prefix] = PrefixRecord(
                    prefix_path=norm_prefix,
                    runner_kind=runner_kind,
                    runner_bin_dir=runner_bin_dir,
                    wineboot_bin=str(Path(runner_bin_dir) / "wineboot") if runner_bin_dir else "",
                    wineserver_bin=str(Path(runner_bin_dir) / "wineserver") if runner_bin_dir else "",
                    wine_bin=str(Path(runner_bin_dir) / "wine") if runner_bin_dir else "",
                    source="descendant_discovery",
                    runner_binding_proven=proven,
                    app_id=app_id,
                    server_pid=desc["pid"] if is_server else None,
                    server_starttime=desc["starttime_ticks"] if is_server else None,
                    env_overrides=runtime_env,
                )
            else:
                rec = discovered[norm_prefix]
                # Only compatible witnesses may refine an incomplete record.
                if app_id and not rec.app_id:
                    rec.app_id = app_id
                if rec.server_pid is None or is_server:
                    rec.env_overrides.update(runtime_env)
                if proven and runner_bin_dir and (not rec.runner_binding_proven or is_server):
                    if rec.runner_kind != "proton":
                        rec.runner_kind = runner_kind
                    rec.runner_bin_dir = runner_bin_dir
                    rec.wineboot_bin = str(Path(runner_bin_dir) / "wineboot")
                    rec.wineserver_bin = str(Path(runner_bin_dir) / "wineserver")
                    rec.wine_bin = str(Path(runner_bin_dir) / "wine")
                    rec.runner_binding_proven = True
                if is_server:
                    rec.runner_binding_proven = proven
                    rec.server_pid = desc["pid"]
                    rec.server_starttime = desc["starttime_ticks"]

            if is_server:
                rec = discovered[norm_prefix]
                rec.server_file = tuple(details["exe_identity"])

        for key in active:
            rec = discovered[key]
            rec.tool_files = proof(rec)
        return [rec for key, rec in discovered.items() if not active_only or key in active]

    @staticmethod
    def _detect_runner_bin_dir(exe: str, env: dict[str, str], runner_kind: str) -> tuple[str, bool]:
        # 1. Exact binary directory from running wineserver/wine exe.
        if Path(exe).name in SERVER_NAMES | LOADERS:
            p = Path(exe).parent
            if (p / "wineserver").exists() or (p / "wineserver64").exists():
                return str(p.resolve()), True
            if str(p) == "/usr/lib/wine" and runner_kind == "wine":
                return "/usr/bin", True
        # 2. An explicit absolute runner path (never resolve it via the agent's PATH).
        for env_key in ("WINESERVER", "WINELOADER", "WINE"):
            p = Path(env.get(env_key, ""))
            if p.is_absolute() and p.is_file() and (p.parent / "wineserver").is_file():
                return str(p.parent.resolve()), True
        # 3. Explicit STEAM_COMPAT_TOOL_PATHS from the running Proton process itself
        for tool_path in env.get("STEAM_COMPAT_TOOL_PATHS", "").split(":"):
            if not tool_path:
                continue
            for sub in ("files/bin", "dist/bin", "bin"):
                cand = Path(tool_path) / sub
                if (cand / "wineserver").exists():
                    return str(cand.resolve()), True
        return "", False


class WineShutdownAdapter:
    """Wine-aware shutdown handshake.

    Protocol:
      1. NEVER calls system wineboot on a Proton compatdata prefix.
      2. NEVER sends simultaneous raw POSIX SIGTERM to wineserver and winedevice.exe.
      3. Requests Windows end-session with the exact runner, then waits for its server.
         Integrated sessions stop the server's device services via the packaged SCM helper.
      4. Verifies ZERO remaining SS descendants for this prefix; if any survive
         (e.g. winedevice.exe), collects scoped PID/FD/maps diagnostics and returns
         passed=False (triggering DRAIN_FAILED — never SIGKILL or whitelist!).
    """

    def __init__(
        self, log_dir: Path, uid: int | None = None, gid: int | None = None,
        *, scm_helper: Path | None = None,
    ) -> None:
        self.log_dir = log_dir
        self.uid = os.getuid() if uid is None else uid
        self.gid = os.getgid() if gid is None else gid
        self.scm_helper = scm_helper
        self.command_runner = None

    def preflight(self, prefix):
        current = proof(prefix, native=self.scm_helper is not None)
        if prefix.tool_files and current != prefix.tool_files:
            raise RunnerConflict("runner changed since discovery")
        if not prefix.tool_files:
            prefix.tool_files = current
        if prefix.server_pid:
            live = read_scoped_proc_details_batch([(prefix.server_pid, prefix.server_starttime)])
            if len(live) == 1 and live[0].get("reader_timeout"):
                raise observation_error("scoped process reader timed out", live[0], "bound_server")
            if (len(live) != 1 or not prefix.server_file
                    or (live[0]["stat"]["pid"], live[0]["stat"]["starttime_ticks"])
                       != (prefix.server_pid, prefix.server_starttime)
                    or tuple(live[0].get("exe_identity") or ()) != prefix.server_file):
                raise RunnerConflict("live server identity changed")
            row = live[0]
            if wine_role(row) != "server":
                raise RunnerConflict("live server role changed")
            if not row["env_read"]:
                raise observation_error("unreadable bound server environment", row, "bound_server")
            exe, env = server_image(row, prefix)
            if (any(env.get(k) for k in ("WINEPREFIX", "STEAM_COMPAT_DATA_PATH", "HOME"))
                    and process_prefix(env, "/home/user") != prefix.prefix_path):
                raise RunnerConflict("live server prefix changed")
            check_observation(prefix, prefix.prefix_path, prefix.runner_kind, prefix.runner_bin_dir,
                              True, env, exe, row["stat"])
        elif self.scm_helper is not None:
            raise RunnerConflict("native shutdown requires a live server")

    def shutdown_prefix(
        self,
        prefix: PrefixRecord,
        supervisor_pid: int,
        *,
        timeout_s: float = 20.0,
        display: str = "",
    ) -> dict[str, Any]:
        res, wait = self.prepare_shutdown(prefix, supervisor_pid, timeout_s=timeout_s, display=display)
        if wait is not None and wait():
            self.verify_shutdown(prefix, supervisor_pid, res)
        return res

    def prepare_shutdown(
        self,
        prefix: PrefixRecord,
        supervisor_pid: int,
        *,
        timeout_s: float = 20.0,
        display: str = "",
        pending=None,
    ) -> tuple[dict[str, Any], Callable[[], bool] | None]:
        """Run end-session and SCM. Defer the pinned wait until every prefix is ready."""
        self.log_dir.mkdir(parents=True, exist_ok=True)
        res: dict[str, Any] = {
            "prefix_path": prefix.prefix_path,
            "runner_kind": prefix.runner_kind,
            "runner_bin_dir": prefix.runner_bin_dir,
            "source": prefix.source,
            "protocol_status": "scm_end_session" if self.scm_helper is not None else "fixture_without_scm",
            "steps": [],
            "passed": False,
        }
        # Safety invariant 1: Refuse unproven runner binding (never guess arbitrary Proton*!)
        if not prefix.runner_binding_proven or not prefix.runner_bin_dir:
            res["error"] = "unproven_proton_runner_binding" if prefix.runner_kind == "proton" else "unproven_wine_runner_binding"
            return res, None
        try:
            self.preflight(prefix)
        except (RunnerConflict, OSError) as exc:
            res["error"] = str(exc)
            return res, None
        res["tool_files"] = prefix.tool_files
        res["server_identity"] = [prefix.server_pid, prefix.server_starttime, prefix.server_file]

        env = os.environ.copy()
        env.update(prefix.env_overrides)
        env["WINEPREFIX"] = prefix.prefix_path
        env["WINEDEBUG"] = "-all"
        env["DISPLAY"] = display
        # The launcher must not allow stale overrides from a wrapper or from
        # the supervisor's environment to dispatch to a different toolchain.
        env.update(WINESERVER=prefix.wineserver_bin, WINELOADER=prefix.wine_bin, WINE=prefix.wine_bin)
        if prefix.runner_bin_dir:
            env["PATH"] = f"{prefix.runner_bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
            # Preserve Proton lib paths if present alongside files/bin
            runner_lib = Path(prefix.runner_bin_dir).parent / "lib"
            runner_lib64 = Path(prefix.runner_bin_dir).parent / "lib64"
            extra_libs = [str(p) for p in (runner_lib64, runner_lib) if p.is_dir()]
            if extra_libs:
                cur_ld = env.get("LD_LIBRARY_PATH", "")
                joined = ":".join(extra_libs)
                if joined not in cur_ld:
                    env["LD_LIBRARY_PATH"] = f"{joined}:{cur_ld}" if cur_ld else joined

        identity = ({"user": self.uid, "group": self.gid, "extra_groups": ()}
                    if os.geteuid() == 0 else {})

        # Steam prefixes all end in "pfx". Keep independent evidence for concurrent drains.
        tag = hashlib.sha256(os.fsencode(prefix.prefix_path)).hexdigest()[:16]
        def dispatch(argv, **kwargs):
            if self.command_runner is None:
                return wait_domain.run(argv, **kwargs)
            return self.command_runner(argv, stage="phase4", runner=prefix.runner_kind,
                                       prefix=prefix.prefix_path, **kwargs)

        def scm(action: str) -> bool:
            loader = prefix.tool_files.get("wine64", [prefix.wine_bin])[0]
            request = uuid.uuid4().hex
            command = [loader, str(self.scm_helper), request, action]
            started = time.monotonic()
            log = self.log_dir / f"scm-{tag}-{action}.log"
            with log.open("wb") as output:
                result = run_pinned(prefix, command, dispatch=dispatch,
                                        env=dict(env, WINE=loader, WINELOADER=loader), stdin=subprocess.DEVNULL,
                                        stdout=output, stderr=subprocess.STDOUT, timeout=24,
                                        **identity)
            with log.open("rb") as stream:
                proof = scm_receipt(stream.read(1024 * 1024 + 1), request, action)
            res["steps"].append({"cmd": command, "rc": result.returncode, "log": str(log),
                                 "receipt": proof, "seconds": round(time.monotonic() - started, 3)})
            if type(result.returncode) is not int or result.returncode != 0 or not proof["complete"]:
                return False
            return action == "list" or proof["devices"] == res["steps"][-2]["receipt"]["devices"]

        def observe(label: str) -> bool:
            rows = [
                {k: v for k, v in p.items() if k != "fds_and_maps"}
                for p in self._prefix_ss_descendants(supervisor_pid, prefix.prefix_path, pending=pending)]
            res.setdefault("process_observations", {})[label] = rows
            return self._has_bound_server(prefix, rows)

        observe("before_end_session")
        # Wine 9's -s suppresses startup in this invocation. Separate -e and
        # -s calls do not combine end-session with suppression of startup.
        if self._prefix_ss_descendants(supervisor_pid, prefix.prefix_path, pending=pending):
            out_log = self.log_dir / f"wineboot-{tag}-end-session.log"
            t0 = time.monotonic()
            cmd = [prefix.wineboot_bin, "-e", "-s"]
            if ("wineboot" not in prefix.tool_files
                    or Path(prefix.wineboot_bin).resolve().name == "wineapploader"):
                cmd = [prefix.wine_bin, "wineboot", "-e", "-s"]
            try:
                with out_log.open("wb") as f_out:
                    cp = run_pinned(prefix, cmd, dispatch=dispatch,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=f_out,
                        stderr=subprocess.STDOUT,
                        timeout=min(timeout_s / 2.0, 12.0),
                        **identity,
                    )
                res["steps"].append({
                    "cmd": cmd,
                    "rc": cp.returncode,
                    "seconds": round(time.monotonic() - t0, 3),
                })
            except Exception as exc:
                res["steps"].append({
                    "cmd": cmd,
                    "error": f"{type(exc).__name__}: {exc}",
                    "seconds": round(time.monotonic() - t0, 3),
                })

        live_server = observe("after_end_session")
        if self.scm_helper is not None and live_server:
            try:
                if any(step.get("rc") != 0 for step in res["steps"]) or not scm("list") or not scm("stop-device"):
                    res["error"] = "wine_scm_shutdown_failed"
                    res["survivors"] = self._prefix_ss_descendants(supervisor_pid, prefix.prefix_path, pending=pending)
                    return res, None
                observe("after_scm_stop")
            except (OSError, RunnerConflict, subprocess.TimeoutExpired) as exc:
                res["error"] = f"wine_scm_shutdown_failed:{exc}"
                res["survivors"] = self._prefix_ss_descendants(supervisor_pid, prefix.prefix_path, pending=pending)
                return res, None

        # Step 2: Wait for wineserver to flush registry and exit cleanly (`wineserver -w`)
        if any(step.get("rc") != 0 for step in res["steps"]) or not res["steps"]:
            res.update(passed=False, error="wine_shutdown_command_failed")
            return res, None
        if not Path(prefix.wineserver_bin).exists():
            res.update(passed=False, error="wineserver_missing")
            return res, None

        def wait_for_server() -> bool:
            """True means the command exited. Its status must still pass verification."""
            ws_log = self.log_dir / f"wineserver-wait-{tag}.log"
            t0 = time.monotonic()
            try:
                with ws_log.open("wb") as f_out:
                    cp = run_pinned(prefix, [prefix.wineserver_bin, "-w"], dispatch=dispatch,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=f_out,
                        stderr=subprocess.STDOUT,
                        # The L3 control measured about 62 s for the server's
                        # configured 60 s idle persistence after SCM completed.
                        timeout=max(timeout_s, 75.0) if self.scm_helper is not None else timeout_s,
                        **identity,
                    )
                res["steps"].append({
                    "cmd": [prefix.wineserver_bin, "-w"],
                    "rc": cp.returncode,
                    "seconds": round(time.monotonic() - t0, 3),
                })
                if type(cp.returncode) is int:
                    return True
            except Exception as exc:
                res["steps"].append({
                    "cmd": [prefix.wineserver_bin, "-w"],
                    "error": f"{type(exc).__name__}: {exc}",
                    "seconds": round(time.monotonic() - t0, 3),
                })

            res["error"] = "wineserver_wait_incomplete"
            return False

        return res, wait_for_server

    def verify_shutdown(self, prefix: PrefixRecord, supervisor_pid: int, res: dict[str, Any], *, pending=None) -> None:
        """Check survivors only after all wait commands have returned."""
        # Step 3: Verify ZERO remaining SS descendants belong to this prefix
        survivors = self._prefix_ss_descendants(supervisor_pid, prefix.prefix_path, pending=pending)
        self._has_bound_server(prefix, survivors)
        res["survivors"] = survivors
        if survivors:
            res["error"] = f"wine_prefix_survivors_after_shutdown:{len(survivors)}"
            res["passed"] = False
        elif (not res["steps"] or res["steps"][-1]["cmd"] != [prefix.wineserver_bin, "-w"]
              or any(step.get("rc") != 0 for step in res["steps"])):
            res["error"] = "wine_shutdown_command_failed"
        else:
            res["passed"] = True

    def _has_bound_server(self, prefix, rows):
        found = False
        for row in rows:
            if row.get("role") != "server":
                if prefix.server_pid and row["pid"] == prefix.server_pid:
                    raise RunnerConflict("live server role changed")
                continue
            if (found or not prefix.server_file or row["pid"] != prefix.server_pid
                    or row["starttime_ticks"] != prefix.server_starttime
                    or tuple(row.get("exe_identity") or ()) != tuple(prefix.server_file)):
                raise RunnerConflict("inconsistent live server role")
            found = True
        if not found and prefix.server_pid and not self._confirmed_departure(
                dict(pid=prefix.server_pid, starttime_ticks=prefix.server_starttime)):
            # A live process cannot disappear from the prefix by exec or
            # a change of environment. A departure still needs its wait.
            raise RunnerConflict("live server role changed")
        return found

    @staticmethod
    def _confirmed_departure(desc):
        # A pidfd can witness departure without consuming the exit status.
        # This is NOT a successful client acknowledgement. P7 must still reap.
        try:
            fd = os.pidfd_open(desc["pid"])
        except ProcessLookupError:
            return True
        except (OSError, AttributeError):
            return False
        try:
            now = read_proc_stat(desc["pid"])
            if now and (now["starttime_ticks"] != desc["starttime_ticks"] or now["state"] in ("Z", "X")):
                return True
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            return any(mask & select.POLLIN for _, mask in poller.poll(20))
        finally:
            os.close(fd)

    def _prefix_ss_descendants(self, supervisor_pid: int, prefix_path: str, *, pending=None) -> list[dict[str, Any]]:
        norm = str(Path(prefix_path).resolve())
        survivors: list[dict[str, Any]] = []
        for details, role in _wine_observations(supervisor_pid, pending):
            desc = details["stat"]
            if role not in ("server", "client", "unreadable"):
                continue
            env = details["env"]
            if not details["env_read"]:
                # A sibling prefix can exit during this batch. Only a proven
                # disappearance may suppress an unreadable live environment.
                if self._confirmed_departure(desc):
                    continue
                if details.get("reader_timeout"):
                    raise RunnerConflict("scoped process reader timed out")
                raise RuntimeError(f"unable to inspect live Wine process at PID {desc['pid']} "
                                   f"starttime={desc['starttime_ticks']} errno={details.get('env_errno')}")
            if process_prefix(env, "/home/user") == norm:
                survivors.append({
                    "pid": desc["pid"],
                    "starttime_ticks": desc["starttime_ticks"],
                    "ppid": desc["ppid"],
                    "state": desc["state"],
                    "comm": desc["comm"],
                    "role": role,
                    "mount_namespace_different": details.get("mount_namespace_different") is True,
                    "exe": details["exe"],
                    "exe_identity": details["exe_identity"],
                    "cmdline": details["cmdline"],
                    "fds_and_maps": read_process_fds_and_maps(desc["pid"]),
                })
        return survivors


# ---------------------------------------------------------------------------
# Steam Adapter (§2, §4)
# ---------------------------------------------------------------------------

class SteamAdapter:
    """Single SS unit owner for Steam (replaces detached entrypoint auto-start)."""

    unit_id = "steam-client"

    def __init__(
        self,
        *,
        uid: int,
        gid: int,
        user_home: str,
        display: str = ":0",
        dbus_address: str = "",
        xdg_runtime_dir: str = "/run/user/1000",
        steam_bin: str = "/usr/bin/steam",
    ) -> None:
        self.uid = uid
        self.gid = gid
        self.user_home = user_home
        self.display = display
        self.dbus_address = dbus_address
        self.xdg_runtime_dir = xdg_runtime_dir
        self.steam_bin = steam_bin

    def _env(self) -> dict[str, str]:
        return {
            "HOME": self.user_home,
            "USER": "user",
            "LOGNAME": "user",
            "LANG": "C.UTF-8",
            "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/games",
            "DISPLAY": self.display,
            "XDG_RUNTIME_DIR": self.xdg_runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": self.dbus_address,
        }

    def start(self, supervisor: "SessionSupervisor") -> str:
        spec = UnitSpec(
            unit_id=self.unit_id,
            argv=[self.steam_bin],
            uid=self.uid,
            gid=self.gid,
            phase=ShutdownPhase.STEAM_PROTON,
            stop_protocol=StopProtocol.STEAM_SHUTDOWN,
            depends_on=[supervisor.desktop_adapter._unit_id, "dbus-session", "xorg"],
            env=self._env(),
            restart_policy="never",
            kind="steam",
            start_new_session=True,
            stdout_path="/var/log/gem-r0-steam.log",
            stderr_path="/var/log/gem-r0-steam.log",
        )
        supervisor.admit_and_spawn(spec)
        return self.unit_id

    def request_shutdown(self, supervisor: "SessionSupervisor", timeout_s: float = 20.0) -> dict[str, Any]:
        if not supervisor.is_unit_alive(self.unit_id):
            return {"stopped": False, "already_stopped": True, "error": "missing_steam_ack"}
        def _drop() -> None:
            if os.geteuid() == 0:
                os.setgid(self.gid)
                os.setuid(self.uid)
        rc = -1
        err = ""
        try:
            cp = wait_domain.run(
                [self.steam_bin, "-shutdown"],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=min(timeout_s, 15.0),
                preexec_fn=_drop if os.geteuid() == 0 else None,
            )
            rc = cp.returncode
            err = cp.stderr.strip()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"

        if rc != 0:
            return dict(stopped=False, shutdown_rc=rc, error="steam_shutdown_refused")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not supervisor.is_unit_alive(self.unit_id):
                return {"stopped": True, "shutdown_rc": rc, "stderr": err}
            time.sleep(0.15)
        return {"stopped": False, "shutdown_rc": rc, "stderr": err, "error": "steam_shutdown_timeout"}


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"
