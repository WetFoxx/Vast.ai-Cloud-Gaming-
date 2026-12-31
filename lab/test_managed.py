"""Focused boundaries of the library ↔ Session Supervisor handoff."""
import copy
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from gem_preview.agent import dispatch
from gem_preview.journal import Hold, uid, wire
from gem_preview.managed import check_snapshot, validate_version, digest, Desktop
from gem_preview.transport import ssh_argv
from gem_r0_lifecycle.finish_verify import InvalidFinish, ns
from gem_r0_lifecycle.finish_obligations import close_proof, Unproved
from gem_r0_lifecycle.ssh_admin_gateway import _library_request


class Binding(unittest.TestCase):
    def test_window_stop_is_independent_of_name_environment_and_prefix(self):
        from gem_preview.desktop_runtime import Native
        from gem_r0_lifecycle import process_tree

        with patch.object(process_tree, "read_scoped_proc_details_batch", side_effect=AssertionError):
            for name in ("xterm", "program.EXE", "application", "wineserver", ""):
                ident = SimpleNamespace(pid=72, starttime_ticks=111, comm=name)
                self.assertEqual(Native.window_role(None, None, ident), "application")

    def test_only_desktop_surfaces_bypass_window_admission(self):
        from gem_r0_lifecycle.windows import _parse_client
        props = ("_NET_WM_PID(CARDINAL) = 72\nWM_PROTOCOLS(ATOM): WM_DELETE_WINDOW\n"
                 "_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_{}\n_NET_WM_STATE(ATOM) = {}")
        for kind in ("DOCK", "DESKTOP"):
            self.assertTrue(_parse_client(props.format(kind, "")).infrastructure)
        for kind in ("DOCK", "DESKTOP", "UTILITY", "DIALOG", "NORMAL"):
            self.assertFalse(_parse_client(props.format(kind, "_NET_WM_STATE_MODAL")).infrastructure)
        self.assertFalse(_parse_client(props.format("UTILITY", "")).infrastructure)

    def test_timezone_is_not_an_extra_nanosecond_or_a_new_snapshot(self):
        for stamp in ("1970-01-01T07:00:00.000000001+07:00",
                      "1969-12-31T20:30:00.000000001-03:30", "1970-01-01T00:00:00.000000001Z"):
            self.assertEqual(ns(stamp), 1)
        self.assertEqual(ns("1969-12-31T23:59:59.999999999Z"), -1)
        for bad in ("-00:00","+24:00","-0:00","+07:60","Zx","", ".0000000000Z"):
            with self.assertRaises(InvalidFinish):
                ns("1970-01-01T00:00:00"+bad)
        with self.assertRaises(InvalidFinish):
            ns("2025-02-29T00:00:00Z")

    def test_snapshot_origin_and_selection(self):
        unit, card, sid, token = uid(), uid(), "a"*64, uid()
        b = dict(run=uid(), source=None, parent=None, identity=[uid(),uid(),5], units=[unit])
        receipt = dict(identity=b["identity"] + ["epoch"], token=token, version="finish-v2", kind="normal",
                       snapshot=sid, source="e"*64, actual_snapshot_manifest="e"*64,
                       scope=dict(roots=["/profile"]), tag="gem-r0-v2:normal:"+token,
                       verified_by="restic-tree-stream-v2", snapshot_tree="b"*64)
        rec = dict(epoch="epoch", binding=b, receipt=receipt, published_units=[unit], profile={"sha256":"f"*64},
                   selection_sha256=digest(b), receipt_sha256=digest(receipt))
        row = dict(kind="finish", parent=None, run=b["run"], source=None,
                   lib=dict(common={"desktop_snapshot":sid}, selection=[card], cards={card:dict(unit=unit)}),
                   observations=dict(managed_seal=True, scope="managed-profile-v1", units=[unit],
                                     launches=[dict(dispatch="admitted", generation=5, returncode=0)],
                                     source_inventory=dict(inventory="f"*64), desktop=rec))
        media = Mock()
        snap = dict(tree="b"*64, paths=["/profile"], tags=[receipt["tag"]])
        media._run.return_value = wire(snap)
        validate_version(row, media)
        media._run.assert_called_once_with("cat","snapshot",sid)
        for extra in (dict(tree="c"*64),dict(paths=["/tmp"]),dict(tags=["latest"])):
            media._run.return_value = wire(dict(snap, **extra))
            with self.assertRaises(Hold):
                check_snapshot(media, receipt)
        for field in ("run","selection","launch","epoch","receipt","checkpoint","missing"):
            r = copy.deepcopy(row)
            ob = r["observations"]
            if field == "run":
                r["run"] = uid()
            if field == "selection":
                r["lib"]["selection"] = []
            if field == "launch":
                ob["launches"][0]["returncode"] = False
            if field == "epoch":
                ob["desktop"]["epoch"] = "other"
            if field == "receipt":
                ob["desktop"]["receipt"]["source"] = "0"*64
            if field == "checkpoint":
                r["kind"] = "save"
            if field == "missing":
                del ob["desktop"]
            with self.subTest(field), self.assertRaises((Hold,KeyError)):
                validate_version(r)

    def test_previous_intent_or_missing_supervisor_never_relaunches(self):
        backend = Mock(name="test")
        e = Mock()
        e.session.base = Path("/not-opened")
        e.session.cat.read.return_value = {"phase":"closing"}
        m = Desktop(backend)
        m.attach(e)
        self.assertEqual(m.phase, "held")
        for action in ("finish","start","launch","park","save"):
            with self.assertRaises(Hold):
                m.guard(action,{})
        backend.preflight.assert_not_called()

    def test_window_discharges_only_one_pinned_launch(self):
        row = dict(instance="a", role="game", pid=34, starttime=456, generation=8)
        phase = {p:dict(passed=True) for p in ("1_seal","2_applications","3_steam_proton",
                                                "4_wine_prefixes","5_desktop_services","6_graphical_infra")}
        phase["1_seal"].update(admission_closed=True, restart_closed=True, save_closed=True,
                               background_save=dict(passed=True, paused=True, active_remaining=0),
                               window_bindings={"a":[105]})
        phase["4_wine_prefixes"].update(prefixes=[], prefix_count=0)
        application = dict(row, acknowledged=True, exited=True, exit_code=0, exit_witness="waitid",
                           exit_diagnostic=dict(reason="waitid_exit",waitid=dict(pid=34,si_code=1,si_status=0)),
                           window_ids=[105], request_rc=0,
                           window_requests=[dict(target=105, before=[105],remaining=[],rc=0)])
        launches = [dict(kind="launch", generation=8, seq=11, runner="native", instance="a", identity=row, unit="card")]
        def replay(**changes):
            phase["2_applications"]["applications"] = [dict(application, **changes)]
            return close_proof(phase, [], launches, [row], 8, require_positive=True)
        self.assertEqual(replay()["covered_launches"], [11])
        for change in (dict(pid=35), dict(exit_code=9),dict(generation=9),dict(request_rc=1),
                       dict(window_ids=[106]),dict(instance="b"),dict(exit_witness="unknown"),
                       dict(exit_diagnostic=dict(reason="waitid_exit",waitid=dict(pid=34,si_code=1,si_status=9)))):
            with self.subTest(change), self.assertRaises(Unproved):
                replay(**change)


