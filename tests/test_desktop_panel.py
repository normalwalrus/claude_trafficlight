"""Tests for the hook-started desktop panel.

A container cannot draw a window, so the hook is what puts the panel on your
screen. That makes three things worth being strict about: it must never start
a second panel, it must never start one nobody asked for, and Quit has to mean
quit - otherwise the next Claude event would undo it.

Nothing here launches a real panel.
"""

import json
import os
import subprocess
import sys
import tempfile
import time

from harness import Skip, eq, ok

import desktop_panel as D


class _Sandbox:
    """Point every path the module writes at a throwaway directory."""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="clt-panel-")
        self.saved = (D.LOCK, D.PAYLOAD_DIR, D.PANEL_DIR, D.PANEL,
                      D.STARTED_STAMP, D.QUIT_STAMP, D.NOTICE_STAMP, D.have_tk)
        D.LOCK = os.path.join(self.tmp, "panel.lock")
        D.PAYLOAD_DIR = self.tmp
        D.PANEL_DIR = os.path.join(self.tmp, "panel")
        D.PANEL = os.path.join(D.PANEL_DIR, "panel.py")
        D.STARTED_STAMP = os.path.join(self.tmp, "panel-started.json")
        D.QUIT_STAMP = os.path.join(self.tmp, "panel-quit.json")
        D.NOTICE_STAMP = os.path.join(self.tmp, "panel-notice.json")
        return self

    def __exit__(self, *exc):
        (D.LOCK, D.PAYLOAD_DIR, D.PANEL_DIR, D.PANEL,
         D.STARTED_STAMP, D.QUIT_STAMP, D.NOTICE_STAMP, D.have_tk) = self.saved

    def tk(self, present):
        """Pretend tkinter is, or is not, importable."""
        D.have_tk = lambda: present

    def stage(self):
        os.makedirs(D.PANEL_DIR, exist_ok=True)
        with open(D.PANEL, "w", encoding="utf-8") as fh:
            fh.write("# not a real panel\n")

    def stamp(self, path, at):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"at": at}, fh)


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.wait()
    return proc.pid


# --- is one already there? ---------------------------------------------------


def test_no_lock_means_no_panel():
    with _Sandbox():
        ok(not D.running(), "nothing has claimed the lock")


def test_a_fresh_lock_from_a_live_process_means_one_is_running():
    with _Sandbox():
        D.touch_lock()
        ok(D.running(), "our own pid, just written")


def test_a_lock_nobody_has_touched_is_ignored():
    """The panel heartbeats every few seconds; a stale file is a panel that
    was killed, and a killed panel should be replaced."""
    with _Sandbox():
        D.touch_lock()
        old = time.time() - D.LOCK_STALE - 5
        os.utime(D.LOCK, (old, old))
        ok(not D.running())


def test_a_lock_held_by_a_dead_process_is_ignored():
    with _Sandbox():
        D.touch_lock(dead_pid())
        ok(not D.running(), "the holder is gone")


# --- who owns the lock, and who should stand down? ---------------------------


def test_owner_pid_names_a_live_holder():
    with _Sandbox():
        D.touch_lock()
        eq(D.owner_pid(), os.getpid(), "a fresh lock we hold names us")


def test_owner_pid_is_zero_without_a_live_fresh_holder():
    with _Sandbox():
        eq(D.owner_pid(), 0, "no lock at all")
        D.touch_lock(dead_pid())
        eq(D.owner_pid(), 0, "a dead holder owns nothing")
        D.touch_lock()
        old = time.time() - D.LOCK_STALE - 5
        os.utime(D.LOCK, (old, old))
        eq(D.owner_pid(), 0, "a stale lock owns nothing")


def test_a_panel_yields_only_to_an_older_live_owner():
    with _Sandbox():
        mypid = os.getpid()
        # Owner is an older (lower) live pid: stand down. pid 1 (init) is always
        # alive and always lower than ours.
        D.touch_lock(1)
        ok(D.should_yield(mypid), "an older live panel wins")
        # Owner is us: never yield to ourselves.
        D.touch_lock(mypid)
        ok(not D.should_yield(mypid), "we do not yield to our own lock")
        # Owner is dead, so there is no one to yield to.
        D.touch_lock(dead_pid())
        ok(not D.should_yield(mypid), "a dead owner is no owner")


def test_a_higher_pid_never_keeps_the_lock_from_a_lower_one():
    """The rule has to be a total order or two panels could each decide the
    other should go. Lower pid wins, both ways round."""
    with _Sandbox():
        D.touch_lock(1)
        ok(D.should_yield(10 ** 9), "the higher pid stands down")
        # And the lower pid, seeing a higher owner, keeps going.
        D.touch_lock(10 ** 9)                       # a pid that is not running
        ok(not D.should_yield(os.getpid()),
           "a higher but dead owner is ignored, so we stay")


