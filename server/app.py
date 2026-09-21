"""Status server for Claude Traffic Light.

Claude Code hooks POST lifecycle events here; the desktop panel subscribes to
/stream and re-renders whenever the session table changes.
"""

import asyncio
import glob
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, Request
from fastapi.responses import (HTMLResponse, JSONResponse, Response,
                               StreamingResponse)
from pydantic import BaseModel

# A session that has not reported anything for this long is assumed dead
# (terminal killed, machine slept, claude crashed) and is dropped.
STALE_SECONDS = int(os.environ.get("STALE_SECONDS", "900"))
REAP_INTERVAL = 30
HEARTBEAT_INTERVAL = 15

# hook event -> traffic light state. None means "remove this session".
EVENT_STATE: Dict[str, Optional[str]] = {
    "SessionStart": "green",
    "UserPromptSubmit": "red",
    "PreToolUse": "red",
    "PostToolUse": "red",
    "SubagentStop": "red",  # a subagent finished, but the main turn is still running
    "Notification": "orange",
    "Stop": "green",
    "SessionEnd": None,
}

app = FastAPI(title="Claude Traffic Light")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# The host's ~/.claude, bind-mounted. Lets the server read transcripts itself
# when the host has no Python for the full hook to run under.
HOST_CLAUDE = os.environ.get("HOST_CLAUDE_DIR", "/host-claude")
HOST_HOME = os.environ.get("HOST_HOME", "")

# Claude Code keeps its own registry of running sessions in ~/.claude/sessions.
# We mount that, so liveness is read rather than guessed from hook traffic: a
# row stays for as long as the session exists, however long it sits idle, and
# goes when the session does.
#
# REGISTRY_TTL ignores registry entries older than this. 0 (the default) means
# presence in the registry is enough - no age check, so nothing ever ages out.
REGISTRY_TTL = int(os.environ.get("REGISTRY_TTL", "0"))

# A session that has just started may report a hook before Claude Code writes
# its registry file, and a file being rewritten can be missed by one scan.
# Both windows have to pass before a row is removed.
NEW_SESSION_GRACE = int(os.environ.get("NEW_SESSION_GRACE", "90"))
MISSING_GRACE = int(os.environ.get("MISSING_GRACE", "60"))

# The registry file is written when a session starts and deleted when it ends -
# if it gets the chance. A session that is killed rather than quit (you close
# the editor window, the terminal goes away) leaves its file behind, and
# nothing in it ever changes again, so from in here a dead session looks
# exactly like one you have had open all morning.
#
# The host-side watcher settles it: it checks the pids and posts the sessions
# that really are running to /live. While those reports keep coming they are
# the truth, and a row they do not cover goes at once rather than waiting out
# MISSING_GRACE. A report older than this is ignored (the watcher polls every
# five seconds, so this is many missed reports, not one).
HOST_REPORT_TTL = int(os.environ.get("HOST_REPORT_TTL", "45"))

# How long a session that ended stays un-adoptable. SessionEnd removes the row
# immediately; Claude Code deletes the registry file a moment later, and
# without this the next sweep would put the row straight back.
ENDED_TOMBSTONE = 120

# What an adopted row says it is doing: nothing, honestly. We know Claude Code
# lists the session, which is not the same as knowing whether it is working,
# waiting or finished - and showing "idle" for a session that is mid-turn is
# exactly the lie the panel must not tell. The first hook replaces it.
ADOPTED_STATE = "unknown"

# Which alert sound, how loud and which theme - held here rather than in each
# panel. The two panels chime at the same events, so a setting that lives in
# one of them means picking a sound in the browser and still hearing the
# desktop panel's old one. The server is the one thing both already talk to.
#
# Deliberately not shared: window size and position (about the window, not
# about you) and the browser's own audio-enabled toggle, which is a permission
# the browser grants on a click rather than a preference.
SETTINGS_KEYS = ("sound", "volume", "theme")
SETTINGS_FILE = os.path.join(HOST_CLAUDE, "claude-trafficlight",
                             "panel-settings.json")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "hookpayload"))
