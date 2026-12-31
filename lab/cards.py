"""Two clean networkless containers. Not a Vast or NVENC qualification."""
import os, sys, shutil, time, traceback
from pathlib import Path
from gem_preview.engine import Engine
from gem_preview.desktop_runtime import capture_agent, platforms_env
from gem_preview.managed import Desktop
from gem_preview.journal import private
from gem_r0_lifecycle.adapters import DbusSessionAdapter
from gem_r0_lifecycle.model import ShutdownPhase, UnitSpec
from gem_r0_lifecycle.topology import discover_coverage
from gem_r0_lifecycle.plasma import installed, KdePlasma527Adapter, SHELL
from gem_r0_lifecycle.supervisor import SessionSupervisor

phase = sys.argv[1]
assert __debug__ and phase in ("A","B","verify") and installed()
assert Path("/.dockerenv").is_file() and os.getuid()==0 and os.listdir("/sys/class/net")==["lo"]
base=private(Path("/lab"))
binary=Path("/usr/local/bin/restic")
class Plasma:
    uid, gid = 1000,100
    name="Plasma X11 / clean test"
    workspace, marker = Path("/home/GEM"),Path("/home/.gem-selection")
    integrated=False
    cold_profile=True
    probe_display=None
    def preflight(self,engine):
        assert not self.workspace.exists() and not self.marker.exists()
        assert not Path("/home/user/.config/dolphinrc").exists()
    def prepare(self,engine):
        ctrl=private(base/"control")
        run=Path("/run/gem-r0-ss")
        run.mkdir(mode=0o755)
        db=DbusSessionAdapter(runtime_dir=run/"dbus",ss_socket_path=run/"ss.sock",uid=self.uid,gid=self.gid)
        kde=KdePlasma527Adapter(uid=self.uid,gid=self.gid,user_home="/home/user",display=":77",
                                  dbus_address=db.bus_address,xdg_runtime_dir="/run/user/1000")
        db.session_env.update(kde.environment(run/"ss.sock"))
        cm=discover_coverage(management_root=ctrl,ss_runtime_dir=run,base_root="/home",
                             xdg_runtime_dir="/run/user/1000",management_owned_files=[str(ctrl/"gate")],
                             desktop_adapter_name=kde.name,desktop_adapter_version=kde.version)
        assert cm.included_roots==["/home"] and cm.mountinfo_sha256
        print(phase,"coverage",cm.included_roots,"mountinfo bound")
        ss=SessionSupervisor(runtime_dir=run,state_file=ctrl/"state.json",management_gate_dir=ctrl/"gate",
                           coverage_manifest=cm,desktop_adapter=kde,dbus_adapter=db,
                           user_socket_gid=self.gid,user_socket_mode=0o660,scenario="session")
        ss.ledger.use_parent_wait()
        return ss,capture_agent(engine,ss,ctrl,native=False)
    def start(self,ss):
        ss.admit_and_spawn(UnitSpec(unit_id="xorg",argv=["/usr/bin/Xvfb",":77","-screen","0",
           "1920x1200x24","-noreset","-nolisten","tcp"],uid=0,gid=0,
           phase=ShutdownPhase.GRAPHICAL_INFRA,kind="service",start_new_session=True))
        db, kde=ss.dbus_adapter,ss.desktop_adapter
        db.register_service_files([Path("/usr/share/dbus-1/services")],skip_wait_proxies=kde.skip_wait_proxies)
        db.start(ss)
        kde.start(ss)
        time.sleep(2)
        assert kde._call(*SHELL, 'print(panels()[0].location+":"+desktops()[0].wallpaperPlugin);')=="bottom:org.kde.image"
        flags=["--file","dolphinrc","--group","General","--key","ShowFullPath"]
        if phase!="A":
            assert kde._run(["kreadconfig5",*flags]).stdout.strip()=="true"
            print("B restored Dolphin setting")
        kde._run(["kwriteconfig5",*flags,"true"]).check_returncode()
        print(phase,"Plasma live")
    def environment(self, ss):
        return dict(platforms_env(self.workspace/"Shared",":77"),USER="user",LOGNAME="user",
                    XDG_RUNTIME_DIR="/run/user/1000",DBUS_SESSION_BUS_ADDRESS=ss.dbus_adapter.bus_address)
    def window_role(self,ss,ident):
        return "application"
