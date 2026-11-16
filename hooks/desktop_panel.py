"""Keeps the desktop panel running, started from the hook.

Nothing in a container can draw a window on your desktop, so the always-on-top
panel has to be a host process. The hooks are the only thing this project runs
on the host, which makes them the only place that can start one - the same
trick :mod:`session_watch` uses to check that sessions are still alive.

So `docker compose up -d` is the whole setup: the container stages the panel
beside the hook payload, and the next Claude session to fire a hook brings the
panel up. It appears when there is something to show, which is when it earns
its place on screen.

Three things stop it being a nuisance:

* It is only staged when TRAFFICLIGHT_DESKTOP_PANEL is on, so a machine that
  never asked for it has nothing to start.
* The panel heartbeats a lock file, so a second one is never started - however
  you started the first, `run.py` included.
* Quit means quit: the panel stamps the moment you chose it, and this refuses
  to start one again until the next `docker compose up` writes a later stamp.
  Collapsing to the badge is the everyday gesture, and the panel remembers
  that by itself - an auto-started panel comes back exactly as you left it.

And one thing stops it being a mystery: when the panel *cannot* start - the
host's Python has no tkinter, which is the normal state of a Debian or Ubuntu
box and of Homebrew's Python - the hook says so instead of giving up quietly.
It reports what happened to the server, so the browser panel can show the
one-line fix, and it posts a single desktop notification per `docker compose
up`. Nothing in the container can install a package on your machine, so this
is the closest `docker compose up` can get to doing it for you.
"""

import json
import os
import sys
import tempfile
import time

STATE_DIR = os.path.join(tempfile.gettempdir(), "claude-trafficlight")

# The panel touches this every few seconds while it runs.
LOCK = os.path.join(STATE_DIR, "panel.lock")
LOCK_STALE = 30.0

PAYLOAD_DIR = os.path.dirname(os.path.abspath(__file__))
PANEL_DIR = os.path.join(PAYLOAD_DIR, "panel")
PANEL = os.path.join(PANEL_DIR, "panel.py")

# Written by the container on every startup, and by the panel when you quit.
STARTED_STAMP = os.path.join(PAYLOAD_DIR, "panel-started.json")
QUIT_STAMP = os.path.join(PAYLOAD_DIR, "panel-quit.json")
# Written when the "tkinter is missing" notification has been shown, so it is
# shown once per `docker compose up` rather than once per hook.
NOTICE_STAMP = os.path.join(PAYLOAD_DIR, "panel-notice.json")

APP_NAME = "Claude Traffic Light"


def _stamp(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh).get("at")
    except Exception:
        return 0.0
    return float(value) if isinstance(value, (int, float)) else 0.0


def write_quit_stamp():
    """Called by the panel when you quit it deliberately."""
    try:
        with open(QUIT_STAMP, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time()}, fh)
        return True
    except OSError:
        return False


def was_quit():
    """True while a deliberate quit still stands.

    The container rewrites the started stamp on every `docker compose up`, so
    that is what brings the panel back - a deliberate act, and the same command
    that turned it on in the first place.
    """
    return _stamp(QUIT_STAMP) > _stamp(STARTED_STAMP)


def running():
    """True while a panel is alive, whoever started it."""
    try:
        age = time.time() - os.path.getmtime(LOCK)
    except OSError:
        return False
    if age > LOCK_STALE:
        return False
    try:
        with open(LOCK, "r", encoding="utf-8") as fh:
            pid = int((fh.read().strip() or "0").split(",")[0])
    except Exception:
        return True            # fresh but unreadable: assume it is there
    if pid <= 0:
        return True
    try:
        import session_watch

        return session_watch.pid_alive(pid)
    except Exception:
        return True


def touch_lock(pid=None):
    """The panel's heartbeat. Also claims the lock before a launch, so two
    hooks firing at the same instant cannot start two panels."""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOCK, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid() if pid is None else pid) + ","
                     + str(int(time.time())))
        return True
    except OSError:
        return False


def clear_lock():
    try:
        os.remove(LOCK)
    except OSError:
        pass