try:
    import transcript as _transcript
except Exception:
    _transcript = None

# The curl fallback launcher posts the raw payload here instead of classifying
# it host-side, so /hook has to reach for the same classifier the full hook
# uses - otherwise a host without Python still goes amber when Claude is
# merely idle, which is the one thing that fix exists to stop.
try:
    import claude_light_hook as _hook
except Exception:  # pragma: no cover - the image always ships the payload
    _hook = None
    print("[app] hook payload unavailable; using the fallback classifier")


# Mirrors the blocking half of claude_light_hook.is_idle_notification. It only
# runs if that import failed, which the image should make impossible - but the
# degraded path silently turning idle sessions amber is the exact bug the
# classifier exists to stop, so it must not be the fallback's behaviour.
_BLOCKING_TYPES = frozenset((
    "permission_prompt", "elicitation_dialog",
    "elicitation_url_dialog", "agent_needs_input",
))
_BLOCKING_HINTS = ("needs your permission", "permission to use",
                   "wants to run", "wants to use")


def _fallback_is_idle(payload: Dict[str, Any]) -> bool:
    kind = str(payload.get("notification_type") or "").strip().lower()
    if kind in _BLOCKING_TYPES:
        return False
    low = str(payload.get("message") or "").lower()
    return not any(hint in low for hint in _BLOCKING_HINTS)


def live_sessions() -> Optional[Dict[str, Dict[str, Any]]]:
    """Sessions Claude Code itself currently lists as running, by id.

    Returns None when the registry cannot be read (no mount), so callers know
    to fall back to the inactivity timeout rather than reaping everything.
    """
    folder = os.path.join(HOST_CLAUDE, "sessions")
    try:
        names = os.listdir(folder)
    except OSError:
        return None

    live: Dict[str, Dict[str, Any]] = {}
    cutoff = time.time() - REGISTRY_TTL if REGISTRY_TTL > 0 else 0
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), "r", encoding="utf-8") as fh:
                entry = json.load(fh)
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        sid = entry.get("sessionId")
        if not sid:
            continue
        stamp = entry.get("updatedAt")
        # updatedAt is milliseconds. A file with no stamp still counts as live:
        # better to keep a row too long than to drop a session that is open.
        if REGISTRY_TTL > 0 and isinstance(stamp, (int, float)):
            if stamp / 1000.0 < cutoff:
                continue
        live[str(sid)] = entry
    return live


def live_session_ids() -> Optional[Set[str]]:
    entries = live_sessions()
    return None if entries is None else set(entries)


def transcript_for(session_id: str) -> str:
    """The transcript of a session we adopted rather than heard from.

    Claude Code names it <session id>.jsonl under a per-project folder, so a
    glob finds it without having to reproduce the folder-slug rules.
    """
    pattern = os.path.join(HOST_CLAUDE, "projects", "*", session_id + ".jsonl")
    matches = glob.glob(pattern)
    return matches[0] if matches else ""


def host_path_to_container(path: str) -> str:
    r"""Translate a host transcript path onto the mount.

    Hook payloads carry host paths (C:\Users\me\.claude\projects\... or
    /home/me/.claude/projects/...). Only paths inside the mounted Claude home
    are accepted; anything else is refused rather than read.
    """
    if not path or not HOST_HOME:
        return ""
    norm = path.replace("\\", "/")
    root = HOST_HOME.replace("\\", "/").rstrip("/") + "/.claude/"
    if not norm.lower().startswith(root.lower()):
        return ""
    relative = norm[len(root):]
    if ".." in relative.split("/"):
        return ""
    candidate = os.path.join(HOST_CLAUDE, *relative.split("/"))
    return candidate if os.path.exists(candidate) else ""


def usage_from_transcript(session_id: str, host_transcript: str):
    """Token accounting done server-side, for the curl fallback hook and for
    sessions adopted from the registry (which sent us no payload at all)."""
    if _transcript is None:
        return None
    if host_transcript:
        local = host_path_to_container(host_transcript)
    else:
        local = transcript_for(session_id)
    if not local:
        return None
    try:
        return _transcript.scan(local, "srv-" + session_id)
    except Exception:
        return None