class Gateway(unittest.TestCase):
    def test_opt_in_only_with_fixed_command_and_server_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp).resolve()/"test"
            key.touch(mode=0o600)
            c = dict(host="127.0.0.1", port=2222, user="root", key=str(key), known_hosts=str(key),
                     agent_id=uid(), platform="docker")
            with self.assertRaises(Hold):
                ssh_argv(c)
            command = ssh_argv(dict(c, gateway="r0-library"))
            self.assertEqual(command[-1],"r0-library")
            self.assertIn("-oStrictHostKeyChecking=yes",command)
            self.assertIn("-oForwardAgent=no",command)
            for x in (dict(gateway="sh"), dict(gateway="r0-library", platform="kvm"),
                      dict(gateway="r0-library", user="user")):
                with self.assertRaises(Hold):
                    ssh_argv(dict(c, **x))

    def test_no_ambient_control_or_downgrade(self):
        status = dict(protocol=1,action="status",data={})
        req = dict(status, action="finish", id=uid(), expected=dict(instance=uid(),head=None,run=uid()))
        self.assertTrue(_library_request(status, sealed=True))
        self.assertTrue(_library_request(req, sealed=False))
        self.assertFalse(_library_request(req, sealed=True))
        for extra in (dict(action="grant"),dict(action="open"),dict(action="import"),dict(action="park"),
                      dict(action="start", data=dict(ids=["/etc"],clean=False)),dict(action="autosave"),
                      dict(action="launch", data=dict(id=uid(), argv=["sh"])),dict(path="/tmp"),
                      dict(data={"uid":0}),dict(action="exec"),dict(protocol=True)):
            self.assertFalse(_library_request(dict(req,**extra),sealed=False))
        with self.assertRaises(Hold):
            dispatch(SimpleNamespace(desktop=None),dict(req,integrated_only=True))