# --- should we start one at all? ---------------------------------------------


def test_nothing_starts_when_the_panel_was_never_staged():
    """Absence is the off switch: a machine that set TRAFFICLIGHT_DESKTOP_PANEL
    to 0 has no panel files, so the hook has nothing to start."""
    with _Sandbox():
        eq(D.ensure_running(), False)
        ok(not os.path.exists(D.LOCK), "and nothing is claimed")


def test_nothing_starts_while_one_is_already_running():
    with _Sandbox() as box:
        box.stage()
        D.touch_lock()
        eq(D.ensure_running(), False, "a second panel must never be started")


def test_nothing_starts_when_it_was_quit():
    with _Sandbox() as box:
        box.stage()
        box.stamp(D.STARTED_STAMP, time.time() - 100)
        box.stamp(D.QUIT_STAMP, time.time())
        ok(D.was_quit(), "the quit is the more recent decision")
        eq(D.ensure_running(), False, "quit has to mean quit")


def test_docker_compose_up_ends_a_quit():
    """The stamp the container writes on every startup is what brings it back -
    the same command that turned the panel on in the first place."""
    with _Sandbox() as box:
        box.stage()
        box.stamp(D.QUIT_STAMP, time.time() - 100)
        box.stamp(D.STARTED_STAMP, time.time())
        ok(not D.was_quit())


def test_quitting_writes_a_stamp_and_drops_the_lock():
    with _Sandbox():
        D.touch_lock()
        ok(D.write_quit_stamp())
        D.clear_lock()
        ok(D.was_quit())
        ok(not D.running(), "and it is no longer claiming to be there")


def test_the_environment_can_turn_it_off():
    with _Sandbox() as box:
        box.stage()
        os.environ["CLAUDE_LIGHT_PANEL"] = "0"
        try:
            eq(D.ensure_running(), False)
        finally:
            os.environ.pop("CLAUDE_LIGHT_PANEL", None)


# --- how it would launch -----------------------------------------------------


def test_it_prefers_a_windowless_interpreter():
    """A console flashing up behind the panel on every session start would be
    intolerable, so pythonw is used where there is one."""
    exe = D.interpreter()
    ok(exe, "some interpreter must be chosen")
    if sys.platform == "win32" and os.path.exists(
            os.path.join(os.path.dirname(sys.executable), "pythonw.exe")):
        ok(os.path.basename(exe).lower().startswith("pythonw"),
           "expected pythonw, got %r" % exe)


def test_a_launched_panel_is_handed_the_lock_under_its_own_pid():
    """The pre-claim is under the hook's pid, which dies the instant the hook
    returns. If the lock were left that way, a hook firing in the seconds before
    the panel heartbeats would read a dead pid and start a second panel. So the
    lock must end up under the panel's own (live) pid."""
    import subprocess as _sub
    with _Sandbox() as box:
        box.stage()
        box.tk(True)
        saved_popen, saved_interp = _sub.Popen, D.interpreter
        D.interpreter = lambda: sys.executable

        class _FakeProc:
            pid = os.getpid()                 # a pid that is certainly alive

        _sub.Popen = lambda *a, **k: _FakeProc()
        try:
            eq(D.ensure_running(), True, "it should launch")
            eq(D.owner_pid(), os.getpid(),
               "the lock names the panel we started, not the dead hook")
        finally:
            _sub.Popen, D.interpreter = saved_popen, saved_interp


def test_tkinter_is_checked_before_launching():
    """have_tk() must agree with a real import: it is the check that decides
    between launching a panel and telling the user how to make one possible."""
    try:
        import tkinter  # noqa: F401
    except Exception:
        eq(D.have_tk(), False, "no tkinter here, and it must say so")
        raise Skip("no tkinter on this host, and have_tk() says so")
    eq(D.have_tk(), True, "the test runner has tkinter, so this must say so")


# --- saying why it is not on screen -----------------------------------------


def test_the_report_names_each_reason_the_panel_is_absent():
    """The browser panel shows this, so every way of ending up without a
    desktop panel has to read differently."""
    with _Sandbox() as box:
        box.tk(True)
        eq(D.report()["state"], "unstaged", "nothing staged")
        box.stage()
        eq(D.report()["state"], "stopped", "staged, nothing running")
        D.touch_lock()
        eq(D.report()["state"], "running")
        D.clear_lock()
        box.stamp(D.STARTED_STAMP, time.time() - 10)
        box.stamp(D.QUIT_STAMP, time.time())
        eq(D.report()["state"], "quit")
        os.environ["CLAUDE_LIGHT_PANEL"] = "0"
        try:
            eq(D.report()["state"], "off")
        finally:
            os.environ.pop("CLAUDE_LIGHT_PANEL", None)