def split_usage(usage):
    """Take the two "what is this session about" fields out of the usage blob.

    They ride in with the token figures because the transcript scan is what
    reads them, but they are not accounting - and a panel should not have to
    dig through a usage dict to find out what a session is working on.
    """
    if not isinstance(usage, dict):
        return {}, "", ""
    rest = {k: v for k, v in usage.items() if k not in ("title", "prompt")}
    title = usage.get("title") if isinstance(usage.get("title"), str) else ""
    prompt = usage.get("prompt") if isinstance(usage.get("prompt"), str) else ""
    return rest, title[:220], prompt[:220]


class Event(BaseModel):
    session_id: str
    event: str
    cwd: Optional[str] = None
    project: Optional[str] = None
    pid: Optional[int] = None
    hwnd: Optional[int] = None
    detail: Optional[str] = None
    tool: Optional[str] = None
    # True when a Notification is the "been sitting idle" kind rather than
    # Claude actually being blocked on you.
    idle: Optional[bool] = False
    # Token accounting, measured host-side by the hook: the transcript lives on
    # the host filesystem and this server runs in a container.
    usage: Optional[Dict[str, Any]] = None
    # Whether the desktop panel is up on the host, and if not, why. Only the
    # host can know: the panel files, the interpreter and tkinter are all there.
    panel: Optional[Dict[str, Any]] = None


# The keys of a panel report worth keeping, and the longest value accepted for
# each. It is displayed verbatim in the browser, so it is bounded here.
PANEL_REPORT_KEYS = ("state", "hint", "python", "platform")
PANEL_REPORT_MAX = 300


def clean_panel_report(report: Any) -> Optional[Dict[str, Any]]:
    """The host's desktop-panel report, reduced to the strings we display."""
    if not isinstance(report, dict) or not isinstance(report.get("state"), str):
        return None
    out: Dict[str, Any] = {}
    for key in PANEL_REPORT_KEYS:
        value = report.get(key)
        if isinstance(value, str) and value:
            out[key] = value[:PANEL_REPORT_MAX]
    out["at"] = time.time()
    return out


class LiveReport(BaseModel):
    """What the host-side watcher sees: the sessions whose process is alive."""

    live: List[str] = []
    interval: Optional[float] = None


class SettingsUpdate(BaseModel):
    """One panel's change. Anything left out keeps its current value."""

    sound: Optional[str] = None
    volume: Optional[int] = None
    theme: Optional[str] = None


