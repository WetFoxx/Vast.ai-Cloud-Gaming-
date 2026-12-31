"""T02/R0 display checks. No test below is a native NVENC qualification."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, Mock

from gem_r0_lifecycle import desktop_video as v, entrypoint as boot, ssh_admin_gateway as gate
from tests.qualification.r0 import r0_desktop_geometry as g
from tests.qualification.l4_prep.test_desktop_geometry import BEFORE, AFTER, DISPLAY, RUN, SUN


class BoundWolfRes(unittest.TestCase):
    """Run the actual Bash helper; replace only OS paths and fake RandR hardware."""

    INACTIVE = "HDMI-0 connected (normal left inverted right x axis y axis)\n   1920x1200    60.00\n"
    ROOT = Path(__file__).resolve().parents[3]
    HELPER = ROOT / "docker/rootfs/usr/local/bin/wolf-res"

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.binding = self.root / "gem-r0-output"
        self.screen = self.root / "screen"
        self.mutations = self.root / "mutations"
        self.helper = self.root / "wolf-res"
        self.headless = self.root / "headless"
        self.env = dict(os.environ, GFX_FIXTURE=work.name, GEM_R0_WOLF_BOUND="1",
                        PATH=work.name + ":/usr/bin:/bin", DISPLAY=":0")
        # id/runuser are the transport substitution, not helper logic.
        self.command("id", '#!/bin/sh\nprintf "%s\\n" "$GFX_UID"\n')
        self.command("runuser", '#!/bin/sh\n[ "$1 $2 $3" = "-u user --" ] || exit 78\n'
                     'shift 3\nexport GFX_UID=1000\nexec "$@"\n')
        self.command("xrandr", "#!" + sys.executable + "\n" + '''
from pathlib import Path
import os
import re
import sys

root = Path(os.environ["GFX_FIXTURE"])
screen = root / "screen"
args = sys.argv[1:]
text = screen.read_text()
if not args or args == ["--query"]:
    print(text, end="")
    raise SystemExit(0)
with (root / "mutations").open("a") as out:
    out.write(" ".join(args) + "\\n")
if os.getenv("GFX_NO_MUTATION"):
    raise SystemExit(0)
if "--mode" in args:
    connector = re.escape(args[1])
    mode = args[args.index("--mode") + 1]
    text = re.sub(rf"(?m)^{connector} connected(?: primary)?(?: \\d+x\\d+[-+]\\d+[-+]\\d+)?",
                  f"{args[1]} connected {mode}+0+0", text)
if "--fb" in args:
    w, h = args[args.index("--fb") + 1].split("x")
    text = re.sub(r"current \\d+ x \\d+,", f"current {w} x {h},", text)
if "--pos" in args:
    text = re.sub(rf"(?m)^({re.escape(args[1])} connected(?: primary)? \\d+x\\d+)[-+]\\d+[-+]\\d+",
                  r"\\g<1>+0+0", text)
screen.write_text(text)
''')

    def command(self, name, content):
        path = self.root / name
        path.write_text(content)
        path.chmod(0o755)

    def run_helper(self, screen, *, moonlight=False, old=False, no_mutation=False):
        redirects = {
            "/etc/wolf-res.conf": self.root / "wolf-res.conf",
            "/var/log/wolf-res.log": self.root / "wolf-res.log",
            "/run/vastgame/headless": self.headless,
            "/run/vastgame/gem-r0-output": self.binding,
            "/usr/local/bin/wolf-res": self.helper,
        }
        source = (self.ROOT / "build/l4-a-42cfdee-145237-2112/image-wolf-res"
                  if old else self.HELPER).read_text()
        for original, fixture in redirects.items():
            source = source.replace(original, '"' + str(fixture) + '"')
        self.command("wolf-res", source)
        self.screen.write_text(screen)
        self.mutations.unlink(missing_ok=True)
        env = dict(self.env, GFX_UID="1000" if moonlight else "0")
        if no_mutation:
            env["GFX_NO_MUTATION"] = "1"
        if moonlight:
            profile = g.prepare({"apps": [{"name": "Desktop"}]}, RUN)
            align = profile["apps"][0]["prep-cmd"][2]["do"]
            command = ["/bin/sh", "-c", align.replace("/usr/local/bin/wolf-res", '"' + str(self.helper) + '"')]
        else:
            command = [str(self.helper), "1920", "1200", "60"]
        rc = subprocess.run(command, env=env, capture_output=True, timeout=10).returncode
        return rc, self.mutations.read_text().splitlines() if self.mutations.exists() else []

    def test_inactive_first_is_the_counterexample_on_both_paths(self):
        v.bind_output("DP-0", self.binding)
        for moonlight in (False, True):
            for block in (BEFORE, AFTER):
                with self.subTest(moonlight=moonlight, initially_aligned=block == AFTER):
                    screen = block.replace("DP-0 connected", self.INACTIVE + "DP-0 connected")
                    if (self.ROOT / "build/l4-a-42cfdee-145237-2112/image-wolf-res").exists():
                        rc, writes = self.run_helper(screen, moonlight=moonlight, old=True)
                        self.assertEqual(rc, 0)
                        self.assertIn("--output HDMI-0 --mode 1920x1200 --rate 60", writes)
                        with self.assertRaises(ValueError):
                            v.output_for(self.screen.read_text(), False, aligned=True)
                    self.assertEqual(self.run_helper(screen, moonlight=moonlight),
                                     (0, ["--output DP-0 --pos 0x0 --fb 1920x1200"]))
                    self.assertEqual(v.output_for(self.screen.read_text(), False, aligned=True), "DP-0")

    def test_binding_fails_closed_before_mutation_and_checks_fresh_geometry(self):
        self.assertEqual(self.run_helper(AFTER, moonlight=True), (1, []))
        v.bind_output("DP-0", self.binding)
        with self.assertRaises(FileExistsError):
            v.bind_output("HDMI-0", self.binding)
        for bad in (AFTER.splitlines()[0] + "\n" + self.INACTIVE,
                    AFTER.replace("DP-0", "HDMI-0"),
                    AFTER + "HDMI-0 connected 1920x1200+0+0\n"):
            self.assertEqual(self.run_helper(bad, moonlight=True), (1, []))
        self.assertEqual(self.run_helper(BEFORE, moonlight=True, no_mutation=True),
                         (1, ["--output DP-0 --pos 0x0 --fb 1920x1200"]))

    def test_headless_only_writes_framebuffer(self):
        self.headless.touch()
        v.bind_output(v.VIRTUAL, self.binding)
        self.assertEqual(self.run_helper(BEFORE, moonlight=True), (1, []))
        self.assertEqual(self.run_helper(BEFORE.splitlines()[0] + "\n", moonlight=True),
                         (0, ["--fb 1920x1200"]))
        self.assertEqual(v.output_for(self.screen.read_text(), True, aligned=True), v.VIRTUAL)


def startup(output="DP-0"):
    return (f"Info: config: 'sunshine_name' = GEM-L4-{RUN[:8]}\n"
            "Info: config: 'capture' = x11\nInfo: config: 'encoder' = nvenc\n"
            "Info: Trying encoder [nvenc]\nError: Failed to gain CAP_SYS_ADMIN\n"
            f"Info: Streaming display: {output} with res 1920x1200 offset by 0x0\n"
            "Info: Found H.264 encoder: h264_nvenc [nvenc]\n")


def unit(name):
    return NS(unit_id=name, identity=name, pidfd=5, generation=1, exited_at=None)


def owner(x):
    return NS(generation=1, _units={"xorg": x}, _lock=threading.RLock(),
              state=NS(value="RUNNING"), coverage_manifest=None, video=None)


LAUNCH = "d" * 32
HEADER = f"GEM-X11 {LAUNCH} {RUN}\n"


def receipt(log, output="DP-0", offset=0):
    return dict(status="READY", launch=LAUNCH, run=RUN, mode="headless" if output == v.VIRTUAL else "monitor",
                output=output, framebuffer="1920x1200", encoder="h264_nvenc",
                offset=offset, size=len(log), sha256=hashlib.sha256(log).hexdigest())


class Modes(unittest.TestCase):
    def test_select_known_failure_only(self):
        denial = "Failed to acquire modesetting permission\nno screens found"
        self.assertEqual(v.select_mode(1, False, denial), "headless")
        self.assertEqual(v.select_mode(0, True, "ok"), "monitor")
        for code, ready, log in [(1,False,"no screens found"), (1,False,denial.splitlines()[0]),
                                 (0,False,denial), (-15,False,denial), (1,True,denial)]:
            with self.assertRaises(v.VideoError):
                v.select_mode(code, ready, log)

    def test_driver_precedes_x_queries_and_has_its_own_deadline(self):
        ss = NS(generation=5, coverage_manifest=None, runtime_dir=Path("/run/ss"))
        def run(argv, **kwargs):
            self.assertEqual(argv, ["/usr/bin/timeout", "--signal=TERM", "600",
                                    "/opt/vastgame/nvidia-setup.sh"])
            self.assertNotIn("timeout", kwargs)
            return NS(returncode=0)
        with (patch.object(v.wait_domain, "run", side_effect=run) as driver,
              patch.object(v, "open_management_file", return_value=io.StringIO()),
              patch.object(v.os.path, "lexists", return_value=False),
              patch.object(v.Path, "exists", return_value=True),
              patch.object(v, "require_no_children"),
              patch.object(v, "set_headless"),
              patch.object(v, "clear_display_marker"),
              patch.object(v, "quiet", return_value=NS(returncode=0)) as quiet,
              patch.object(v, "probe_output", return_value="headless")):
            plan = v.prepare_display(ss, ":0")
        driver.assert_called_once()
        self.assertEqual([x.args[0] for x in quiet.call_args_list],
                         [[v.SETUP, v.BASE], [v.SETUP, v.BASE, "headless"]])
        self.assertEqual(plan, dict(generation=5, mode="headless", ready=True))

    def test_headless_marker_survives_no_old_generation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            if os.getuid() != 0:
                # The actual root-owned marker is exercised in the image.
                with self.assertRaises(v.VideoError):
                    v.set_headless(True, root/"headless")
                return
            marker = root / "headless"
            v.set_headless(True, marker)
            self.assertTrue(marker.exists())
            v.set_headless(False, marker)
            self.assertFalse(marker.exists())
            dest = root / "foreign"
            dest.write_text("untouched")
            marker.symlink_to(dest)
            with self.assertRaises(v.VideoError):
                v.set_headless(False, marker)
            self.assertEqual(dest.read_text(), "untouched")

    def test_preload_only_sunshine(self):
        clean = {"HOME":"/home/user", "DISPLAY":":0"}
        for row,old in [("00000000:01:00.0, 595.84, 12.0\n",False),
                        ("00000000:02:00.0, 575.10, 8.6\n",True),
                        ("00000000:02:00.0, 590.10, 6.1\n",True)]:
            with patch.object(v.wait_domain, "run", return_value=NS(returncode=0,stdout=row)), \
                    patch.object(v, "check_library"):
                for headless in (True,False):
                    name,env=v.sunshine_launch(clean,headless)
                    self.assertEqual("cuda12" in name,old)
                    self.assertEqual(env["VG_NV_KEEP"],row.split(",")[0])
                    self.assertEqual(env["LD_PRELOAD"].split(),[v.VGPAD,v.VGNV]+([v.VGRR] if headless else []))
                    self.assertNotIn("LD_PRELOAD",clean)

    def test_wrong_library_not_silent(self):
        with tempfile.TemporaryDirectory() as root:
            name = str(Path(root).resolve()/"libvgrr.so")
            with self.assertRaises(FileNotFoundError):
                v.check_library(name)
            Path(name).write_bytes(b"wrong")
            with patch.dict(v.LIBRARIES,{name:v.LIBRARIES[v.VGRR]}), self.assertRaises(v.VideoError):
                v.check_library(name)

    def test_real_and_virtual_are_distinct(self):
        raw = AFTER.splitlines()[0]+"\n"
        self.assertEqual(v.output_for(raw,True,aligned=True),"VIRTUAL-0")
        self.assertEqual(v.output_for(AFTER,False,aligned=True),"DP-0")
        for block,headless in [(BEFORE,False),(raw,False),(AFTER,True),
                (raw+"DP-0 disconnected\n",True),(raw+"garbage\n",True),
                (BEFORE.splitlines()[0],True),(AFTER.replace("DP-0","VIRTUAL-0"),False)]:
            with self.assertRaises(ValueError):
                v.output_for(block,headless,aligned=True)

    def test_stock_root_helper_resolves_runuser_without_widening_xrandr(self):
        for headless in (False, True):
            with self.subTest(headless=headless):
                x = unit("xorg")
                screen = AFTER.splitlines()[0] + "\n" if headless else AFTER

                def quiet(argv, *, env):
                    if argv[0] == "/usr/local/bin/wolf-res":
                        # The stock root branch execs runuser, installed only in /usr/sbin.
                        self.assertEqual(argv, ["/usr/local/bin/wolf-res", "1920", "1200", "60"])
                        self.assertEqual(env["DISPLAY"], ":0")
                        self.assertEqual(env["LC_ALL"], "C")
                        self.assertEqual(env["GEM_R0_WOLF_BOUND"], "1")
                        return NS(returncode=0 if "/usr/sbin" in env["PATH"].split(":") else 127)
                    self.assertEqual(argv, ["/usr/bin/xrandr", "--query"])
                    self.assertEqual(env, {"DISPLAY": ":0", "PATH": "/usr/bin:/bin", "LC_ALL": "C"})
                    return NS(returncode=0, stdout=screen)

                with (patch.dict(v.os.environ, {"PATH": "/untrusted-test-path"}),
                      patch.object(v, "current", return_value=True),
                      patch.object(v, "quiet", side_effect=quiet) as run):
                    self.assertEqual(v.check_x(owner(x), x, ":0", headless, align=True),
                                     v.VIRTUAL if headless else "DP-0")
                    self.assertEqual(run.call_args_list[1].kwargs["env"]["PATH"], "/usr/sbin:/usr/bin:/bin")
                    self.assertEqual(run.call_count, 3)

    def test_nonzero_helper_never_reaches_postcheck(self):
        x = unit("xorg")
        with (patch.object(v, "current", return_value=True),
              patch.object(v, "quiet", side_effect=[NS(returncode=0, stdout=AFTER),
                                                     NS(returncode=127)]) as run):
            with self.assertRaisesRegex(v.VideoError, "^display_alignment_failed$"):
                v.check_x(owner(x), x, ":0", False, align=True)
            self.assertEqual(run.call_count, 2)

    def test_changed_output_is_never_used_for_alignment(self):
        x = unit("xorg")
        different = NS(returncode=0, stdout=AFTER.replace("DP-0", "HDMI-1"))
        with (patch.object(v, "current", return_value=True),
              patch.object(v, "quiet", return_value=different) as run):
            with self.assertRaisesRegex(v.VideoError, "^display_changed$"):
                v.check_x(owner(x), x, ":0", False, align=True, expected="DP-0")
            run.assert_called_once()
        with (patch.object(v, "current", return_value=True),
              patch.object(v, "quiet", side_effect=[NS(returncode=0, stdout=AFTER),
                                                     NS(returncode=0), different])):
            with self.assertRaisesRegex(v.VideoError, "^display_changed$"):
                v.check_x(owner(x), x, ":0", False, align=True, expected="DP-0")

    def test_aligned_nonzero_randr_and_dead_xorg_are_not_ready(self):
        x = unit("xorg")
        for alive, rc, expected in ((True, 1, "xorg_not_ready"), (False, 0, "xorg_not_alive")):
            with self.subTest(alive=alive, rc=rc):
                with (patch.object(v, "current", return_value=alive),
                      patch.object(v.time, "sleep"),
                      patch.object(v, "quiet", side_effect=(
                          lambda argv, **_: NS(returncode=0) if argv[0].endswith("wolf-res")
                          else NS(returncode=rc, stdout=AFTER)))):
                    with self.assertRaisesRegex(v.VideoError, "^" + expected + "$"):
                        v.check_x(owner(x), x, ":0", False, align=True)

    def test_helper_success_is_not_alignment(self):
        x=unit("xorg")
        with patch.object(v,"current",return_value=True), \
                patch.object(v,"quiet",return_value=NS(stdout=BEFORE,returncode=0)):
            with self.assertRaisesRegex(v.VideoError,"geometry"):
                v.check_x(owner(x),x,":0",False,align=True)

    def test_ordinary_and_virtual_stream(self):
        for name in ("DP-0",v.VIRTUAL):
            raw=(HEADER + startup(name)).encode()
            proof=receipt(raw,name,4)
            status=dict(state="RUNNING",generation=1,capture_epoch=None,video=proof)
            stream=SUN.replace("DP-0",name)
            log=g.verify_startup(b"old\n"+raw+stream.encode(),status,RUN)
            with self.assertRaises(ValueError):
                g.verify_startup(b"old\n"+raw,status,RUN[:8]+"9"*24)
            display=DISPLAY if name=="DP-0" else (
                f"GEM-L4-{RUN}\n"+BEFORE.splitlines()[0]+"\n"+AFTER.splitlines()[0]+"\n")
            self.assertIn(name,g.verify(display,log,RUN,proof)["capture"])
            for bad in (log.replace("0x0","960x1320"),log+"CLIENT DISCONNECTED\n",log.replace(name,"foreign")):
                with self.assertRaises(ValueError):
                    g.verify(display,bad,RUN,proof)
            with self.assertRaises(ValueError):
                g.verify_startup(b"old\n"+raw,status,"f"*32)
            with self.assertRaises(ValueError):
                g.verify_startup(b"old\n"+raw+raw,status,RUN)
            with self.assertRaises(ValueError):
                g.verify_startup(raw,status,RUN)
            if name==v.VIRTUAL:
                with self.assertRaises(ValueError):
                    g.verify(display,log,RUN)
                with self.assertRaises(ValueError):
                    g.verify(DISPLAY,log,RUN,proof)

    def test_both_modes_reach_the_real_launch_path(self):
        for headless in (False,True):
            x,s = unit("xorg"),unit("sunshine")
            ss=owner(x)
            ss._units["sunshine"]=s
            ss.display_plan=dict(generation=1,ready=True,mode="headless" if headless else "monitor")
            ss.admit_and_spawn=Mock(return_value=x)
            ss.dbus_adapter=Mock(bus_address="mock")
            ss.dbus_adapter.start.return_value="mock"
            ss.desktop_adapter=Mock()
            ss.steam_adapter=Mock()
            name=v.VIRTUAL if headless else "DP-0"
            output=AFTER.splitlines()[0]+"\n" if headless else AFTER
            proof=receipt(startup(name).encode(),name)
            proof.pop("status")
            smi=NS(stdout="00000000:01:00.0, 595.84, 12.0\n",returncode=0)
            live = NS(xorg=x, sun=s, proof=proof, check=Mock(), stale=False)
            with tempfile.TemporaryDirectory() as root, \
                    patch.object(boot.pwd,"getpwnam",return_value=NS(pw_uid=1000,pw_gid=100,pw_dir=root)), \
                    patch.object(os,"chown"),patch.object(v,"set_headless") as mark, \
                    patch.object(v,"bind_output") as bind, \
                    patch.object(v,"quiet",return_value=NS(stdout=output,returncode=0)), \
                    patch.object(v.wait_domain,"run",return_value=smi),patch.object(v,"check_library"), \
                    patch.object(v,"verify_identity_alive",return_value=True), \
                    patch.object(v,"await_capture",return_value=live) as capture:
                result=boot.launch_desktop_stack(ss)
                self.assertEqual((result["status"],result["output"]),("READY",name))
                self.assertEqual(mark.called,headless)
                bind.assert_called_once_with(name)
                spec=capture.call_args.args[2]
                self.assertEqual((spec.unit_id,spec.uid,spec.gid),("sunshine",1000,100))
                self.assertTrue(spec.clean_env)
                self.assertEqual(spec.env["GEM_R0_WOLF_BOUND"], "1")
                self.assertEqual(v.VGRR in spec.env["LD_PRELOAD"],headless)
                self.assertNotIn("LD_PRELOAD",ss.admit_and_spawn.call_args.args[0].env)
                ss.steam_adapter.start.assert_called_once_with(ss)
                capture.side_effect=v.VideoError("sunshine_capture_failed")
                ss.steam_adapter.reset_mock()
                with self.assertRaises(v.VideoError):
                    boot.launch_desktop_stack(ss)
                ss.steam_adapter.start.assert_not_called()


class Admission(unittest.TestCase):
    def test_current_proof_only(self):
        log=startup()
        self.assertTrue(v.startup_ready(log,"DP-0"))
        for bad in ("HTTP 200\n","",log.split("Found H.264")[0],log.rstrip(),
                    log.replace("h264_nvenc","libx264")):
            self.assertFalse(v.startup_ready(bad,"DP-0"))
        for bad in ("Unable to initialize capture method","Platform failed to initialize",
                    "Video failed to find working encoder","cannot be preloaded"):
            with self.assertRaises(v.VideoError):
                v.startup_ready(log+bad+"\n","DP-0")
        for bad in (log.replace("DP-0","DP-2"),log.replace("0x0","960x1320"),
                    log.replace("Streaming display", "no capture")):
            with self.assertRaises(v.VideoError):
                v.startup_ready(bad,"DP-0")

    def test_log_cursor_and_revocation(self):
        x,s=unit("xorg"),unit("sunshine")
        ss=owner(x)
        stale=startup().encode()
        with tempfile.TemporaryDirectory() as d, patch.object(v,"open_management_file",side_effect=lambda _,p,m:p.open(m)), \
                patch.object(v,"verify_identity_alive",return_value=True):
            path=Path(d)/"sun.log"
            path.write_bytes(stale)
            def spawn(spec, expected_generation, stdout_fd, stderr_fd):
                ss._units["sunshine"]=s
                self.assertEqual(expected_generation,1)
                os.write(stdout_fd,body)
                return s
            ss.admit_and_spawn=spawn
            body=b"HTTP 200\n"
            with self.assertRaisesRegex(v.VideoError,"timeout"):
                v.await_capture(ss,x,None,"DP-0",log_path=path,timeout=0.05)
            body=b"Error: Unable to initialize capture method\n"
            with self.assertRaisesRegex(v.VideoError,"failed"):
                v.await_capture(ss,x,None,"DP-0",log_path=path)
            body=stale
            offset=path.stat().st_size
            capture=v.await_capture(ss,x,None,"DP-0",log_path=path)
            self.assertEqual(capture.proof["offset"],offset)
            ss.video=capture
            self.assertEqual(v.video_status(ss)["status"],"READY")
            ss.generation=2
            self.assertEqual(v.video_status(ss)["status"],"STALE")
            ss.generation=1
            ss._units["sunshine"]=unit("sunshine")
            self.assertEqual(v.video_status(ss)["status"],"STALE")

            ss._units["sunshine"]=s
            proof=v.video_status(ss)
            for reason in ("Failed to create session", "Unable to initialize capture method"):
                bad = ("Error: " + reason + "\n").encode()
                status = dict(state="RUNNING",generation=1,video=proof)
                with self.assertRaises(ValueError):
                    g.verify_startup(path.read_bytes()+bad,status,RUN)
                with self.assertRaises(v.VideoError):
                    g.verify(DISPLAY,SUN+bad.decode(),RUN,proof)
            with self.assertRaisesRegex(ValueError, "geometry"):
                g.verify_startup(path.read_bytes() + b"Info: Streaming display: DP-0 with res 1920x1200 offset by 960x1320\n", status, RUN)
            with path.open("ab") as stream:
                stream.write(bad)
            self.assertEqual(v.video_status(ss)["status"],"STALE")
            path.write_bytes(path.read_bytes()[:-len(bad)])
            self.assertEqual(v.video_status(ss)["status"],"STALE")

    def test_restored_ready_requires_actual_inventory_and_full_run(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            before = DISPLAY.encode()
            inv = p/"restored.json"
            (p/"display").write_bytes(before)
            # A different host can legitimately have no connected monitor.
            raw = (HEADER.replace(RUN, "-") + startup(v.VIRTUAL)).encode()
            proof = dict(receipt(raw, v.VIRTUAL), run=None)
            (p/"status").write_text(json.dumps(dict(state="RUNNING",generation=1,video=proof)))
            (p/"sun").write_bytes(raw)
            def call(run=RUN):
                args = ["cli","--run",run,"ready",str(p/"sun"),"--status",str(p/"status"),
                        "--restored",str(inv),"--display-log",str(p/"display")]
                with patch.object(g.sys,"argv",args),contextlib.redirect_stdout(io.StringIO()):
                    g.main()
            with self.assertRaises(FileNotFoundError):
                call()
            inv.write_text(json.dumps(dict(entries={g.OUTPUT:dict(
                type="file",size=len(before),sha256=hashlib.sha256(before).hexdigest())})))
            h = hashlib.sha256(inv.read_bytes()).hexdigest()
            (p/"restore-command.json").write_text(json.dumps(dict(
                inventory_verified=True, fresh_target=True, rc=0, host_a=10, host_b=20,
                instance_a=1, instance_b=2, snapshot_id="a"*64, inventory_sha256=dict(restored=h),
                restored_inventory_sha256=h)))
            call()
            with self.assertRaisesRegex(ValueError,"not bound"):
                call(RUN[:8]+"9"*24)
            (p/"display").write_bytes(before*2)
            with self.assertRaisesRegex(ValueError,"already used"):
                call()
            (p/"display").write_bytes(before)
            inv.write_bytes(inv.read_bytes()+b" ")
            with self.assertRaisesRegex(ValueError,"unverified restore"):
                call()

    def test_gateway_refuses_early_and_revoked_pair(self):
        ok=dict(state="RUNNING",generation=1,video=receipt(startup().encode()))
        with tempfile.TemporaryDirectory() as d, patch.object(gate,"_pair",return_value={"paired":True}) as pair, \
                patch.object(gate.sys,"argv",["test","--control",d,"--runtime",d]), \
                patch.dict(os.environ,SSH_ORIGINAL_COMMAND="r0-pair"),contextlib.redirect_stdout(io.StringIO()):
            Path(d,"managed").touch()
            for row,rc in [({},77),({"video":{"status":"PENDING"}},77),({"video":{"status":"STALE"}},77),(ok,0)]:
                with patch.object(gate,"_status",return_value=dict({"state":"RUNNING"},**row)), \
                        patch.object(gate.sys,"stdin",NS(buffer=io.BytesIO(b"{}\n"))):
                    self.assertEqual(gate.main(),rc)
            self.assertEqual(pair.call_count,1)