def test_a_missing_tkinter_is_reported_with_the_fix():
    with _Sandbox() as box:
        box.stage()
        box.tk(False)
        got = D.report()
        eq(got["state"], "no_tk")
        ok(got["hint"], "a fix must always be offered")
        eq(got["python"], sys.executable, "which interpreter lacks it")
        # ...and it beats every other reason: nothing else matters if the
        # panel cannot be drawn at all.
        D.touch_lock()
        eq(D.report()["state"], "no_tk")


def test_the_fix_matches_the_distribution():
    """The command has to be the one that works on that box - a Fedora user
    told to run apt has learned nothing."""
    linux = "linux"
    eq(D.tk_install_command(linux, ["pop", "ubuntu", "debian"]),
       "sudo apt install -y python3-tk")
    eq(D.tk_install_command(linux, ["fedora"]), "sudo dnf install -y python3-tkinter")
    eq(D.tk_install_command(linux, ["arch"]), "sudo pacman -S --needed tk")
    eq(D.tk_install_command(linux, ["opensuse-tumbleweed", "opensuse", "suse"]),
       "sudo zypper install -y python3-tk")
    eq(D.tk_install_command(linux, ["alpine"]), "sudo apk add python3-tkinter")
    eq(D.tk_install_command(linux, ["somethingelse"]), "", "unknown: no command")
    ok("python3-tk" in D.tk_install_hint(linux, ["somethingelse"]),
       "but still a hint that names the usual package")
    eq(D.tk_install_command("darwin", exe="/opt/homebrew/bin/python3"),
       "brew install python-tk")
    eq(D.tk_install_command("darwin", exe="/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"),
       "", "python.org's build ships tkinter; nothing to install")
    ok("python.org" in D.tk_install_hint("darwin", exe="/usr/bin/python3"))
    eq(D.tk_install_command("win32"), "", "no package manager to call")
    ok("tcl/tk" in D.tk_install_hint("win32"))


def test_the_desktop_notification_is_shown_once_per_compose_up():
    """Every hook would otherwise say it again, dozens of times a session."""
    with _Sandbox() as box:
        box.stage()
        box.tk(False)
        shown = []
        post = lambda title, body: shown.append(body) or True
        box.stamp(D.STARTED_STAMP, time.time() - 5)
        ok(D.notify_missing_tk(post), "the first hook after a start says so")
        eq(len(shown), 1)
        ok(D.tk_install_hint() in shown[0], "and the fix is in the message")
        eq(D.notify_missing_tk(post), False, "the next hook is silent")
        eq(D.notify_missing_tk(post), False)
        eq(len(shown), 1)
        # A later docker compose up is a fresh start, and gets one more.
        box.stamp(D.STARTED_STAMP, time.time() + 1)
        ok(D.notify_missing_tk(post))
        eq(len(shown), 2)


def test_ensure_running_notifies_rather_than_launching_without_tkinter():
    with _Sandbox() as box:
        box.stage()
        box.tk(False)
        box.stamp(D.STARTED_STAMP, time.time() - 5)
        shown = []
        saved = D._notify
        D._notify = lambda title, body: shown.append(body) or True
        try:
            eq(D.ensure_running(), False, "nothing to launch")
        finally:
            D._notify = saved
        eq(len(shown), 1, "but the user was told, once")
        ok(not os.path.exists(D.LOCK), "and no lock was claimed for a panel that cannot exist")


def test_nothing_is_said_when_the_panel_was_never_wanted():
    """A machine with TRAFFICLIGHT_DESKTOP_PANEL=0 has no panel files and
    must not be nagged about tkinter."""
    with _Sandbox() as box:
        box.tk(False)
        box.stamp(D.STARTED_STAMP, time.time() - 5)
        shown = []
        saved_notify = D.notify_missing_tk
        D.notify_missing_tk = lambda post=None: shown.append(1)
        try:
            eq(D.ensure_running(), False)
        finally:
            D.notify_missing_tk = saved_notify
        eq(shown, [])
        eq(D.report()["state"], "unstaged")


def test_a_started_stamp_is_only_written_when_the_container_starts():
    """`docker compose up -d` does nothing when the container is already
    running, so the panel's menu names `docker compose restart` instead. This
    is the fact that makes that label the honest one."""
    with _Sandbox() as box:
        box.stage()
        first = time.time()
        box.stamp(D.STARTED_STAMP, first)     # what the container writes
        box.stamp(D.QUIT_STAMP, first + 1)
        ok(D.was_quit(), "a quit after that start stands")
        # ...and only a later start clears it.
        box.stamp(D.STARTED_STAMP, first + 2)
        ok(not D.was_quit())
