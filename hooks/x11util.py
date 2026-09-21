"""X11 window lookup and activation through libX11, with no helper programs.

The Linux half of click-to-focus. The panel used to lean on ``wmctrl`` or
``xdotool``, which almost no machine has installed by default - so on a fresh
Linux box a double-click on a session said "window not found" and nothing else.
libX11 itself is on every machine that can show an X window at all, and ctypes
can drive it well enough for the two things needed here:

    windows()       - every top-level window as (window id, owner pid, title)
    activate(wid)   - ask the window manager to raise and focus one of them

Both are shared between the hook, which records the window hosting a session
when it starts, and the panel, which raises it when you double-click. Under a
Wayland session this still sees XWayland windows and nothing else, which is
why the panel keeps ``wmctrl``/``xdotool`` as a fallback.

Everything here returns an empty answer rather than raising: no DISPLAY, no
libX11, a window manager that ignores the request - none of them may stop the
hook posting its event or the panel drawing its rows.
"""

import ctypes
import ctypes.util
import os
import sys
import time

IS_LINUX = sys.platform.startswith("linux")

# From X.h / Xatom.h.
_ClientMessage = 33
_SubstructureNotifyMask = 1 << 19
_SubstructureRedirectMask = 1 << 20
_XA_STRING = 31
_AnyPropertyType = 0

_lib = None
_lib_tried = False


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
        # XEvent is a union padded to 24 longs; keep the struct that large so
        # the server never reads past what we allocated.
        ("_pad", ctypes.c_long * 12),
    ]


def _load():
    """libX11, or None. Loaded once; a failure is remembered too."""
    global _lib, _lib_tried
    if _lib_tried:
        return _lib
    _lib_tried = True
    if not IS_LINUX:
        return None
    try:
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(name)
    except Exception:
        return None
    try:
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XDefaultRootWindow.restype = ctypes.c_ulong
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XGetWindowProperty.restype = ctypes.c_int
        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
            ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XSendEvent.restype = ctypes.c_int
        lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                   ctypes.c_long, ctypes.c_void_p]
        lib.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XMapRaised.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XSetErrorHandler.restype = ctypes.c_void_p
        lib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    except Exception:
        return None
    # A BadWindow for a window that closed between listing and use would
    # otherwise abort the whole process: Xlib's default handler calls exit().
    try:
        handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        lib._quiet_handler = handler_type(lambda d, e: 0)
        lib.XSetErrorHandler(lib._quiet_handler)
    except Exception:
        pass
    _lib = lib
    return lib


def available():
    """Whether there is an X display this process can talk to."""
    return bool(IS_LINUX and os.environ.get("DISPLAY") and _load())


class _Display(object):
    """Open the display for one operation and always close it after."""

    def __init__(self):
        self.lib = _load()
        self.dpy = None
        self.root = 0

    def __enter__(self):
        if not self.lib or not os.environ.get("DISPLAY"):
            return None
        try:
            self.dpy = self.lib.XOpenDisplay(None)
        except Exception:
            self.dpy = None
        if not self.dpy:
            return None
        self.root = self.lib.XDefaultRootWindow(self.dpy)
        return self

    def __exit__(self, *exc):
        if self.dpy:
            try:
                self.lib.XCloseDisplay(self.dpy)
            except Exception:
                pass
        return False

    def atom(self, name):
        return self.lib.XInternAtom(self.dpy, name.encode("ascii"), 0)

    def prop(self, window, name):
        """(format, [values]) of a property: longs for format 32, bytes
        otherwise. ([], 0) when the window has no such property."""
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        after = ctypes.c_ulong()
        data = ctypes.c_void_p()
        status = self.lib.XGetWindowProperty(
            self.dpy, window, self.atom(name), 0, 1 << 20, 0, _AnyPropertyType,
            ctypes.byref(actual_type), ctypes.byref(actual_format),
            ctypes.byref(nitems), ctypes.byref(after), ctypes.byref(data))
        if status != 0 or not data.value:
            return 0, []
        try:
            n = int(nitems.value)
            if actual_format.value == 32:
                values = list((ctypes.c_ulong * n).from_address(data.value))
            elif actual_format.value == 16:
                values = list((ctypes.c_ushort * n).from_address(data.value))
            else:
                values = ctypes.string_at(data.value, n)
            return int(actual_format.value), values
        finally:
            self.lib.XFree(data)

    def title(self, window):
        for name in ("_NET_WM_NAME", "WM_NAME"):
            fmt, raw = self.prop(window, name)
            if fmt == 8 and raw:
                return bytes(raw).decode("utf-8", "replace")
        return ""

    def pid(self, window):
        fmt, values = self.prop(window, "_NET_WM_PID")
        if fmt == 32 and values:
            return int(values[0])
        return 0

    def clients(self):
        fmt, values = self.prop(self.root, "_NET_CLIENT_LIST")
        return [int(v) for v in values] if fmt == 32 else []


def windows():
    """Every managed top-level window as (window id, owner pid, title).

    Windows that do not say who owns them are left out: without a pid they
    can never be matched to a session anyway.
    """
    out = []
    try:
        with _Display() as d:
            if d is None:
                return out
            for wid in d.clients():
                pid = d.pid(wid)
                if pid:
                    out.append((wid, pid, d.title(wid)))
    except Exception:
        return []
    return out