def owner_pid():
    """The live pid currently holding a fresh panel lock, or 0.

    Unlike running(), which answers "is a panel up?" and errs towards yes, this
    names the holder so a panel can tell whether the lock is *its own* or
    another panel's. 0 when the lock is missing, stale, unreadable, or its
    holder has exited.
    """
    try:
        age = time.time() - os.path.getmtime(LOCK)
    except OSError:
        return 0
    if age > LOCK_STALE:
        return 0
    try:
        with open(LOCK, "r", encoding="utf-8") as fh:
            pid = int((fh.read().strip() or "0").split(",")[0])
    except Exception:
        return 0
    if pid <= 0:
        return 0
    try:
        import session_watch

        return pid if session_watch.pid_alive(pid) else 0
    except Exception:
        return 0


def should_yield(mypid):
    """True when another, older panel already owns the lock, so this one should
    stand down.

    Duplicates can still be started - two hooks firing in the instant before a
    panel claims the lock, or a panel that stalled long enough for its lock to
    go stale and a replacement to spawn. Exactly one should survive, so the rule
    is deterministic: the lowest live pid wins. Every higher-pid panel yields to
    it the moment it reads a lower owner, and the lowest never yields, so a
    cluster of panels collapses to one within a heartbeat or two.
    """
    owner = owner_pid()
    return bool(owner) and owner != mypid and owner < mypid


def have_tk():
    """Whether this interpreter can draw a panel at all.

    The hook and the panel run under the same interpreter, so asking here is
    asking the right question.
    """
    try:
        import importlib.util

        return importlib.util.find_spec("tkinter") is not None
    except Exception:
        return False


# --- saying so when it cannot start ------------------------------------------


def _os_release_ids():
    """The distribution and its family, lower-cased: ["pop", "ubuntu", "debian"]."""
    ids = []
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as fh:
            for line in fh:
                key, _, value = line.partition("=")
                if key.strip() in ("ID", "ID_LIKE"):
                    ids.extend(value.strip().strip('"').strip("'").lower().split())
    except OSError:
        pass
    return ids


def tk_install_command(platform=None, ids=None, exe=None):
    """The command that would give this host's Python tkinter, or "".

    A runnable string, not prose - install.py offers to run it. Empty when
    there is nothing sensible to run: on Windows tkinter comes with the
    python.org installer and is only missing when it was unticked.
    """
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        exe = sys.executable if exe is None else exe
        exe = (exe or "").lower()
        if "/homebrew/" in exe or "/usr/local/cellar/" in exe or "/usr/local/opt/" in exe:
            return "brew install python-tk"
        return ""
    if not platform.startswith("linux"):
        return ""
    ids = _os_release_ids() if ids is None else [str(i).lower() for i in ids]
    for name in ids:
        if name in ("debian", "ubuntu", "pop", "linuxmint", "elementary",
                    "zorin", "kali", "raspbian", "neon"):
            return "sudo apt install -y python3-tk"
        if name in ("fedora", "rhel", "centos", "rocky", "almalinux", "nobara"):
            return "sudo dnf install -y python3-tkinter"
        if name in ("arch", "manjaro", "endeavouros", "cachyos", "garuda"):
            return "sudo pacman -S --needed tk"
        if name in ("opensuse", "opensuse-tumbleweed", "opensuse-leap", "suse", "sles"):
            return "sudo zypper install -y python3-tk"
        if name == "alpine":
            return "sudo apk add python3-tkinter"
        if name in ("void",):
            return "sudo xbps-install -S python3-tkinter"
        if name in ("nixos",):
            return ""
    return ""


def tk_install_hint(platform=None, ids=None, exe=None):
    """One line a person can act on. Always says something."""
    platform = sys.platform if platform is None else platform
    command = tk_install_command(platform, ids, exe)
    if command:
        return command
    if platform == "darwin":
        return ("install Python from python.org, which includes tkinter, "
                "or 'brew install python-tk' for a Homebrew Python")
    if platform.startswith("linux"):
        return "install your distribution's tkinter package for Python 3 (often python3-tk)"
    if platform == "win32":
        return "re-run the Python installer, choose Modify, and tick 'tcl/tk and IDLE'"
    return "install tkinter for this Python"