def _allowed(name: str) -> Set[str]:
    """The names a static definition file offers, for validating a setting.

    Read rather than hard-coded: sounds.json and themes.json are generated from
    panel/chime.py and panel/themes.py at build time, so this cannot drift from
    what the panels can actually play or paint.
    """
    try:
        with open(os.path.join(STATIC_DIR, name), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return set()
    order = data.get("order")
    return {str(x) for x in order} if isinstance(order, list) else set()


class Settings:
    """The panel preferences both panels share.

    Revision 0 means nothing has ever been set. A panel that sees it sends its
    own stored values up, so switching to shared settings adopts the choice you
    already made rather than resetting you to the defaults.
    """

    def __init__(self) -> None:
        self.values: Dict[str, Any] = {"sound": "oven", "volume": 60,
                                       "theme": "midnight"}
        self.revision = 0
        self.load()

    def payload(self) -> Dict[str, Any]:
        out = dict(self.values)
        out["revision"] = self.revision
        return out

    def load(self) -> None:
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
        except Exception:
            return
        if not isinstance(stored, dict):
            return
        clean = self.clean(stored)
        self.values.update(clean)
        try:
            self.revision = max(0, int(stored.get("revision", 1)))
        except (TypeError, ValueError):
            self.revision = 1

    def save(self) -> None:
        """Persist beside the hook payload, which is on the host's mount, so
        the settings survive rebuilding or deleting the container."""
        folder = os.path.dirname(SETTINGS_FILE)
        try:
            os.makedirs(folder, exist_ok=True)
            tmp = SETTINGS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.payload(), fh, indent=2)
            os.replace(tmp, SETTINGS_FILE)
        except OSError:
            return          # no mount, or read-only: memory-only is fine
        # On Linux the container is root, so anything it writes into the user's
        # home would otherwise be theirs to look at but not to delete.
        if hasattr(os, "chown"):
            try:
                st = os.stat(HOST_CLAUDE)
                os.chown(SETTINGS_FILE, st.st_uid, st.st_gid)
            except OSError:
                pass

    @staticmethod
    def clean(update: Dict[str, Any]) -> Dict[str, Any]:
        """Only the settings we recognise, only with values a panel can use."""
        out: Dict[str, Any] = {}
        sounds = _allowed("sounds.json")
        themes = _allowed("themes.json")
        sound = update.get("sound")
        if isinstance(sound, str) and (not sounds or sound in sounds):
            out["sound"] = sound
        theme = update.get("theme")
        if isinstance(theme, str) and (not themes or theme in themes):
            out["theme"] = theme
        volume = update.get("volume")
        if isinstance(volume, bool):
            volume = None
        if isinstance(volume, (int, float)):
            out["volume"] = max(0, min(100, int(volume)))
        return out

    def apply(self, update: Dict[str, Any]) -> bool:
        clean = self.clean(update)
        if not clean:
            return False
        changed = any(self.values.get(k) != v for k, v in clean.items())
        self.values.update(clean)
        # A first write counts even when it matches the defaults: it is what
        # takes the settings from "never set" to "this is the choice".
        if not changed and self.revision:
            return False
        self.revision += 1
        self.save()
        return True