@unittest.skipUnless(sys.platform == "linux", "requires Linux child and pidfd")
class Handover(unittest.TestCase):
    def test_stopped_is_not_a_substitute_for_wait(self):
        from gem_r0_lifecycle.supervisor import SessionSupervisor
        import threading
        import time
        unit = SimpleNamespace(unit_id="desktop", generation=3, identity=SimpleNamespace(pid=13),
                               exited_at=None, exit_code=None)
        ss = SimpleNamespace(_lock=threading.RLock(), generation=3, _effect_allowed=lambda:None,
                             _units={"desktop":unit}, _pid_to_unit={13:unit})
        for result in (0,9,None):
            unit.exited_at = unit.exit_code = None
            tries = []
            def poll(old):
                self.assertIs(old,unit)
                tries.append(old)
                if len(tries) == 2 and result is not None:
                    old.exited_at = time.time()
                    old.exit_code = result
            ss._poll_unit_locked = poll
            self.assertEqual(SessionSupervisor._recorded_stop(ss,unit,time.monotonic()+
                             (.1 if result is None else 1)), result)
            self.assertGreaterEqual(len(tries),2)
        ss._units["desktop"] = copy.copy(unit)
        self.assertIsNone(SessionSupervisor._recorded_stop(ss,unit,time.monotonic()+1))

    def test_transferred_direct_child_cannot_disappear_during_cancel(self):
        import select
        from gem_r0_lifecycle import windows
        from gem_r0_lifecycle.model import UnitSpec, StopProtocol, CoverageManifest
        from gem_r0_lifecycle.supervisor import SessionSupervisor
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            d = Path(tmp)
            (d/"profile").mkdir()
            (d/"ctrl").mkdir()
            scope = CoverageManifest([str(d/"profile")],str(d/"ctrl"),[str(d/"ss"),str(d/"gate")])
            ss = SessionSupervisor(runtime_dir=d/"ss",state_file=d/"ctrl/state.json",
                                   coverage_manifest=scope,management_gate_dir=d/"gate")
            ss.initialize()
            rd,wr = os.pipe()
            try:
                u = ss.admit_and_spawn(UnitSpec("game", [sys.executable,"-c",
                    "import sys; sys.stdin.buffer.read(); sys.exit(9)"], uid=os.geteuid(),gid=os.getegid(),
                    kind="game",stop_protocol=StopProtocol.WM_DELETE),stdin_fd=rd)
                pid, fd = u.identity.pid, u.pidfd
                batch = [("game",pid,u.identity.starttime_ticks)]
                with patch.object(windows,"clients",return_value={25:windows.Client(pid,True)}):
                    with self.assertRaises(RuntimeError):
                        ss.register_window_group(batch,generation=ss.generation,direct_instances={pid:uid()})
                    self.assertIs(ss._pid_to_unit[pid],u)
                    ss.register_window_group(batch,generation=ss.generation,direct_instances={pid:u.instance})
                self.assertIs(ss._windows[pid],u)
                self.assertTrue(ss.is_unit_alive("game"))
                self.assertEqual(u.pidfd,fd)
                with ss._lock:
                    with self.assertRaisesRegex(RuntimeError,"still_active"):
                        ss._check_handover_locked()
                    os.close(wr)
                    wr = None
                    self.assertTrue(select.select([fd],[],[],5)[0])
                    with self.assertRaisesRegex(RuntimeError,"failed_instances"):
                        ss._check_handover_locked()
                    self.assertEqual(ss._exit_failures[u.instance]["exit_code"],9)
                    self.assertNotIn(pid,ss.ledger.launches)
            finally:
                os.close(rd)
                if wr is not None:
                    os.close(wr)
                ss.shutdown_supervisor()
