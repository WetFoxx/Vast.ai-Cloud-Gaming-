"""Isolated checks for Desktop profile boundaries. No accounts or network."""
import hashlib
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from gem_r0_lifecycle import plasma, windows
from gem_r0_lifecycle.adapters import SteamAdapter
from gem_r0_lifecycle.model import LifecycleState, ManagedSessionMode
from gem_r0_lifecycle.supervisor import SessionSupervisor
from tests.qualification.r0.r0_lifecycle_validator import _verify_desktop_settings

OPEN = Path(__file__).resolve().parents[2] / "docker/gem-plasma/open.py"


class Plasma(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.kde = plasma.KdePlasma527Adapter(uid=os.getuid(), gid=os.getgid(),
            user_home=str(self.home), display=":77", dbus_address="test", xdg_runtime_dir=str(self.home))
        self.ss = SimpleNamespace(is_unit_alive=lambda k: False, capture_epoch="new", desktop_adapter=self.kde)

    def test_epoch_and_coverage(self):
        p = self.home / plasma.SETTINGS
        p.parent.mkdir()
        self.kde._containment = "1"
        p.write_text("[Containments][1][VastGame]\nFinishEpoch=new\n")
        self.assertFalse(self.kde.settings_flushed(self.ss))
        self.kde._logout_ack = True
        self.assertTrue(self.kde.settings_flushed(self.ss))
        source = {"/home/user/" + plasma.SETTINGS: dict(type="file", sha256=hashlib.sha256(p.read_bytes()).hexdigest())}
        cov = dict(desktop_adapter_name=self.kde.name, desktop_adapter_version=self.kde.version)
        stages = {"1_seal": dict(epoch="new", desktop_inhibit=dict(adapter=self.kde.name)),
                  "5_desktop_services": dict(desktop_adapter=dict(settings_proof=self.kde.settings_proof))}
        _verify_desktop_settings(cov, source, stages)
        for key in ("channel", "key", "value", "file_sha256", "containment"):
            with patch.dict(self.kde.settings_proof, {key:"wrong"}), self.assertRaises(ValueError):
                _verify_desktop_settings(cov, source, stages)
        with patch.dict(cov, desktop_adapter_name="xfce4-x11"), self.assertRaises(ValueError):
            _verify_desktop_settings(cov, source, stages)
        for content in ("FinishEpoch=old", "FinishEpoch=new\nFinishEpoch=new", "[Other]\nFinishEpoch=new"):
            p.write_text("[Containments][1][VastGame]\n" + content)
            self.assertFalse(self.kde.settings_flushed(self.ss))

    def test_steam_dependency(self):
        self.ss.admit_and_spawn = Mock()
        SteamAdapter(uid=1000, gid=100, user_home="/home/user").start(self.ss)
        spec, = self.ss.admit_and_spawn.call_args.args
        self.assertEqual(spec.depends_on, ["desktop-plasma", "dbus-session", "xorg"])

    def test_exec_needs_live_generation_and_real_peer(self):
        self.kde.uid = 1000
        ss = self.ss
        ss._lock = threading.RLock()
        ss.ss_pid, ss.generation, ss._drain_thread, ss._seal_active = 1, 21, None, False
        ss.mode, ss.state = ManagedSessionMode.MANAGED, LifecycleState.RUNNING
        ss.is_unit_alive = lambda k: True
        ss._record_event, ss._effect_allowed = Mock(), Mock()
        def admitted(g=21):
            return SessionSupervisor._admit_desktop_exec(ss, dict(expected_generation=g),
                                                         peer_pid=4, peer_uid=1000)["admitted"]
        with patch("gem_r0_lifecycle.supervisor.is_verified_descendant") as check:
            check.return_value = (False, None)
            self.assertFalse(admitted())
            check.return_value = (True, SimpleNamespace(uid=1000, starttime_ticks=77))
            self.assertTrue(admitted())
            self.assertFalse(admitted(20))
            ss._seal_active = True
            self.assertFalse(admitted())
            ss._seal_active, ss.state = False, LifecycleState.DRAINING
            self.assertFalse(admitted())
        ss._record_event.assert_called_once()

    def test_dock_fallback_is_not_an_application_or_dialog(self):
        dock = "_NET_WM_WINDOW_TYPE_DOCK, _KDE_NET_WM_WINDOW_TYPE_OVERRIDE, _NET_WM_WINDOW_TYPE_NORMAL"
        props = ("_NET_WM_PID(CARDINAL) = 101\nWM_PROTOCOLS(ATOM): protocols  WM_DELETE_WINDOW\n"
                 "WM_TRANSIENT_FOR:  not found.\n_NET_WM_STATE(ATOM) = \n_NET_WM_WINDOW_TYPE(ATOM) = " + dock)
        self.assertTrue(windows._parse_client(props).infrastructure)
        for change in (props + ", _NET_WM_WINDOW_TYPE_DIALOG",
                       props.replace("STATE(ATOM) = ", "STATE(ATOM) = _NET_WM_STATE_MODAL"),
                       props.replace(":  not found.", "(WINDOW): window id # 0x11"),
                       props.replace(dock, "_NET_WM_WINDOW_TYPE_NORMAL, " + dock)):
            self.assertFalse(windows._parse_client(change).infrastructure)

    def test_missing_profile_cannot_use_xfce_with_orphaned_actions(self):
        with patch.object(plasma, "ROOT", self.home / "missing"), patch.object(plasma, "ACTIONS", self.home):
            self.assertFalse(plasma.installed())
            (self.home / "vg-wine.desktop").touch()
            with self.assertRaisesRegex(RuntimeError, "plasma_profile_missing"):
                plasma.installed()

    def test_no_dialog_on_admission_timeout(self):
        spec = importlib.util.spec_from_file_location("plasma_action", OPEN)
        action = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(action)
        with patch.dict(os.environ, GEM_SS_SOCKET="/tmp/missing", GEM_SS_GENERATION="2"), \
                patch.object(action, "admit", side_effect=TimeoutError), patch.object(os, "execvpe") as execute:
            with self.assertRaises(TimeoutError):
                action.launch(["unknown"])
            execute.assert_not_called()

    def test_dolphin_targets(self):
        spec = importlib.util.spec_from_file_location("plasma_action", OPEN)
        action = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(action)
        action.HOME, action.WORK = self.home, self.home/"GEM"
        game = action.WORK/"Games"/"Игры"/"папка с пробелами"
        game.mkdir(parents=True)
        (action.WORK/"Shared").mkdir()
        with patch.object(action.shutil, "which", return_value="/usr/bin/wine"):
            for name, args in (("Игра.EXE", []), ("Патч & 1.MSI", ["msiexec", "/i"])):
                p = game/name
                p.write_bytes(b"fixture")
                env = {}
                self.assertEqual(action.wine_launch(p, env), ["/usr/bin/wine", *args, str(p)])
                self.assertEqual(Path(env["WINEPREFIX"]), game.parent/".wine")
                self.assertEqual(Path(env["HOME"]), action.WORK/"Shared")
            external = self.home/"Downloads"
            external.mkdir()
            exe = external/"test.exe"
            exe.touch()
            env = {}
            self.assertEqual(action.wine_launch(exe, env)[-1], str(exe))
            self.assertEqual(Path(env["WINEPREFIX"]), self.home/".wine")
            link = external/"shortcut.exe"
            link.symlink_to(exe)
            steam = self.home/"steamapps"/"compatdata"/"1"/"pfx"/"drive_c"/"test.exe"
            steam.parent.mkdir(parents=True)
            steam.touch()
            for dangerous in (link, steam):
                with self.assertRaises(ValueError):
                    action.wine_launch(dangerous, {})