class Store:
    def __init__(self) -> None:
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.subscribers: Set[asyncio.Queue] = set()
        self.revision = 0
        # sid -> when it first went missing from Claude Code's registry
        self.missing_since: Dict[str, float] = {}
        # The last host report: which sessions are really running, and when we
        # were told. None until a watcher reaches us at all.
        self.host_live: Optional[Set[str]] = None
        self.host_live_at = 0.0
        # sid -> when it ended, so a registry file that outlives the session by
        # a moment cannot resurrect the row.
        self.ended: Dict[str, float] = {}
        # The host's latest word on the desktop panel: {"state": "no_tk",
        # "hint": "sudo apt install -y python3-tk", ...}. None until a hook
        # that knows has reported. This is how the browser panel can show the
        # fix for a desktop panel that never appeared.
        self.desktop_panel: Optional[Dict[str, Any]] = None

    def host_live_ids(self, now: Optional[float] = None) -> Optional[Set[str]]:
        """The host's verdict, or None when it is missing or too old to use."""
        now = time.time() if now is None else now
        if self.host_live is None:
            return None
        if now - self.host_live_at > HOST_REPORT_TTL:
            return None
        return self.host_live

    def set_host_live(self, ids: List[str]) -> None:
        self.host_live = {str(i) for i in ids}
        self.host_live_at = time.time()

    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        rows = sorted(self.sessions.values(), key=lambda s: s["started"])
        return {
            "type": "snapshot",
            "now": now,
            "revision": self.revision,
            "sessions": rows,
            # Carried on every frame rather than sent as an event of its own:
            # a snapshot is already the complete state, so a panel that joins
            # late or misses one still ends up with the current settings.
            "settings": settings.payload(),
            "desktop_panel": self.desktop_panel,
        }

    def publish(self) -> None:
        self.revision += 1
        payload = json.dumps(self.snapshot())
        for q in list(self.subscribers):
            # Every message is a complete snapshot, so when a slow subscriber
            # has backed up the newest one is the only one worth keeping: drop
            # from the front rather than discarding the update we just made.
            while True:
                try:
                    q.put_nowait(payload)
                    break
                except asyncio.QueueFull:
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break

    def apply(self, ev: Event) -> None:
        now = time.time()
        state = EVENT_STATE.get(ev.event, "red")

        # Host-wide rather than per session, and every hook carries it, so the
        # newest report is the truth. A hook too old to send one changes
        # nothing.
        if ev.panel is not None:
            report = clean_panel_report(ev.panel)
            if report is not None:
                self.desktop_panel = report

        # An idle notification says nothing new about what the session is
        # doing, so it must not repaint the lamp. A finished session stays
        # green instead of turning amber a minute later.
        existing = self.sessions.get(ev.session_id)
        if ev.event == "Notification" and ev.idle:
            if existing is None:
                state = "green"
            else:
                state = existing["state"]

        if state is None:
            self.sessions.pop(ev.session_id, None)
            self.missing_since.pop(ev.session_id, None)
            self.ended[ev.session_id] = now
            self.publish()
            return

        # It reported, so it is not over after all (a resumed session keeps its
        # id). Clear the tombstone or the row could never be adopted again.
        self.ended.pop(ev.session_id, None)

        usage, title, prompt = split_usage(ev.usage)

        s = self.sessions.get(ev.session_id)
        if s is None:
            s = {
                "session_id": ev.session_id,
                "project": ev.project or "claude",
                "cwd": ev.cwd or "",
                "pid": ev.pid,
                "hwnd": ev.hwnd,
                "state": state,
                "since": now,
                "started": now,
                "updated": now,
                "detail": ev.detail or "",
                "tool": ev.tool or "",
                "usage": usage,
                # What the session is about: Claude Code's own title for the
                # conversation, and the last thing you typed into it.
                "title": title,
                "prompt": prompt,
                "last_event": ev.event,
            }
            self.sessions[ev.session_id] = s
        else:
            # Late-arriving identity details win over the placeholders.
            if ev.project:
                s["project"] = ev.project
            if ev.cwd:
                s["cwd"] = ev.cwd
            if ev.pid:
                s["pid"] = ev.pid
            if ev.hwnd:
                s["hwnd"] = ev.hwnd
            if s["state"] != state:
                s["state"] = state
                s["since"] = now
            s["updated"] = now
            s["detail"] = ev.detail or ""
            s["last_event"] = ev.event
            # A hook that could not read the transcript sends nothing rather
            # than zeroes; keep the last good reading instead of blanking it.
            if ev.tool is not None:
                s["tool"] = ev.tool
            if ev.usage:
                s["usage"] = usage
                # A conversation that has not been titled yet, or a resumed one
                # before its first prompt, reports an empty string. Keep what we
                # had rather than blanking the row.
                if title:
                    s["title"] = title
                if prompt:
                    s["prompt"] = prompt

        self.publish()

    def adopt(self, live: Dict[str, Dict[str, Any]]) -> bool:
        """Add rows for running sessions we have not heard from.

        Hooks only fire when something happens, so a session that is simply
        sitting there - or any session at all after the container restarts -
        would otherwise be invisible despite being open. Claude Code lists it,
        so it belongs on the panel.
        """
        added = False
        now_ = time.time()
        for sid, at in list(self.ended.items()):
            if now_ - at > ENDED_TOMBSTONE:
                self.ended.pop(sid, None)
        for sid, entry in live.items():
            if sid in self.sessions or sid in self.ended:
                continue
            cwd = str(entry.get("cwd") or "")
            project = os.path.basename(cwd.replace("\\", "/").rstrip("/")) or "claude"
            now = time.time()
            stamp = entry.get("updatedAt")
            started = stamp / 1000.0 if isinstance(stamp, (int, float)) else now
            usage, title, prompt = split_usage(usage_from_transcript(sid, ""))
            self.sessions[sid] = {
                "session_id": sid,
                "project": project,
                "cwd": cwd,
                "pid": entry.get("pid"),
                "hwnd": 0,
                # We know it is running, not what it is doing - and green
                # would claim it had finished, while it may be mid-turn.
                "state": ADOPTED_STATE,
                "since": started,
                "started": started,
                "updated": now,
                "detail": "",
                "tool": "",
                "usage": usage,
                "title": title,
                "prompt": prompt,
                "last_event": "Adopted",
                "adopted": True,
            }
            added = True
        return added

    def reap(self) -> None:
        """Drop sessions that are really gone - and only those.

        Hook traffic is not a liveness signal: a session you leave open in your
        editor fires nothing at all between turns, so a row must never be
        removed just because it has been quiet. Claude Code's own registry says
        what is running, and a row is removed once the session has left it (you
        closed the tab, or quit Claude) - or, when the host-side watcher is
        reporting, once the process behind the entry is gone. A killed session
        leaves its registry file behind, so without that second check a row
        could outlive the session by hours.

        The inactivity timeout survives solely as the fallback for when neither
        can be read - without the mount there is nothing else to go on.
        """
        now = time.time()
        live = live_sessions()
        host = self.host_live_ids(now)
        dead = []

        # The registry says which sessions exist; the host says which of them
        # are still running. Only entries that pass both are live.
        if live is not None and host is not None:
            live = {sid: entry for sid, entry in live.items() if sid in host}

        if live is not None and self.adopt(live):
            self.publish()

        if live is None and host is None:
            cutoff = now - STALE_SECONDS
            for sid, s in self.sessions.items():
                if s["updated"] < cutoff:
                    dead.append(sid)
        else:
            # A host report is a checked fact, not a scan that can race, and
            # the watcher already sits out a sweep before dropping anything.
            # Waiting another minute on top of that is just a row that lies.
            grace = 0 if host is not None else MISSING_GRACE
            known = set(live) if live is not None else set(host or ())
            for sid, s in self.sessions.items():
                if sid in known:
                    self.missing_since.pop(sid, None)
                    continue
                # Too new to have been registered yet.
                if now - s.get("started", now) < NEW_SESSION_GRACE:
                    continue
                first = self.missing_since.setdefault(sid, now)
                if now - first >= grace:
                    dead.append(sid)

        for sid in dead:
            self.sessions.pop(sid, None)
            self.missing_since.pop(sid, None)
        if dead:
            self.publish()