def report():
    """What happened to the panel on this host, for the server.

    The hook sends this with every event. It is the only way the browser panel
    can know why the desktop one never appeared: the reasons are all on the
    host, and the container cannot see any of them.
    """
    if os.environ.get("CLAUDE_LIGHT_PANEL", "1") in ("0", "false", "no"):
        return {"state": "off"}
    if not os.path.exists(PANEL):
        return {"state": "unstaged"}
    if not have_tk():
        return {
            "state": "no_tk",
            "hint": tk_install_hint(),
            "python": sys.executable or "",
            "platform": sys.platform,
        }
    if was_quit():
        return {"state": "quit"}
    if running():
        return {"state": "running"}
    return {"state": "stopped"}


def _notify(title, body):
    """Post a desktop notification, without waiting for it. Linux and macOS
    only: Windows has no one-liner for this, and the browser banner is there.
    Returns True if something was launched."""
    import shutil
    import subprocess

    args = None
    if sys.platform.startswith("linux"):
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        if shutil.which("notify-send"):
            args = ["notify-send", "--app-name=" + APP_NAME,
                    "--icon=dialog-information", title, body]
    elif sys.platform == "darwin":
        if shutil.which("osascript"):
            script = ('display notification "%s" with title "%s"'
                      % (body.replace('"', "'"), title.replace('"', "'")))
            args = ["osascript", "-e", script]
    if not args:
        return False
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    except Exception:
        return False
    return True


def notify_missing_tk(post=None):
    """Say once, on the desktop, that the panel wants tkinter.

    Once per `docker compose up`: that rewrites the started stamp, and a notice
    older than it has not been shown for this start. Every hook after the first
    costs one stat and says nothing.
    """
    post = _notify if post is None else post
    if _stamp(NOTICE_STAMP) >= _stamp(STARTED_STAMP):
        return False
    try:
        with open(NOTICE_STAMP, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time()}, fh)
    except OSError:
        return False        # cannot remember having said it, so do not say it
    hint = tk_install_hint()
    return bool(post(APP_NAME + ": the desktop panel needs tkinter",
                     "This Python has no tkinter, so only the browser panel is "
                     "running. Fix: " + hint + " - then start a new Claude "
                     "session."))


def interpreter():
    """The interpreter to launch with - pythonw where there is one, so no
    console flashes up behind the panel."""
    exe = sys.executable
    if not exe:
        return ""
    if sys.platform == "win32":
        base = os.path.basename(exe).lower()
        if base.startswith("python"):
            windowed = os.path.join(os.path.dirname(exe),
                                    base.replace("python", "pythonw", 1))
            if os.path.exists(windowed):
                return windowed
    return exe


def ensure_running():
    """Start the panel if it is wanted, absent, and possible."""
    if os.environ.get("CLAUDE_LIGHT_PANEL", "1") in ("0", "false", "no"):
        return False
    if not os.path.exists(PANEL):
        return False           # not staged: this machine did not ask for it
    if not have_tk():
        # The one failure worth interrupting for: the user asked for the panel
        # and this machine cannot draw it. Said once per docker compose up.
        try:
            notify_missing_tk()
        except Exception:
            pass
        return False
    if was_quit() or running():
        return False
    exe = interpreter()
    if not exe:
        return False
    import subprocess

    touch_lock()               # claimed under this pid until the panel takes over
    kwargs = {"cwd": PANEL_DIR, "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x08000000   # DETACHED | NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([exe, PANEL], **kwargs)
    except Exception:
        clear_lock()
        return False
    # Hand the lock straight to the panel we just started. The pre-claim above
    # was under this hook's pid, which dies the moment the hook returns - a few
    # seconds before the panel comes up and starts its own heartbeat. In that
    # gap running() would read a dead pid and the next hook would start a
    # second panel. The panel's pid is alive for the whole of that gap, so
    # writing it closes the window.
    touch_lock(proc.pid)
    return True


def main(argv):
    """Run by hand: say what it would do, and do it."""
    if len(argv) > 1 and argv[1] == "--status":
        print("staged:  " + ("yes" if os.path.exists(PANEL) else "no"))
        print("running: " + ("yes" if running() else "no"))
        print("quit:    " + ("yes, until the next docker compose up"
                             if was_quit() else "no"))
        print("tkinter: " + ("yes" if have_tk() else
                             "no  (fix: " + tk_install_hint() + ")"))
        print("python:  " + (sys.executable or "?"))
        return 0
    print("started" if ensure_running() else "not started (see --status)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception:
        sys.exit(0)
