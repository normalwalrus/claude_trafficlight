"""Desktop integration tests.

Only the inert paths are exercised: nothing here steals focus from a real
window or plays audio at the user.
"""

import os

from harness import Skip, eq, ok

import chime
import desktop as D


def test_capabilities_reports_the_expected_shape():
    caps = D.capabilities()
    for key in ("platform", "focus", "audio", "focus_hint"):
        ok(key in caps, "missing capability key: " + key)
    ok(isinstance(caps["focus"], bool), "focus is a bool")
    ok(isinstance(caps["audio"], bool), "audio is a bool")


def test_focus_session_is_inert_for_junk_arguments():
    for pid, hint in ((0, 0), (None, 0), ("abc", 0), (-1, 0), (999999999, 0),
                      (0, 999999999), (None, None)):
        got = D.focus_session(pid, hint)
        ok(isinstance(got, tuple) and len(got) == 2,
           "focus_session(%r, %r) should return a pair" % (pid, hint))
        eq(got[0], False, "focus_session(%r, %r) should not claim success" % (pid, hint))


def test_window_title_is_inert_for_bad_handles():
    for handle in (0, None, -1):
        eq(D.window_title(handle), "", "title for %r" % handle)


# --- X11 (pure parts run everywhere; the live parts only under a display) -----

import x11util as X  # noqa: E402

# One editor process owning a window per project, plus an unrelated window.
X_WINDOWS = [
    (0x100, 4000, "Logs - Google Chrome"),
    (0x201, 3000, "Welcome - trafficlight - Visual Studio Code"),
    (0x202, 3000, "README.md - travel_planner - Visual Studio Code"),
    (0x300, 5000, "Terminal"),
]
# hook -> throwaway shell -> claude -> user's shell -> editor's pty host -> editor
CHAIN = [(9001, "python3"), (9000, "bash"), (8000, "claude"), (7000, "bash"),
         (3001, "code"), (3000, "code"), (1, "systemd")]


def test_the_nearest_window_owning_ancestor_is_picked():
    eq(X.pick_window(X_WINDOWS, CHAIN, ""), (0x201, 3000))
    eq(X.pick_window(X_WINDOWS, [(5000, "gnome-terminal")], ""), (0x300, 5000))
    eq(X.pick_window(X_WINDOWS, [(1234, "nothing")], ""), (0, 0))
    eq(X.pick_window([], CHAIN, ""), (0, 0))


def test_the_window_titled_after_the_sessions_folder_wins():
    """The Windows bug, on Linux: one editor process owns every window."""
    eq(X.pick_window(X_WINDOWS, CHAIN, "/home/me/projects/travel_planner")[0], 0x202)
    eq(X.pick_window(X_WINDOWS, CHAIN, "/home/me/projects/trafficlight")[0], 0x201)
    # no title matches: the first window rather than nothing
    eq(X.pick_window(X_WINDOWS, CHAIN, "/home/me/projects/other")[0], 0x201)


def test_the_durable_owner_skips_shells_and_the_hook_itself():
    eq(X.durable_owner(CHAIN, skip=1), 8000)
    eq(X.durable_owner([(9001, "python3"), (9000, "sh")], skip=1), 0)
    eq(X.durable_owner([], skip=1), 0)
    # a terminal that runs claude directly, no shell in between
    eq(X.durable_owner([(9001, "python3"), (5000, "gnome-terminal-")], skip=1), 5000)


def test_ancestry_starts_at_the_process_and_climbs_towards_init():
    chain = X.ancestry(os.getpid())
    if not chain:
        raise Skip("no /proc here")
    eq(chain[0][0], os.getpid())
    ok(all(isinstance(p, int) and p > 1 for p, _c in chain), "pids")
    eq(X.ancestry("junk"), [])
    eq(X.ancestry(0), [])


def test_x11_lookups_never_raise_without_a_display():
    """Every entry point has to be safe from a hook with no DISPLAY."""
    saved = os.environ.pop("DISPLAY", None)
    try:
        eq(X.available(), False)
        eq(X.windows(), [])
        eq(X.active_window(), 0)
        eq(X.window_title(0x1234), "")
        eq(X.activate(0x1234), False)
        eq(X.find_window(os.getpid()), (0, 0))
    finally:
        if saved is not None:
            os.environ["DISPLAY"] = saved


def test_x11_window_listing_is_well_formed_under_a_display():
    if not X.available():
        raise Skip("no X11 display")
    found = X.windows()
    for wid, pid, title in found:
        ok(isinstance(wid, int) and wid > 0, "window id")
        ok(isinstance(pid, int) and pid > 0, "pid")
        ok(isinstance(title, str), "title")
    ok(isinstance(X.active_window(), int), "active window is an int")
    eq(X.activate(0), False)
    eq(X.activate("junk"), False)
    # a window that cannot exist: a clean False, not an Xlib abort
    eq(X.activate(0x7ffffff0), False)
    eq(X.window_title(0x7ffffff0), "")


def test_a_chime_is_written_once_and_reused():
    """Playback needs a file on every platform; it must not be rewritten each
    time a chime sounds."""
    data = chime._wav("green", "quiet")
    first = D._cached_wav("test-key", data)
    if first is None:
        raise Skip("no writable temp dir")
    second = D._cached_wav("test-key", data)
    eq(first, second, "same path reused")
    ok(os.path.exists(first), "file exists")
    with open(first, "rb") as fh:
        head = fh.read(12)
    eq(head[:4], b"RIFF", "RIFF header")
    eq(head[8:12], b"WAVE", "WAVE header")


def test_distinct_chimes_get_distinct_files():
    a = D._cached_wav("k-orange", chime._wav("orange", "quiet"))
    b = D._cached_wav("k-green", chime._wav("green", "quiet"))
    if a is None or b is None:
        raise Skip("no writable temp dir")
    ok(a != b, "different keys must not share a file")


def test_chime_play_reports_whether_it_actually_played():
    """The whole point of the rewrite: a silent failure used to be invisible."""
    got = chime.play("green", "quiet")
    ok(isinstance(got, bool), "play() returns a bool")
    if D.can_play():
        eq(got, True, "play() should succeed where audio is available")
