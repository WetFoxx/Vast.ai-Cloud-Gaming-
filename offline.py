"""Linux, offline. Exercise the real Restic -> rclone boundary before Xorg."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(sys.platform == "linux" and shutil.which("restic") and shutil.which("rclone"),
                     "requires Linux, Restic and rclone")
class CloudWait(unittest.TestCase):
    def test_managed_library(self):
        # Never change subreaper state or inspect children of the test runner.
        subprocess.run([sys.executable, "-B", "-c",
                        "import runpy,sys; runpy.run_path(sys.argv[1])['exercise']()",
                        str(Path(__file__).resolve())], check=True, timeout=300)


def exercise():
    from gem_preview import PROTOCOL
    from gem_preview.agent import dispatch
    from gem_preview.engine import Engine
    from gem_preview.journal import uid
    from gem_preview.managed import Desktop
    from gem_preview.storage import StorageError
    from gem_r0_lifecycle.desktop_video import VideoError, require_no_children
    from gem_r0_lifecycle.process_tree import set_child_subreaper

    case = unittest.TestCase()
    os.umask(0o077)
    print(os.uname().release, os.uname().machine, subprocess.check_output(
        ["restic", "version"], text=True).strip(), subprocess.check_output(
        ["rclone", "version"], text=True).splitlines()[0], flush=True)

    class Probe:
        integrated = True
        name = "offline"
        probe_display = ":98"

        def preflight(self, engine):
            self.run = uid()
            set_child_subreaper()
            require_no_children()

        def prepare(self, engine):
            self.engine = engine
            return self, None

        def initialize(self, *, display):
            case.assertEqual(display, self.probe_display)
            case.assertIn("проверяю экран", self.engine.state()["phase"])
            require_no_children()
            self.checked = True
            # A real unrelated wait status must still prevent video admission.
            with subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"]) as child:
                os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
                self.engine.session.store.snapshots()
                with case.assertRaises(VideoError) as caught:
                    require_no_children()
                case.assertEqual(child.wait(), 7)
                raise caught.exception

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        cloud = dict(RESTIC_REPOSITORY="rclone:t2:", RCLONE_CONFIG="/dev/null",
                     RCLONE_CONFIG_T2_TYPE="alias", RCLONE_CONFIG_T2_REMOTE=str(base / "remote"))
        binary = shutil.which("restic")
        for profile in ("seed", "fresh", "independent"):
            vault = base / profile / "vault"
            vault.mkdir(parents=True)
            (vault / "restic.password").write_text("only-a-local-fixture\n")
        # Only the credentials adapter is replaced. No network or OAuth.
        with patch("gem_preview.storage._cloud", return_value=cloud):
            first = Engine(base / "seed", binary, desktop=Desktop(Probe()),
                           cloud_env={"GEM_PREVIEW_INIT": "1"})
            require_no_children()
            for item in ("Alpha", "Beta"):
                folder = base / item
                folder.mkdir()
                (folder / (item + ".bin")).write_bytes(b"\xff\x01\0")
                first.session.import_path(folder)
                require_no_children()
            first.session.store.check()
            require_no_children()
            backend = Probe()
            fresh = Engine(base / "fresh", binary, desktop=Desktop(backend), cloud_env={})
            require_no_children()
            state = fresh.state()
            case.assertEqual(len(state["cards"]), 2)
            card, = [c["id"] for c in state["cards"] if c["title"] == "Alpha"]
            old = fresh.session.store
            with patch("gem_preview.agent._cloud", return_value={}):
                result = dispatch(fresh, dict(protocol=PROTOCOL, action="grant", id=uid(),
                                  expected={k: state[k] for k in ("instance", "run", "head")},
                                  data={"grant": {}}))
            case.assertTrue(result["ok"])
            store = fresh.session.store
            case.assertIsNot(old, store)
            case.assertIs(fresh.session.cat.store, store)
            require_no_children()
            other, = [c["id"] for c in state["cards"] if c["title"] == "Beta"]
            for action, change in (("rename", {"title": "Beta Test"}),
                                   ("hide", {"hidden": True}), ("hide", {"hidden": False})):
                with patch.object(store, "_run", wraps=store._run) as commands:
                    result = fresh.call(action, dict(id=other, **change))
                case.assertTrue(result["ok"], result["error"])
                case.assertEqual([x.args[0] for x in commands.call_args_list],
                                 ["snapshots", "backup", "restore", "snapshots"])
                case.assertIn("--verify", commands.call_args_list[2].args)
                require_no_children()
            reread = Engine(base / "independent", binary, desktop=Desktop(Probe()), cloud_env={})
            case.assertEqual(reread.state()["head"], fresh.state()["head"])
            beta, = [c for c in reread.state()["cards"] if c["id"] == other]
            case.assertEqual(beta["title"], "Beta Test")
            case.assertFalse(beta["hidden"])
            require_no_children()
            print("3 verified edits, 4 calls each, cold reader matched", flush=True)
            with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                  stdin=subprocess.PIPE) as alive:
                with case.assertRaises(VideoError):
                    require_no_children()
                alive.stdin.close()
                case.assertEqual(alive.wait(timeout=5), 0)
            startup = fresh.call("start", dict(ids=[card], clean=False))
            case.assertTrue(backend.checked, startup["error"])
            case.assertFalse(startup["ok"])
            case.assertEqual(startup["state"]["desktop"]["phase"], "held")
            case.assertTrue(startup["state"]["desktop"]["start_failed"])
            case.assertIn("дочерние процессы", startup["state"]["message"])
            files = list(fresh.session.workspace.rglob("*.bin"))
            case.assertEqual([x.name for x in files], ["Alpha.bin"])
            case.assertEqual(files[0].read_bytes(), b"\xff\x01\0")
            require_no_children()
            proofs = [json.loads(p.read_bytes()) for p in base.glob("*/vault/storage-waits/*.json")]
            case.assertTrue({"init", "snapshots", "backup", "restore", "check"}.issubset(
                {p["operation"] for p in proofs}))
            for proof in proofs:
                case.assertTrue(proof["echild"])
                case.assertEqual(proof["rc"], 0)
                for child in proof["waits"]:
                    case.assertEqual(child["parent"], proof["owner"])
                    case.assertEqual(child["raw"], 0)
            print("cards=2 restored=Alpha ECHILD before display, unrelated exit 7 preserved, held;",
                  len(proofs), "receipts,", sum(len(p["waits"]) for p in proofs), "adopted exits")
            # Backend fails after its direct parent returns success.
            script = base / "bad_backend.py"
            script.write_text("import os\nif os.fork() == 0: os._exit(9)\nos._exit(0)\n")
            with patch.object(store, "restic", Path(sys.executable)):
                with case.assertRaises(StorageError):
                    store._run(str(script))
            failed, = [row for p in store.wait_logs.glob("*.json")
                       for row in json.loads(p.read_bytes())["waits"] if row["code"]]
            case.assertEqual((failed["si_status"], failed["raw"], failed["code"]), (9, 9 << 8, 9))
            require_no_children()
            print("backend exit 9 rejected, raw=2304, ECHILD")


if __name__ == "__main__":
    unittest.main()
