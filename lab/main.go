// Test-only executable. Replace this pid with the isolated X11 probe;
// no launcher waits on behalf of the managed program.
package main

import (
	"os"
	"syscall"
)

func main() {
	if syscall.Exec("/usr/bin/python3", []string{"python3", "-IB", "-c", `
from pathlib import Path
import os, signal, sys, time
from Xlib import X, Xatom, display
signal.alarm(100)
assert not any(k in os.environ for k in ("RESTIC_PASSWORD", "VAST_API_KEY", "RCLONE_CONFIG_T2_TOKEN"))
home = Path.home()
d = display.Display()
screen = d.screen()
w = screen.root.create_window(10, 10, 240, 150, 0, screen.root_depth, X.InputOutput,
                              X.CopyFromParent, background_pixel=screen.white_pixel)
w.set_wm_name("GEM integrated application")
stop = d.intern_atom("WM_DELETE_WINDOW")
w.set_wm_protocols([stop])
w.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
w.change_property(d.intern_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32,
                  [d.intern_atom("_NET_WM_WINDOW_TYPE_NORMAL")])
w.map()
d.sync()
slot = Path("slot1.sav")
value = int(slot.read_text())
slot.write_text(str(value + 1))
config = Path(os.environ["XDG_CONFIG_HOME"]) / "Title" / "user.sav"
assert config == home / ".config" / "Title" / "user.sav"
assert int(config.read_text()) == value + 35
config.write_text(str(value + 36))
(home / "start.dat").write_text(str(value))
while True:
    ev = d.next_event()
    if ev.type == X.ClientMessage and ev.data[1][0] == stop:
        slot.write_text(str(value + 2))
        config.write_text(str(value + 37))
        w.destroy()
        d.sync()
        d.close()
        status = 9 if Path("bad-status").exists() else 0
        if os.fork() == 0:
            time.sleep(.65)
            (home / "последняя запись.bin").write_bytes(b"last")
            os._exit(0)
        sys.exit(status)
`}, os.Environ()) != nil {
		os.Exit(77)
	}
}
