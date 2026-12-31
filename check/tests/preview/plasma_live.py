"""Only in a disposable, offline Ubuntu 24.04 container, with an empty /home/user."""
import json
import os
import subprocess
from pathlib import Path
import time

from gem_r0_lifecycle.adapters import DbusSessionAdapter
from gem_r0_lifecycle.agent import GemAgent
from gem_r0_lifecycle.model import CoverageManifest, ShutdownPhase, UnitSpec
from gem_r0_lifecycle.plasma import installed, KdePlasma527Adapter, SHELL, SETTINGS
from gem_r0_lifecycle.supervisor import SessionSupervisor


def main():
    if (not __debug__ or not Path("/.dockerenv").is_file() or not installed() or os.getuid() != 0
            or sorted(os.listdir("/sys/class/net")) != ["lo"]):
        raise RuntimeError("only run in the test container")
    ctrl = Path("/lab")
    restore = (ctrl / "receipts/HEAD").exists()
    ctrl.mkdir(mode=0o700, exist_ok=restore)
    run = Path("/run/gem-r0-ss")
    run.mkdir(mode=0o755)
    uid, gid = 1000, 100
    home = Path("/home/user")
    db = DbusSessionAdapter(runtime_dir=run/"dbus", ss_socket_path=run/"ss.sock", uid=uid, gid=gid)
    kde = KdePlasma527Adapter(uid=uid, gid=gid, user_home=str(home), display=":77",
                              dbus_address=db.bus_address, xdg_runtime_dir="/run/user/1000")
    db.session_env.update(kde.environment(run/"ss.sock"))
    cm = CoverageManifest([str(home)], str(ctrl), desktop_adapter_name=kde.name,
                          desktop_adapter_version=kde.version)
    ss = SessionSupervisor(runtime_dir=run, state_file=ctrl/"state.json", management_gate_dir=ctrl/"gate",
                           coverage_manifest=cm, desktop_adapter=kde, dbus_adapter=db,
                           user_socket_gid=gid, user_socket_mode=0o660)
    ss.ledger.use_parent_wait()
    ss.initialize()
    ga = GemAgent(management_root=ctrl, restic_bin="/usr/local/bin/restic", restic_repo="/lab/repo",
                  restic_password="disposable", coverage_manifest=cm, isolate_storage=False)
    ss.bind_agent(ga)
    if restore:
        assert not (home / SETTINGS).exists() and not (home / ".config/dolphinrc").exists()
        restored = ga.restore_confirmed_finish_v2(ctrl/"receipts")
        restored_home = restored / "home/user"
        epoch = json.loads((ctrl/"receipts/HEAD").read_text())
        print("restored", epoch["snapshot"], flush=True)
        assert b"FinishEpoch=" in (restored_home / SETTINGS).read_bytes()
        assert b"ShowFullPath=true" in (restored_home / ".config/dolphinrc").read_bytes()
        home.rename(ctrl / "clean-profile")
        restored_home.rename(home)
    else:
        ga.init_repository()
    plan = ga.prepare_finish_v2(ss, ctrl/"receipts", session_wide=True)
    ss.admit_and_spawn(UnitSpec(unit_id="xorg", argv=["/usr/bin/Xvfb", ":77", "-screen", "0",
            "1920x1080x24", "-noreset", "-nolisten", "tcp"], uid=0, gid=0,
            phase=ShutdownPhase.GRAPHICAL_INFRA, kind="service", start_new_session=True))
    db.register_service_files([Path("/usr/share/dbus-1/services")], skip_wait_proxies=kde.skip_wait_proxies)
    db.start(ss)
    kde.start(ss)
    print("ready", flush=True)
    if restore:
        assert kde._call(*SHELL, "print(panels().length);") == "0"
        print("preserved user layout without panel", flush=True)

    time.sleep(2)
    layout = kde._call(*SHELL, 'print((panels().length?panels()[0].location:"empty")+":"+desktops()[0].wallpaperPlugin);')
    print(layout, flush=True)
    assert layout == ("empty" if restore else "bottom") + ":org.kde.image"
    if restore:
        assert kde._run(["kreadconfig5", "--file", "dolphinrc", "--group", "General", "--key", "ShowFullPath"]).stdout.strip() == "true"
        print("restored settings read by KConfig", flush=True)
    change = kde._run(["kwriteconfig5", "--file", "dolphinrc", "--group", "General", "--key", "ShowFullPath", "true"])
    change.check_returncode()
    kde._run(["import", "-window", "root", "-resize", "1100x", "/tmp/desktop.jpg"]).check_returncode()
    theme = kde._run(["kreadconfig5", "--file", "kdeglobals", "--group", "General", "--key", "ColorScheme"])
    assert theme.stdout.strip() == "BreezeDark"
    print("theme", theme.stdout.strip())
    for mime in ("application/vnd.microsoft.portable-executable", "application/x-msi"):
        app = kde._run(["xdg-mime", "query", "default", mime]).stdout.strip()
        assert app == "vg-wine.desktop"
        print(mime, app)
    if os.environ.get("CHECK_DESKTOP_CLICKS") == "1":
        # Separate instrumented route probe. There is deliberately no Windows runner.
        recorder = Path("/usr/local/bin/wine")
        if recorder.exists() or Path("/usr/bin/wine").exists():
            raise RuntimeError("only run the dispatch probe in an empty ARM test container")
        with recorder.open("x") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$WINEPREFIX\" \"$@\" >/tmp/wine-action\n")
        recorder.chmod(0o755)
        exe = home/"Downloads"/"Проба GEM.exe"
        exe.write_bytes(Path("/opt/gem_r0_lifecycle/wine-device-scm.exe").read_bytes())
        os.chown(exe, uid, gid)
    if restore:
        # A normal menu action with no panel (same .desktop Exec via KIO).
        # Do not keep pipes connected to a graphical grandchild.
        from gem_r0_lifecycle.process_tree import wait_domain
        wait_domain.run(["/usr/bin/kioclient5", "exec", "/usr/share/applications/vg-downloads.desktop"],
                        env=kde.env, user=uid, group=gid, extra_groups=(), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
    else:
        kde._run(["xdotool", "mousemove", "280", "1056", "click", "1"]).check_returncode()
    time.sleep(2)
    window = kde._run(["xdotool", "search", "--onlyvisible", "--class", "^dolphin$"])
    assert window.returncode == 0 and window.stdout.strip(), "Dolphin did not open"
    print("admitted", sorted(ss._units),flush=True)
    kde._run(["import", "-window", "root", "-resize", "1100x", "/tmp/file.jpg"]).check_returncode()
    if os.environ.get("CHECK_DESKTOP_CLICKS") == "1":
        win = window.stdout.splitlines()[0]
        action = Path("/tmp/wine-action")
        def click(confirm=False):
            kde._run(["xdotool", "mousemove", "--window", win, "445", "91",
                      "click", "--repeat", "2", "--delay", "90", "1"]).check_returncode()
            if confirm:
                # The stock Dolphin prompt stays enabled. Consent only to this
                # fixture on an offline ARM VM with no installed Wine.
                time.sleep(1)
                title = kde._run(["xdotool", "getactivewindow", "getwindowname"]).stdout.strip()
                print("dialog", title, flush=True)
                assert title == "Dolphin"
                kde._run(["xdotool", "mousemove", "945", "516", "click", "1"]).check_returncode()
            end = time.monotonic() + 5
            while not action.is_file() and time.monotonic() < end:
                time.sleep(.1)
            kde._run(["import", "-window", "root", "-resize", "1100x", "/tmp/after-click.jpg"]).check_returncode()
            return action.read_text().splitlines()
        assert click(confirm=True) == [str(exe.parent), str(home / ".wine"), str(exe)]
        print("EXE double-click dispatched", flush=True)
        msi = exe.with_suffix(".msi")
        exe.rename(msi)
        msi.write_bytes(b"fixture")
        action.unlink()
        time.sleep(1)
        assert click() == [str(msi.parent), str(home / ".wine"), "msiexec", "/i", str(msi)]
        print("MSI double-click dispatched", flush=True)
        recorder.unlink()
        action.unlink()
        msi.unlink()
    if not restore:
        kde._call(*SHELL, "panels()[0].remove();")
        time.sleep(1)
    from gem_preview.managed import Desktop
    from gem_preview.desktop_runtime import Native
    desk = Desktop(Native())
    desk.ss, desk.binding = ss, dict(identity=[None, None, ss.generation])
    desk.enroll_windows()
    print("open clients", [(p, u.spec.kind) for p,u in ss._windows.items()], flush=True)
    assert any(u.spec.kind == "application" for u in ss._windows.values())
    print("closing", flush=True)
    result = ga.execute_finish_capture(ss, finish_plan=plan, phase_timeout_s=20, echild_timeout_s=12)
    (ctrl / "report.json").write_text(json.dumps(result, indent=2))
    print("result", result.get("passed"), result.get("stage"), result.get("error"), result.get("drain",{}).get("error"),
          result.get("drain",{}).get("phases",{}).get("5_desktop_services",{}).get("desktop_adapter"), flush=True)
    ss.shutdown_supervisor()
    if not result.get("passed"):
        raise RuntimeError("unverified Finish")


if __name__ == "__main__":
    main()
