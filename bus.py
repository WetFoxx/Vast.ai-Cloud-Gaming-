"""Run in a fresh offline Linux container as root, with the live desktop account IDs."""
import json
import os
from pathlib import Path
import stat
import subprocess
import time

from gem_r0_lifecycle.adapters import DbusSessionAdapter
from gem_r0_lifecycle.model import CoverageManifest
from gem_r0_lifecycle.process_tree import wait_domain
from gem_r0_lifecycle.supervisor import SessionSupervisor


def main():
    if (not __debug__ or os.getuid() != 0 or not Path("/.dockerenv").is_file()
            or sorted(os.listdir("/sys/class/net")) != ["lo"]):
        raise RuntimeError("requires isolated test container")
    uid, gid = 1000, 100
    run, ctrl, home = map(Path, ("/run/gem-r0-ss", "/tmp/agent", "/tmp/profile"))
    run.mkdir()
    run.chmod(0o755)  # r0-bootstrap-entrypoint.sh
    os.umask(0o077)  # gem_preview.agent.main, before any D-Bus service is registered
    for p in (ctrl, home):
        p.mkdir()
    os.chown(home, uid, gid)
    db = DbusSessionAdapter(runtime_dir=run/"dbus", ss_socket_path=run/"ss.sock",
                            uid=uid, gid=gid, session_env={"HOME": str(home)})
    ss = SessionSupervisor(runtime_dir=run, state_file=ctrl/"state.json", management_gate_dir=ctrl/"gate",
                           coverage_manifest=CoverageManifest([str(home)], str(ctrl), [str(run)]),
                           dbus_adapter=db, user_socket_gid=gid, user_socket_mode=0o660)
    ss.ledger.use_parent_wait()
    ss.initialize()
    send = ["/usr/bin/dbus-send", "--session", "--print-reply", "--reply-timeout=2000",
            "--dest=org.freedesktop.DBus", "/org/freedesktop/DBus"]
    iface = "org.freedesktop.DBus."
    name = "org.gem.Probe"
    service = name + ".service"
    # A real one-shot activation. RequestName takes ownership and then exits.
    spec = " ".join([*send, iface+"RequestName", "string:"+name, "uint32:4"])
    (home/service).write_text(f"[D-BUS Service]\nName={name}\nExec={spec}\n")
    db.register_service_files([home], skip_wait_proxies=True)

    def call(method, *args):
        return wait_domain.run([*send, iface+method, *args], env=dict(DBUS_SESSION_BUS_ADDRESS=db.bus_address),
                               user=uid, group=gid, extra_groups=(), stdin=subprocess.DEVNULL,
                               text=True, capture_output=True, timeout=4)

    def listed(expected):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            reply = call("ListActivatableNames")
            if reply.returncode == 0 and (name in reply.stdout) == expected:
                return
            time.sleep(.025)
        raise AssertionError((expected, reply.stdout, reply.stderr))

    def mode(p):
        return oct(stat.S_IMODE(p.stat().st_mode))

    try:
        try:
            db.start(ss)
        finally:
            print("modes", {p.name: mode(p) for p in (db.runtime_dir, db.conf_path, db.service_dir,
                   db.service_dir/service, db.empty_service_dir, db.socket_dir, db.runtime_dir/"dbus-daemon.log")})
            if not db.bus_socket.exists():
                print((db.runtime_dir/"dbus-daemon.log").read_text()[-400:])
        listed(True)
        reply = call("StartServiceByName", "string:"+name, "uint32:0")
        assert reply.returncode == 0 and "uint32 1" in reply.stdout, reply.stderr
        assert db.seal_activation(ss)["sighup_reload_sent"]
        listed(False)
        reply = call("StartServiceByName", "string:"+name, "uint32:0")
        assert reply.returncode and "ServiceUnknown" in reply.stderr, reply.stderr
        db.reopen(ss)
        listed(True)
        record, = ss.status()["admitted_dbus_activations"]
        assert (record["peer_uid"], record["service_name"], record["generation"]) == (uid, name, ss.generation)
        assert not ctrl.stat().st_mode & 0o077
        assert mode(ss.control_socket_path) == mode(db.runtime_dir/"dbus-daemon.log") == "0o600"
        assert mode(db.socket_dir) == "0o700" and db.socket_dir.stat().st_uid == uid
        for p in (db.runtime_dir, db.service_dir, db.empty_service_dir, db.service_dir/service,
                  db.conf_path, db.runtime_dir/f"activate-{name}.sh"):
            st = p.stat()
            assert st.st_uid == 0 and st.st_gid == gid and not st.st_mode & 0o027, p
        assert os.umask(0o077) == 0o077
        assert db.stop_bus(ss)["bus_stopped"]
        print(json.dumps(dict(uid=uid, gid=gid, arch=os.uname().machine, kernel=os.uname().release,
                              activation=True, seal=True, reopen=True, private=True, stopped=True)))
    finally:
        ss.shutdown_supervisor()


if __name__ == "__main__":
    main()