settings = Settings()
store = Store()


@app.on_event("startup")
async def _start_reaper() -> None:
    async def loop() -> None:
        # Adopt immediately: after a restart the panel would otherwise sit
        # empty until each session happened to fire a hook, and an idle one
        # never will.
        store.reap()
        while True:
            await asyncio.sleep(REAP_INTERVAL)
            store.reap()

    asyncio.create_task(loop())


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    """The browser panel - the one UI that needs nothing installed on the host."""
    path = os.path.join(STATIC_DIR, "index.html")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return HTMLResponse(fh.read())
    except OSError:
        return HTMLResponse(
            "<h1>Claude Traffic Light</h1><p>static/index.html is missing "
            "from the image.</p>",
            status_code=500,
        )


def _static_json(name: str, empty: str) -> Response:
    try:
        with open(os.path.join(STATIC_DIR, name), "r", encoding="utf-8") as fh:
            return Response(fh.read(), media_type="application/json")
    except OSError:
        return Response(empty, media_type="application/json", status_code=404)


@app.get("/sounds.json")
async def sounds_json() -> Response:
    """The alert-sound definitions, exported from panel/chime.py at build time
    so the browser and the desktop panel play the same six sounds."""
    return _static_json("sounds.json", '{"order": [], "sounds": {}, "voices": {}}')


@app.get("/themes.json")
async def themes_json() -> Response:
    """The colour themes, exported from panel/themes.py, for the same reason."""
    return _static_json("themes.json", '{"order": [], "themes": {}}')


@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    report = store.host_live_ids()
    return {
        "ok": True,
        "sessions": len(store.sessions),
        "stale_seconds": STALE_SECONDS,
        # Whether anything is checking that the registered sessions are alive,
        # which is the difference between a closed session disappearing in
        # seconds and it sitting there until Claude Code is next started.
        "host_watcher": report is not None,
        "host_live": sorted(report) if report is not None else None,
        "host_report_age": (round(time.time() - store.host_live_at, 1)
                            if store.host_live is not None else None),
        # The host's word on the desktop panel, when a hook has reported one.
        "desktop_panel": store.desktop_panel,
    }


