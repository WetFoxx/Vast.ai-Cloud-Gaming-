"""Offline checks for the qualification fixture, not a claim of a live Moonlight stream."""
import unittest

from tests.qualification.l4_prep.desktop_geometry import ALIGN, QUERY, prepare, verify


RUN = "0123456789abcdef" * 2
OTHER = "fedcba9876543210" * 2
BEFORE = """Screen 0: minimum 64 x 64, current 3840 x 3840, maximum 32767 x 32767
DP-0 connected primary 1920x1200+960+1320 0mm x 0mm
DP-1 disconnected
"""
AFTER = BEFORE.replace("3840 x 3840", "1920 x 1200").replace("960+1320", "0+0")
DISPLAY = f"GEM-L4-{RUN}\n" + BEFORE + AFTER
SUN = f"""Info: Executing Do Cmd: [/usr/bin/echo GEM-L4-{RUN}]
Info: Executing Do Cmd: [{QUERY}]
Info: Executing Do Cmd: [{ALIGN}]
Info: Executing Do Cmd: [{QUERY}]
Info: Executing [Desktop]
Info: CLIENT CONNECTED
Info: Streaming display: DP-0 with res 1920x1200 offset by 0x0
"""


class Geometry(unittest.TestCase):
    def test_only_stock_desktop_before_stream(self):
        apps = {"apps": [{"name": "Low Res Desktop"}, {"name": "Desktop"}]}
        prepared = prepare(apps, RUN)
        self.assertEqual(prepared["apps"][0], apps["apps"][0])
        self.assertNotIn("prep-cmd", apps["apps"][1])
        self.assertEqual([x["do"] for x in prepared["apps"][1]["prep-cmd"]],
                         ["/usr/bin/echo GEM-L4-" + RUN, QUERY, ALIGN, QUERY])
        for bad in (prepared, {"apps": []}, {"apps": [{"name": "Desktop"}] * 2}):
            with self.assertRaises(ValueError):
                prepare(bad, RUN)
        with self.assertRaises(ValueError):
            prepare(apps, "bad run")

    def test_verified_and_repeated(self):
        self.assertEqual(verify(DISPLAY, SUN, RUN)["before"]["framebuffer"], "3840x3840")
        self.assertEqual(verify(DISPLAY * 2, SUN * 2, RUN)["after"]["active"],
                         [("DP-0", "1920x1200+0+0")])

    def test_no_false_success_even_if_helper_exited_zero(self):
        for bad in (BEFORE, AFTER.replace("1920 x 1200", "3840 x 3840"),
                    AFTER.replace("DP-0", "HDMI-1"), AFTER + "DP-1 connected 1280x720+0+0\n", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(DISPLAY.replace(AFTER, bad), SUN, RUN)

    def test_stale_shifted_or_unconfirmed_stream(self):
        for bad in (SUN.replace("0x0", "960x1320"), SUN.replace("DP-0", "HDMI-1"),
                    SUN.replace(RUN, OTHER), SUN + "Info: CLIENT DISCONNECTED\n",
                    SUN + "Info: CLIENT CONNECTED\n", SUN + f"Info: Executing Do Cmd: [{ALIGN}]\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(DISPLAY, bad, RUN)
        with self.assertRaises(ValueError):
            verify(DISPLAY, SUN, OTHER)

    def test_application_switch_and_missing_or_reordered_commands(self):
        capture = SUN[SUN.index("Info: CLIENT CONNECTED"):]
        switched = SUN + "Info: CLIENT DISCONNECTED\nInfo: Executing [Low Res Desktop]\n" + capture
        for bad in (switched, SUN + "Info: Executing: [another] in [/tmp]\n" + capture,
                    SUN.replace(f"Info: Executing Do Cmd: [{QUERY}]\n", ""),
                    SUN.replace(QUERY, ALIGN, 1), SUN + "Info: Executing [Desktop]\n" + capture):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(DISPLAY, bad, RUN)
        self.assertIn("0x0", verify(DISPLAY, SUN + "Info: CLIENT DISCONNECTED\n" + capture, RUN)["capture"])

    def test_identity_must_precede_both_measurements(self):
        for bad in (BEFORE + AFTER + f"GEM-L4-{RUN}\n", DISPLAY + BEFORE, DISPLAY.replace(RUN, OTHER),
                    DISPLAY * 2, DISPLAY.replace(AFTER, AFTER.replace("Screen 0:", "Screen 1:"))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(bad, SUN, RUN)

    def test_other_active_output_without_connection(self):
        for state in ("unknown connection", "disconnected"):
            other = "DP-1 " + state + " 1280x720+0+0"
            with self.subTest(state=state), self.assertRaises(ValueError):
                verify(DISPLAY.replace("DP-1 disconnected", other), SUN, RUN)

    def test_b_needs_new_records_after_exact_archived_display(self):
        import hashlib
        from tests.qualification.r0.r0_desktop_geometry import current_display, OUTPUT

        a = DISPLAY.encode()
        entry = dict(type="file", size=len(a), sha256=hashlib.sha256(a).hexdigest())
        inventory = {"entries": {OUTPUT: entry}}
        b = DISPLAY.replace("DP-0", "DP-2")
        new = current_display(a + b.encode(), inventory)
        self.assertEqual(verify(new, SUN.replace("DP-0", "DP-2"), RUN)["after"]["active"],
                         [("DP-2", "1920x1200+0+0")])
        for bad in (a, a[:-1], a.replace(b"DP-0", b"DP-1") + b.encode()):
            with self.assertRaises(ValueError):
                current_display(bad, inventory)
        with self.assertRaises(ValueError):
            verify(current_display(a + b"other\n", inventory), SUN, RUN)

    def test_native_install_binds_fresh_desktop_to_this_run(self):
        import hashlib
        import json
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from tests.qualification.r0 import r0_desktop_geometry as g

        repo = "rclone:t2:gem-next-t02-r0-l4-" + RUN
        data = b'{"apps":[{"name":"Desktop"},{"name":"Other"}]}'
        with tempfile.TemporaryDirectory() as work, patch.object(g, "STOCK_SHA256", hashlib.sha256(data).hexdigest()):
            root = Path(work).resolve()
            owner = root.stat().st_uid, root.stat().st_gid
            stock = root / "stock.json"
            stock.write_bytes(data)
            conf = root / "sunshine-docker.conf"
            config = (f"sunshine_name = GEM-L4-{RUN[:8]}\ncapture = x11\n"
                      f"file_apps = {g.CONFIG}/apps.json\n")
            conf.write_text(config)
            conf.chmod(0o600)
            apps = root / "apps.json"
            log = root / Path(g.OUTPUT).name

            def install(name=repo):
                return g.install_native(name, directory=root, stock=stock, owner=owner)

            for candidate in (repo[:-1], repo + "/app", repo.replace(RUN, OTHER)):
                with self.assertRaises(ValueError):
                    install(candidate)
            self.assertFalse(apps.exists())
            for content in [config.replace("apps.json", "other.json"), config + "capture = x11\n"]:
                conf.write_text(content)
                with self.assertRaises(ValueError):
                    install()
            conf.write_text(config)
            apps.symlink_to(stock)
            with self.assertRaises(ValueError):
                install()
            apps.unlink()
            apps.write_bytes(b"custom")
            apps.chmod(0o600)
            with self.assertRaises(ValueError):
                install()
            self.assertEqual(apps.read_bytes(), b"custom")
            apps.write_bytes(data)
            log.touch()
            with self.assertRaises(ValueError):
                install()
            log.unlink()
            receipt = install()
            self.assertEqual(receipt["run"], RUN)
            self.assertEqual(receipt["apps_sha256"], hashlib.sha256(apps.read_bytes()).hexdigest())
            self.assertEqual(json.loads(apps.read_bytes()), prepare(json.loads(data), RUN))
            self.assertEqual(apps.stat().st_mode & 0o777, 0o600)
            self.assertEqual((apps.stat().st_uid, apps.stat().st_gid), owner)
            self.assertEqual(stock.read_bytes(), data)
            self.assertEqual(install(), receipt)
            apps.unlink()
            self.assertEqual(install(), receipt)
            stock.write_bytes(data + b" ")
            with self.assertRaises(ValueError):
                install()
