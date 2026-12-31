"""One-shot KDE file action. No shell expansion, fallback execution or retry."""
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import sys

HOME = Path("/home/user")
WORK = Path("/home/GEM")
FOLDERS = dict(games="Downloads/Games", mods="Mods", downloads="Downloads", documents="Documents")


def wine_launch(target, env):
    # Reuse the library's prefix policy for selected units. Never attach system
    # Wine to Proton's compatdata, or silently change an installed program's prefix.
    if (not target.is_absolute() or target.resolve(strict=True) != target
            or target.suffix.lower() not in (".exe", ".msi")
            or any(p.casefold() in {"compatdata", "steamapps", ".steam", "pfx"} for p in target.parts)
            or not target.is_file() or target.stat().st_mode & (stat.S_ISUID | stat.S_ISGID)):
        raise ValueError("unbound target")
    games = WORK / "Games"
    if target.is_relative_to(games):
        from gem_preview.library import wine_prefix
        parts = target.relative_to(games).parts
        if len(parts) < 2:
            raise ValueError("missing unit")
        prefix = wine_prefix(games / parts[0], target)
        shared = WORK / "Shared"
        if shared.resolve(strict=True) != shared or not shared.is_dir():
            raise ValueError("missing shared profile")
        env.update(HOME=str(shared), XDG_CONFIG_HOME=str(shared / ".config"),
                   XDG_DATA_HOME=str(shared / ".local/share"), XDG_CACHE_HOME=str(shared / ".cache"))
    else:
        prefix = HOME / ".wine"
        roots = [p.parent for p in target.parents if p.name == "drive_c"]
        if roots and roots != [prefix]:
            raise ValueError("unknown prefix")
        if (target.is_relative_to(WORK) or not target.is_relative_to(HOME)
                or any((p / "dosdevices").exists() and p != prefix for p in target.parents)):
            raise ValueError("unknown profile")
    wine = shutil.which("wine", path="/usr/local/bin:/usr/bin:/bin")
    if prefix.resolve() != prefix or not wine:
        raise ValueError("unavailable prefix or Wine")
    env["WINEPREFIX"] = str(prefix)
    return [wine, *(["msiexec", "/i"] if target.suffix.lower() == ".msi" else []), str(target)]


def admit(sock, generation):
    req = dict(op="admit_desktop_exec", expected_generation=generation)
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(8)
        channel.connect(sock)
        channel.sendall(json.dumps(req).encode() + b"\n")
        with channel.makefile("rb") as stream:
            reply = json.loads(stream.readline(8192))
    if (not isinstance(reply, dict) or reply.get("admitted") is not True or reply.get("peer_pid") != os.getpid()
            or reply.get("generation") != generation):
        # A sealed session must not gain a dialog in response to a rejected launch.
        sys.exit(75)


def command(args):
    generation = int(os.environ["GEM_SS_GENERATION"])
    sock = os.environ["GEM_SS_SOCKET"]
    env = {k: os.environ[k] for k in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
            "XDG_CONFIG_DIRS", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE", "LANG", "USER",
            "LOGNAME", "XAUTHORITY", "PULSE_SERVER") if k in os.environ}
    env.update(HOME=str(HOME), PATH="/usr/local/bin:/usr/bin:/bin:/usr/games", GEM_SS_SOCKET=sock)
    cwd = HOME
    if len(args) == 1 and args[0] in FOLDERS:
        path = HOME / FOLDERS[args[0]]
        if args[0] == "games" and (WORK / "Games").is_dir():
            path = WORK / "Games"
        if not path.is_dir():
            raise ValueError("missing directory")
        argv = ["/usr/bin/dolphin", str(path)]
    elif args == ["steam"]:
        argv = ["steam", "steam://open/games"]
    elif len(args) == 2 and args[0] == "wine":
        target = Path(args[1])
        cwd = target.parent
        argv = wine_launch(target, env)
    else:
        raise ValueError("invalid action")
    os.chdir(cwd)
    env["GEM_SS_GENERATION"] = str(generation)
    return argv, env


def launch(args):
    # Even an error dialog is a new application. Never create it on a
    # missing, closed or ambiguous channel, or after a failed exec.
    sock = os.environ["GEM_SS_SOCKET"]
    generation = int(os.environ["GEM_SS_GENERATION"])
    try:
        argv, env = command(args)
    except (OSError, ValueError, ImportError, RuntimeError):
        argv = ["/usr/bin/kdialog", "--title", "VASTGAME Desktop", "--sorry",
                "Не удалось открыть файл. Проверьте его расположение и профиль в библиотеке GEM."]
        env = os.environ.copy()
    admit(sock, generation)
    os.execvpe(argv[0], argv, env)


if __name__ == "__main__":
    if os.getuid() != 1000 or os.geteuid() != 1000:
        sys.exit(77)
    sys.path.insert(0, "/opt/vastgame/gem-test/agent.pyz")
    try:
        launch(sys.argv[1:])
    except (OSError, ValueError, KeyError, RuntimeError):
        sys.exit(75)
