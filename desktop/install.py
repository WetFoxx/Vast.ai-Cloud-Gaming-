"""Build-time desktop defaults. Never writes to /home, /root or /etc/skel."""
import base64
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess as sp

# Ubuntu kinit requests CAP_SYS_RESOURCE just for OOM priority tuning.
# Docker lacks it by design. Drop that file capability rather than granting it.
helper, = Path("/usr/lib").glob("*-linux-gnu/libexec/kf5/start_kdeinit")
if "security.capability" in os.listxattr(helper):
    os.removexattr(helper, "security.capability")

src = Path(__file__).parent
base = Path("/usr/share/vastgame-desktop")
base.mkdir(exist_ok=False)
xdg = base / "xdg"
xdg.mkdir()
apps = Path("/usr/share/applications")
mark = (src / "logo-mark.png").read_bytes()
icon = Path("/usr/share/icons/hicolor/256x256/apps/vastgame.png")
icon.parent.mkdir(parents=True, exist_ok=True)
icon.write_bytes(mark)
svg = (src / "wallpaper.svg").read_text()
rng = random.Random(527)
stars = ''.join(f'<circle cx="{rng.randrange(3840)}" cy="{rng.randrange(1090)}" '
                f'r="{rng.choice([1,1,1,2,3])}" opacity=".{rng.randrange(2,8)}"/>' for _ in range(520))
svg = svg.replace("STARS", stars).replace("MARK", "data:image/png;base64," + base64.b64encode(mark).decode())
paper = base / "Twilight.png"
sp.run(["rsvg-convert", "-o", paper], input=svg.encode(), check=True)
if paper.read_bytes()[16:24] != bytes.fromhex("00000f0000000870"):
    raise ValueError("4K wallpaper missing")
for name in ("layout.js", "open.py"):
    shutil.copyfile(src / name, base / name)
# Do not install a user service manager, lock screen or file indexer in the container.
defaults = {
    "startkderc": "[General]\nsystemdBoot=false",
    "ksmserverrc": "[General]\nloginMode=emptySession\nconfirmLogout=false",
    "kscreenlockerrc": "[Daemon]\nAutolock=false\nLockOnResume=false",
    "ksplashrc": "[KSplash]\nEngine=none\nTheme=None",
    "baloofilerc": "[Basic Settings]\nIndexing-Enabled=false",
    "kded5rc": "[Module-kscreen]\nautoload=false",
    "kwinrc": "[Compositing]\nEnabled=false",
    "plasmarc": "[Theme]\nname=breeze-dark",
    "dolphinrc": "[General]\nRememberOpenedTabs=false",
}
colors = Path("/usr/share/color-schemes/BreezeDark.colors").read_text()
if "[General]" not in colors:
    raise ValueError("Breeze Dark is missing")
defaults["kdeglobals"] = colors + (
    "\n[KDE]\nLookAndFeelPackage=org.kde.breezedark.desktop\nSingleClick=false\nwidgetStyle=Breeze\n[Icons]\nTheme=breeze-dark")
mimes = ("application/vnd.microsoft.portable-executable", "application/x-msdownload",
         "application/x-ms-dos-executable", "application/x-msi", "application/x-ms-ne-executable")
defaults["kde-mimeapps.list"] = "[Default Applications]\ninode/directory=org.kde.dolphin.desktop;\n" + "\n".join(
    t + "=vg-wine.desktop;" for t in mimes)
for name, text in defaults.items():
    (xdg / name).write_text(text + "\n")

paths = [icon, paper, base/"open.py", base/"layout.js", *xdg.iterdir()]
for key, label, name, pic in (
        ("steam", "Steam", "Steam", "steam"),
        ("games", "Games", "Игры", "folder-games"),
        ("mods", "Mods", "Моды", "folder-development"),
        ("downloads", "Downloads", "Загрузки", "folder-download"),
        ("documents", "Documents", "Документы", "folder-documents"),
        ("wine", "Open with Wine", "Открыть через Wine", "wine")):
    p = apps / f"vg-{key}.desktop"
    flags = " %f\nNoDisplay=true\nMimeType=" + ";".join(mimes) + ";" if key == "wine" else ""
    p.write_text(f"[Desktop Entry]\nType=Application\nName={label}\nName[ru]={name}\nIcon={pic}\n"
                 f"Exec=/usr/bin/python3 -I -B {base}/open.py {key}{flags}\nTerminal=false\nCategories=Game;\n")
    sp.run(["desktop-file-validate", p], check=True)
    paths.append(p)
sp.run(["update-desktop-database", apps], check=True)
versions = sp.check_output(["dpkg-query", "-W", r"-f=${binary:Package}=${Version}\n"], text=True)
(base / "packages.txt").write_text(versions)
paths.append(base / "packages.txt")
(base / "profile.json").write_text(json.dumps({
    "adapter": "kde-plasma-5.27-x11",
    "files": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
}, sort_keys=True) + "\n")