@app.post("/live")
async def post_live(report: LiveReport) -> Dict[str, Any]:
    """The host-side watcher reporting which sessions still have a process.

    Nothing inside the container can tell a killed session from an idle one:
    Claude Code's registry file outlives the session it describes and is never
    rewritten afterwards. This is the only signal that can, so acting on it at
    once - rather than on the next sweep - is what makes a closed session
    disappear while you are still looking at the panel.
    """
    store.set_host_live(report.live)
    store.reap()
    return {"ok": True, "sessions": len(store.sessions)}


@app.post("/event")
async def post_event(ev: Event) -> Dict[str, Any]:
    store.apply(ev)
    return {"ok": True, "state": store.sessions.get(ev.session_id, {}).get("state")}


@app.post("/hook/{event}")
async def post_hook(event: str, request: Request) -> Dict[str, Any]:
    """Raw Claude Code hook payload, posted by the curl fallback launcher.

    The full hook does this parsing host-side (and adds the window handle it
    can only get from there). This endpoint exists so a machine with no Python
    still lights up - the server has one, and can reach the transcripts through
    the same mount it installs the hooks into.
    """
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    event = str(payload.get("hook_event_name") or event or "Unknown")[:60]
    session_id = str(payload.get("session_id") or "")[:200]
    if not session_id:
        return {"ok": False, "error": "no session_id"}

    cwd = str(payload.get("cwd") or "")
    project = os.path.basename(cwd.replace("\\", "/").rstrip("/")) or "claude"

    tool = ""
    detail = ""
    idle = False
    if event == "Notification":
        if _hook is not None:
            idle = _hook.is_idle_notification(payload)
            detail = _hook.notification_detail(payload)
        else:
            idle = _fallback_is_idle(payload)
            detail = str(payload.get("message") or "")[:120]
    elif event == "PreToolUse":
        tool = str(payload.get("tool_name") or "")[:40]
        detail = tool

    usage = None
    if event != "SessionEnd":
        usage = usage_from_transcript(
            session_id, str(payload.get("transcript_path") or "")
        )

    store.apply(Event(
        session_id=session_id,
        event=event,
        cwd=cwd,
        project=project,
        detail=detail,
        tool=tool,
        idle=idle,
        usage=usage,
    ))
    return {"ok": True, "state": store.sessions.get(session_id, {}).get("state")}


@app.get("/settings")
async def get_settings() -> Dict[str, Any]:
    return settings.payload()


@app.put("/settings")
async def put_settings(update: SettingsUpdate) -> Dict[str, Any]:
    """A panel changing the alert sound, the volume or the theme.

    Both panels chime at the same events, so this is the one place the choice
    can live and be heard: whoever changes it, the other follows on its next
    snapshot, and it survives a container rebuild.
    """
    if settings.apply(update.model_dump(exclude_none=True)):
        store.publish()
    return settings.payload()


@app.get("/sessions")
async def get_sessions() -> JSONResponse:
    return JSONResponse(store.snapshot())


@app.delete("/sessions/{session_id}")
async def delete_session(session_id: str) -> Dict[str, Any]:
    existed = store.sessions.pop(session_id, None) is not None
    if existed:
        store.publish()
    return {"ok": True, "removed": existed}


@app.delete("/sessions")
async def clear_sessions() -> Dict[str, Any]:
    n = len(store.sessions)
    store.sessions.clear()
    store.publish()
    return {"ok": True, "removed": n}


@app.get("/stream")
async def stream() -> StreamingResponse:
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    store.subscribers.add(q)

    async def gen():
        try:
            yield f"data: {json.dumps(store.snapshot())}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=HEARTBEAT_INTERVAL)
                except asyncio.TimeoutError:
                    # A named event, not a bare comment: a panel cannot see
                    # comments, so it has no way to tell a quiet server from a
                    # dead one - and a dead one leaves it showing rows that
                    # stopped being true some time ago.
                    yield "event: ping\ndata: {}\n\n"
                    continue
                yield f"data: {payload}\n\n"
        finally:
            store.subscribers.discard(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