def invoke(name, **args):
    print(phase, name)
    def exception(frame,event,arg):
        if event=="exception" and frame.f_code.co_name=="call" and frame.f_code.co_filename.endswith("/engine.py"):
            traceback.print_exception(*arg)
        return exception
    sys.settrace(exception)
    try:
        if engine.desktop:
            from gem_preview.agent import dispatch
            from gem_preview.journal import uid
            from gem_r0_lifecycle.ssh_admin_gateway import _library_request
            state=engine.state()
            msg=dict(action=name,data=args,protocol=1,id=uid(),expected={k:state[k] for k in ("instance","run","head")})
            assert _library_request(msg,sealed=False)
            reply=dispatch(engine,msg)
        else:
            reply=engine.call(name,args)
    finally:sys.settrace(None)
    assert reply["ok"] and not reply["state"]["delete_allowed"],reply.get("error")
    return reply["state"]
def ids(state):
    assert len(state["cards"])==2
    one,=[c["id"] for c in state["cards"] if c["kind"]=="linux"]
    other,=[c["id"] for c in state["cards"] if c["id"]!=one]
    return one,other
if phase=="A":
    engine=Engine(base,binary)
    alpha,beta=Path("/fixture/Alpha"),Path("/fixture/Beta")
    alpha.mkdir(parents=True)
    beta.mkdir()
    shutil.copy("/fixture/player",alpha/"player")
    (alpha/"slot1.sav").write_text("0")
    (beta/"resources").write_bytes(b"excluded-but-retained")
    invoke("import",path=str(alpha))
    one,other=ids(invoke("import",path=str(beta)))
    shared=Path(invoke("start",ids=[one],clean=False)["workspace"])/"Shared"
    (shared/".config/Title").mkdir(parents=True,exist_ok=True)
    (shared/".config/Title/user.sav").write_text("35")
    (shared/"данные.bin").write_bytes(b"\xff\x01\x00")
    invoke("finish")
else:
    assert {p.name for p in base.iterdir()}=={"vault"}
if phase=="verify":
    desktop=Desktop(Plasma())
    engine=Engine(base,binary,desktop=desktop)
    one,other=ids(engine.state())
    root=Path(invoke("start",ids=[one,other],clean=False)["workspace"])
    resources,=root.rglob("resources")
    slot,=root.rglob("slot1.sav")
    assert resources.read_bytes()==b"excluded-but-retained" and slot.read_text()=="4"
    assert (root/"Shared/.config/Title/user.sav").read_text()=="39"
    assert (root/"Shared/последняя запись.bin").read_bytes()==b"last"
    assert invoke("finish")["desktop"]["verified"]
    desktop.close()
    engine.session.store.check()
    print("verified both independent groups + slot 4 + preferences 39 + delayed save")
    sys.exit(0)
desktop=Desktop(Plasma())
engine=Engine(base,binary,desktop=desktop)
try:
    state=engine.state()
    one,other=ids(state)
    assert state["last_selection"]==[one]
    opened=invoke("start",ids=[one],clean=False)
    assert opened["desktop"]["phase"]=="playing" and {c["id"] for c in opened["cards"] if c["selected"]}=={one}
    root=Path(opened["workspace"])
    shared=root/"Shared"
    assert not list(root.rglob("resources")) and (shared/"данные.bin").read_bytes()==b"\xff\x01\x00"
    slot,=root.rglob("slot1.sav")
    expected=0 if phase=="A" else 2
    assert slot.read_text()==str(expected)
    if phase!="A":
        assert (shared/"последняя запись.bin").read_bytes()==b"last"
    invoke("launch",id=one)
    until=time.monotonic()+12
    while not (shared/"start.dat").exists() or (shared/"start.dat").read_text()!=str(expected):
        assert time.monotonic()<until,"window did not load slot"
        time.sleep(.1)
    print(phase,"application loaded",expected)
    invoke("save")
    assert engine.session.active["checkpoint"]
    final=invoke("finish")
    assert final["desktop"]["verified"] and final["head"]!=state["head"] and not final["pending"]
    print(phase,"Finish verified",final["desktop"]["snapshot"])
finally:
    desktop.close()