def active_window():
    """The window that has focus right now, or 0."""
    try:
        with _Display() as d:
            if d is None:
                return 0
            fmt, values = d.prop(d.root, "_NET_ACTIVE_WINDOW")
            return int(values[0]) if fmt == 32 and values else 0
    except Exception:
        return 0


def window_title(wid):
    try:
        with _Display() as d:
            return d.title(int(wid)) if d is not None and wid else ""
    except Exception:
        return ""


def activate(wid, wait=0.4):
    """Raise and focus a window. True once the window manager reports it as
    the active window, which is the only proof the request was honoured.

    Sends _NET_ACTIVE_WINDOW the way a pager would (source indication 2), which
    is what every EWMH window manager accepts from another client. Raising the
    window as well is for the few that honour the raise but not the focus.
    """
    try:
        wid = int(wid)
    except (TypeError, ValueError):
        return False
    if not wid:
        return False
    try:
        with _Display() as d:
            if d is None:
                return False
            ev = _XClientMessageEvent()
            ev.type = _ClientMessage
            ev.send_event = 1
            ev.display = d.dpy
            ev.window = wid
            ev.message_type = d.atom("_NET_ACTIVE_WINDOW")
            ev.format = 32
            ev.data[0] = 2          # source: a pager or taskbar, i.e. the user
            ev.data[1] = 0          # timestamp: CurrentTime
            ev.data[2] = 0          # our own active window: none
            mask = _SubstructureRedirectMask | _SubstructureNotifyMask
            d.lib.XSendEvent(d.dpy, d.root, 0, mask, ctypes.byref(ev))
            d.lib.XMapRaised(d.dpy, wid)
            d.lib.XSync(d.dpy, 0)
            deadline = time.time() + wait
            while True:
                fmt, values = d.prop(d.root, "_NET_ACTIVE_WINDOW")
                if fmt == 32 and values and int(values[0]) == wid:
                    return True
                if time.time() >= deadline:
                    return False
                time.sleep(0.03)
    except Exception:
        return False


# --- process ancestry --------------------------------------------------------

SHELLS = frozenset(("sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh",
                    "busybox", "env"))


def _proc_stat(pid):
    """(ppid, comm) from /proc, or (0, "")."""
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8", errors="replace") as fh:
            stat = fh.read()
        # comm is in parentheses and may itself contain spaces or parentheses.
        head, _, tail = stat.rpartition(")")
        comm = head.partition("(")[2]
        ppid = int(tail.split()[1])
        return ppid, comm
    except Exception:
        return 0, ""


def ancestry(pid, limit=16):
    """[(pid, comm)] for a process and its ancestors, nearest first.

    Stops below init. Uses /proc, which is what makes it cheap enough to run
    on every hook; where there is no /proc the answer is just the pid itself.
    """
    chain = []
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return chain
    seen = set()
    while pid > 1 and pid not in seen and len(chain) < limit:
        seen.add(pid)
        ppid, comm = _proc_stat(pid)
        chain.append((pid, comm))
        if not ppid:
            break
        pid = ppid
    return chain


def durable_owner(chain, skip=0):
    """The nearest ancestor likely to outlive a hook: the first one that is not
    a shell or the hook's own interpreter. `skip` drops the first few entries
    (the hook itself). Returns 0 when nothing qualifies.

    A hook runs as python under a throwaway shell under Claude. By the time
    the panel is clicked the shell is gone, so recording it would be useless;
    Claude itself lives as long as the session does.
    """
    for pid, comm in chain[skip:]:
        low = (comm or "").lower()
        if low in SHELLS or low.startswith("python"):
            continue
        return pid
    return 0


def pick_window(found, chain, cwd=""):
    """The window hosting a process, from `windows()` output and `ancestry()`.

    The nearest ancestor that owns any window wins. When it owns several - an
    editor with one window per project - the title that names the session's
    folder decides, the same way it does on Windows. Returns (wid, owner pid)
    or (0, 0).
    """
    by_pid = {}
    for wid, pid, title in found:
        by_pid.setdefault(pid, []).append((wid, title))
    for pid, _comm in chain:
        candidates = by_pid.get(pid)
        if candidates:
            return _best(candidates, cwd), pid
    return 0, 0


def _best(candidates, cwd):
    if len(candidates) == 1:
        return candidates[0][0]
    terms = _cwd_terms(cwd)
    best, best_score = candidates[0][0], 0
    for wid, title in candidates:
        low = (title or "").lower()
        for i, term in enumerate(terms):
            if term in low and len(terms) - i > best_score:
                best, best_score = wid, len(terms) - i
                break
    return best


def _cwd_terms(cwd):
    """Path segments of a cwd, deepest first, skipping the generic ones.
    Kept in step with winutil.cwd_terms."""
    if not cwd:
        return []
    generic = {"src", "app", "lib", "code", "repo", "repos", "projects",
               "documents", "desktop", "downloads", "users", "home", "dev",
               "work", "temp", "tmp"}
    terms = []
    for part in reversed([p for p in str(cwd).replace("\\", "/").split("/") if p]):
        low = part.lower().strip()
        if len(low) < 3 or low in generic:
            continue
        terms.append(low)
    return terms[:4]


def find_window(pid, cwd=""):
    """(wid, owner pid) of the window hosting `pid` or an ancestor, else (0, 0)."""
    if not available():
        return 0, 0
    return pick_window(windows(), ancestry(pid), cwd)
