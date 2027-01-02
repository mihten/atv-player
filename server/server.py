#!/usr/bin/env python3
"""ATV Player media server.

- Library: scans the read-only roots (scanner.py) into SQLite, served as JSON.
- Streaming: /media/<id> serves the original file with HTTP Range (VLC on the Apple TV plays it as is).
- atv-audio (optional): a sink process (role=sink) plays the TV's sound elsewhere, from /media/<id>?audio=main.
- Artwork: /art/<id> embedded/folder cover for audio, a frame grab for video (cached).
- Queue + remote control: one queue per player kind (Apple TV app = "tv", iPhone app = "phone"), so the
  devices play independently. Player apps connect as role=player&kind=<kind>; the web UI at / is a
  role=remote that controls one of the queues (TV by default). All state changes are pushed over
  WebSocket; nothing polls.
"""
import asyncio
import contextlib
import datetime
import hashlib
import ipaddress
import json
import logging
import math
import mimetypes
import os
import random
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import time
from io import BytesIO
from pathlib import Path

from aiohttp import WSMsgType, web

import box_sound
import loudness
import lyrics
import scanner
import badges
import settings as settings_mod
import shares as shares_mod

# Site config comes from the environment (systemd EnvironmentFile, see server/site.example/). Library folders, their
# display names, skip patterns, the rescan schedule, the server name and the optional admin password live in
# DATA/settings.json and are changed in the web remote; ATV_ROOTS / ATV_ROOT_NAMES only fill that file on the first
# start (JSON {"<root key>": "<path>"}; the keys are stored in the library DB). Without either the library starts empty.
DATA = Path(os.environ.get("ATV_DATA", "/var/lib/atv-media"))
DATA.mkdir(parents=True, exist_ok=True)
SETTINGS = settings_mod.Settings(str(DATA / "settings.json"))
ROOTS = SETTINGS.roots()  # updated IN PLACE when the settings change (other modules hold this dict)
# Network shares (Settings -> Library): mounted by the root helper atv_mountd.py below shares_mod.MOUNT_BASE, which is
# always a place the folder picker may use.
SPOOL = shares_mod.Spool(os.environ.get("ATV_MOUNTS_DIR") or str(DATA / "mounts"))
if not any(shares_mod.MOUNT_BASE == b or shares_mod.MOUNT_BASE.startswith(b.rstrip("/") + "/") for b in SETTINGS.bases):
    SETTINGS.extra_bases.append(shares_mod.MOUNT_BASE)
CACHE = Path(os.environ.get("ATV_CACHE", "/var/cache/atv-media"))
# Disk of the server's own data + cache: the web page shows a permanent note from this fill level (percent) on.
DISK_WARN = float(os.environ.get("ATV_DISK_WARN", "80"))
DISK: dict = {}
AUDIO_DIR = CACHE / "audio"
DB = DATA / "library.db"
STATE_FILE = DATA / "state.json"
STATIC = Path(__file__).resolve().parent / "static"
PORT = int(os.environ.get("ATV_PORT", "8080"))
VERSION = "0.34.3"
ROOT_NAMES = SETTINGS.root_names()  # display name per root key (same in-place rule)
STARTED = time.time()

log = logging.getLogger("atv-media")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("audio/flac", ".flac")
mimetypes.add_type("audio/x-wavpack", ".wv")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/x-matroska", ".mka")

LIB: dict[int, dict] = {}
LAST_SCAN: dict = {}
SCANNING = False
PLAYERS: dict = {}  # ws -> session kind ("tv" / "phone" / "box" / "mtv")
MTV_OUT: dict = {}  # ws of a TV Player -> its reported output (screen, sound device, volume): `output` in the state
REMOTES: dict = {}  # ws -> session kind the web remote controls
SINKS: dict = {}  # session kind -> the atv-audio sink's ws (only "tv"; a new sink replaces the old one)
SINK_INFO: dict = {}  # session kind -> {"name", "output"} as last reported by its sink
RELAY_TYPES = ("route", "sound", "lip_sync", "clock", "volume")  # TV -> sink, replayed in this order on sink connect
SINK_RELAY: dict = {}  # session kind -> {type: last message of that type from its TV}
SINK_LOGGED: dict = {}  # session kind -> the last output line logged
SINK_AUDIO: dict = {}  # session kind -> the sink's last audio_info (outputs, headphones; Settings -> atv-audio)
# Several atv-audio programs (e.g. a USB dongle box and a built-in Bluetooth box) may connect, each with its own id
# (/ws?role=sink&id=...). One is ACTIVE: it is SINKS["tv"] and its box player is a normal player of session "box";
# the others are in standby (told so, get nothing else, their messages are dropped). ACTIVE_SINK keeps the chosen id
# while that program is away (a restart), so the output never moves by itself.
SINK_POOL: dict = {}  # sink id -> {"ws", "name", "output", "audio"}
SINK_SEEN: dict = {}  # sink id -> {"name", "codec"} of its last real output (a program in standby has none)
SINK_IDS: dict = {}  # sink ws -> sink id
BOX_OF: dict = {}  # sink id -> the box player ws of that program
BOX_SINK: dict = {}  # box player ws -> sink id
ACTIVE_SINK: dict = {"id": None}
# The iPhone with Sound output ATV-Server (0.31.0): the server's own player (the active program's box player) plays the
# iPhone's queue, the iPhone only watches and sends commands (a muted iPhone player opened its own Bluetooth stream to
# the same headphones, and without any sound iOS suspends it when locked). VIEWERS: iPhone sockets in that mode; they
# get the phone session's state but no load / control, and their player reports are ignored.
PHONE_SRV: dict = {"on": False}
# "This browser" on the web page (0.34.0): the page itself plays the Web Player queue (picture + sound on that PC). It
# joins as role=player&kind=box&local=1; the atv-audio program's box player is PARKED meanwhile (still a player of
# session "box" in PLAYERS, but not in box.players: it gets nothing, its reports are dropped) and the headphone rules
# (the Apple TV / iPhone / TV Player own the output) do not apply to the box. The newest browser wins; the browser
# leaving gives the queue back to the server's player, paused. out: its {percent, muted} (the page's volume slider).
LOCAL_BOX: dict = {"ws": None, "out": None}
VIEWERS: set = set()
VIEWER_TYPES = ("cmd", "ping", "log", "volume", "server_play", "server_sound")
SWITCH_LOCK = asyncio.Lock()
ART_LOCKS: dict[int, asyncio.Lock] = {}

SUMMARY_KEYS = ("id", "kind", "title", "artist", "album", "folder", "root", "duration", "lossless",
                "codec", "acodec", "track", "disc", "year", "width", "height", "hidden", "lufs", "tpeak", "lyr",
                "fps", "dyn", "vlead", "videos")
FULL_KEYS = SUMMARY_KEYS + ("audio_track", "audio_ord", "sub_track", "sub_ord", "channels", "bitrate")


def summary(it, keys=SUMMARY_KEYS):
    d = {k: it.get(k) for k in keys}
    d["lossless"] = bool(it.get("lossless"))
    d["hidden"] = bool(it.get("hidden"))
    d["acodec"] = it.get("acodec") or None  # "" = video without audio
    d["fps"] = it.get("fps") or None  # 0 = unknown / song
    d["dyn"] = it.get("dyn") or None  # "sdr" / "pq" / "hlg" / "dv"; "" = song
    d["art"] = bool(it.get("has_art"))
    d["videos"] = (video_count(it["id"]) or None) if it["kind"] == "audio" else None  # linked music videos
    d["loved"] = is_loved(it["id"])
    d["audio_copy"] = it["id"] in AUDIO_COPIES  # the sink's main-track copy exists (no badge any more)
    d["badges"], d["abadges"] = badges.item_badges(it)  # the facts every player shows (badges.py)
    return d


def full(it):
    d = summary(it, FULL_KEYS)
    try:
        d["subs"] = json.loads(it.get("subs") or "null")
    except ValueError:
        d["subs"] = None
    d["versions"] = [{"id": i, "kind": LIB[i]["kind"], "label": VERSION_LABEL.get(i, ""),
                      "duration": LIB[i].get("duration")} for i in VERSIONS.get(it["id"], [])] or None
    return d


def sort_key(it):
    return (it["root"], it["folder"].lower(), it.get("disc") or 0, it.get("track") or 0,
            (it.get("artist") or "").lower(), it["title"].lower())


def video_key(it):
    return ((it.get("artist") or "").lower(), it["title"].lower())


def load_library():
    con = scanner.connect(DB)
    rows = con.execute("SELECT * FROM items").fetchall()
    meta = con.execute("SELECT value FROM meta WHERE key = 'last_scan'").fetchone()
    con.close()
    LIB.clear()
    for r in rows:
        LIB[r["id"]] = dict(r)
    LAST_SCAN.clear()
    if meta:
        LAST_SCAN.update(json.loads(meta["value"]))
    link_versions()


# ---------------------------------------------------------------- song <-> music video versions
# A song and its music videos (official, live, acoustic, lyric video ...) form one group: same normalised artist (main
# artist, without "feat. ...") and title (scanner.norm drops the "(...)" / "[...]" parts). Rebuilt after every
# load_library; hidden duplicates are not members. Shared/LocalLibrary.swift (VersionLinks) has the same rules.

VERSIONS: dict[int, list[int]] = {}  # item id -> every member of its group (2+ members), songs first
VERSION_LABEL: dict[int, str] = {}  # item id -> "Official video", "Live at Wembley 1986", "Song", "Video" ...
VERSION_CLASS: dict[int, int] = {}  # 0 official / plain / remaster, 1 lyric / visualizer / audio, 2 live / other

FEAT_RE = re.compile(r"\s+(?:feat\.|ft\.|featuring\s).*$", re.I)
BRACKET_RE = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")
NOISE_WORDS = {"official", "music", "video", "hd", "4k", "hq"}


def version_key(it):
    artist = scanner.norm(FEAT_RE.sub("", it.get("artist") or ""))
    title = scanner.norm(FEAT_RE.sub("", it.get("title") or ""))
    return (artist, title) if artist and title else None


def version_label(title, kind):
    """(label, class) from the bracket text of a title, e.g. "(Live at Wembley 1986)" -> ("Live at Wembley 1986", 2)."""
    parts, official = [], False
    for text in BRACKET_RE.findall(title or ""):
        words = text.split()
        if not words or words[0].lower().rstrip(".") in ("feat", "ft", "featuring", "with"):
            continue
        official = official or any(w.lower() == "official" for w in words)
        rest = " ".join(w for w in words if w.lower() not in NOISE_WORDS)
        if rest:
            parts.append(rest)
    text = " · ".join(parts)
    low = text.lower()
    words = re.findall(r"[a-z0-9]+", low)
    if any(w == "live" or w.startswith(("acoustic", "unplugged", "remix")) for w in words):
        cls = 2
    elif any(w == "audio" or w.startswith(("lyric", "visuali")) for w in words):
        cls = 1
    elif not words or any(w.startswith("remaster") for w in words):
        cls = 0
    else:
        cls = 2
    if not text:
        text = "Official video" if official and kind == "video" else ("Video" if kind == "video" else "Song")
    elif kind == "video" and low in ("lyric", "lyrics"):
        text = "Lyric video"
    return text[:1].upper() + text[1:], cls


def link_versions():
    VERSIONS.clear()
    VERSION_LABEL.clear()
    VERSION_CLASS.clear()
    groups: dict = {}
    for it in LIB.values():
        if it["hidden"]:
            continue
        key = version_key(it)
        if key:
            groups.setdefault(key, []).append(it["id"])
    for members in groups.values():
        if len(members) < 2:
            continue
        for i in members:
            VERSION_LABEL[i], VERSION_CLASS[i] = version_label(LIB[i]["title"], LIB[i]["kind"])
        members.sort(key=lambda i: (LIB[i]["kind"] != "audio", VERSION_CLASS[i], VERSION_LABEL[i].lower(), i))
        for i in members:
            VERSIONS[i] = members


def video_count(item_id):
    return sum(1 for i in VERSIONS.get(item_id, []) if LIB[i]["kind"] == "video")


def preferred_video(item_id):
    """The video "Prefer videos" plays instead of a song: the first one of the song's own class, else the best one."""
    it = LIB.get(item_id)
    if not it or it["kind"] != "audio":
        return None
    videos = [i for i in VERSIONS.get(item_id, []) if LIB[i]["kind"] == "video"]
    own = VERSION_CLASS.get(item_id, 0)
    return next((i for i in videos if VERSION_CLASS[i] == own), videos[0] if videos else None)


def collection(name, root=None, folder=None, recursive=True, playlist=None, mix=None):
    if name in AUTO_NAMES:  # auto-playlists from the play history and the hearts
        return auto_items(name)
    if name == "mix":  # Home: the folders and playlists of Mix 1 / Mix 2, each file once
        return mix_items(mix)
    if name == "playlist":  # playlist order; hidden duplicates stay playable, vanished files are skipped
        pl = PLAYLISTS.get(playlist) if playlist is not None else None
        return [LIB[i] for i in pl["items"] if i in LIB] if pl else []
    items = [it for it in LIB.values() if not it["hidden"]]
    if name == "music":
        items = [it for it in items if it["kind"] == "audio"]
    elif name == "videos":
        items = [it for it in items if it["kind"] == "video"]
        return sorted(items, key=video_key)
    elif name == "folder":
        folder = (folder or "").strip("/")
        if recursive:
            items = [it for it in items if it["root"] == root and
                     (not folder or it["folder"] == folder or it["folder"].startswith(folder + "/"))]
        else:
            items = [it for it in items if it["root"] == root and it["folder"] == folder]
    return sorted(items, key=sort_key)


# ---------------------------------------------------------------- sessions (one queue per device kind)
# Each kind of player app has its OWN queue: "tv" (the Apple TV app; also any player that sends no kind,
# i.e. apps older than 0.11) and "phone" (the iPhone app). They play independently, also at the same
# time. Several players of one kind would share that kind's queue (this home has one of each).
# The TV session keeps the original state.json; other kinds use state-<kind>.json. A web remote controls
# one session at a time: ?session=<kind> on /ws or a {"type": "select", "session": <kind>} message.

STATE_VERSION = 3  # 3 = repeat is always "all" (stored "off" / "one" are dropped on load)
KINDS = ("tv", "phone", "box", "mtv", "ltv")
# "box": the atv-audio program plays this queue by itself (player role kind=box), the web remote is its only UI.
# "mtv": a video player on its own screen output (mtv/ in the repo); its own queue, controlled from its on-screen UI
# and the web remote. Unlike "box" it never shares an output with the Apple TV.
# "ltv": a web app on a TV (static/ltv/, LTVPlayer); plays its own queue on its own screen, controlled from its own UI
# and the web remote. Its sound is the TV's own, or (0.33.0) the atv-audio headphones exactly like the TV Player's.
KIND_NAMES = {"tv": "Apple TV", "phone": "iPhone", "box": "Web Player", "mtv": "TV Player", "ltv": "LTVPlayer"}
# Players with their own picture whose sound the server makes on the headphones (route / lip_sync / clock / sink_volume /
# sink_connect / output from the player, Stop, the server's sound message): the TV Player and LTVPlayer.
TV_SCREENS = ("mtv", "ltv")
# Sessions whose player gets its sound settings (preset, boost, loudness) from the server: `sound` before every load.
SERVER_SOUND = ("box", "mtv", "ltv")
SAVED_KEYS = ("queue", "original", "index", "shuffle", "repeat", "position", "source", "source_items",
              "prefer_videos", "swapped", "pinned", "dropped", "noted", "sound")


class Session:
    def __init__(self, kind):
        self.kind = kind
        self.file = STATE_FILE if kind == "tv" else DATA / f"state-{kind}.json"
        self.queue: list[int] = []
        self.original: list[int] = []
        self.index = -1
        self.shuffle = False
        # Always "all": every queue plays endlessly (user rule, 2026-11-14: no Repeat setting any more).
        self.repeat = "all"
        self.playing = False
        self.want_play = False
        self.position = 0.0
        self.position_at = time.time()
        self.duration = 0.0
        self.errors = 0
        # Playlist id the queue was started from (None = anything else), and its playable ids at that time:
        # an edit of that playlist rebuilds the upcoming part of the queue (follow_playlist).
        self.source = None
        self.source_items: list[int] = []
        self.noted = None  # item whose current start is already in the play history
        # "Prefer videos": songs in the queue are played as one of their music videos (prefer_list). swapped: queue
        # entry -> the song it replaced (also for a version picked by hand); pinned: entries picked by hand with
        # switch_version, which the flag never changes back; dropped: video -> songs left out for it ("no doubles"),
        # put back when the flag goes off.
        self.prefer_videos = kind == "ltv"  # LTVPlayer shows pictures: on by default (a stored state wins on load)
        self.swapped: dict[int, int] = {}
        self.pinned: list[int] = []
        self.dropped: dict[int, list[int]] = {}
        # SERVER_SOUND sessions: their sound settings (box_sound.clean) and the notice shown in the web remote until
        # the next Play
        self.sound = dict(box_sound.DEFAULT)
        self.notice = None
        # a Stop (TV Player): the player holds nothing; the next Play loads the current item again, from the start
        self.stopped = False
        # sink_claim: wanted / playing at the last check (a Play = its rising edge) and when it last gave the headphones
        # away (a status still in flight from before that pause must not take them back)
        self.claim_was = False
        self.yielded_at = 0.0

    @property
    def players(self):
        lw = LOCAL_BOX["ws"] if self.kind == "box" else None  # a browser plays the box queue: only that one counts
        return [ws for ws, kind in PLAYERS.items() if kind == self.kind and ws not in VIEWERS and (lw is None or ws is lw)]

    @property
    def viewers(self):
        """iPhone sockets that only watch this session (PHONE_SRV): the state, nothing to play."""
        return [ws for ws in VIEWERS if PLAYERS.get(ws) == self.kind]

    @property
    def listeners(self):
        """Players plus the session's sink: everything that follows load/control/state. The sink follows ONE session:
        the Apple TV's, or the TV Player's while its sound is routed to the headphones (sink_ws)."""
        sink = sink_ws(self.kind)
        return self.players + ([sink] if sink is not None else [])

    @property
    def current_id(self):
        return self.queue[self.index] if 0 <= self.index < len(self.queue) else None

    @property
    def current(self):
        cid = self.current_id
        return LIB.get(cid) if cid is not None else None

    def to_dict(self):
        cur = self.current
        upcoming = [summary(LIB[i]) for i in self.queue[self.index + 1:self.index + 6] if i in LIB]
        return {
            "session": self.kind, "session_name": KIND_NAMES[self.kind], "sessions": sessions_summary(),
            "queue": self.queue, "index": self.index, "shuffle": self.shuffle, "repeat_mode": self.repeat,
            "prefer_videos": self.prefer_videos, "mixes": mixes_summary(),
            "playing": self.playing, "position": self.position, "position_at": self.position_at,
            "server_time": time.time(), "duration": self.duration,
            "current": full(cur) if cur else None, "upcoming": upcoming,
            "players": len(self.players), "scanning": SCANNING, "last_scan": LAST_SCAN, "version": VERSION,
            "server_name": server_name(), "disk": DISK,
            "sink": (sink_state(self.kind) if self.kind == "tv" else box_sink_state() if self.kind == "box"
                     else mtv_sink_state(self.kind) if self.kind in TV_SCREENS
                     else phone_sink_state() if self.kind == "phone" else None),
            **(box_extra(self) if self.kind in SERVER_SOUND else {}),
            **({"output": mtv_output(self)} if self.kind in TV_SCREENS else {}),
        }

    def save(self):
        data = {k: getattr(self, k) for k in SAVED_KEYS}
        data["state_version"] = STATE_VERSION
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.file)

    def load(self):
        try:
            data = json.loads(self.file.read_text())
        except (OSError, ValueError):
            return
        version = data.get("state_version", 1)
        for k in SAVED_KEYS:  # unknown keys (e.g. "output" from server 0.9.0) are ignored
            if k in data:
                setattr(self, k, data[k])
        self.repeat = "all"  # states saved with "off" / "one" (before 0.30.0) play endlessly too
        self.prefer_videos = bool(self.prefer_videos)  # the Web Player too since 0.33.1 (it shows the picture now)
        self.swapped = {int(k): int(v) for k, v in (self.swapped or {}).items()}  # JSON keys are strings
        self.pinned = [int(i) for i in self.pinned or []]
        self.dropped = {int(k): [int(i) for i in v] for k, v in (self.dropped or {}).items()}
        self.sound = box_sound.clean(self.sound)
        self.prune()

    def prune(self):
        """Drop ids that vanished from the library (after a rescan)."""
        cur = self.current_id
        self.queue = [i for i in self.queue if i in LIB]
        self.original = [i for i in self.original if i in LIB]
        self.swapped = {k: v for k, v in self.swapped.items() if k in LIB and v in LIB}
        self.pinned = [i for i in self.pinned if i in LIB]
        self.dropped = {k: [i for i in v if i in LIB] for k, v in self.dropped.items() if k in LIB}
        if cur in self.queue:
            self.index = self.queue.index(cur)
        elif self.queue:
            self.index = min(max(self.index, 0), len(self.queue) - 1)
        else:
            self.index = -1


SESSIONS = {kind: Session(kind) for kind in KINDS}


# ---------------------------------------------------------------- play history (shuffle with memory)
# A plain random.shuffle forgets what played before: every new "Shuffle ..." and every repeat-all lap was a fresh
# permutation, so recently heard songs came back far too often (user report 2026-10-26). The server remembers when each
# item last started playing (shared by all sessions, DATA/history.json, entries expire after HISTORY_DAYS) and every
# shuffle puts the least recently heard items first.

HISTORY_FILE = DATA / "history.json"
HISTORY_DAYS = 30
PLAYED: dict[int, float] = {}  # item id -> time it last started playing


def load_history():
    try:
        data = json.loads(HISTORY_FILE.read_text())
    except (OSError, ValueError):
        return
    cutoff = time.time() - HISTORY_DAYS * 86400
    PLAYED.clear()
    PLAYED.update({int(k): float(v) for k, v in data.get("played", {}).items() if float(v) > cutoff})


def save_history():
    tmp = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"played": {str(k): round(v, 1) for k, v in PLAYED.items()}}))
    tmp.replace(HISTORY_FILE)


def note_played(item_id):
    now = time.time()
    PLAYED[item_id] = now
    note_play(item_id, now)
    cutoff = now - HISTORY_DAYS * 86400
    for k in [k for k, v in PLAYED.items() if v <= cutoff]:
        del PLAYED[k]
    try:
        save_history()
    except OSError as e:
        log.warning("history not saved: %s", e)


def smart_shuffle(ids):
    """Shuffled copy of ids that keeps recently heard items away from the front: items not played within HISTORY_DAYS
    first (random order), then the recently played ones split by age into an older and a newer half, each half shuffled.
    The items heard last therefore come last, also on a repeat-all lap, while a small, often played playlist still gets a
    different order every time."""
    cutoff = time.time() - HISTORY_DAYS * 86400
    fresh, recent = [], []
    for i in ids:
        (recent if PLAYED.get(i, 0) > cutoff else fresh).append(i)
    random.shuffle(fresh)
    recent.sort(key=lambda i: PLAYED[i])
    half = len(recent) // 2
    older, newer = recent[:half], recent[half:]
    random.shuffle(older)
    random.shuffle(newer)
    return fresh + older + newer


# ---------------------------------------------------------------- listening history and hearts (auto-playlists)
# DATA/listening.db keeps every start for good (plays) and the hearts (loved), for the auto-playlists (Loved, Most played,
# Recently added, Not heard in a while, On this day). PLAYED above stays the 30-day shuffle memory. On first start the
# last plays of history.json are imported as plays.

LISTEN_DB = DATA / "listening.db"
LISTEN = None  # sqlite3 connection (listening())
PLAY_COUNT: dict[int, int] = {}  # item id -> number of starts
LAST_PLAY: dict[int, float] = {}  # item id -> last start (no expiry)
LOVED: dict[int, float] = {}  # item id -> when it got its heart
AUTO_LISTS = (("loved", "Loved"), ("most_played", "Most played"), ("recent", "Recently added"),
              ("forgotten", "Not heard in a while"), ("on_this_day", "On this day"))
AUTO_NAMES = {key for key, _ in AUTO_LISTS}
AUTO_SIZE = 100
FORGOTTEN_DAYS = 90
FIRST_SCAN_GAP = 600  # s without a new item ends the first scan (its items all got about the same "added")


def listening():
    global LISTEN
    if LISTEN is None:
        DATA.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(LISTEN_DB)
        con.executescript("""
            CREATE TABLE IF NOT EXISTS plays (id INTEGER NOT NULL, at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS plays_at ON plays (at);
            CREATE TABLE IF NOT EXISTS loved (id INTEGER PRIMARY KEY, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        """)
        LISTEN = con
    return LISTEN


def load_listening():
    con = listening()
    if con.execute("SELECT 1 FROM meta WHERE key = 'history_imported'").fetchone() is None:
        try:
            played = json.loads(HISTORY_FILE.read_text()).get("played") or {}
        except (OSError, ValueError, AttributeError):
            played = {}
        rows = []
        for k, v in played.items():
            try:
                rows.append((int(k), float(v)))
            except (TypeError, ValueError):
                pass
        con.executemany("INSERT INTO plays (id, at) VALUES (?, ?)", rows)
        con.execute("INSERT INTO meta (key, value) VALUES ('history_imported', ?)", (str(len(rows)),))
        con.commit()
        log.info("listening history: %d plays imported from %s", len(rows), HISTORY_FILE.name)
    PLAY_COUNT.clear()
    LAST_PLAY.clear()
    LOVED.clear()
    for i, n, last in con.execute("SELECT id, COUNT(*), MAX(at) FROM plays GROUP BY id"):
        PLAY_COUNT[i], LAST_PLAY[i] = n, last
    LOVED.update(dict(con.execute("SELECT id, at FROM loved").fetchall()))


def note_play(item_id, at):
    PLAY_COUNT[item_id] = PLAY_COUNT.get(item_id, 0) + 1
    LAST_PLAY[item_id] = max(at, LAST_PLAY.get(item_id, 0))
    try:
        con = listening()
        con.execute("INSERT INTO plays (id, at) VALUES (?, ?)", (item_id, at))
        con.commit()
    except sqlite3.Error as e:
        log.warning("play not saved: %s", e)


def is_loved(item_id):
    """The heart is per version group: a song loved shows as loved while its video plays (and the other way round)."""
    return any(i in LOVED for i in VERSIONS.get(item_id, (item_id,)))


def set_loved(item_id, on):
    """Heart on / off. On marks the item, off clears every member of its group. Returns False when nothing changed."""
    if on == is_loved(item_id):
        return False
    now = time.time()
    gone = [i for i in VERSIONS.get(item_id, (item_id,)) if i in LOVED]
    try:
        con = listening()
        if on:
            con.execute("INSERT OR REPLACE INTO loved (id, at) VALUES (?, ?)", (item_id, now))
        else:
            con.executemany("DELETE FROM loved WHERE id = ?", [(i,) for i in gone])
        con.commit()
    except sqlite3.Error as e:
        log.warning("heart not saved: %s", e)
        return False
    if on:
        LOVED[item_id] = now
    else:
        for i in gone:
            LOVED.pop(i, None)
    return True


def group_last_play(item_id):
    """Last start of any version of the item (a song heard as its video counts as heard)."""
    return max(LAST_PLAY.get(i, 0) for i in VERSIONS.get(item_id, (item_id,)))


def added_time(items):
    """Item id -> time it came into the library. The first scan gives every item about the same "added" (one block
    without a FIRST_SCAN_GAP pause from the earliest one): those items use their file time instead, never later than
    "added" (a retagged old file gets a new mtime)."""
    first_end, prev = None, None
    for it in sorted(items, key=lambda it: it["added"]):
        if prev is not None and it["added"] - prev > FIRST_SCAN_GAP:
            break
        prev = first_end = it["added"]
    first = first_end is not None
    return {it["id"]: (min(it["mtime"], it["added"]) if first and it["added"] <= first_end else it["added"])
            for it in items}


def on_this_day(now=None):
    """Ids played within 3 days of today's date in earlier years, newest year first (in a year: last played first)."""
    now = now or time.time()
    con = listening()
    first = con.execute("SELECT MIN(at) FROM plays").fetchone()[0]
    if first is None:
        return []
    today = datetime.date.fromtimestamp(now)
    out, seen = [], set()
    for year in range(today.year - 1, datetime.date.fromtimestamp(first).year - 2, -1):
        try:
            day = today.replace(year=year)
        except ValueError:  # 29 February
            day = today.replace(year=year, day=28)
        lo = time.mktime((day - datetime.timedelta(days=3)).timetuple())
        hi = min(time.mktime((day + datetime.timedelta(days=4)).timetuple()), now - 300 * 86400)
        rows = con.execute("SELECT id, MAX(at) AS last FROM plays WHERE at >= ? AND at < ? GROUP BY id "
                           "ORDER BY last DESC", (lo, hi))
        for i, _ in rows:
            if i in LIB and i not in seen:
                seen.add(i)
                out.append(i)
    return out[:AUTO_SIZE]


def auto_items(name, now=None):
    """Items of an auto-playlist, in its order. History lists keep hidden duplicates that were played (like playlists)."""
    now = now or time.time()
    if name == "loved":  # once per version group, by its newest loved member
        ids, seen = [], set()
        for i in sorted((i for i in LOVED if i in LIB), key=lambda i: -LOVED[i]):
            if i not in seen:
                seen.update(VERSIONS.get(i, (i,)))
                ids.append(i)
    elif name == "most_played":
        ids = sorted((i for i in PLAY_COUNT if i in LIB), key=lambda i: (-PLAY_COUNT[i], -LAST_PLAY[i]))[:AUTO_SIZE]
    elif name == "recent":
        visible = [it for it in LIB.values() if not it["hidden"]]
        added = added_time(visible)
        ids = sorted(added, key=lambda i: (-added[i], -i))[:AUTO_SIZE]
    elif name == "forgotten":
        cutoff = now - FORGOTTEN_DAYS * 86400
        ids = sorted(it["id"] for it in LIB.values() if not it["hidden"] and group_last_play(it["id"]) < cutoff)
        random.Random(datetime.date.fromtimestamp(now).isoformat()).shuffle(ids)  # same order all day
        ids = ids[:AUTO_SIZE]
    elif name == "on_this_day":
        try:
            ids = on_this_day(now)
        except sqlite3.Error as e:
            log.warning("on this day: %s", e)
            ids = []
    else:
        return []
    return [LIB[i] for i in ids]


def auto_lists():
    """The auto-playlists for the menus: non-empty ones, Loved always."""
    out = []
    for key, name in AUTO_LISTS:
        items = auto_items(key)
        if items or key == "loved":
            entry = {"key": key, "name": name, "count": len(items),
                     "first_art": next((it["id"] for it in items if it.get("has_art")), None)}
            if key == "loved":  # every item shown with a heart (the web remote's rows): loved ones and their versions
                entry["ids"] = sorted({j for it in items for j in VERSIONS.get(it["id"], (it["id"],))})
            out.append(entry)
    return out


def session_for(kind):
    return SESSIONS.get(kind) or SESSIONS["tv"]


def sessions_summary():
    out = []
    for kind, s in SESSIONS.items():
        cur = s.current
        out.append({"session": kind, "name": KIND_NAMES[kind], "players": len(s.players), "playing": s.playing,
                    "title": cur["title"] if cur else None})
    return out


# ---------------------------------------------------------------- playlists
# Stored in DATA/playlists.json as item ids (ids survive renames/moves, see scanner.carry_over_ids).
# Ids whose file vanished stay in the list (shown as missing, skipped when playing), so a file that
# comes back keeps its place. Managed over HTTP (/api/playlists...); every change is pushed to all
# clients as {"type": "playlists"} so open web remotes reload.

PLAYLISTS_FILE = DATA / "playlists.json"
PLAYLISTS: dict[int, dict] = {}
NEXT_PLAYLIST_ID = 1


def load_playlists():
    global NEXT_PLAYLIST_ID
    try:
        data = json.loads(PLAYLISTS_FILE.read_text())
    except (OSError, ValueError):
        return
    PLAYLISTS.clear()
    for pl in data.get("playlists", []):
        PLAYLISTS[int(pl["id"])] = {"id": int(pl["id"]), "name": str(pl["name"]),
                                    "items": [int(i) for i in pl.get("items", [])],
                                    "created": pl.get("created") or time.time(),
                                    "updated": pl.get("updated") or time.time()}
    NEXT_PLAYLIST_ID = max([data.get("next_id", 1)] + [i + 1 for i in PLAYLISTS])


def save_playlists():
    data = {"next_id": NEXT_PLAYLIST_ID, "playlists": sorted(PLAYLISTS.values(), key=lambda p: p["id"])}
    tmp = PLAYLISTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(PLAYLISTS_FILE)


def playlist_summary(pl):
    present = [LIB[i] for i in pl["items"] if i in LIB]
    return {"id": pl["id"], "name": pl["name"], "count": len(pl["items"]), "missing": len(pl["items"]) - len(present),
            "videos": sum(1 for it in present if it["kind"] == "video"),
            "duration": sum(it.get("duration") or 0 for it in present),
            "first_art": next((it["id"] for it in present if it.get("has_art")), None),
            "created": pl["created"], "updated": pl["updated"]}


def playlist_detail(pl):
    d = playlist_summary(pl)
    d["items"] = [summary(LIB[i]) if i in LIB else {"id": i, "missing": True, "title": f"Missing file (#{i})"}
                  for i in pl["items"]]
    return d


def follow_playlist(s, pl_id):
    """The playlist this session's queue came from was edited: rebuild the queue from its new contents. The current
    item keeps playing (also when it was removed); items already played this round stay behind it; with shuffle the
    rest is shuffled again, without it the playlist order is used from the current item on. Deleted / emptied = stop
    following (the queue stays as it is)."""
    pl = PLAYLISTS.get(pl_id)
    new = [i for i in pl["items"] if i in LIB] if pl else []
    if not new:
        s.source, s.source_items = None, []
        return False
    if new == s.source_items:  # rename only
        return False
    playing = s.current_id
    # Compared and rebuilt with the playlist's own entries: a version swap counts as the song it replaced.
    queue = [s.swapped.get(i, i) for i in s.queue]
    cur = queue[s.index] if 0 <= s.index < len(queue) else None
    if s.shuffle:
        # Played part: each id once, in the order first heard, and never the current item (it is playing again, not
        # behind). Without this a playlist that holds an entry twice could put that id twice into the rebuilt queue.
        keep, seen, played = set(new), {cur}, []
        for i in queue[:max(s.index, 0)]:
            if i in keep and i not in seen:
                seen.add(i)
                played.append(i)
        rest = list(new)
        for i in played + ([cur] if cur is not None else []):
            if i in rest:
                rest.remove(i)
        rest = smart_shuffle(rest)
        s.queue = played + ([cur] if cur is not None else []) + rest
        s.index = len(played) if cur is not None else 0
    elif cur in new:
        s.queue, s.index = list(new), new.index(cur)
    else:
        keep = set(new)
        k = sum(1 for i in queue[:max(s.index, 0)] if i in keep)
        s.queue = new[:k] + ([cur] if cur is not None else []) + new[k:]
        s.index = k
    s.original, s.source_items = list(new), list(new)
    s.dropped = {}  # rebuilt from the playlist's own entries
    if playing is not None and playing != cur:
        # The current entry stays the version that is playing; the playlist's own entry of that video goes (no doubles).
        other = next((n for n, i in enumerate(s.queue) if i == playing and n != s.index), None)
        if other is not None:
            del s.queue[other]
            if other < s.index:
                s.index -= 1
        s.queue[s.index] = playing
        if cur in s.original:
            if playing in s.original:
                s.original.remove(playing)
            s.original[s.original.index(cur)] = playing
    # The rest of the queue is the playlist's own entries now: only the playing version can still stand for a song
    # (a stale swap would later turn a video added to the playlist into its song).
    s.swapped = {k: v for k, v in s.swapped.items() if k == playing and playing != cur}
    if s.prefer_videos:
        s.queue, where = prefer_list(s, s.queue, set(s.queue), keep=s.index)
        s.index = where[s.index] if s.queue else -1
        at = s.original.index(playing) if playing in s.original else None
        s.original, _ = prefer_list(s, s.original, set(s.original), keep=at)
    log.info("[%s] queue follows playlist %s: %d items now, current %s kept", s.kind, pl_id, len(s.queue), playing)
    return True


async def playlists_changed(pl_id=None):
    save_playlists()
    for s in SESSIONS.values():
        if pl_id is not None and s.source == pl_id and follow_playlist(s, pl_id):
            s.save()
            await broadcast_state(s)
    msg = {"type": "playlists", "id": pl_id}
    for ws in list(PLAYERS) + list(SINKS.values()) + list(REMOTES):
        await send(ws, msg)


# ---------------------------------------------------------------- mixes (Home: the two small shuffle tiles)
# Two named sets of folders and / or playlists, stored in DATA/mixes.json and shared by every app and the web remote:
# a tile plays all their files once each, shuffled (collection "mix"). The state carries a short summary (name, how many
# folders / playlists) so the tiles follow an edit at once; the full list comes from GET /api/mixes.

MIXES_FILE = DATA / "mixes.json"
MIX_COUNT = 2
MIX_MAX_SOURCES = 40
MIX_NAME_MAX = 40
MIXES: list[dict] = []  # [{"name": "Mix 1", "sources": [{"type": "folder", "root", "folder", "recursive"} | {"type": "playlist", "id"}]}]


def default_mixes():
    return [{"name": f"Mix {n}", "sources": []} for n in range(1, MIX_COUNT + 1)]


def clean_mix_name(value, fallback):
    return " ".join(str(value or "").split())[:MIX_NAME_MAX] or fallback


def clean_mix_source(src):
    """A stored / posted source in its canonical form, or None when it is not one."""
    if not isinstance(src, dict):
        return None
    if src.get("type") == "playlist":
        try:
            return {"type": "playlist", "id": int(src.get("id"))}
        except (TypeError, ValueError):
            return None
    if src.get("type") == "folder" and isinstance(src.get("root"), str) and src["root"]:
        return {"type": "folder", "root": src["root"], "folder": str(src.get("folder") or "").strip("/"),
                "recursive": src.get("recursive", True) is not False}
    return None


def clean_mix_sources(value):
    out = []
    for src in value if isinstance(value, list) else []:
        c = clean_mix_source(src)
        if c is not None and c not in out:
            out.append(c)
    return out[:MIX_MAX_SOURCES]


def load_mixes():
    MIXES[:] = default_mixes()
    try:
        data = json.loads(MIXES_FILE.read_text())
    except (OSError, ValueError):
        return
    for n, mix in enumerate(data.get("mixes", [])[:MIX_COUNT]):
        if isinstance(mix, dict):
            MIXES[n] = {"name": clean_mix_name(mix.get("name"), f"Mix {n + 1}"),
                        "sources": clean_mix_sources(mix.get("sources"))}


def save_mixes():
    tmp = MIXES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mixes": MIXES}, indent=1))
    tmp.replace(MIXES_FILE)


def mix_items(n):
    """The files of mix n (1-based): every source in order, each file once. A vanished playlist or folder adds nothing."""
    if n is None or not 1 <= n <= len(MIXES):
        return []
    seen, out = set(), []
    for src in MIXES[n - 1]["sources"]:
        if src["type"] == "playlist":
            items = collection("playlist", playlist=src["id"])
        else:
            items = collection("folder", src["root"], src["folder"], src.get("recursive", True))
        for it in items:
            if it["id"] not in seen:
                seen.add(it["id"])
                out.append(it)
    return out


def mixes_summary():
    """In every state message: enough for the Home tiles."""
    return [{"name": m["name"], "folders": sum(1 for x in m["sources"] if x["type"] == "folder"),
             "playlists": sum(1 for x in m["sources"] if x["type"] == "playlist")} for m in MIXES]


def mix_source_detail(src):
    if src["type"] == "playlist":
        pl = PLAYLISTS.get(src["id"])
        n = len(collection("playlist", playlist=src["id"])) if pl else 0
        return {**src, "name": pl["name"] if pl else "(deleted playlist)", "count": n, "missing": pl is None}
    items = collection("folder", src["root"], src["folder"], src.get("recursive", True))
    leaf = src["folder"].rsplit("/", 1)[-1] if src["folder"] else ROOT_NAMES.get(src["root"], src["root"])
    return {**src, "name": leaf, "root_name": ROOT_NAMES.get(src["root"], src["root"]), "count": len(items),
            "missing": not items}


def mixes_detail():
    return [{"number": n, "name": m["name"], "sources": [mix_source_detail(x) for x in m["sources"]],
             "count": len(mix_items(n))} for n, m in enumerate(MIXES, start=1)]


def mixes_drop_playlist(pl_id):
    """A deleted playlist leaves every mix."""
    changed = False
    for m in MIXES:
        keep = [x for x in m["sources"] if not (x["type"] == "playlist" and x["id"] == pl_id)]
        if len(keep) != len(m["sources"]):
            m["sources"], changed = keep, True
    if changed:
        save_mixes()
    return changed


async def loved_changed():
    """A heart changed: every queue's state (current / upcoming carry "loved"), and {"type": "auto"} to every client
    so open auto-playlist screens reload."""
    await broadcast_all()
    for ws in list(PLAYERS) + list(SINKS.values()) + list(REMOTES):
        await send(ws, {"type": "auto"})


async def send(ws, msg):
    try:
        await ws.send_str(json.dumps(msg))
    except (ConnectionResetError, RuntimeError):
        pass


async def broadcast_state(s):
    """State of session s to its players and to the remotes watching it."""
    msg = {"type": "state", "state": s.to_dict()}
    for ws in s.listeners + s.viewers + [ws for ws, kind in list(REMOTES.items()) if kind == s.kind]:
        await send(ws, msg)
    prefetch_copies(s)
    await sink_claim(s)
    if s is sink_owner() and tv_owns_output():
        await box_yield_to_tv()
    # Remotes watching ANOTHER queue only get who is connected/playing, so a web page in "Auto" mode
    # can follow whichever app starts playing.
    other = {"type": "sessions", "sessions": sessions_summary()}
    for ws, kind in list(REMOTES.items()):
        if kind != s.kind:
            await send(ws, other)


async def broadcast_all():
    """Every session (scan status, player connected/gone: the session list in every state changes)."""
    for s in SESSIONS.values():
        await broadcast_state(s)


def load_message(s, autoplay, position=0.0, present=False):
    """present: the user picked something to play (show the player). False for auto-advance,
    next/previous, error skips and reconnect resyncs."""
    cur = s.current
    return {"type": "load", "item": full(cur) if cur else None, "position": position, "autoplay": autoplay,
            "present": present}


async def to_players(s, msg):
    for ws in s.listeners:
        await send(ws, msg)


# ---------------------------------------------------------------- atv-audio sink
# A separate process (server/sink/atv_audio.py) plays the TV's sound on another output. It connects as role=sink to
# session "tv", follows the same load/control/state as the players, gets the TV's route/sound/lip_sync/clock messages
# relayed and reports its output; it never counts as a player.

def sink_state(kind):
    # route: the TV's Sound output is atv-audio (its last route message; false once the TV is gone)
    route = bool((SINK_RELAY.get(kind, {}).get("route") or {}).get("sink"))
    sinks = sinks_list()
    if SINKS.get(kind) is None:
        return {"connected": False, "name": None, "output": None, "route": route, "audio": None, "sinks": sinks}
    info = SINK_INFO.get(kind) or {}
    out, audio = info.get("output"), SINK_AUDIO.get(kind)
    if ABTEST["running"]:  # blind test: nothing may tell which output plays
        out = dict(out, name="Blind test", codec=None) if out else out
        audio = None
    return {"connected": True, "name": info.get("name"), "output": out, "route": route, "audio": audio,
            "sinks": sinks}


def sinks_list():
    """Every connected atv-audio program: [{id, name, codec, ready, active}] (hidden during a blind test)."""
    if ABTEST["running"]:
        return []
    out = []
    for sid, p in sorted(SINK_POOL.items()):
        o, seen = p.get("output") or {}, SINK_SEEN.get(sid) or {}
        out.append({"id": sid, "name": o.get("name") or seen.get("name") or sid, "codec": o.get("codec") or seen.get("codec"),
                    "ready": bool(o.get("ready")), "active": sid == ACTIVE_SINK["id"]})
    return out


def clean_audio_info(data):
    """The sink's audio_info: {outputs: [{key, name, kind, codec, default}], devices: [{address, name, paired, connected,
    audio}], scanning, busy, error, can_bluetooth, can_outputs, codecs: [{codec, label}] (aptx_hd / aptx_adaptive), dongle: {name, state, codec, firmware} | None (a USB
    Bluetooth dongle that reports its headphones, e.g. BTD 700)}. Bounded and typed, the rest dropped."""
    def s(v, n=120):
        return str(v)[:n] if v is not None else None
    outs = [{"key": s(o.get("key"), 200), "name": s(o.get("name")), "kind": s(o.get("kind"), 20),
             "codec": s(o.get("codec"), 40), "default": bool(o.get("default"))}
            for o in (data.get("outputs") or [])[:20] if isinstance(o, dict) and o.get("key")]
    devs = [{"address": s(d.get("address"), 40), "name": s(d.get("name")), "paired": bool(d.get("paired")),
             "connected": bool(d.get("connected")), "audio": bool(d.get("audio"))}
            for d in (data.get("devices") or [])[:40] if isinstance(d, dict) and d.get("address")]
    dg = data.get("dongle")
    dongle = ({"name": s(dg.get("name"), 60), "state": s(dg.get("state"), 20), "codec": s(dg.get("codec"), 40),
               "firmware": s(dg.get("firmware"), 20)} if isinstance(dg, dict) else None)
    codecs = [{"codec": s(c.get("codec"), 30), "label": s(c.get("label"), 30)}   # aptX HD / aptX Adaptive the headphones offer
              for c in (data.get("codecs") or [])[:4] if isinstance(c, dict) and c.get("codec") in ("aptx_hd", "aptx_adaptive")]
    return {"outputs": outs, "devices": devs, "scanning": bool(data.get("scanning")), "busy": s(data.get("busy"), 200),
            "error": s(data.get("error"), 300), "can_bluetooth": bool(data.get("can_bluetooth")),
            "can_outputs": bool(data.get("can_outputs")), "codecs": codecs, "dongle": dongle}


# ---------------------------------------------------------------- the "atv-audio" session (box)
# The same atv-audio program also joins as a PLAYER of session "box" and plays that queue by itself. One output:
# the TV wins (owner decision). While the TV plays with its Sound output = atv-audio, the box is paused and a Play
# for the box is refused with a notice; the box plays again only on a new Play. Headphone buttons (the sink's
# `button` messages) act on the session that owns the output: the TV while its sound goes to atv-audio, else the box.

IN_USE_NOTICE = "atv-audio is in use by the Apple TV: paused"
IN_USE_NOTICE_MTV = "atv-audio is in use by the TV Player: paused"
IN_USE_NOTICE_PHONE = "atv-audio is in use by the iPhone: paused"
IN_USE_NOTICE_LTV = "atv-audio is in use by LTVPlayer: paused"
BOX_CURVES = {v: box_sound.curve(v) for v, _ in box_sound.choices() if v not in ("off", "custom")}  # editor: start from


# The Apple TV, the TV Player and the iPhone (0.30.1) can each have their sound output set to the headphones (owner,
# 2026-11-13: the TV Player is an alternative to the Apple TV, not its replacement; 2026-11-14: the iPhone may use them
# too). One output, one source: the last one to press Play takes the headphones, the one that had them is paused with a
# notice (sink_claim).
ROUTERS = ("tv", "mtv", "ltv", "phone")  # sessions whose sound can go to the headphones; also the order when nobody claimed
SINK_CLAIM = {"kind": None}  # one of ROUTERS: holds the headphones (chose them while nobody else did, or pressed Play last)
CLAIM_GUARD = 2.0  # s after giving the headphones away in which a session's Play does not take them back


def route_on(kind, assume=None):
    """Session `kind` (tv / mtv / phone) has its sound output set to the headphones (its last route message) and a
    player. `assume`: count that session as connected (its player just left; who held the headphones before?)."""
    return (bool((SINK_RELAY.get(kind, {}).get("route") or {}).get("sink"))
            and (bool(SESSIONS[kind].players) or kind == assume))


def owner_kind(assume=None):
    """The session that holds the headphones: the claimant while its output is the headphones, else the first of
    ROUTERS whose output is; nobody: the Apple TV (the sink follows its session with route off)."""
    c = SINK_CLAIM["kind"]
    if c in ROUTERS and route_on(c, assume):
        return c
    return next((k for k in ROUTERS if route_on(k, assume)), "tv")


def mtv_routed(kind="mtv"):
    """The TV Player (or LTVPlayer: kind "ltv") feeds the headphones (its sound output is the headphones and it holds
    them)."""
    return owner_kind() == kind


def route_claim(kind, on):
    """Session `kind`'s sound output changed to / away from the headphones. On: it holds them when nobody else uses
    them (choosing the headphones never takes them from another one; only a Play does). Off: the next one whose output
    is the headphones holds them."""
    others = [k for k in ROUTERS if k != kind]
    if on and not any(route_on(k) for k in others):
        SINK_CLAIM["kind"] = kind
    elif not on and SINK_CLAIM["kind"] == kind:
        SINK_CLAIM["kind"] = next((k for k in others if route_on(k)), None)


def drop_claim(kind):
    route_claim(kind, False)


def sink_owner():
    """The session that feeds the sink's TV input: the one holding the headphones, else the Apple TV's session."""
    return SESSIONS[owner_kind()]


async def sink_follow_owner(before):
    """The sink's source changed from `before`: replay the new owner's state into the sink."""
    after = sink_owner()
    if after is not before:
        log.info("sink: now follows %s", KIND_NAMES[after.kind])
        await sink_bind(after)
    return after


async def sink_claim(s):
    """Last Play takes the headphones: the Apple TV, the TV Player or the iPhone starts playing (rising edge of
    want_play / playing) with its sound output on the headphones while another one holds them -> it takes them, the
    other one is paused and shows a notice (its own notice, and the web remote's)."""
    if s.kind not in ROUTERS:
        return
    wants = bool(s.want_play or s.playing)
    edge, s.claim_was = wants and not s.claim_was, wants
    if not edge or not route_on(s.kind) or time.time() - s.yielded_at < CLAIM_GUARD:
        return
    before = sink_owner()
    SINK_CLAIM["kind"] = s.kind
    if before is s:
        return
    log.info("sink: %s pressed Play: it takes the headphones from %s", KIND_NAMES[s.kind], KIND_NAMES[before.kind])
    if before.want_play or before.playing:
        before.want_play = before.playing = before.claim_was = False
        before.yielded_at = time.time()
        text = f"The headphones went to the {KIND_NAMES[s.kind]} — playback paused"
        await to_players(before, {"type": "control", "action": "pause"})
        await to_players(before, {"type": "notice", "text": text})
        if before.kind in SERVER_SOUND:
            before.notice = {"text": text, "at": time.time()}
        log.info("[%s] notice: %s", before.kind, text)
    await sink_follow_owner(before)
    await broadcast_state(before)


def sink_ws(kind):
    """The sink that follows session `kind` (None: it does not follow that session now)."""
    if kind in ROUTERS:
        return SINKS.get("tv") if owner_kind() == kind else None
    return SINKS.get(kind)


def tv_routed():
    """The sink's TV input is in use: the owning session's sound goes to atv-audio."""
    s = sink_owner()
    return bool((SINK_RELAY.get(s.kind, {}).get("route") or {}).get("sink")) and bool(s.players)


def tv_owns_output():
    """The Apple TV or the TV Player plays (or is starting) with its sound on atv-audio."""
    s = sink_owner()
    return tv_routed() and (s.playing or s.want_play)


def in_use_notice():
    return {"tv": IN_USE_NOTICE, "mtv": IN_USE_NOTICE_MTV, "ltv": IN_USE_NOTICE_LTV,
            "phone": IN_USE_NOTICE_PHONE}[sink_owner().kind]


def box_sink_state():
    """The box always plays through the sink: its status in the box state (route = it is the box's output)."""
    st = sink_state("tv")
    return dict(st, route=st["connected"], in_use_by_tv=tv_owns_output(), in_use_by=KIND_NAMES[sink_owner().kind])


def phone_sink_state():
    """The iPhone's view of the sink: like the Apple TV's (connected, output, audio), route = its own last choice,
    away = it connected from outside the home network (0.30.2: then the headphones are not its output)."""
    return dict(sink_state("tv"), route=bool((SINK_RELAY.get("phone", {}).get("route") or {}).get("sink")),
                away=phone_away(), server=PHONE_SRV["on"])


# ---------------------------------------------------------------- the iPhone on the server's player (0.31.0)
def server_sound(s):
    """Sessions whose player gets `sound` from the server: the Web Player, the TV Player, and the iPhone's queue while
    the server's player plays it."""
    return s.kind in SERVER_SOUND or (s.kind == "phone" and PHONE_SRV["on"])


def server_session():
    """The session the server's own player (box player) plays: the iPhone's queue in PHONE_SRV mode, else the Web
    Player's."""
    return SESSIONS["phone"] if PHONE_SRV["on"] else SESSIONS["box"]


def box_player_ws():
    """The active program's box player (None: no atv-audio program connected)."""
    ws = BOX_OF.get(ACTIVE_SINK["id"]) if ACTIVE_SINK["id"] else None
    return ws if ws is not None and ws in PLAYERS else None


# ---------------------------------------------------------------- "This browser": the web page plays the box queue (0.34.0)
def box_local():
    """The browser that plays the Web Player queue itself, or None (the atv-audio program's box player plays it)."""
    ws = LOCAL_BOX["ws"]
    return ws if ws is not None and ws in PLAYERS else None


def box_parked(ws):
    """A box player (the atv-audio program's) that waits while a browser plays the Web Player queue."""
    return LOCAL_BOX["ws"] is not None and ws is not LOCAL_BOX["ws"] and PLAYERS.get(ws) == "box"


def local_state():
    """The box state's `local`: a browser plays the queue ({percent, muted} = its volume), or None."""
    if box_local() is None:
        return None
    return dict(LOCAL_BOX["out"] or {"percent": None, "muted": False})


async def box_local_join(ws):
    """A browser chose "This browser": it becomes the box queue's player. Like any change of the sound output the
    queue stays where it is, paused; the server's own box player (if any) is paused and parked; an older browser
    that played it is told and dropped (the newest wins)."""
    box = SESSIONS["box"]
    pos = live_position(box)
    old = LOCAL_BOX["ws"]
    if old is not None and old is not ws:
        PLAYERS.pop(old, None)
        await send(old, {"type": "local_replaced"})
        asyncio.create_task(old.close(message=b"replaced"))
    was_server = LOCAL_BOX["ws"] is None
    LOCAL_BOX["ws"], LOCAL_BOX["out"] = ws, None
    bws = box_player_ws()
    if was_server and bws is not None and PLAYERS.get(bws) == "box" and (box.want_play or box.playing):
        await send(bws, {"type": "control", "action": "pause"})
    box.want_play = box.playing = False
    box.position, box.position_at = pos, time.time()
    box.notice = None
    box.save()
    log.info("Web Player: plays in a browser now (%s, at %.0f s)%s", (box.current or {}).get("title"), pos,
             "" if was_server else "; it replaced another browser")
    await send(ws, {"type": "state", "state": box.to_dict()})
    if box.current and await ensure_current_file(box):
        await send(ws, load_message(box, False, pos))


async def box_local_leave(ws):
    """The browser stopped playing the box queue (mode changed, tab closed, connection lost): the server's player
    gets the queue back, paused at the browser's last position."""
    box = SESSIONS["box"]
    pos = live_position(box)
    LOCAL_BOX["ws"], LOCAL_BOX["out"] = None, None
    PLAYERS.pop(ws, None)
    box.want_play = box.playing = False
    box.position, box.position_at = pos, time.time()
    box.save()
    log.info("Web Player: the browser left; back on the server's player (paused at %.0f s)", pos)
    bws = box_player_ws()
    if bws is not None and PLAYERS.get(bws) == "box":
        await box_player_join(bws)
    await broadcast_all()


def phone_sound(data):
    """The iPhone's Equalizer / Boost / Loudness ({preset, boost, loudness, custom}) as box_sound settings: the app's
    tone presets are "a:<id>", the server's "t:<id>"."""
    preset = str(data.get("preset") or "off")
    if not box_sound.valid_preset(preset) and preset.startswith("a:") and box_sound.valid_preset("t:" + preset[2:]):
        preset = "t:" + preset[2:]
    return box_sound.clean({"preset": preset, "boost": data.get("boost", 0), "loudness": data.get("loudness"),
                            "custom": data.get("custom")})


async def phone_srv_load(ws, play=False):
    """The server's player gets the iPhone's queue: its state, sound and the current item at the iPhone's position."""
    phone = SESSIONS["phone"]
    await send(ws, {"type": "state", "state": phone.to_dict()})
    if phone.current and await ensure_current_file(phone):
        await send(ws, box_sound.message(phone.sound, phone.current))
        await send(ws, load_message(phone, play, phone.position))


async def phone_take_output():
    """The iPhone's queue (on the server's player) pressed Play while the Apple TV / TV Player plays on the headphones:
    last Play wins, that one is paused with a notice. True when something was paused (its sound needs a moment to
    stop before the server's player may take the output)."""
    owner = sink_owner()
    if owner.kind == "phone" or not tv_owns_output():
        return False
    owner.want_play = owner.playing = owner.claim_was = False
    owner.yielded_at = time.time()
    text = "The headphones went to the iPhone — playback paused"
    log.info("sink: the iPhone (server's player) pressed Play: it takes the headphones from %s", KIND_NAMES[owner.kind])
    await to_players(owner, {"type": "control", "action": "pause"})
    await to_players(owner, {"type": "notice", "text": text})
    if owner.kind in SERVER_SOUND:
        owner.notice = {"text": text, "at": time.time()}
    await broadcast_state(owner)
    return True


async def phone_srv_set(on, position=None):
    """Sound output ATV-Server on the iPhone (`server_play` from the app, or off when an iPhone connects from outside
    the home network). Both ways the queue stays where it is, paused (like any Sound output change). `position`: where
    the iPhone's own player was (its last status may still be on the way)."""
    phone, box = SESSIONS["phone"], SESSIONS["box"]
    if on == PHONE_SRV["on"]:
        return
    bws = box_player_ws()
    position = live_position(phone) if position is None else position
    if on:
        if (box.want_play or box.playing) and box_local() is None:  # the Web Player gives its player up, paused
            box.want_play = box.playing = False
            if bws is not None:
                await send(bws, {"type": "control", "action": "pause"})
            await box_notice(box, IN_USE_NOTICE_PHONE)
        PHONE_SRV["on"] = True
        VIEWERS.update(ws for ws, kind in PLAYERS.items() if kind == "phone" and ws is not bws)
        before = sink_owner()  # the iPhone no longer feeds the sink's TV input
        SINK_RELAY.setdefault("phone", {})["route"] = {"type": "route", "sink": False}
        drop_claim("phone")
        await sink_follow_owner(before)
        phone.position, phone.position_at = position, time.time()
        phone.want_play = phone.playing = phone.claim_was = False
        phone.save()
        log.info("iPhone: Sound output ATV-Server -> the server's player plays its queue (%s, at %.0f s)%s",
                 (phone.current or {}).get("title"), position, "" if bws else "; no atv-audio program connected")
        if bws is not None:
            PLAYERS[bws] = "phone"
            await phone_srv_load(bws)
    else:
        PHONE_SRV["on"] = False
        VIEWERS.clear()
        if bws is not None and PLAYERS.get(bws) == "phone":
            await send(bws, {"type": "control", "action": "pause"})
            await box_player_join(bws)  # its own (paused) Web Player queue again
        phone.position, phone.position_at = position, time.time()
        phone.want_play = phone.playing = phone.claim_was = False
        phone.save()
        log.info("iPhone: Sound output back on the iPhone (at %.0f s)", position)
        if phone.current and await ensure_current_file(phone):
            await to_players(phone, load_message(phone, False, position))
    await broadcast_state(phone)
    await broadcast_state(box)


# ---------------------------------------------------------------- the iPhone away from home (0.30.2)
# The headphones are at home: an iPhone that connects from outside the home network must never play on them (no
# accidental playback at home while away). Home = ATV_HOME_NETS minus ATV_AWAY_HOSTS (e.g. a VPN router that NATs its
# clients to one LAN address). Behind a reverse proxy (ATV_PROXIES) the client is the last X-Forwarded-For entry; a
# proxy that sends none counts as away. X-Forwarded-For from anyone else is ignored.
def _nets(text):
    out = []
    for part in re.split(r"[,\s]+", text or ""):
        if part:
            try:
                out.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                log.warning("ignoring bad network %r", part)
    return out


HOME_NETS = _nets(os.environ.get("ATV_HOME_NETS", "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8 ::1/128 fc00::/7"))
AWAY_HOSTS = _nets(os.environ.get("ATV_AWAY_HOSTS", ""))
PROXIES = _nets(os.environ.get("ATV_PROXIES", ""))
PHONE_FROM = {}  # iPhone player socket -> (client address, away); the newest connection last


def _addr(text):
    try:
        a = ipaddress.ip_address(str(text or "").strip().strip("[]"))
    except ValueError:
        return None
    return (a.ipv4_mapped or a) if a.version == 6 else a


def _within(addr, nets):
    return addr is not None and any(addr.version == n.version and addr in n for n in nets)


def client_addr(request):
    """The client's address: the peer, or behind a trusted proxy the address it put last in X-Forwarded-For (None: a
    proxy that sent none)."""
    peer = request.remote
    if _within(_addr(peer), PROXIES):
        last = (request.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        return last or None
    return peer


def is_home(addr):
    a = _addr(addr)
    return _within(a, HOME_NETS) and not _within(a, AWAY_HOSTS)


def phone_away():
    """The newest connected iPhone player came from outside the home network."""
    return next(reversed(PHONE_FROM.values()))[1] if PHONE_FROM else False


async def phone_away_route_off(addr):
    """An iPhone connected from outside the home network: its headphones route goes off at once (an older socket of
    the same iPhone from home may still be open and hold them)."""
    before = sink_owner()
    if route_on("phone"):
        log.info("sink: the iPhone connected from outside the home network (%s): its headphones route is off", addr)
    SINK_RELAY.setdefault("phone", {})["route"] = {"type": "route", "sink": False}
    drop_claim("phone")
    await sink_follow_owner(before)
    if PHONE_SRV["on"]:
        log.info("iPhone: connected from outside the home network: the server's player stops playing its queue")
        await phone_srv_set(False)


def mtv_sink_state(kind="mtv"):
    """The TV Player's (or LTVPlayer's) view of the headphones: the sink and its output; route = its sound goes there;
    codecs = what the headphones offer (aptX HD / Adaptive; LTVPlayer's Settings switch them). None: no sink."""
    if SINKS.get("tv") is None:
        return None
    st = sink_state("tv")
    return {"connected": True, "name": st["name"], "output": st["output"], "route": mtv_routed(kind),
            "codecs": (st.get("audio") or {}).get("codecs") or []}


async def sink_connect_headphones():
    """The TV Player chose Headphones and they are not ready: ask the sink to connect them once (the player repeats
    this at most once more within its one-minute window). A USB dongle connects by itself on `connect`; with BlueZ the
    paired headphones: one already connected first (A2DP missing, Connect adds it), else the one whose name the output
    had, else the first. Returns the address / "dongle" asked for, or None when nothing was sent."""
    sink = SINKS.get("tv")
    if sink is None or ABTEST["running"]:
        log.info("atv-audio: connect for the TV Player skipped (%s)", "blind test" if sink else "atv-audio not connected")
        return None
    out = (SINK_INFO.get("tv") or {}).get("output") or {}
    if out.get("ready"):
        return None
    audio = SINK_AUDIO.get("tv") or {}
    if audio.get("dongle") is not None:
        await send(sink, {"type": "audio_cmd", "op": "connect"})
        log.info("atv-audio: connect (dongle) for the TV Player")
        return "dongle"
    devs = [d for d in audio.get("devices") or [] if d.get("paired") and d.get("audio")]
    if not devs:
        log.info("atv-audio: connect for the TV Player: no paired headphones")
        return None
    dev = (next((d for d in devs if d.get("connected")), None)
           or next((d for d in devs if out.get("name") and d.get("name") == out.get("name")), None) or devs[0])
    await send(sink, {"type": "audio_cmd", "op": "connect", "address": dev["address"]})
    log.info("atv-audio: connect %s (%s) for the TV Player", dev["address"], dev.get("name"))
    return dev["address"]


def box_extra(s):
    cur = s.current
    return {"sound": s.sound, "sound_presets": box_sound.choices(), "sound_curves": BOX_CURVES,
            "sound_label": box_sound.label(s.sound, cur), "notice": s.notice,
            **({"local": local_state()} if s.kind == "box" else {})}


async def box_send_sound(s):
    """The player's `sound` (from the session's settings and the current track's loudness); sent before every load."""
    if server_sound(s):
        msg = box_sound.message(s.sound, s.current)
        for ws in s.players:
            await send(ws, msg)
        sink = SINKS.get("tv") if s.kind in TV_SCREENS and mtv_routed(s.kind) else None
        if sink is not None:   # the headphones' equalizer / gain / limiter: the sink applies them
            await send(sink, msg)


async def box_notice(s, text):
    s.notice = {"text": text, "at": time.time()}
    log.info("[%s] notice: %s", s.kind, text)
    for ws in s.viewers:  # the iPhone on the server's player shows it like its own notices
        await send(ws, {"type": "notice", "text": text})
    await broadcast_state(s)


async def box_yield_to_tv():
    """The TV took the output: pause the box, or the iPhone's queue on the server's player (it does not resume by
    itself)."""
    box = server_session()
    if box is SESSIONS["box"] and box_local() is not None:  # a browser plays it: not on the headphones
        return
    if box.want_play or box.playing:
        box.want_play = box.playing = False
        await to_players(box, {"type": "control", "action": "pause"})
        await box_notice(box, in_use_notice())


def owner_session(asked=None):
    """Session the headphone buttons act on: the sink names the one that holds its output; checked here."""
    if asked == "tv" and tv_routed():
        return sink_owner()
    if asked == "box" and server_session().players:
        return server_session()
    return sink_owner() if tv_routed() else server_session()


def live_position(s):
    return s.position + (time.time() - s.position_at if s.playing else 0.0)


async def on_button(data):
    """Headphone button from the sink: {cmd play|pause|next|prev|seek, session}; seek has delta (s, +- 60)."""
    c = data.get("cmd")
    if c not in ("play", "pause", "next", "prev", "seek"):
        return
    s = owner_session(data.get("session"))
    if s.kind == "box" and box_local() is not None:  # a browser plays the box queue: not the headphones' business
        log.info("button: %s ignored (the Web Player plays in a browser)", c)
        return
    msg: dict = {"cmd": c}
    extra = ""
    if c == "prev":
        msg["position"] = live_position(s)
    elif c == "seek":
        if s.current is None:
            return
        try:
            delta = max(-60.0, min(60.0, float(data.get("delta"))))
        except (TypeError, ValueError, OverflowError):
            return
        dur = s.duration or (s.current or {}).get("duration") or 0
        pos = live_position(s) + delta
        msg["position"] = max(0.0, min(pos, dur - 1.0) if dur > 1 else pos)
        s.position, s.position_at = msg["position"], time.time()  # a second step before the next status adds up
        extra = f" {delta:+.0f} s -> {msg['position']:.1f}"
    log.info("button: %s%s -> %s (%s)", c, extra, KIND_NAMES[s.kind], s.kind)
    await handle_cmd(s, msg)


def clean_mtv_output(data):
    """The TV Player's `output` message: {name, screen, device, volume 0..100, muted, version}, bounded and typed."""
    def s(v, n=80):
        return str(v)[:n] if v is not None else None
    try:
        volume = max(0, min(100, int(round(float(data.get("volume"))))))
    except (TypeError, ValueError, AttributeError, OverflowError):
        volume = None
    out = {"name": s(data.get("name"), 60), "screen": s(data.get("screen"), 60), "device": s(data.get("device"), 120),
           "volume": volume, "muted": bool(data.get("muted")), "version": s(data.get("version"), 20),
           "sound": "headphones" if data.get("sound") == "headphones" else "hdmi"}
    remote = clean_mtv_remote(data.get("remote"))
    if remote is not None:  # only a player whose receiver can learn buttons (Flirc) reports it
        out["remote"] = remote
    return out


def clean_mtv_remote(r):
    """The player's remote profiles: {can, profiles [names], active [names in use together], progress {state, name, text, index, total, label,
    note}, functions [the player's functions], details {profile: {set [functions with a button], names {function: button name}}}},
    bounded and typed, or None."""
    if not isinstance(r, dict):
        return None

    def t(v, n):
        return str(v)[:n] if v is not None else ""
    prog = r.get("progress") if isinstance(r.get("progress"), dict) else {}
    state = prog.get("state") if prog.get("state") in ("idle", "learning", "switching", "testing", "review") else "idle"
    out_prog = {"state": state, "name": t(prog.get("name"), 30), "text": t(prog.get("text"), 160)}
    if state == "learning":
        for k in ("index", "total"):
            try:
                out_prog[k] = max(0, min(99, int(prog.get(k))))
            except (TypeError, ValueError):
                out_prog[k] = 0
        out_prog.update(label=t(prog.get("label"), 12), optional=bool(prog.get("optional")), note=t(prog.get("note"), 80))
    if state in ("testing", "review"):  # the test after a learn: what is expected / lit / fired by mistake / found wrong
        def lst(v, n, m):
            return [t(x, m) for x in (v if isinstance(v, list) else [])[:n]]
        out_prog.update(phase=prog.get("phase") if prog.get("phase") in ("test1", "test2", "review") else "",
                        expected=lst(prog.get("expected"), 12, 16), lit=lst(prog.get("lit"), 12, 16),
                        strays=lst(prog.get("strays"), 12, 24), problems=lst(prog.get("problems"), 4, 160),
                        end=t(prog.get("end"), 16))
    profiles = [t(n, 30) for n in (r.get("profiles") if isinstance(r.get("profiles"), list) else [])[:40]]
    act = r.get("active") if isinstance(r.get("active"), list) else [r.get("active")] if r.get("active") else []
    # the player's functions, and per profile which have a button + the names typed for them (Settings overview)
    functions = [t(f, 16) for f in (r.get("functions") if isinstance(r.get("functions"), list) else [])[:16] if f]
    details = {}
    raw = r.get("details") if isinstance(r.get("details"), dict) else {}
    for name in profiles:
        d = raw.get(name) if isinstance(raw.get(name), dict) else {}
        have = [f for f in (d.get("set") if isinstance(d.get("set"), list) else []) if f in functions]
        names = d.get("names") if isinstance(d.get("names"), dict) else {}
        details[name] = {"set": have, "names": {f: t(v, 30) for f, v in names.items() if f in functions and v}}
    return {"can": bool(r.get("can")), "profiles": profiles, "active": [t(n, 30) for n in act[:40] if n],
            "progress": out_prog, "functions": functions, "details": details}


def mtv_output(s):
    """Output of the session's player (None while none is connected or it has not reported yet)."""
    for ws in s.players:
        if ws in MTV_OUT:
            return MTV_OUT[ws]
    return None


def clean_volume(data):
    """{percent 0..100, muted} or None."""
    try:
        percent = max(0, min(100, int(round(float(data.get("percent"))))))
    except (TypeError, ValueError, AttributeError, OverflowError):  # OverflowError: Infinity / 1e999
        return None
    return {"percent": percent, "muted": bool(data.get("muted"))}


def clean_output(out):
    if not isinstance(out, dict):
        return None
    kind = out.get("kind") if out.get("kind") in ("bluetooth", "usb", "other") else "other"
    codec = out.get("codec")
    clean = {"kind": kind, "name": str(out.get("name") or "")[:120],
             "codec": str(codec)[:40] if codec else None, "ready": bool(out.get("ready"))}
    vol = clean_volume({"percent": out.get("volume"), "muted": out.get("muted")})
    if vol is not None:  # the output's own volume (sink 0.16.6+)
        clean["volume"], clean["muted"] = vol["percent"], vol["muted"]
    return clean


SINK_CLOCK_STATES = ("playing", "paused", "stalled", "ended")


def clean_mtv_sink_msg(data):
    """route / lip_sync / clock from the TV Player's player, typed and bounded, or None."""
    kind = data.get("type")
    try:
        if kind == "route":
            return {"type": "route", "sink": bool(data.get("sink"))}
        if kind == "lip_sync":
            return {"type": "lip_sync", "ms": max(-200, min(400, int(data.get("ms"))))}
        if kind == "clock" and data.get("state") in SINK_CLOCK_STATES:
            return {"type": "clock", "item": int(data.get("item")), "position": max(0.0, float(data.get("position"))),
                    "at": float(data.get("at")), "state": data["state"]}
    except (TypeError, ValueError, OverflowError):
        pass
    return None


async def mtv_to_sink(s, data):
    """The TV Player's (or LTVPlayer's) route / lip sync / clock for the atv-audio sink: kept for a later bind, sent only
    while that player owns the sink. A route that changes the owner replays the whole state of the new owner into the
    sink."""
    msg = clean_mtv_sink_msg(data)
    if msg is None:
        return
    before = sink_owner()
    was = (SINK_RELAY.get(s.kind, {}).get("route") or {}).get("sink")
    SINK_RELAY.setdefault(s.kind, {})[msg["type"]] = msg
    if msg["type"] == "route" and bool(was) != msg["sink"]:
        route_claim(s.kind, msg["sink"])
    if msg["type"] == "route" and was is not None and was != msg["sink"]:
        await output_rule(s, msg["sink"])
    after = sink_owner()
    if msg["type"] == "route" and before is not after:
        await sink_follow_owner(before)
    elif after is s:
        sink = SINKS.get("tv")
        if sink is not None:
            await send(sink, msg)
    if msg["type"] == "route":
        await broadcast_state(SESSIONS["tv"])
        await broadcast_state(SESSIONS["phone"])
        for k in TV_SCREENS:  # the other TV screen's route view may change too
            if k != s.kind:
                await broadcast_state(SESSIONS[k])
        await broadcast_state(s)  # the web remote's volume slider follows the route
        await broadcast_state(SESSIONS["box"])


async def output_rule(s, headphones):
    """The TV Player's sound output was changed (web remote or its menu): HDMI = Equalizer Off + Boost 0, Headphones =
    Equalizer on (box_sound.for_output); Loudness stays."""
    new = box_sound.for_output(s.sound, headphones)
    if new != s.sound:
        s.sound = new
        s.save()
        log.info("[%s] sound for %s: %s", s.kind, "the headphones" if headphones else "HDMI", box_sound.label(s.sound, s.current))
        await box_send_sound(s)


async def sink_volume(vol):
    """The headphones' own volume (the sink's output): kept for a reconnecting sink, sent to it."""
    msg = {"type": "volume", **vol}
    SINK_RELAY.setdefault("tv", {})["volume"] = msg
    sink = SINKS.get("tv")
    if sink is not None:
        await send(sink, msg)


def pong(data):
    return {"type": "pong", "n": data.get("n"), "t": time.monotonic()}


async def sink_connected(s, ws, sid="atv-audio"):
    """A sink program connected: the active one (the chosen id, or the first while none is chosen) takes over
    SINKS["tv"]; any other waits in standby. The same id again = that program restarted: the old ws is dropped."""
    prev = SINK_POOL.get(sid)
    SINK_POOL[sid] = {"ws": ws, "name": None, "output": None, "audio": None}
    SINK_IDS[ws] = sid
    if prev is not None and prev["ws"] is not ws:
        log.info("sink %s replaced by a new connection", sid)
        SINK_IDS.pop(prev["ws"], None)
        asyncio.create_task(prev["ws"].close(message=b"replaced"))
    active, chosen = ACTIVE_SINK["id"], SETTINGS.data.get("active_sink")
    if active is None or active == sid:
        await sink_activate(s, sid)
    else:
        bws = BOX_OF.get(sid)
        if bws is not None:
            PLAYERS.pop(bws, None)
        await send(ws, {"type": "standby", "on": True})
        log.info("sink %s in standby (active: %s)", sid, active)
        if sid == chosen and not ABTEST["running"]:
            asyncio.create_task(switch_sink(sid))  # the chosen one is back (e.g. after a restart): it takes over
        await broadcast_state(s)
        await broadcast_state(SESSIONS["box"])


async def sink_bind(owner):
    """Replay session `owner`'s state into the active sink, as on a fresh connect: the sink follows ONE session at a
    time (the Apple TV's, or the TV Player's while its sound is routed to the headphones). Its state, the current item
    (or none) and what the TV side keeps for it: route, sound, lip sync, clock; the volume belongs to the output."""
    ws = SINKS.get("tv")
    if ws is None:
        return
    await send(ws, {"type": "state", "state": owner.to_dict()})
    if owner.current and file_exists(owner.current):
        await send(ws, load_message(owner, owner.want_play, owner.position))
    else:
        await send(ws, {"type": "load", "item": None, "position": 0, "autoplay": False, "present": False})
    relay = SINK_RELAY.get(owner.kind, {})
    if "route" not in relay:
        await send(ws, {"type": "route", "sink": False})
    for kind in RELAY_TYPES:
        if kind == "sound" and owner.kind in TV_SCREENS:  # the server makes the TV Player's / LTVPlayer's sound message
            await send(ws, box_sound.message(owner.sound, owner.current))
            continue
        last = SINK_RELAY.get("tv" if kind == "volume" else owner.kind, {}).get(kind)
        if last is not None:
            await send(ws, last)
    PREFETCHED.pop(owner.kind, None)  # queue copies for what plays now


async def mtv_follow_sink():
    """The sink changed (connected, gone, its output ready / lost): the TV Player's and the iPhone's states carry it to
    their players (the iPhone's Settings show it; 0.30.1)."""
    for kind in ("mtv", "ltv", "phone"):
        if SESSIONS[kind].players:
            await broadcast_state(SESSIONS[kind])


async def sink_activate(s, sid):
    """Make the connected sink `sid` THE sink (SINKS["tv"]) and replay what it needs, as on a fresh connect."""
    ws = SINK_POOL[sid]["ws"]
    ACTIVE_SINK["id"] = sid
    SINKS[s.kind] = ws
    p = SINK_POOL[sid]
    if p.get("output") is not None or p.get("name") is not None:
        SINK_INFO[s.kind] = {"name": p.get("name"), "output": p.get("output")}
    else:
        SINK_INFO.pop(s.kind, None)
    if p.get("audio") is not None:
        SINK_AUDIO[s.kind] = p["audio"]
    else:
        SINK_AUDIO.pop(s.kind, None)
    SINK_LOGGED.pop(s.kind, None)
    box_ws = BOX_OF.get(sid)
    if box_ws is not None and box_ws not in PLAYERS:
        await box_player_join(box_ws)
    await sink_bind(sink_owner())
    await send(ws, {"type": "standby", "on": False})  # active: it takes the headphones (after the replay above)
    await broadcast_state(s)
    await mtv_follow_sink()


async def sink_message(s, ws, data):
    kind = data.get("type")
    sid = SINK_IDS.get(ws)
    if kind == "ping":
        await send(ws, pong(data))
        return
    if sid is not None and kind == "sink":
        SINK_POOL[sid].update(name=str(data.get("name") or "")[:120] or None, output=clean_output(data.get("output")))
        o = SINK_POOL[sid]["output"] or {}
        if o.get("name"):
            seen = SINK_SEEN.setdefault(sid, {})
            seen["name"] = o["name"]
            if o.get("codec"):
                seen["codec"] = o["codec"]
        SINK_WAKE.set()
    elif sid is not None and kind == "audio_info":
        SINK_POOL[sid]["audio"] = clean_audio_info(data)
    if SINKS.get(s.kind) is not ws:  # a standby sink (or a replaced one): only its status counts, and its log
        if kind == "log" and sid is not None:
            log.info("sink[%s standby]: %s", sid, str(data.get("message"))[:1500])
        elif kind in ("sink", "audio_info"):
            await broadcast_state(SESSIONS["box"])
        return
    if kind == "sink":
        SINK_INFO[s.kind] = {"name": str(data.get("name") or "")[:120] or None, "output": clean_output(data.get("output"))}
        out = SINK_INFO[s.kind]["output"]
        if out and out["ready"] and "volume" in out:  # a reconnecting sink gets the last volume again
            SINK_RELAY.setdefault(s.kind, {})["volume"] = {"type": "volume", "percent": out["volume"],
                                                           "muted": out["muted"]}
        line = f"{out['kind']} '{out['name']}' {out['codec'] or 'codec unknown'} ready={out['ready']}" if out else "none"
        if SINK_LOGGED.get(s.kind) != line:  # volume-only changes (a slider) are not logged
            SINK_LOGGED[s.kind] = line
            log.info("sink[%s]: %s, output %s", s.kind, SINK_INFO[s.kind]["name"], line)
        await broadcast_state(s)
        await mtv_follow_sink()
    elif kind == "ready":
        await asyncio.gather(*(send(p, {"type": "sink_ready", "id": data.get("item")}) for p in sink_owner().players))
    elif kind == "log":
        log.info("sink[%s]: %s", s.kind, str(data.get("message"))[:1500])
    elif kind == "button":
        await on_button(data)
    elif kind == "audio_info":
        info = clean_audio_info(data)
        if info != SINK_AUDIO.get(s.kind):
            SINK_AUDIO[s.kind] = info
            await broadcast_state(s)
            if SESSIONS["box"].kind != s.kind:
                await broadcast_state(SESSIONS["box"])


async def relay_to_sink(s, data):
    """Apple TV / iPhone player -> sink: remembered for the next sink connect, forwarded unchanged while that session
    holds the headphones (the one sink is registered as session "tv")."""
    SINK_RELAY.setdefault(s.kind, {})[data["type"]] = data
    sink = SINKS.get("tv")
    if sink is not None and s is sink_owner():  # while another session owns the sink these messages only wait
        await send(sink, data)


# ---------------------------------------------------------------- several atv-audio programs: switch + blind test
SINK_WAKE = asyncio.Event()  # set on every sink status message (switch_sink waits for headphones free / taken)
SWITCH_FREE_WAIT = 8.0  # s at most for the old program to free the headphones
SWITCH_TAKE_WAIT = 12.0  # s at most for the new one to have them


def clean_sink_id(v):
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(v or ""))[:40] or "atv-audio"


async def wait_sink(sid, ready, timeout):
    """Until program `sid` reports its output ready (True) / not ready (False); False on timeout or when it is gone."""
    end = time.monotonic() + timeout
    while True:
        p = SINK_POOL.get(sid)
        if p is None:
            return False
        if bool((p.get("output") or {}).get("ready")) == ready:
            return True
        left = end - time.monotonic()
        if left <= 0:
            return False
        SINK_WAKE.clear()
        try:
            await asyncio.wait_for(SINK_WAKE.wait(), min(left, 0.5))
        except asyncio.TimeoutError:
            pass


async def box_player_join(ws):
    """The active program's box player becomes THE box player: state, sound and the current item (resumes if the
    box was playing)."""
    if PHONE_SRV["on"]:  # it plays the iPhone's queue (paused after a reconnect)
        PLAYERS[ws] = "phone"
        await phone_srv_load(ws, SESSIONS["phone"].want_play and not tv_owns_output())
        return
    box = SESSIONS["box"]
    PLAYERS[ws] = "box"
    if LOCAL_BOX["ws"] is not None:  # a browser plays the box queue: this player waits (parked), told nothing
        return
    await send(ws, {"type": "state", "state": box.to_dict()})
    if box.current and await ensure_current_file(box):
        await send(ws, box_sound.message(box.sound, box.current))
        play = box.want_play and not ABTEST["running"] and not tv_owns_output()
        await send(ws, load_message(box, play, box.position))


async def switch_sink(new_sid, gap=None, persist=True):
    """Move atv-audio's output to program `new_sid`: the old one goes to standby and frees the headphones FIRST
    (headphones with two-device multipoint have room for only one of them next to a phone), then the new one takes them and
    gets the current state. gap: the switch takes exactly this long (blind test: timing must not tell). Returns
    the real duration (s) or None when `new_sid` is not connected. SWITCH_OK[0] says whether the new program got
    the headphones. Runs shielded: a cancelled caller (Stop) never leaves a half-done switch without an active
    program."""
    return await asyncio.shield(_switch_sink(new_sid, gap, persist))


SWITCH_OK = [True]


async def _switch_sink(new_sid, gap=None, persist=True):
    async with SWITCH_LOCK:
        t0 = time.monotonic()
        SWITCH_OK[0] = True
        if new_sid not in SINK_POOL:
            SWITCH_OK[0] = False
            return None
        if persist and SETTINGS.data.get("active_sink") != new_sid:
            SETTINGS.data["active_sink"] = new_sid
            SETTINGS.save()
        tv, box = SESSIONS["tv"], SESSIONS["box"]
        old_sid, old_ws = ACTIVE_SINK["id"], SINKS.get("tv")
        if old_sid != new_sid or old_ws is None:
            log.info("atv-audio: switching %s -> %s", old_sid, new_sid)
            box_pos = live_position(box)
            if old_ws is not None and old_sid != new_sid:
                bws = BOX_OF.get(old_sid)
                if bws is not None:
                    PLAYERS.pop(bws, None)
                SINKS.pop("tv", None)
                SINK_INFO.pop("tv", None)
                SINK_AUDIO.pop("tv", None)
                PREFETCHED.pop("tv", None)
                await send(old_ws, {"type": "standby", "on": True})
                if not await wait_sink(old_sid, False, SWITCH_FREE_WAIT):
                    log.warning("atv-audio: %s did not free the headphones within %d s", old_sid, SWITCH_FREE_WAIT)
            box.position, box.position_at = box_pos, time.time()
            ACTIVE_SINK["id"] = new_sid
            await send(SINK_POOL[new_sid]["ws"], {"type": "standby", "on": False})
            if not await wait_sink(new_sid, True, SWITCH_TAKE_WAIT):
                SWITCH_OK[0] = False
                log.warning("atv-audio: %s has no headphones after %d s", new_sid, SWITCH_TAKE_WAIT)
            if new_sid in SINK_POOL:
                await sink_activate(tv, new_sid)
            await broadcast_state(box)
        took = time.monotonic() - t0
        if gap is not None:
            if took > gap:
                log.warning("blind test: switch took %.1f s, longer than the fixed %.1f s", took, gap)
            await asyncio.sleep(max(0.0, gap - took))
        log.info("atv-audio: %s active (switch %.1f s)", new_sid, took)
        return took


# Blind A/B test (web remote, atv-audio queue): his own list of excerpts; each trial plays one excerpt through
# A and B (the two programs in random order, same fixed switch time before each), he votes A / B / same.
ABTEST: dict = {"running": False, "phase": None, "trial": 0, "trials": [], "result": None, "error": None}
ABTEST_GAP = float(os.environ.get("ATV_ABTEST_GAP") or 10)
AB: dict = {"task": None, "status": None, "status_evt": asyncio.Event(), "evt": asyncio.Event(), "vote": None,
            "replay": None}


def abtest_status(ws, data):
    if BOX_SINK.get(ws) == ACTIVE_SINK["id"]:
        AB["status"] = data
        AB["status_evt"].set()


def sink_label(sid):
    o = dict(SINK_SEEN.get(sid) or {}, **{k: v for k, v in ((SINK_POOL.get(sid) or {}).get("output") or {}).items() if v})
    codec = {"aptx_hd": "aptX HD", "aptx_adaptive": "aptX Adaptive", "aptx": "aptX", "sbc": "SBC", "ldac": "LDAC"}.get(
        o.get("codec") or "", o.get("codec") or "")
    return f"{o.get('name') or sid}{' · ' + codec if codec else ''} ({sid})"


def binomial_p(k, n):
    """Two-sided exact binomial test against 50 %: chance of a split at least this uneven by guessing."""
    if n == 0:
        return 1.0
    k = max(k, n - k)
    tail = sum(math.comb(n, i) for i in range(k, n + 1)) / 2 ** n
    return min(1.0, 2 * tail if k * 2 != n else 1.0)


def abtest_result(trials, labels):
    rows, wins = [], {}
    for t in trials:
        v = t.get("vote")
        better = t["a"] if v == "a" else t["b"] if v == "b" else None
        if better:
            wins[better] = wins.get(better, 0) + 1
        rows.append({"title": t["title"], "start": t["start"], "a": labels[t["a"]], "b": labels[t["b"]],
                     "vote": v, "better": labels[better] if better else None})
    n = sum(wins.values())
    top = max(wins, key=wins.get) if wins else None
    return {"rows": rows, "wins": {labels[k]: v for k, v in wins.items()},
            "same": sum(1 for t in trials if t.get("vote") == "same"), "decided": n,
            "p": round(binomial_p(wins.get(top, 0), n), 4) if n else None, "labels": [labels[k] for k in labels]}


def abtest_public():
    t, trials = ABTEST, ABTEST["trials"]
    cur = trials[t["trial"]] if t["running"] and t["trial"] < len(trials) else None
    return {"running": t["running"], "phase": t["phase"], "trial": t["trial"] + 1 if cur else None,
            "total": len(trials), "title": cur["title"] if cur else None, "start": cur["start"] if cur else None,
            "length": cur["length"] if cur else None, "voted": sum(1 for x in trials if x.get("vote")),
            "result": t["result"], "error": t["error"], "programs": len(SINK_POOL), "gap": ABTEST_GAP}


async def abtest_excerpt(t, which):
    sid = t[which]
    ABTEST["phase"] = f"switch_{which}"
    await switch_sink(sid, gap=ABTEST_GAP, persist=False)
    if not SWITCH_OK[0]:
        raise RuntimeError(f"{which.upper()} did not get the headphones (are they connected to a third device?)")
    ws = BOX_OF.get(sid)
    item = LIB.get(t["id"])
    if ws is None or item is None:
        raise RuntimeError(f"atv-audio {'program' if ws is None else 'item'} gone")
    if tv_owns_output():
        raise RuntimeError("the Apple TV took atv-audio")
    await send(ws, box_sound.message(SESSIONS["box"].sound, item))
    AB["status"] = None
    AB["status_evt"].clear()
    await send(ws, {"type": "load", "item": full(item), "position": t["start"], "autoplay": True, "present": False})
    ABTEST["phase"] = f"play_{which}"
    end = time.monotonic() + 15
    while not (AB["status"] and AB["status"].get("item") == item["id"] and AB["status"].get("playing")):
        left = end - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"{which.upper()} did not start playing")
        AB["status_evt"].clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(AB["status_evt"].wait(), min(left, 0.5))
    await asyncio.sleep(t["length"])
    await send(ws, {"type": "control", "action": "pause"})


async def abtest_run(trials, labels, before):
    box = SESSIONS["box"]
    try:
        if box.want_play or box.playing:
            box.want_play = box.playing = False
            await to_players(box, {"type": "control", "action": "pause"})
        await broadcast_all()
        for i, t in enumerate(trials):
            ABTEST["trial"] = i
            await abtest_excerpt(t, "a")
            await abtest_excerpt(t, "b")
            while True:
                ABTEST["phase"] = "vote"
                AB["evt"].clear()
                await AB["evt"].wait()
                if AB["replay"]:
                    which, AB["replay"] = AB["replay"], None
                    await abtest_excerpt(t, which)
                    continue
                if AB["vote"]:
                    t["vote"], AB["vote"] = AB["vote"], None
                    break
        ABTEST["result"] = abtest_result(trials, labels)
        name = DATA / f"abtest-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
        with open(name, "w") as f:
            json.dump({"trials": trials, "labels": labels, "result": ABTEST["result"], "gap": ABTEST_GAP}, f, indent=1)
        log.info("blind test done: %s (saved %s)", ABTEST["result"]["wins"], name.name)
    except asyncio.CancelledError:
        ABTEST["error"] = "stopped"
        if any(t.get("vote") for t in trials):
            ABTEST["result"] = abtest_result([t for t in trials if t.get("vote")], labels)
    except Exception as e:
        ABTEST["error"] = str(e) or repr(e)
        log.warning("blind test: %s", ABTEST["error"])
    finally:
        ABTEST["phase"] = "finishing"
        # its own task: a second Stop (cancel) must not interrupt the way back
        AB["finish"] = asyncio.ensure_future(abtest_finish(before))


async def abtest_finish(before):
    """After a blind test (done, stopped or failed): pause, back to the program chosen before, test over. Always ends
    with running False and, when any program is connected, an active one."""
    try:
        ws = BOX_OF.get(ACTIVE_SINK["id"])
        if ws is not None:
            with contextlib.suppress(Exception):
                await send(ws, {"type": "control", "action": "pause"})
        target = before if before in SINK_POOL else (ACTIVE_SINK["id"] if ACTIVE_SINK["id"] in SINK_POOL
                                                     else next(iter(sorted(SINK_POOL)), None))
        if target is not None and (target != ACTIVE_SINK["id"] or SINKS.get("tv") is None):
            with contextlib.suppress(Exception):
                await switch_sink(target, persist=False)  # back to the chosen program before the test counts as over
    finally:
        ABTEST["running"], ABTEST["phase"] = False, "done"
        ws = BOX_OF.get(ACTIVE_SINK["id"])
        with contextlib.suppress(Exception):
            if ws is not None:
                await box_player_join(ws)  # the box queue as it was (paused)
            await broadcast_all()


async def api_abtest(request):
    if request.method == "GET":
        return web.json_response(abtest_public())
    need_admin(request)
    body = await _json_body(request)
    op = body.get("op")
    if op == "start":
        if ABTEST["running"]:
            raise web.HTTPConflict(text="a blind test is running")
        ids = sorted(SINK_POOL)
        if len(ids) != 2:
            raise web.HTTPConflict(text=f"a blind test needs exactly two atv-audio programs connected ({len(ids)} now)")
        if tv_owns_output():
            raise web.HTTPConflict(text="the Apple TV plays through atv-audio")
        try:
            length = max(5.0, min(120.0, float(body.get("length") or 30)))
            per = max(1, min(4, int(body.get("per_song") or 2)))
            items = [(int(x["id"]), max(0.0, float(x.get("start") or 0))) for x in (body.get("items") or [])][:20]
        except (TypeError, ValueError, KeyError):
            raise web.HTTPBadRequest(text="items: [{id, start}], length, per_song")
        items = [(i, st) for i, st in items if i in LIB]
        if not items:
            raise web.HTTPBadRequest(text="no songs in the test list")
        trials = [{"id": i, "title": LIB[i].get("title") or str(i), "start": st, "length": length}
                  for i, st in items for _ in range(per)]
        if body.get("shuffle"):
            random.shuffle(trials)
        for t in trials:
            t["a"], t["b"] = random.sample(ids, 2)
        labels = {sid: sink_label(sid) for sid in ids}
        ABTEST.update(running=True, phase="starting", trial=0, trials=trials, result=None, error=None)
        AB.update(vote=None, replay=None, stopping=False)
        log.info("blind test: %d trials (%d songs x %d), %s vs %s", len(trials), len(items), per, *ids)
        AB["task"] = asyncio.create_task(abtest_run(trials, labels, ACTIVE_SINK["id"]))
    elif op == "vote":
        if not ABTEST["running"] or ABTEST["phase"] != "vote" or body.get("choice") not in ("a", "b", "same"):
            raise web.HTTPConflict(text="no vote now")
        AB["vote"] = body["choice"]
        AB["evt"].set()
    elif op == "replay":
        if not ABTEST["running"] or ABTEST["phase"] != "vote" or body.get("which") not in ("a", "b"):
            raise web.HTTPConflict(text="no replay now")
        AB["replay"] = body["which"]
        AB["evt"].set()
    elif op == "stop":
        if AB["task"] and not AB["task"].done() and not AB.get("stopping"):
            AB["stopping"] = True  # one cancel: a second click must not break the way back
            AB["task"].cancel()
    elif op == "clear":
        if not ABTEST["running"]:
            ABTEST.update(trials=[], result=None, error=None, phase=None)
    else:
        raise web.HTTPBadRequest(text="unknown op")
    return web.json_response(abtest_public())


# ---------------------------------------------------------------- main audio track copies (for the sink)
# CACHE/audio/<id>.main.mka = the video's default audio track only (stream copy), so the sink does not read the
# picture over the LAN. One ffmpeg at a time (low priority) for all of it: the next items of the TV queue while a
# sink is connected, missing copies on request, and the web remote's "Extract missing audio" job.

AUDIO_COPIES: set = set()  # ids of videos with a fresh main copy (the summary's audio_copy)
COPY_QUEUE: list = []  # ids waiting for the worker, first = next
COPY_FAILED: dict = {}  # id -> item mtime the copy failed for (not retried automatically)
COPY_WAKE = asyncio.Event()
COPY_WORKER = None
COPY_JOB = {"running": False, "done": 0, "total": 0, "ids": set()}
COPY_PUSH = {"at": 0.0, "pending": False}
PREFETCHED: dict = {}  # session kind -> the queue slice copies were last queued for
PREFETCH = 4  # current item + the next 3


def main_copy_path(item_id):
    return AUDIO_DIR / f"{item_id}.main.mka"


def main_copy_fresh(it):
    try:
        return main_copy_path(it["id"]).stat().st_mtime >= it["mtime"]
    except OSError:
        return False


def wants_copy(it):
    return it is not None and it["kind"] == "video" and it.get("acodec") != ""  # "" = no audio track


def load_audio_copies():
    """AUDIO_COPIES from the files in CACHE/audio (startup and after every scan)."""
    AUDIO_COPIES.clear()
    for f in AUDIO_DIR.glob("*.main.mka"):
        try:
            it = LIB.get(int(f.name.split(".", 1)[0]))
        except ValueError:
            continue
        if wants_copy(it) and main_copy_fresh(it):
            AUDIO_COPIES.add(it["id"])


def make_main_copy(it, out):
    """Stream copy of the default audio track (audio_ord; None = the only / first track) into a .mka."""
    tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp.mka")
    try:
        res = subprocess.run(
            scanner.LOW_PRIORITY + ["ffmpeg", "-v", "error", "-y", "-i", item_path(it), "-map", f"0:a:{it.get('audio_ord') or 0}",
                   "-c", "copy", "-f", "matroska", str(tmp)],
            capture_output=True, timeout=900,
        )
    except BaseException:  # timeout, no nice/ffmpeg: no partial file left behind
        tmp.unlink(missing_ok=True)
        raise
    if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        log.warning("main audio copy of %s failed: %s", it["id"], res.stderr.decode("utf-8", "replace")[-200:])
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out)
    return True


def copy_candidates():
    return [it for it in LIB.values() if not it["hidden"] and wants_copy(it)]


# CACHE/audio holds both kinds of copies (<id>.main.mka for the sink, <id>.mka for the remotes' "audio only") and is
# kept under ATV_AUDIO_CACHE_MB (default 15 GB): copies of files that left the library go first, then the least recently
# used (last read or written). Never what a session plays now or next, nor what the copy worker still has queued.
AUDIO_CACHE_BYTES = max(256, int(os.environ.get("ATV_AUDIO_CACHE_MB") or 15360)) * 1024 * 1024


def audio_in_use():
    """Ids whose audio copies must stay: every session's current + next items, prefetched slices, the copy queue."""
    ids = set(COPY_QUEUE)
    for ahead in PREFETCHED.values():
        ids.update(ahead)
    for s in SESSIONS.values():
        if 0 <= s.index < len(s.queue):
            ids.update(s.queue[s.index:s.index + PREFETCH])
    return ids


def audio_cache_trim(keep=()):
    """Delete audio copies of removed items, then the least recently used while CACHE/audio is over AUDIO_CACHE_BYTES.
    keep: item ids never deleted. Returns the ids whose main copy was deleted."""
    keep = set(keep)
    files = []
    for f in AUDIO_DIR.glob("*.mka"):
        if f.name.endswith(".tmp.mka"):
            continue
        try:
            item_id = int(f.name.split(".", 1)[0])
            st = f.stat()
        except (ValueError, OSError):
            continue
        files.append((max(st.st_atime, st.st_mtime), st.st_size, item_id, f))
    total = sum(sz for _, sz, _, _ in files)
    gone = []
    if LIB:  # only once the library is loaded: an empty LIB would make every copy look orphaned
        for entry in files:
            _, sz, item_id, f = entry
            if item_id not in LIB and item_id not in keep:
                f.unlink(missing_ok=True)
                total -= sz
                gone.append(entry)
    files = [e for e in files if e not in gone]
    for entry in sorted(files):
        if total <= AUDIO_CACHE_BYTES:
            break
        _, sz, item_id, f = entry
        if item_id in keep:
            continue
        f.unlink(missing_ok=True)
        total -= sz
        gone.append(entry)
    if gone:
        log.info("audio cache: %d copies deleted (%.1f MB), %.1f MB left", len(gone),
                 sum(sz for _, sz, _, _ in gone) / 1e6, total / 1e6)
    return {item_id for _, _, item_id, f in gone if f.name.endswith(".main.mka")}


async def audio_cache_check(extra=()):
    """audio_cache_trim() keeping what is in use (+ extra); the badge set and the remotes follow deleted main copies."""
    removed = audio_cache_trim(keep=audio_in_use() | set(extra))
    if removed & AUDIO_COPIES:
        AUDIO_COPIES.difference_update(removed)
        await push_copies()


def mark_used(path):
    """Record that an audio copy was just served (its atime; mtime stays = the freshness check). Done here because the
    cache disk may be mounted noatime. At most once an hour per file: a stream sends many Range requests."""
    try:
        st = path.stat()
        now = time.time_ns()
        if now - st.st_atime_ns > 3600 * 10**9:
            os.utime(path, ns=(now, st.st_mtime_ns))  # nanoseconds: a float round trip would move mtime
    except OSError:
        pass


# ---------------------------------------------------------------- copies a browser can play (0.34.0)
# A browser that plays the Web Player queue ("This browser") cannot decode WavPack or ALAC: /media/<id>?web=1 serves a
# FLAC copy of those songs (built once, ~1 s per song; at most ATV_WEB_CACHE_MB, the oldest go first). Everything
# else: the original file, as without ?web=1.
WEB_DIR = CACHE / "web"
WEB_CODECS = ("wv", "wavpack", "alac")
WEB_CACHE_BYTES = max(64, int(os.environ.get("ATV_WEB_CACHE_MB") or 1024)) * 1024 * 1024
WEB_LOCKS: dict[int, asyncio.Lock] = {}
WEB_PREFETCHED: dict = {"ids": ()}


def web_needs_copy(it):
    return it is not None and it["kind"] == "audio" and str(it.get("codec") or "").lower() in WEB_CODECS


def web_copy_path(item_id):
    return WEB_DIR / f"{item_id}.flac"


def web_copy_fresh(it):
    try:
        return web_copy_path(it["id"]).stat().st_mtime >= it["mtime"]
    except OSError:
        return False


def make_web_copy(it, out):
    """FLAC copy of a song's audio (tags and cover dropped: the page shows the server's)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp.flac")
    try:
        res = subprocess.run(
            scanner.LOW_PRIORITY + ["ffmpeg", "-v", "error", "-y", "-i", item_path(it), "-map", "0:a:0",
                                    "-map_metadata", "-1", "-c:a", "flac", "-compression_level", "0", "-f", "flac", str(tmp)],
            capture_output=True, timeout=900,
        )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        log.warning("browser copy of %s failed: %s", it["id"], res.stderr.decode("utf-8", "replace")[-200:])
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out)
    return True


def web_cache_trim(keep=()):
    """Delete the oldest browser copies while the folder holds more than WEB_CACHE_BYTES (never the ones in keep)."""
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in WEB_DIR.glob("*.flac")]
    except OSError:
        return
    total = sum(sz for _, sz, _ in files)
    for _, sz, f in sorted(files):
        if total <= WEB_CACHE_BYTES:
            break
        if f.name in keep:
            continue
        f.unlink(missing_ok=True)
        total -= sz


async def ensure_web_copy(it):
    """The song's browser copy exists (built now if needed). False: it could not be made."""
    if web_copy_fresh(it):
        return True
    async with WEB_LOCKS.setdefault(it["id"], asyncio.Lock()):
        if web_copy_fresh(it):
            return True
        started = time.time()
        async with FFMPEG_JOBS:
            ok = await asyncio.get_running_loop().run_in_executor(None, make_web_copy, it, web_copy_path(it["id"]))
        if ok:
            log.info("browser copy %s in %.1f s ('%s')", it["id"], time.time() - started, it["title"])
            web_cache_trim(keep={web_copy_path(i).name for i in WEB_PREFETCHED["ids"]} | {web_copy_path(it["id"]).name})
        return ok


def web_prefetch(ids):
    """Browser copies for the box queue's current + next item while a browser plays it."""
    ids = tuple(ids)
    if ids == WEB_PREFETCHED["ids"]:
        return
    WEB_PREFETCHED["ids"] = ids
    for i in ids:
        it = LIB.get(i)
        if web_needs_copy(it) and not web_copy_fresh(it) and file_exists(it):
            asyncio.create_task(ensure_web_copy(it))


def copies_status():
    videos = copy_candidates()
    copies = sum(1 for it in videos if it["id"] in AUDIO_COPIES)
    return {"running": COPY_JOB["running"], "done": COPY_JOB["done"], "total": COPY_JOB["total"],
            "missing": len(videos) - copies, "copies": copies}


async def push_copies(force=False):
    """Progress to the web remotes, at most ~2 per second (the last state always goes out)."""
    wait = COPY_PUSH["at"] + 0.5 - time.monotonic()
    if wait > 0 and not force:
        if not COPY_PUSH["pending"]:
            COPY_PUSH["pending"] = True
            asyncio.get_running_loop().call_later(wait, lambda: asyncio.create_task(push_copies(force=True)))
        return
    COPY_PUSH["at"], COPY_PUSH["pending"] = time.monotonic(), False
    msg = dict(type="audio_copies", **copies_status())
    for ws in list(REMOTES):
        await send(ws, msg)


def queue_copies(ids, front=False):
    """Queue main copies (missing / stale ones only). front: before everything else, in the given order."""
    ids = [i for i in ids if wants_copy(LIB.get(i)) and i not in AUDIO_COPIES and COPY_FAILED.get(i) != LIB[i]["mtime"]]
    if not ids:
        return
    if front:
        COPY_QUEUE[:] = ids + [i for i in COPY_QUEUE if i not in ids]
    else:
        COPY_QUEUE.extend(i for i in ids if i not in COPY_QUEUE)
    global COPY_WORKER
    if COPY_WORKER is None or COPY_WORKER.done():
        COPY_WORKER = asyncio.create_task(copy_worker())
    COPY_WAKE.set()


def job_step(item_id):
    if COPY_JOB["running"] and item_id in COPY_JOB["ids"]:
        COPY_JOB["ids"].discard(item_id)
        COPY_JOB["done"] += 1
        if not COPY_JOB["ids"]:
            COPY_JOB["running"] = False
            log.info("audio copies: job done, %d items", COPY_JOB["total"])


async def copy_worker():
    loop = asyncio.get_running_loop()
    while True:
        if not COPY_QUEUE:
            COPY_WAKE.clear()
            await COPY_WAKE.wait()
            continue
        item_id = COPY_QUEUE.pop(0)
        it = LIB.get(item_id)
        if wants_copy(it) and not main_copy_fresh(it) and os.path.isfile(item_path(it)):
            async with MAIN_LOCKS.setdefault(item_id, asyncio.Lock()):  # an offline download may be building it
                if not main_copy_fresh(it):
                    started = time.time()
                    try:
                        async with FFMPEG_JOBS:
                            ok = await loop.run_in_executor(None, make_main_copy, it, main_copy_path(item_id))
                    except Exception as e:  # noqa: BLE001 - the worker must keep running (and the job must end)
                        log.warning("main audio copy of %s: %s", item_id, e)
                        ok = False
                    if ok:
                        log.info("main audio copy %s in %.1f s ('%s')", item_id, time.time() - started, it["title"])
                    else:
                        COPY_FAILED[item_id] = it["mtime"]
        if it is not None and main_copy_fresh(it):
            AUDIO_COPIES.add(item_id)
            await audio_cache_check(extra={item_id})
        job_step(item_id)
        await push_copies(force=not COPY_JOB["running"])


def prefetch_copies(s):
    """While a sink is connected to the session (or the box player to its own): copies for the current item and
    the next 3 (queue order). A browser playing the box queue gets its FLAC copies instead (current + next)."""
    if s.kind == "box" and box_local() is not None:
        if s.index >= 0:
            web_prefetch(s.queue[s.index:s.index + 2])
        return
    if (sink_ws(s.kind) is None and not (s.kind == "box" and s.players)) or s.index < 0:
        return
    ahead = tuple(s.queue[s.index:s.index + PREFETCH])
    if PREFETCHED.get(s.kind) == ahead:
        return
    PREFETCHED[s.kind] = ahead
    queue_copies(list(ahead), front=True)


def file_exists(it):
    return os.path.isfile(item_path(it))


async def ensure_current_file(s):
    """Files get renamed/replaced on the NAS between scans; VLC then just stops (HTTP 404, no
    error event) and looks stuck on "paused". Rescan right away (a rename keeps the id), then
    drop queue entries whose file is still missing. Returns False if nothing is left to play."""
    cur = s.current
    if cur is None or file_exists(cur):
        return cur is not None
    log.warning("[%s] file missing for item %s (%s/%s): rescanning", s.kind, cur["id"], cur["root"], cur["relpath"])
    was_last = s.index == len(s.queue) - 1
    await run_scan(wait=True)
    if cur["id"] not in LIB and was_last:  # prune() stepped back onto the previous item
        s.index = len(s.queue) - 1
        s.save()
        await stop_playback(s)
        return False
    while s.current is not None and not file_exists(s.current):
        gone = s.queue.pop(s.index)
        s.original = [i for i in s.original if i != gone]
        log.warning("[%s] still missing after rescan, removed from queue: %s", s.kind, gone)
        if s.index >= len(s.queue):
            s.index = len(s.queue) - 1
            s.save()
            await stop_playback(s)
            return False
    s.save()
    if s.current is None:
        await stop_playback(s)
        return False
    return True


async def start_current(s, position=0.0, autoplay=True, present=False, noted=None):
    if not await ensure_current_file(s):
        return
    if s.kind == "box" and autoplay:
        if box_local() is not None:  # a browser plays it: its own sound, nobody else's headphones
            s.notice = None
        elif PHONE_SRV["on"]:
            autoplay = False
            s.notice = {"text": IN_USE_NOTICE_PHONE, "at": time.time()}
        elif tv_owns_output():
            autoplay = False
            s.notice = {"text": in_use_notice(), "at": time.time()}
        else:
            s.notice = None
    if s.kind == "phone" and PHONE_SRV["on"] and autoplay and present and await phone_take_output():
        await asyncio.sleep(1.0)  # the Apple TV's / TV Player's paused clock reaches the sink first
    s.stopped = False
    s.position, s.position_at = position, time.time()
    s.duration = (s.current or {}).get("duration") or 0.0
    s.want_play = autoplay
    s.playing = False
    s.noted = noted  # None: the next "playing" status of this start goes into the play history
    s.save()
    await box_send_sound(s)
    await to_players(s, load_message(s, autoplay, position, present))
    await broadcast_state(s)


async def stop_playback(s):
    s.want_play = False
    s.playing = False
    await to_players(s, {"type": "control", "action": "stop"})
    await broadcast_state(s)


def prefer_list(s, ids, present, keep=None):
    """ids with every song that has a music video replaced by preferred_video (noted in s.swapped). No doubles: a song
    whose video is already in `present` (or was chosen for another song) is dropped (noted in s.dropped). keep: a
    position left as it is (the current item). Returns (new list, new position of every old position; a dropped song
    gets its video's)."""
    out, where, chosen, dropped = [], [], {}, {}
    for n, i in enumerate(ids):
        video = None if n == keep or i in s.pinned else preferred_video(i)
        if video is None:
            where.append(len(out))
            out.append(i)
        elif (video in present and video not in chosen) or chosen.get(video, i) != i:
            where.append(None)
            dropped[n] = (video, len(out))
            songs = s.dropped.setdefault(video, [])
            if i not in songs:
                songs.append(i)
        else:
            chosen[video] = i
            s.swapped[video] = i
            where.append(len(out))
            out.append(video)
    for n, (video, at) in dropped.items():
        where[n] = out.index(video) if video in out else min(at, max(len(out) - 1, 0))
    return out, where


def unswap(s, i):
    """The song a "Prefer videos" swap replaced (entries picked by hand stay)."""
    return s.swapped[i] if i in s.swapped and i not in s.pinned else i


def restore_list(s, ids, start=0, keep=None):
    """Prefer videos off: the entries from `start` on (except position keep) go back to their song, and the songs
    dropped for a video come back right after it (after the current item when that is the video, at the end when the
    video is gone). Songs already in ids are not added again."""
    back, seen = {}, set(ids)
    for video, songs in s.dropped.items():
        for song in songs:
            if song not in seen:
                seen.add(song)
                back.setdefault(video, []).append(song)
    out = list(ids[:start])
    if start > 0:
        out.extend(back.pop(ids[start - 1], []))
    for n in range(start, len(ids)):
        out.append(ids[n] if n == keep else unswap(s, ids[n]))
        out.extend(back.pop(ids[n], []))
    for songs in back.values():
        out.extend(songs)
    return out


def apply_prefer(s, whole=False):
    """The flag changed (or a repeat-all lap starts, whole=True): on = songs after the current item become their
    videos, off = swapped entries after it go back to their song and dropped songs come back. The unshuffled order
    follows (all but the current item), so shuffle off keeps the choice."""
    cur = s.current_id
    start = 0 if whole else s.index + 1
    at = s.original.index(cur) if not whole and cur in s.original else None
    if s.prefer_videos:
        rest, _ = prefer_list(s, s.queue[start:], set(s.queue))
        s.queue = s.queue[:start] + rest
        s.original, _ = prefer_list(s, s.original, set(s.original), keep=at)
    else:
        s.queue = restore_list(s, s.queue, start)
        s.original = restore_list(s, s.original, keep=at)
        s.dropped = {}
        s.swapped = {k: v for k, v in s.swapped.items() if k in s.queue}
    if whole:
        s.index = 0 if s.queue else -1


async def set_queue(s, ids, start_index=None, shuffle=False):
    """start_index None = beginning (or a random first track when shuffling)."""
    ids = [i for i in ids if i in LIB]
    if not ids:
        return
    if start_index is not None:
        start_index = min(max(int(start_index), 0), len(ids) - 1)
    s.swapped, s.pinned, s.dropped = {}, [], {}
    if s.prefer_videos:
        ids, where = prefer_list(s, ids, set(ids))
        if start_index is not None:
            start_index = where[start_index]
    s.original = list(ids)
    if shuffle:
        rest = smart_shuffle([i for n, i in enumerate(ids) if n != start_index])
        s.queue = ([ids[start_index]] if start_index is not None else []) + rest
        s.index = 0
    else:
        s.queue = list(ids)
        s.index = start_index or 0
    s.shuffle = shuffle
    s.errors = 0
    await start_current(s, present=True)


async def advance(s, user):
    if not s.queue:
        return
    if s.index + 1 < len(s.queue):
        s.index += 1
    else:  # always repeat all: a new lap
        if s.shuffle:  # new lap: the items just heard go to the back, not straight to the front again
            s.queue = smart_shuffle(s.queue)
        s.index = 0
        if s.prefer_videos or s.swapped:
            apply_prefer(s, whole=True)
    await start_current(s)


async def switch_version(s, msg):
    """Replace the current entry with another version of it (song <-> video, official <-> live) and start it: at the
    same position when both are the same cut (durations within 5 s), else from the start."""
    cur = s.current
    try:
        new_id = int(msg.get("id"))
    except (TypeError, ValueError):
        return
    if cur is None or new_id == cur["id"] or new_id not in VERSIONS.get(cur["id"], []):
        return
    old_id, new = cur["id"], LIB[new_id]
    live = s.position + (time.time() - s.position_at if s.playing else 0)
    position = float(msg["position"]) if msg.get("position") is not None else live
    a, b = cur.get("duration") or 0, new.get("duration") or 0
    same_cut = a > 0 and b > 0 and abs(a - b) <= 5
    s.queue[s.index] = new_id
    if s.index < len(s.original) and s.original[s.index] == old_id:
        s.original[s.index] = new_id
    elif old_id in s.original:
        s.original[s.original.index(old_id)] = new_id
    raw = s.swapped.get(old_id, old_id)  # the playlist / collection entry this slot came from
    if old_id not in s.queue:
        s.swapped.pop(old_id, None)
    if raw != new_id:
        s.swapped[new_id] = raw
    else:
        s.swapped.pop(new_id, None)
    if new_id not in s.pinned:
        s.pinned.append(new_id)
    # The same listen goes on: not a new start in the play history (the shuffle memory still gets the new id).
    noted = None
    if s.noted == old_id:
        noted = new_id
        PLAYED[new_id] = time.time()
        try:
            save_history()
        except OSError as e:
            log.warning("history not saved: %s", e)
    log.info("[%s] version %s -> %s (%s) at %.0f s", s.kind, old_id, new_id, VERSION_LABEL.get(new_id, ""),
             position if same_cut else 0)
    s.errors = 0
    await start_current(s, position=max(position, 0) if same_cut else 0.0, present=True, noted=noted)


async def handle_cmd(s, msg):
    cmd = msg.get("cmd")
    if cmd == "play_ids":
        s.source, s.source_items = None, []
        await set_queue(s, msg.get("ids") or [], msg.get("start_index"), bool(msg.get("shuffle")))
    elif cmd == "play_collection":
        name = msg.get("collection", "all")
        playlist = None
        if name == "playlist":
            try:
                playlist = int(msg.get("playlist"))
            except (TypeError, ValueError):
                return
        mix = None
        if name == "mix":
            try:
                mix = int(msg.get("mix"))
            except (TypeError, ValueError):
                return
        items = collection(name, msg.get("root"), msg.get("folder"),
                           msg.get("recursive", True) is not False, playlist, mix)
        ids = [it["id"] for it in items]
        if msg.get("start_index") is not None:  # playlists may hold the same song twice
            start = int(msg["start_index"])
            if playlist is not None:  # index in the stored list -> index among the playable items
                stored = PLAYLISTS[playlist]["items"] if playlist in PLAYLISTS else []
                start = sum(1 for i in stored[:start] if i in LIB)
        else:
            start = ids.index(msg["start_id"]) if msg.get("start_id") in ids else None
        log.info("[%s] play %s%s: %d items, shuffle %s", s.kind, name,
                 f" {playlist}" if playlist is not None else f" {mix}" if mix is not None else "",
                 len(ids), bool(msg.get("shuffle")))
        await set_queue(s, ids, start, bool(msg.get("shuffle")))
        if ids:
            s.source, s.source_items = playlist, (list(ids) if playlist is not None else [])
            s.save()
    elif cmd == "enqueue":
        ids = [i for i in (msg.get("ids") or []) if i in LIB]
        if not ids:
            return
        if not s.queue:
            await set_queue(s, ids)
            return
        for i in ids:  # picked by hand: an older automatic swap of the same video no longer applies to it
            s.swapped.pop(i, None)
        if s.prefer_videos:
            ids, _ = prefer_list(s, ids, set(s.queue) | set(ids))
        pos = s.index + 1 if msg.get("mode") == "next" else len(s.queue)
        s.source, s.source_items = None, []  # edited by hand: no longer just the playlist
        s.queue[pos:pos] = ids
        s.original.extend(ids)
        s.save()
        await broadcast_state(s)
    elif cmd == "next":
        await advance(s, user=True)
    elif cmd == "prev":
        position = float(msg.get("position", s.position) or 0)
        if position > 5 or s.index <= 0:
            await to_players(s, {"type": "control", "action": "seek", "position": 0})
        else:
            s.index -= 1
            await start_current(s)
    elif cmd == "jump":
        idx = int(msg.get("index", -1))
        if 0 <= idx < len(s.queue):
            s.index = idx
            await start_current(s, present=True)
    elif cmd == "stop" and s.kind in TV_SCREENS:   # the picture goes away; the current item stays, Play starts it again
        s.stopped = True
        s.position, s.position_at = 0.0, time.time()
        s.notice = None
        s.save()
        await stop_playback(s)
    elif cmd in ("toggle", "play", "pause"):
        if cmd == "play" or (cmd == "toggle" and not s.playing):
            if s.kind == "box" and PHONE_SRV["on"] and box_local() is None:  # the server's player plays the iPhone's queue
                await box_notice(s, IN_USE_NOTICE_PHONE)
                return
            if s.kind == "box" and tv_owns_output() and box_local() is None:
                await box_notice(s, in_use_notice())
                return
            if s.stopped and s.current is not None:  # after a Stop the player holds nothing: load it again, from 0:00
                await start_current(s)
                return
            if s.kind == "phone" and PHONE_SRV["on"] and await phone_take_output():
                await asyncio.sleep(1.0)  # the Apple TV's / TV Player's paused clock reaches the sink first
            if server_sound(s):
                s.notice = None
                cmd = "play"
            s.want_play = True
        else:
            s.want_play = False
            if server_sound(s):
                cmd = "pause"
        await to_players(s, {"type": "control", "action": cmd})
        if server_sound(s):
            await broadcast_state(s)
    elif cmd == "sound" and server_sound(s):  # web remote: {preset, boost, loudness}
        new = box_sound.clean({**s.sound, **{k: msg[k] for k in ("preset", "boost", "loudness", "custom") if k in msg}})
        if new != s.sound:
            s.sound = new
            s.save()
            log.info("[%s] sound: %s", s.kind, box_sound.label(s.sound, s.current))
            await box_send_sound(s)
        await broadcast_state(s)
    elif cmd == "dismiss" and server_sound(s):
        s.notice = None
        await broadcast_state(s)
    elif cmd == "seek":
        await to_players(s, {"type": "control", "action": "seek", "position": float(msg.get("position", 0))})
    elif cmd == "shuffle":
        on = bool(msg.get("on", not s.shuffle))
        cur = s.current_id
        if on and not s.shuffle:
            rest = smart_shuffle(s.queue[s.index + 1:])
            s.queue = s.queue[:s.index + 1] + rest
        elif not on and s.shuffle and s.original:
            s.queue = list(s.original)
            s.index = s.queue.index(cur) if cur in s.queue else 0
        s.shuffle = on
        s.save()
        await broadcast_state(s)
    elif cmd == "repeat":
        pass  # always repeat all (0.30.0); apps older than that still send it
    elif cmd == "prefer_videos":
        on = bool(msg.get("on", not s.prefer_videos))
        if on != s.prefer_videos:
            s.prefer_videos = on
            apply_prefer(s)
            log.info("[%s] prefer videos %s", s.kind, "on" if on else "off")
        s.save()
        await broadcast_state(s)
    elif cmd == "switch_version":
        await switch_version(s, msg)
    elif cmd == "remove":
        idx = int(msg.get("index", -1))
        if 0 <= idx < len(s.queue) and idx != s.index:
            s.source, s.source_items = None, []
            gone = s.queue.pop(idx)
            if idx < s.index:
                s.index -= 1
            if gone not in s.queue:
                s.swapped.pop(gone, None)
                s.dropped.pop(gone, None)
            s.save()
            await broadcast_state(s)
    elif cmd == "clear":
        s.source, s.source_items = None, []
        cur = s.current_id
        s.queue = [cur] if cur is not None else []
        s.original = list(s.queue)
        s.index = 0 if s.queue else -1
        s.swapped = {k: v for k, v in s.swapped.items() if k in s.queue}
        s.pinned = [i for i in s.pinned if i in s.queue]
        s.dropped = {}
        s.save()
        await broadcast_state(s)
    elif cmd == "love":  # {id (default: the current item), on (missing = toggle)}
        try:
            item_id = int(msg["id"]) if msg.get("id") is not None else s.current_id
        except (TypeError, ValueError):
            return
        if item_id not in LIB:
            return
        on = not is_loved(item_id) if msg.get("on") is None else bool(msg.get("on"))
        if set_loved(item_id, on):
            log.info("[%s] heart %s: %s '%s'", s.kind, "on" if on else "off", item_id, LIB[item_id]["title"])
            await loved_changed()
    elif cmd == "love_ids":  # web remote select mode: {ids, on (default true)}, one push at the end
        on = msg.get("on", True) is not False
        changed = 0
        for i in msg.get("ids") or []:
            try:
                item_id = int(i)
            except (TypeError, ValueError):
                continue
            if item_id in LIB and set_loved(item_id, on):
                changed += 1
        if changed:
            log.info("[%s] heart %s: %d items", s.kind, "on" if on else "off", changed)
            await loved_changed()
    elif cmd == "rescan":
        asyncio.create_task(run_scan())


async def on_message(s, data, role, ws=None):
    kind = data.get("type")
    if ws is not None and ws in VIEWERS and kind not in VIEWER_TYPES:
        return  # the iPhone watching its queue on the server's player: its own player reports do not count
    if kind == "cmd":
        await handle_cmd(s, data)
    elif kind == "ping" and ws is not None:
        await send(ws, pong(data))
    elif kind == "volume" and role == "remote" and s.kind in TV_SCREENS:  # web remote: the TV Player's / LTVPlayer's volume
        vol = clean_volume(data)
        if vol is not None:
            if mtv_routed(s.kind):  # its sound is on the headphones: their own volume (the sink's output)
                await sink_volume(vol)
            else:
                await to_players(s, {"type": "volume", **vol})
    elif role == "player" and s.kind in TV_SCREENS and kind in ("route", "lip_sync", "clock"):
        await mtv_to_sink(s, data)
    elif role == "player" and s.kind in TV_SCREENS and kind == "sink_volume":  # its volume keys / menu: the headphones' own volume
        vol = clean_volume(data)
        if vol is not None and mtv_routed(s.kind):  # only while its sound is on the headphones (else it is its own volume)
            await sink_volume(vol)
    elif role == "player" and s.kind in TV_SCREENS and kind == "sink_connect":  # Headphones chosen on the TV, not ready yet
        await sink_connect_headphones()
    elif role == "player" and kind == "output" and s.kind in TV_SCREENS:  # screen, sound device, volume as it is now
        MTV_OUT[ws] = clean_mtv_output(data)
        await broadcast_state(s)
    elif kind == "volume" and role == "remote" and s.kind == "box" and box_local() is not None:
        vol = clean_volume(data)  # a browser plays the box queue: its own volume (not the headphones')
        if vol is not None:
            await send(box_local(), {"type": "volume", **vol})
    elif role == "player" and kind == "output" and s.kind == "box" and ws is not None and ws is box_local():
        vol = clean_volume(data)  # the browser's volume as it is now
        if vol is not None and vol != LOCAL_BOX["out"]:
            LOCAL_BOX["out"] = vol
            await broadcast_state(s)
    elif kind == "volume" and role == "player" and s.kind == "box" and box_local() is not None:
        pass  # the parked server player / the browser never set the headphones' volume
    elif (kind == "volume" and role in ("player", "remote")  # TV quick panel, web remote; the iPhone only while its
          and (s.kind in ("tv", "box") or (s.kind == "phone" and (route_on("phone") or PHONE_SRV["on"])))):  # sound goes to the headphones
        vol = clean_volume(data)
        if vol is not None:
            await sink_volume(vol)  # one output: the sink of both
    elif role == "player" and kind == "server_play" and s.kind == "phone":  # iPhone Sound output ATV-Server (0.31.0)
        on = bool(data.get("on"))
        if on and PHONE_FROM.get(ws, (None, False))[1]:
            log.info("iPhone: server's player refused: it is away from home (%s)", PHONE_FROM[ws][0])
            on = False
        try:
            at = max(0.0, float(data["position"])) if on and data.get("position") is not None else None
        except (TypeError, ValueError):
            at = None
        await phone_srv_set(on, at)
    elif role == "player" and kind == "server_sound" and s.kind == "phone":  # its Equalizer / Boost / Loudness
        new = phone_sound(data)
        if new != s.sound:
            s.sound = new
            s.save()
            log.info("[phone] sound for the server's player: %s", box_sound.label(s.sound, s.current))
            await box_send_sound(s)
    elif role == "player" and kind == "notice" and server_sound(s):  # e.g. the headphones went away: paused
        s.want_play = False
        await box_notice(s, str(data.get("text") or "")[:200])
    elif role == "player" and kind in RELAY_TYPES and s.kind in ("tv", "phone"):  # the Apple TV, the iPhone (0.30.1)
        if s.kind == "phone" and kind == "route" and data.get("sink") and PHONE_FROM.get(ws, (None, False))[1]:
            log.info("sink: refused the iPhone's route: it is away from home (%s)", PHONE_FROM[ws][0])
            data = {"type": "route", "sink": False}  # away from home: never the headphones (its volume then never
            # reaches them either: the volume branch above needs its route on)
        before = sink_owner()
        await relay_to_sink(s, data)
        if kind == "route":
            route_claim(s.kind, bool(data.get("sink")))
            await sink_follow_owner(before)  # several on the headphones: a route can move the sink
            for k in ("tv", "phone", "mtv", "ltv", "box"):  # web remote: the volume slider follows the sound output
                await broadcast_state(SESSIONS[k])
    elif role == "player" and kind == "sink_codec" and s.kind in ("tv", "ltv"):  # Settings: aptX HD / aptX Adaptive
        await tv_sink_codec(s, data.get("codec"))
    elif role == "player" and kind == "status":
        if data.get("item") != s.current_id:
            return
        s.playing = bool(data.get("playing"))
        s.position = float(data.get("position") or 0)
        s.position_at = time.time()
        if data.get("duration"):
            s.duration = float(data["duration"])
        if s.playing:
            s.errors = 0
            if s.noted != s.current_id:
                s.noted = s.current_id
                s.save()  # a server restart in mid-track must not count this start again
                note_played(s.current_id)
        await broadcast_state(s)
    elif role == "player" and kind == "log":
        log.info("player[%s]: %s", s.kind, str(data.get("message"))[:1500])  # seek trace lines are ~700 chars
    elif role == "player" and kind == "ended":
        if data.get("item") == s.current_id:
            await advance(s, user=False)
    elif role == "player" and kind == "error":
        if data.get("item") == s.current_id:
            s.errors += 1
            log.warning("[%s] player error on %s: %s", s.kind, data.get("item"), data.get("message"))
            if s.errors >= 3:
                await stop_playback(s)
            else:
                await advance(s, user=False)


# ---------------------------------------------------------------- HTTP handlers

@web.middleware
async def api_no_store(request, handler):
    """API answers change with every edit; without this the apps' URL cache may hand out an old playlist.
    LTVPlayer's files (/static/ltv/) are revalidated on every load (ETag), so a copied update shows at the next start."""
    resp = await handler(request)
    if request.path.startswith("/api/") and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    elif request.path.startswith("/static/ltv/") and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-cache"
    return resp


async def ws_handler(request):
    q = request.query
    role = q.get("role") if q.get("role") in ("player", "sink") else "remote"
    ws = web.WebSocketResponse(heartbeat=45)
    await ws.prepare(request)
    sid = clean_sink_id(q.get("id") if role == "sink" else q.get("sink"))
    standby_box = False
    local = role == "player" and q.get("kind") == "box" and q.get("local") == "1" and not q.get("sink")
    if role == "sink":
        kind = "tv"  # only the TV session has a sink
    elif role == "player":
        kind = q.get("kind") if q.get("kind") in KINDS else "tv"  # apps before 0.11 send no kind: the TV
        if kind == "box" and q.get("sink"):
            old = BOX_OF.get(sid)
            BOX_OF[sid], BOX_SINK[ws] = ws, sid
            if old is not None and old is not ws:
                BOX_SINK.pop(old, None)
            active = ACTIVE_SINK["id"] or SETTINGS.data.get("active_sink")
            standby_box = active not in (None, sid) or ABTEST["running"]
        if not standby_box:
            if kind == "phone" and PHONE_SRV["on"]:
                VIEWERS.add(ws)  # the server's player plays its queue: this iPhone only watches (until server_play off)
            PLAYERS[ws] = kind
    else:
        kind = q.get("session") if q.get("session") in KINDS else "tv"
        REMOTES[ws] = kind
    s = SESSIONS[kind]
    addr = client_addr(request)
    away = False
    if role == "player" and kind == "phone":
        away = not is_home(addr)
        PHONE_FROM[ws] = (addr, away)
    log.info("%s (%s) connected from %s%s%s", role, kind, request.remote,
             "" if addr == request.remote else f" for {addr or 'an unknown client'}", " (away from home)" if away else "")
    if away:
        await phone_away_route_off(addr)
    if role == "sink":
        await sink_connected(s, ws, sid)
    elif not local:  # the browser gets its state in box_local_join
        await send(ws, {"type": "state", "state": s.to_dict()})
    if local:
        await box_local_join(ws)
    elif role == "player" and kind == "box" and not standby_box and (PHONE_SRV["on"] or LOCAL_BOX["ws"] is not None):
        await box_player_join(ws)  # the server's player is busy with the iPhone's queue / parked for a browser
    elif role == "player" and not standby_box and ws not in VIEWERS:
        if s.current and await ensure_current_file(s):
            if server_sound(s):
                await send(ws, box_sound.message(s.sound, s.current))
            if s.kind == "box":
                if s.want_play and tv_owns_output():
                    s.want_play = False
            await send(ws, load_message(s, s.want_play, s.position))
    if role == "player" and not standby_box:
        await broadcast_all()
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if role == "remote" and data.get("type") == "select":  # web remote switches TV / iPhone queue
                s = session_for(data.get("session"))
                REMOTES[ws] = s.kind
                await send(ws, {"type": "state", "state": s.to_dict()})
                continue
            if role == "sink":
                await sink_message(s, ws, data)
                continue
            if role == "player":  # the box player plays the iPhone's queue in PHONE_SRV mode: its reports go there
                s = SESSIONS[PLAYERS.get(ws, kind)]
            if role == "player" and s.kind == "box" and (ws not in PLAYERS or ABTEST["running"] or box_parked(ws)):
                # a standby program's box player, any box player during a blind test (the test drives it), or the
                # server's box player while a browser plays the queue (parked)
                if ABTEST["running"] and data.get("type") == "status":
                    abtest_status(ws, data)
                elif data.get("type") == "log":
                    log.info("player[box %s]: %s", BOX_SINK.get(ws, "?"), str(data.get("message"))[:1500])
                elif data.get("type") == "ping":
                    await send(ws, pong(data))
                continue
            await on_message(s, data, role, ws)
    finally:
        log.info("%s (%s) disconnected", role, s.kind)
        if role == "sink":
            sid = SINK_IDS.pop(ws, None)
            if sid is not None and (SINK_POOL.get(sid) or {}).get("ws") is ws:
                SINK_POOL.pop(sid, None)
            if SINKS.get(s.kind) is ws:  # not when a newer sink replaced this one (ACTIVE_SINK keeps the choice)
                SINKS.pop(s.kind, None)
                SINK_INFO.pop(s.kind, None)
                SINK_AUDIO.pop(s.kind, None)
                PREFETCHED.pop(s.kind, None)
            await broadcast_state(s)
            await broadcast_state(SESSIONS["box"])
            await mtv_follow_sink()
        elif role == "player":
            if ws is LOCAL_BOX["ws"]:  # the browser that played the box queue: back to the server's player, paused
                await box_local_leave(ws)
            s = SESSIONS[PLAYERS.get(ws, kind)]
            VIEWERS.discard(ws)
            bsid = BOX_SINK.pop(ws, None)
            if bsid is not None and BOX_OF.get(bsid) is ws:
                BOX_OF.pop(bsid, None)
            if ws not in PLAYERS:  # a standby program's box player: it never counted
                return ws
            PLAYERS.pop(ws, None)
            MTV_OUT.pop(ws, None)
            PHONE_FROM.pop(ws, None)
            if not s.players:
                s.playing = False
                s.want_play = False
                s.save()
                if s.kind in ROUTERS:  # its headphones route goes with it (its player is gone already, so
                    # route_on(kind) is False: whether it HELD the headphones = the owner as if it were still there)
                    held = route_on(s.kind, assume=s.kind) and owner_kind(assume=s.kind) == s.kind
                    drop_claim(s.kind)
                    if s.kind in TV_SCREENS:  # the server makes the TV Player's / LTVPlayer's sound: nothing of it is kept
                        SINK_RELAY.pop(s.kind, None)
                    else:  # the Apple TV / iPhone plays its own sound again on its next connect
                        SINK_RELAY.setdefault(s.kind, {})["route"] = {"type": "route", "sink": False}
                    if held and sink_owner() is not s:  # another one waited for them (or the Apple TV's session)
                        await sink_bind(sink_owner())
                    elif held:  # the Apple TV left and nobody else wants them: silence the sink now
                        sink = SINKS.get("tv")
                        if sink is not None:
                            await send(sink, {"type": "route", "sink": False})
            await broadcast_all()
        else:
            REMOTES.pop(ws, None)
    return ws


async def index(_request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


async def api_library(request):
    kind = request.query.get("kind")
    show_all = request.query.get("all") == "1"
    items = [it for it in LIB.values() if (show_all or not it["hidden"]) and (not kind or it["kind"] == kind)]
    items.sort(key=video_key if kind == "video" else sort_key)
    resp = web.json_response({"items": [summary(it) for it in items], "last_scan": LAST_SCAN})
    resp.enable_compression()
    return resp


async def api_collection(request):
    items = collection(request.match_info["name"], request.query.get("root"), request.query.get("folder"))
    resp = web.json_response({"items": [summary(it) for it in items]})
    resp.enable_compression()
    return resp


async def api_folders(_request):
    """Top-level folders per root with visible item counts."""
    counts: dict = {}
    for it in LIB.values():
        if it["hidden"]:
            continue
        top = it["folder"].split("/", 1)[0] if it["folder"] else ""
        key = (it["root"], top)
        c = counts.setdefault(key, {"root": it["root"], "folder": top, "audio": 0, "video": 0})
        c[it["kind"]] += 1
    folders = sorted(counts.values(), key=lambda c: (c["root"], c["folder"].lower()))
    return web.json_response({"folders": folders})


async def api_browse(request):
    """No root: the library roots. With root (+ folder): direct subfolders and the folder's own files."""
    root = request.query.get("root")
    if not root:
        roots = [{"root": r, "name": ROOT_NAMES.get(r, r),
                  "count": sum(1 for it in LIB.values() if it["root"] == r and not it["hidden"])} for r in ROOTS]
        return web.json_response({"roots": roots})
    if root not in ROOTS:
        raise web.HTTPNotFound()
    folder = (request.query.get("folder") or "").strip("/")
    prefix = folder + "/" if folder else ""
    subs: dict = {}
    items = []
    total = 0
    for it in LIB.values():
        if it["hidden"] or it["root"] != root:
            continue
        f = it["folder"]
        if f == folder:
            items.append(it)
            total += 1
        elif f.startswith(prefix):
            name = f[len(prefix):].split("/", 1)[0]
            subs[name] = subs.get(name, 0) + 1
            total += 1
    subfolders = [{"name": n, "folder": prefix + n, "count": c}
                  for n, c in sorted(subs.items(), key=lambda kv: kv[0].lower())]
    items.sort(key=sort_key)
    resp = web.json_response({"root": root, "folder": folder, "subfolders": subfolders,
                              "items": [summary(it) for it in items], "total": total})
    resp.enable_compression()
    return resp


async def api_item(request):
    it = LIB.get(int(request.match_info["id"]))
    if not it:
        raise web.HTTPNotFound()
    return web.json_response(full(it))


async def api_state(request):
    return web.json_response(session_for(request.query.get("session")).to_dict())


async def api_auto(_request):
    return web.json_response(auto_lists())


async def api_history(request):
    """Play history behind the shuffle: count and the most recently started items (?limit=N, default 20)."""
    limit = min(max(int(request.query.get("limit", 20)), 0), 500)
    latest = sorted(PLAYED.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return web.json_response({"days": HISTORY_DAYS, "count": len(PLAYED), "recent": [
        {"id": i, "at": at, "title": LIB[i]["title"] if i in LIB else None,
         "artist": LIB[i].get("artist") if i in LIB else None} for i, at in latest]})


# Playlist API. Bodies are JSON. Item lists are library ids; unknown ids are rejected on add.

def _playlist_or_404(request):
    pl = PLAYLISTS.get(int(request.match_info["id"]))
    if pl is None:
        raise web.HTTPNotFound(text="no such playlist")
    return pl


async def _json_body(request):
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="JSON body expected")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="JSON object expected")
    return body


def _clean_name(value):
    name = " ".join(str(value or "").split())[:120]
    if not name:
        raise web.HTTPBadRequest(text="name required")
    return name


def _clean_ids(value, known_only=True):
    if not isinstance(value, list):
        raise web.HTTPBadRequest(text="ids must be a list")
    try:
        ids = [int(i) for i in value]
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="ids must be integers")
    return [i for i in ids if i in LIB] if known_only else ids


def _ids_from_source(body):
    """ids, or a source to expand: {"folder": {root, folder, recursive}}, {"queue": true},
    {"playlist": id}. Folders follow the library order and skip hidden duplicates (like Play all)."""
    if "ids" in body:
        return _clean_ids(body["ids"])
    if body.get("queue"):  # {"queue": true, "session": "tv"|"phone"}: the queue the web remote shows
        return [i for i in session_for(body.get("session")).queue if i in LIB]
    if isinstance(body.get("folder"), dict):
        f = body["folder"]
        if f.get("root") not in ROOTS:
            raise web.HTTPBadRequest(text="unknown root")
        return [it["id"] for it in collection("folder", f["root"], f.get("folder") or "", f.get("recursive", True) is not False)]
    if body.get("playlist") is not None:
        src = PLAYLISTS.get(int(body["playlist"]))
        return list(src["items"]) if src else []
    return []


async def api_playlists(_request):
    pls = sorted(PLAYLISTS.values(), key=lambda p: p["name"].lower())
    return web.json_response({"playlists": [playlist_summary(p) for p in pls]})


async def api_playlist_get(request):
    resp = web.json_response(playlist_detail(_playlist_or_404(request)))
    resp.enable_compression()
    return resp


async def api_playlist_create(request):
    global NEXT_PLAYLIST_ID
    body = await _json_body(request)
    now = time.time()
    pl = {"id": NEXT_PLAYLIST_ID, "name": _clean_name(body.get("name")), "items": _ids_from_source(body),
          "created": now, "updated": now}
    NEXT_PLAYLIST_ID += 1
    PLAYLISTS[pl["id"]] = pl
    log.info("playlist %s created: %r, %d items", pl["id"], pl["name"], len(pl["items"]))
    await playlists_changed(pl["id"])
    return web.json_response(playlist_detail(pl), status=201)


async def api_playlist_update(request):
    """{"name": ...} renames; {"items": [...]} replaces the whole list (reorder/remove, missing ids kept)."""
    pl = _playlist_or_404(request)
    body = await _json_body(request)
    if "name" in body:
        pl["name"] = _clean_name(body["name"])
    if "items" in body:
        known = set(pl["items"]) | set(LIB)
        pl["items"] = [i for i in _clean_ids(body["items"], known_only=False) if i in known]
    pl["updated"] = time.time()
    await playlists_changed(pl["id"])
    return web.json_response(playlist_detail(pl))


async def api_playlist_add(request):
    """Append (or insert at "position") ids or a source, see _ids_from_source. Duplicates allowed
    unless "skip_existing": true."""
    pl = _playlist_or_404(request)
    body = await _json_body(request)
    ids = _ids_from_source(body)
    if body.get("skip_existing"):
        have = set(pl["items"])
        ids = [i for i in ids if i not in have]
    pos = body.get("position")
    pos = len(pl["items"]) if pos is None else max(0, min(int(pos), len(pl["items"])))
    pl["items"][pos:pos] = ids
    pl["updated"] = time.time()
    await playlists_changed(pl["id"])
    return web.json_response({"added": len(ids), "playlist": playlist_summary(pl)})


async def api_mixes(_request):
    return web.json_response({"mixes": mixes_detail()})


async def api_mix_update(request):
    """PUT /api/mixes/<1|2> {"name"?, "sources"?}: the whole source list is replaced. Unknown playlists / roots are refused."""
    n = int(request.match_info["n"])
    if not 1 <= n <= len(MIXES):
        raise web.HTTPNotFound(text="no such mix")
    body = await _json_body(request)
    mix = MIXES[n - 1]
    if "name" in body:
        mix["name"] = clean_mix_name(body["name"], f"Mix {n}")
    if "sources" in body:
        raw = body["sources"]
        if not isinstance(raw, list) or any(clean_mix_source(x) is None for x in raw):
            raise web.HTTPBadRequest(text="sources: a list of folders (root, folder) and playlists (id)")
        sources = clean_mix_sources(raw)  # each once, at most MIX_MAX_SOURCES
        for src in sources:
            if src["type"] == "playlist" and src["id"] not in PLAYLISTS:
                raise web.HTTPBadRequest(text=f"playlist {src['id']} does not exist")
            if src["type"] == "folder" and src["root"] not in ROOT_NAMES:
                raise web.HTTPBadRequest(text=f"unknown root {src['root']!r}")
        mix["sources"] = sources
    save_mixes()
    log.info("mix %d saved: %r, %d sources", n, mix["name"], len(mix["sources"]))
    await broadcast_all()
    for ws in list(PLAYERS) + list(SINKS.values()) + list(REMOTES):
        await send(ws, {"type": "mixes"})
    return web.json_response({"mixes": mixes_detail()})


async def api_playlist_delete(request):
    pl = _playlist_or_404(request)
    del PLAYLISTS[pl["id"]]
    log.info("playlist %s deleted: %r", pl["id"], pl["name"])
    if mixes_drop_playlist(pl["id"]):
        await broadcast_all()
    await playlists_changed(pl["id"])
    return web.json_response({"deleted": pl["id"]})


# Apple TV screenshots (web remote 📷, or POST from scripts). The capture runs in a separate process
# (ATV_SHOT_CMD, pymobiledevice3 over Wi-Fi, no root); files go to ATV_SHOT_DIR (unset = disabled).
# ATV_SHOT_SHARE optionally names that folder as users see it (e.g. a Windows share path) for the
# web remote's toast. One capture at a time, nothing polls.
SHOT_DIR = Path(os.environ["ATV_SHOT_DIR"]) if os.environ.get("ATV_SHOT_DIR") else None
SHOT_SHARE = os.environ.get("ATV_SHOT_SHARE", "").rstrip("\\/")
SHOT_CMD = os.environ.get("ATV_SHOT_CMD", "/opt/atv-shot/atv-shot.py")
SHOT_LOCK = asyncio.Lock()
SHOT_NAME = re.compile(r"^atv-\d{8}-\d{6}(-\d+)?\.(png|jpg)$")


async def api_screenshot(_request):
    if SHOT_DIR is None or not os.access(SHOT_CMD, os.X_OK) or not SHOT_DIR.is_dir():
        raise web.HTTPServiceUnavailable(text="screenshot helper or target folder not available")
    if SHOT_LOCK.locked():
        raise web.HTTPConflict(text="a screenshot is already being taken")
    async with SHOT_LOCK:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name, n = f"atv-{stamp}.png", 1
        while (SHOT_DIR / name).exists() or (SHOT_DIR / name).with_suffix(".jpg").exists():
            n += 1
            name = f"atv-{stamp}-{n}.png"
        proc = await asyncio.create_subprocess_exec(
            SHOT_CMD, str(SHOT_DIR / name), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=150)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise web.HTTPGatewayTimeout(text="screenshot timed out")
        line = (out.decode(errors="replace").strip().splitlines() or [""])[-1]
        try:
            result = json.loads(line)
        except ValueError:
            result = {"ok": False, "error": (err.decode(errors="replace").strip().splitlines() or ["no output"])[-1]}
        if not result.get("ok"):
            log.warning("screenshot failed (exit %s): %s", proc.returncode, result.get("error"))
            return web.json_response({"ok": False, "error": result.get("error")}, status=502)
        jpg = name[:-4] + ".jpg" if result.get("jpg") else None
        log.info("screenshot %s (%s bytes; jpg %s bytes; %s s)", name, result.get("bytes"),
                 result.get("jpg_bytes"), result.get("seconds"))
        return web.json_response({"ok": True, "name": name, "url": f"/shots/{name}",
                                  "share_path": f"{SHOT_SHARE}\\{name}" if SHOT_SHARE else None,
                                  "jpg": jpg, "jpg_url": f"/shots/{jpg}" if jpg else None,
                                  "jpg_share_path": f"{SHOT_SHARE}\\{jpg}" if jpg and SHOT_SHARE else None,
                                  "bytes": result.get("bytes"), "jpg_bytes": result.get("jpg_bytes"),
                                  "seconds": result.get("seconds")})


async def shot_file(request):
    name = request.match_info["name"]
    if SHOT_DIR is None or not SHOT_NAME.match(name) or not (SHOT_DIR / name).is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(SHOT_DIR / name, headers={"Cache-Control": "no-cache"})


# Optional sync before a manual rescan, for libraries that are a local COPY of another place (e.g. a NAS mirrored to
# a local disk by a root job). The server only asks: it writes a token to <ATV_SYNC_SPOOL>/request; the site's own
# job (root, e.g. a systemd .path unit with PathExists= on that file) reads and deletes the request, copies, and
# writes <ATV_SYNC_STATUS> = {"token": .., "state": "waiting|running|done|failed", "changes": N, "message": ".."}.
# Both unset (the default): no sync, Rescan scans the folders as they are.
SYNC_SPOOL = os.environ.get("ATV_SYNC_SPOOL", "")
SYNC_STATUS = os.environ.get("ATV_SYNC_STATUS", "")
SYNC_START_WAIT = float(os.environ.get("ATV_SYNC_START_WAIT") or 20)  # no answer from the job by then: give up
SYNC_TIMEOUT = float(os.environ.get("ATV_SYNC_TIMEOUT") or 1800)  # a first big copy can take long
SYNC_LOCK = asyncio.Lock()


def read_sync_status():
    try:
        st = json.loads(Path(SYNC_STATUS).read_text())
        return st if isinstance(st, dict) else None
    except (OSError, ValueError):
        return None


async def sync_library():
    """Ask the site's sync job to refresh the library folders and wait for it. None when no sync is configured,
    else {"ok": bool, "changes": int, "error": str}. Concurrent callers share one run after the running one."""
    if not (SYNC_SPOOL and SYNC_STATUS):
        return None
    async with SYNC_LOCK:
        token = secrets.token_hex(8)
        request_file = Path(SYNC_SPOOL) / "request"
        try:
            os.makedirs(SYNC_SPOOL, mode=0o755, exist_ok=True)
            tmp = Path(SYNC_SPOOL) / ".request.tmp"
            tmp.write_text(token)
            os.replace(tmp, request_file)
        except OSError as e:
            log.warning("sync: cannot write the request: %s", e)
            return {"ok": False, "changes": 0, "error": f"cannot ask for a sync ({e.strerror or e})"}
        log.info("sync: requested (%s)", token)
        t0, answered = time.monotonic(), False
        while True:
            await asyncio.sleep(0.5)
            st = read_sync_status()
            if st and st.get("token") == token:
                answered = True
                if st.get("state") in ("done", "failed"):
                    ok = st.get("state") == "done"
                    res = {"ok": ok, "changes": int(st.get("changes") or 0),
                           "error": "" if ok else str(st.get("message") or "sync failed")[:300]}
                    log.info("sync: %s after %.1f s", res, time.monotonic() - t0)
                    return res
            waited = time.monotonic() - t0
            if not answered and waited > SYNC_START_WAIT:
                request_file.unlink(missing_ok=True)
                log.warning("sync: no answer from the sync job after %.0f s", waited)
                return {"ok": False, "changes": 0, "error": "the sync job did not answer"}
            if waited > SYNC_TIMEOUT:
                log.warning("sync: still running after %.0f s, scanning what is there", waited)
                return {"ok": False, "changes": 0, "error": f"sync still running after {int(waited // 60)} min"}


async def sync_then_scan(force=False):
    await sync_library()
    await run_scan(force=force, wait=True)


async def api_rescan(request):
    """Default: start a scan in the background. ?wait=1 (web remote ⟳ Rescan button): run it now
    (waiting for a running one first) and return what changed, with the titles of new items.
    With a sync configured (ATV_SYNC_SPOOL/STATUS) both first refresh the library copy; ?sync=0 skips that
    (the sync job's own rescan request after a scheduled copy)."""
    force = request.query.get("full") == "1"
    do_sync = request.query.get("sync") != "0"
    if request.query.get("wait") != "1":
        if do_sync and SYNC_SPOOL and SYNC_STATUS:
            if not SYNC_LOCK.locked():
                asyncio.create_task(sync_then_scan(force=force))
        elif not SCANNING:
            asyncio.create_task(run_scan(force=force))
        return web.json_response({"scanning": True})
    before = {i: it["hidden"] for i, it in LIB.items()}
    sync = await sync_library() if do_sync else None
    await run_scan(force=force, wait=True)
    added = [LIB[i] for i in LIB if i not in before]
    removed = sum(1 for i in before if i not in LIB)
    visible = [it for it in added if not it["hidden"]]
    return web.json_response({
        "ok": True, "added": len(added), "added_visible": len(visible), "removed": removed,
        "renamed": len(LAST_SCAN.get("renamed_ids") or []), "updated": LAST_SCAN.get("updated", 0),
        "items": len(LIB), "seconds": LAST_SCAN.get("seconds"), "sync": sync,
        "new": [" - ".join(x for x in (it.get("artist"), it["title"]) if x) for it in visible[:10]],
    })


def item_path(it):
    """A folder removed in the settings a moment ago: no path (treated as a missing file until the rescan)."""
    return os.path.join(ROOTS.get(it["root"], "/nonexistent-library-folder"), it["relpath"])


AUDIO_LOCKS: dict[int, asyncio.Lock] = {}
# Video keyframe times per item (seconds), computed once per file version with ffprobe; the iPhone app uses them to
# cover the picture until the next keyframe after its picture track comes back mid-stream (else it is blocky).
KEYFRAMES: dict[int, tuple[float, list]] = {}
KEYFRAME_SEM = asyncio.Semaphore(1)  # one ffprobe at a time on the small CT
# Heavy ffmpeg/ffprobe jobs (audio copies, keyframe index, thumbnails) share ATV_FFMPEG_JOBS slots (default 2), and
# thumbnails take at most ONE of them, so a song start never waits behind a page full of thumbnails. 2026-11-05:
# unlimited thumbnail frame grabs (4K decode, ~450 MB each) ran the 2 GB server VM out of memory twice.
FFMPEG_JOBS = asyncio.Semaphore(max(1, int(os.environ.get("ATV_FFMPEG_JOBS") or 2)))
ART_SEM = asyncio.Semaphore(1)


def video_keyframes(path):
    """Presentation times (s) of the first video stream's keyframes, sorted. Reads the packet index only, no decoding."""
    res = subprocess.run(
        [*scanner.LOW_PRIORITY, "ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=300,
    )
    times = []
    for line in res.stdout.splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                times.append(round(float(parts[0]), 3))
            except ValueError:
                pass
    return sorted(set(times))


def make_audio_only(it, out):
    """Copy the audio tracks of a music video into a .mka (no re-encoding, a few seconds). The remote
    (mobile data) setting "audio only" streams this instead of the 4K video. Track order is kept, so the
    app's audio ordinal still points at the right track."""
    tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp.mka")
    res = subprocess.run(
        [*scanner.LOW_PRIORITY, "ffmpeg", "-v", "error", "-y", "-i", item_path(it), "-map", "0:a", "-c:a", "copy", "-f", "matroska", str(tmp)],
        capture_output=True, timeout=900,
    )
    if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        log.warning("audio-only copy of %s failed: %s", it["id"], res.stderr.decode("utf-8", "replace")[-200:])
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out)
    return True


# ---------------------------------------------------------------- offline downloads (iPhone app)
# /media/<id>?audio=best: the item's OWN audio, never another version of its group (a group mixes different recordings:
# studio song, live videos, covers by other singers) and never transcoded: a song's original file, a video's default
# audio track (the best one in this library by the owner's default-track rule) as a stream copy (the main copy the
# atv-audio sink uses). /api/offline/<collection> lists what that serves for a whole list.

AUDIO_INFO: dict[int, tuple] = {}  # item id -> (mtime, audio_ord, info) from the audio_probe table / ffprobe
MAIN_LOCKS: dict[int, asyncio.Lock] = {}


def probe_audio(it):
    """codec, bit depth (lossless only), sample rate and bit rate of the default audio track."""
    res = subprocess.run(
        [*scanner.LOW_PRIORITY, "ffprobe", "-v", "error", "-select_streams", f"a:{it.get('audio_ord') or 0}", "-show_entries",
         "stream=codec_name,bits_per_raw_sample,bits_per_sample,sample_rate,bit_rate:stream_tags=BPS:format=bit_rate",
         "-of", "json", item_path(it)],
        capture_output=True, text=True, timeout=60,
    )
    data = json.loads(res.stdout or "{}")
    stream = (data.get("streams") or [{}])[0]

    def num(*values):
        for v in values:
            try:
                n = int(float(v))
            except (TypeError, ValueError):
                continue
            if n > 0:
                return n
        return None

    tags = {k.upper(): v for k, v in (stream.get("tags") or {}).items()}
    bitrate = num(stream.get("bit_rate"), tags.get("BPS"),
                  (data.get("format") or {}).get("bit_rate") if it["kind"] == "audio" else None)
    return {"codec": stream.get("codec_name") or it.get("acodec") or it.get("codec"),
            "bits": num(stream.get("bits_per_raw_sample"), stream.get("bits_per_sample")),
            "rate": num(stream.get("sample_rate")), "bitrate": bitrate or num(it.get("bitrate"))}


def audio_info(it):
    """Probe result for the item's default audio track: memory, then library.db, then ffprobe (stored)."""
    key = (it["mtime"], it.get("audio_ord"))
    hit = AUDIO_INFO.get(it["id"])
    if hit and hit[:2] == key:
        return hit[2]
    info = None
    try:
        con = sqlite3.connect(DB)
        row = con.execute("SELECT mtime, audio_ord, codec, bits, rate, bitrate FROM audio_probe WHERE item_id = ?",
                          (it["id"],)).fetchone()
        if row and abs(row[0] - it["mtime"]) < 1 and row[1] == it.get("audio_ord"):
            info = {"codec": row[2], "bits": row[3], "rate": row[4], "bitrate": row[5]}
        else:
            try:
                info = probe_audio(it)
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                log.warning("audio probe of %s: %s", it["id"], e)
                info = {"codec": it.get("acodec") or it.get("codec"), "bits": None, "rate": None,
                        "bitrate": it.get("bitrate")}
            else:
                con.execute("INSERT OR REPLACE INTO audio_probe (item_id, mtime, audio_ord, codec, bits, rate, bitrate)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?)", (it["id"], it["mtime"], it.get("audio_ord"), info["codec"],
                                                              info["bits"], info["rate"], info["bitrate"]))
                con.commit()
        con.close()
    except sqlite3.Error as e:
        log.warning("audio probe cache: %s", e)
        info = info or probe_audio(it)
    AUDIO_INFO[it["id"]] = key + (info,)
    return info


def has_audio(it):
    return it["kind"] == "audio" or it.get("acodec") != ""  # "" = a video without an audio track


def probe_all(items):
    """Executor: probe results for these item dicts (snapshots; never reads LIB)."""
    return {it["id"]: audio_info(it) for it in items}


async def probe(items):
    unique = list({it["id"]: it for it in items}.values())
    if not unique:
        return {}
    return await asyncio.get_running_loop().run_in_executor(None, probe_all, unique)


def audio_format(it, info):
    codec = (info or {}).get("codec") or it.get("acodec") or it.get("codec") or "?"
    bits, rate = (info or {}).get("bits"), (info or {}).get("rate")
    if bits and rate and it.get("lossless"):
        return f"{codec} {bits}/{rate}"
    return f"{codec} {rate}" if rate else codec


def offline_rev(it):
    """Changes when the served file changes (rescan: new mtime, new default track)."""
    return f"{it['id']}:{int(it['mtime'])}:{it.get('audio_ord') or 0}"


def offline_entry(entry_id, src, info):
    if src["kind"] == "audio":
        size, exact = src["size"], True
    elif main_copy_fresh(src):
        size, exact = main_copy_path(src["id"]).stat().st_size, True
    else:  # estimated until the copy exists
        rate = (info or {}).get("bitrate") or 0
        size, exact = (int(rate * (src.get("duration") or 0) / 8) or None), False
    return {"id": entry_id, "source": src["id"], "rev": offline_rev(src), "size": size, "size_exact": exact,
            "format": audio_format(src, info) if info else None, "item": full(src)}


async def offline_list(name, playlist=None):
    """LIB / VERSIONS are read on the event loop only; the executor probes snapshots of the items."""
    if name == "playlist":
        pl = PLAYLISTS.get(playlist)
        if pl is None:
            return None
        title = pl["name"]
    elif name in AUTO_NAMES:
        title = dict(AUTO_LISTS)[name]
    else:
        return None
    rows = [it for it in collection(name, playlist=playlist) if has_audio(it)]
    infos = await probe(rows)  # format label, and the size estimate of a video without its copy yet (cached in the DB)
    entries = [offline_entry(it["id"], it, infos.get(it["id"])) for it in rows]
    stamp = hashlib.sha1(json.dumps([title] + [(e["id"], e["rev"]) for e in entries]).encode()).hexdigest()[:16]
    return {"collection": name, "playlist": playlist, "name": title, "stamp": stamp, "items": entries,
            "size": sum(e["size"] or 0 for e in entries)}


async def api_offline(request):
    """A list for the iPhone's offline downloads: each entry with the id ?audio=best serves (source = the entry), rev, size
    (exact, or estimated from the bit rate until a video's copy exists) and item; stamp changes with the list."""
    try:
        playlist = int(request.query["playlist"]) if "playlist" in request.query else None
    except ValueError:
        raise web.HTTPBadRequest(text="bad playlist id")
    out = await offline_list(request.match_info["name"], playlist)
    if out is None:
        raise web.HTTPNotFound(text="no such list")
    resp = web.json_response(out)
    resp.enable_compression()
    return resp


async def media_best(it):
    if not has_audio(it):
        raise web.HTTPNotFound(text="no audio track")
    src, src_id = it, it["id"]  # the item itself (a snapshot: a rescan meanwhile does not change it under us)
    info = (await probe([src]))[src_id]
    headers = {"X-Audio-Source": str(src_id), "X-Audio-Format": audio_format(src, info)}
    if src["kind"] == "audio":
        path = item_path(src)
        if not os.path.isfile(path):
            raise web.HTTPNotFound()
        headers["Content-Type"] = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return web.FileResponse(path, chunk_size=512 * 1024, headers=headers)
    out = main_copy_path(src_id)
    if not main_copy_fresh(src):  # build it and wait; never the video file
        if not os.path.isfile(item_path(src)):
            raise web.HTTPNotFound()
        async with MAIN_LOCKS.setdefault(src_id, asyncio.Lock()):  # shared with copy_worker: built once
            if not main_copy_fresh(src):
                started = time.time()
                async with FFMPEG_JOBS:
                    ok = await asyncio.get_running_loop().run_in_executor(None, make_main_copy, src, out)
                if not ok:
                    COPY_FAILED[src_id] = src["mtime"]
                    raise web.HTTPServiceUnavailable(text="audio copy failed")
                log.info("main audio copy %s in %.1f s for a download ('%s')", src_id, time.time() - started,
                         src["title"])
        AUDIO_COPIES.add(src_id)
        await audio_cache_check(extra={src_id})
        await push_copies()
    mark_used(out)
    headers["Content-Type"] = "audio/x-matroska"
    return web.FileResponse(out, chunk_size=512 * 1024, headers=headers)


async def media(request):
    it = LIB.get(int(request.match_info["id"]))
    if not it:
        raise web.HTTPNotFound()
    path = item_path(it)
    if not os.path.isfile(path):
        log.warning("media %s: file missing (%s), rescanning", it["id"], it["relpath"])
        asyncio.create_task(run_scan())
        raise web.HTTPNotFound()
    if request.query.get("audio") == "best":  # offline download (iPhone): audio only, best version of the group
        return await media_best(it)
    if request.query.get("web") == "1" and web_needs_copy(it):  # a browser (This browser): WavPack / ALAC as FLAC
        if await ensure_web_copy(it):
            return web.FileResponse(web_copy_path(it["id"]), chunk_size=512 * 1024,
                                    headers={"Content-Type": "audio/flac", "X-Web-Copy": "flac"})
        raise web.HTTPServiceUnavailable(text="browser copy failed")
    if request.query.get("audio") == "main":  # the sink: only the track the TV plays
        variant = request.query.get("v")
        if it["kind"] == "video" and variant not in ("copy", "orig"):
            # Redirect to a fixed variant, so an open stream's later Range requests never switch files when the
            # copy appears. Cacheable: ffmpeg re-requests the first URL on every seek unless the redirect is cached.
            variant = "copy" if main_copy_fresh(it) else "orig"
            if variant == "orig":  # no waiting: the original now (the sink picks the track), the copy later
                queue_copies([it["id"]], front=True)
            raise web.HTTPFound(f"/media/{it['id']}?audio=main&v={variant}",
                                headers={"Cache-Control": "private, max-age=86400",
                                         "X-Audio-Copy": "main" if variant == "copy" else "original"})
        if it["kind"] == "video" and variant == "copy":
            if not main_copy_path(it["id"]).is_file():
                raise web.HTTPNotFound()
            mark_used(main_copy_path(it["id"]))
            return web.FileResponse(main_copy_path(it["id"]), chunk_size=512 * 1024,
                                    headers={"Content-Type": "audio/x-matroska", "X-Audio-Copy": "main"})
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return web.FileResponse(path, chunk_size=512 * 1024, headers={"Content-Type": ctype, "X-Audio-Copy": "original"})
    if request.query.get("audio") == "1" and it["kind"] == "video":
        out = AUDIO_DIR / f"{it['id']}.mka"
        fresh = lambda: out.exists() and out.stat().st_mtime >= it["mtime"]  # noqa: E731
        if not fresh():
            async with AUDIO_LOCKS.setdefault(it["id"], asyncio.Lock()):  # concurrent requests: copy once
                if not fresh():
                    async with FFMPEG_JOBS:
                        await asyncio.get_running_loop().run_in_executor(None, make_audio_only, it, out)
                    if fresh():
                        await audio_cache_check(extra={it["id"]})
        if fresh():
            mark_used(out)
            return web.FileResponse(out, chunk_size=512 * 1024, headers={"Content-Type": "audio/x-matroska"})
        # copy failed: fall through and serve the original file
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return web.FileResponse(path, chunk_size=512 * 1024, headers={"Content-Type": ctype})


def video_art(path):
    """The best picture stored inside a video file (see scanner.video_pictures), or None. A picture Pillow cannot read
    is skipped, so the next one (or the frame grab) is used."""
    from PIL import Image
    try:
        pictures = scanner.video_pictures(path)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        log.warning("art: cannot list pictures in %s: %s", path, e)
        return None
    for kind, index, name in pictures:
        try:
            data = scanner.video_picture_bytes(path, kind, index)
            if data:
                Image.open(BytesIO(data)).verify()
                return data
        except Exception as e:  # noqa: BLE001 - a broken picture must not break the thumbnail
            log.info("art: picture %s (%s %s) in %s unusable: %s", index, kind, name, path, e)
    return None


def make_art(it, out):
    """Write a <=800 px JPEG for the item to out. Returns True if art exists."""
    from PIL import Image
    path = item_path(it)
    data = None
    if it["kind"] == "audio":
        data = scanner.embedded_art(path)
        if data is None:
            fa = scanner.folder_art(os.path.dirname(path))
            if fa:
                data = Path(fa).read_bytes()
    else:
        data = video_art(path)
        if data is None:
            # No picture inside the file: one frame at 25 % (max 30 s). -noaccurate_seek decodes only the keyframe
            # there instead of every frame up to t; -threads 2 keeps a 4K decode's frame buffers small.
            t = min(30.0, (it.get("duration") or 0) * 0.25)
            res = subprocess.run(
                [*scanner.LOW_PRIORITY, "ffmpeg", "-v", "error", "-threads", "2", "-noaccurate_seek", "-ss", f"{t:.1f}",
                 "-i", path, "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=800:-2", "-f", "image2", "-c:v", "mjpeg",
                 "pipe:1"],
                capture_output=True, timeout=120,
            )
            data = res.stdout or None
    if not data:
        out.with_suffix(".none").touch()
        return False
    img = Image.open(BytesIO(data)).convert("RGB")
    img.thumbnail((800, 800))
    tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    img.save(tmp, "JPEG", quality=85)
    tmp.replace(out)
    return True


# Thumbnail cache file names carry a version: v2 (2026-11-05) prefers the pictures stored inside video files over a
# frame grab, so every older thumbnail (an unversioned <id>.jpg / <id>.none) is made again once.
ART_TAG = "v2"


def art_path(item_id):
    return CACHE / "art" / f"{item_id}.{ART_TAG}.jpg"


def drop_old_art():
    for f in (CACHE / "art").iterdir():
        if f.is_file() and f".{ART_TAG}." not in f.name:
            f.unlink(missing_ok=True)


ART_SIZES = (160, 320, 480, 640)  # ?s=<px>: the next size up of these (LTVPlayer's cards / posters / row thumbs)


def make_art_size(full, out, px):
    """A smaller copy (longest side px) of the full thumbnail: the TV decodes and uploads far less than an 800 px JPEG
    for a 280 px card."""
    from PIL import Image
    with Image.open(full) as img:
        img = img.convert("RGB")
        img.thumbnail((px, px))
        tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp")
        img.save(tmp, "JPEG", quality=85)
    tmp.replace(out)


async def art(request):
    it = LIB.get(int(request.match_info["id"]))
    if not it:
        raise web.HTTPNotFound()
    out = art_path(it["id"])
    none_marker = out.with_suffix(".none")
    fresh = lambda p: p.exists() and p.stat().st_mtime >= it["mtime"]  # noqa: E731
    try:
        want = int(request.query.get("s") or 0)
    except ValueError:
        want = 0
    px = next((n for n in ART_SIZES if n >= want), None) if want > 0 else None  # above 640: the full one
    lock = ART_LOCKS.setdefault(it["id"], asyncio.Lock())
    async with lock:  # concurrent requests for the same item: generate once
        if fresh(none_marker):
            raise web.HTTPNotFound()
        if not fresh(out):
            async with ART_SEM, FFMPEG_JOBS:
                ok = await asyncio.get_running_loop().run_in_executor(None, make_art, it, out)
            if not ok:
                raise web.HTTPNotFound()
        if px is not None:
            small = out.with_name(f"{it['id']}.{ART_TAG}.s{px}.jpg")
            if not (small.exists() and small.stat().st_mtime >= out.stat().st_mtime):
                await asyncio.get_running_loop().run_in_executor(None, make_art_size, out, small, px)
            out = small
    # no-cache = clients keep a copy but revalidate it: a changed picture (cover embedded later, new file) shows at once,
    # an unchanged one costs a 304 (FileResponse answers If-None-Match / If-Modified-Since from the cached file).
    return web.FileResponse(out, headers={"Cache-Control": "no-cache"})


SCAN_LOCK = asyncio.Lock()


LOUDNESS_TASK = None


def _loudness_result(item_id, lufs, tpeak):
    it = LIB.get(item_id)
    if it is not None:
        it["lufs"], it["tpeak"] = lufs, tpeak


async def run_loudness():
    """Measure loudness of files that have no value yet, in the background (low priority). The apps
    get the values with the next queue/library push."""
    global LOUDNESS_TASK
    if LOUDNESS_TASK is not None and not LOUDNESS_TASK.done():
        return
    async def job():
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, loudness.run, DB, dict(ROOTS), _loudness_result)
        except Exception:
            log.exception("loudness job failed")
    LOUDNESS_TASK = asyncio.create_task(job())


LYRICS_TASK = None


def _lyrics_result(item_id, lvl):
    it = LIB.get(item_id)
    if it is not None:
        it["lyr"] = lvl


async def run_lyrics():
    """Read the embedded lyrics of files that have not been looked at yet (fast: tags + one ffmpeg per video)."""
    global LYRICS_TASK
    if LYRICS_TASK is not None and not LYRICS_TASK.done():
        return

    async def job():
        try:
            await asyncio.get_running_loop().run_in_executor(None, lyrics.run, DB, dict(ROOTS), _lyrics_result)
        except Exception:
            log.exception("lyrics job failed")
    LYRICS_TASK = asyncio.create_task(job())


async def api_keyframes(request):
    """{"id", "times": [s, ...]} = video keyframe times of one item (empty for songs). Cached per file mtime."""
    it = LIB.get(int(request.match_info["id"]))
    if not it:
        raise web.HTTPNotFound(text="no such item")
    times = []
    if it["kind"] == "video":
        cached = KEYFRAMES.get(it["id"])
        if cached and cached[0] == it["mtime"]:
            times = cached[1]
        else:
            path = item_path(it)
            if not os.path.isfile(path):
                raise web.HTTPNotFound(text="file missing")
            async with KEYFRAME_SEM:
                cached = KEYFRAMES.get(it["id"])
                if cached and cached[0] == it["mtime"]:
                    times = cached[1]
                else:
                    started = time.time()
                    try:
                        async with FFMPEG_JOBS:
                            times = await asyncio.get_running_loop().run_in_executor(None, video_keyframes, path)
                    except (subprocess.SubprocessError, OSError) as e:
                        log.warning("keyframes %s: %s", it["id"], e)
                        raise web.HTTPServiceUnavailable(text="keyframe index failed")
                    KEYFRAMES[it["id"]] = (it["mtime"], times)
                    log.info("keyframes %s: %d in %.1f s ('%s')", it["id"], len(times), time.time() - started, it["title"])
    resp = web.json_response({"id": it["id"], "times": times})
    resp.enable_compression()
    return resp


async def api_lyrics(request):
    """Embedded lyrics of one item: {"id", "lyr": 0|1|2, "tracks": [{ord, lang, title, is_default, forced,
    synced, cues: [{s, e, t}]}]}. Extracted on demand when the background job has not reached the file yet."""
    item_id = int(request.match_info["id"])
    found = await asyncio.get_running_loop().run_in_executor(None, lyrics.get_or_extract, DB, dict(ROOTS), item_id)
    if found is None:
        raise web.HTTPNotFound(text="no such item")
    lvl, data = found
    _lyrics_result(item_id, lvl)
    resp = web.json_response({"id": item_id, "lyr": lvl, "tracks": data["tracks"]})
    resp.headers["Cache-Control"] = "no-cache"
    resp.enable_compression()
    return resp


async def api_lyrics_status(request):
    counts = await asyncio.get_running_loop().run_in_executor(None, lyrics.counts, DB)
    counts["running"] = LYRICS_TASK is not None and not LYRICS_TASK.done()
    return web.json_response(counts)


async def api_audio_copies(request):
    """GET: progress. POST: build every missing main audio copy in the background (409 while that job runs)."""
    if request.method == "POST":
        if COPY_JOB["running"]:
            return web.json_response({"running": True}, status=409)
        ids = [it["id"] for it in copy_candidates() if it["id"] not in AUDIO_COPIES]
        for i in ids:
            COPY_FAILED.pop(i, None)  # the button retries failed ones
        COPY_JOB.update(running=bool(ids), done=0, total=len(ids), ids=set(ids))
        log.info("audio copies: job started, %d missing", len(ids))
        queue_copies(ids)
        await push_copies(force=True)
    return web.json_response(copies_status())


async def api_loudness(request):
    counts = await asyncio.get_running_loop().run_in_executor(None, loudness.counts, DB)
    counts["running"] = LOUDNESS_TASK is not None and not LOUDNESS_TASK.done()
    return web.json_response(counts)


async def run_scan(force=False, wait=False):
    """wait=False: skip if a scan is already running. wait=True: wait for it, then scan again
    (unchanged files are skipped, a rescan takes well under a second)."""
    global SCANNING
    if SCAN_LOCK.locked() and not wait:
        return
    async with SCAN_LOCK:
        SCANNING = True
        await broadcast_all()
        try:
            stats = await asyncio.get_running_loop().run_in_executor(
                None, scanner.scan, DB, dict(ROOTS), force, settings_mod.skip_matcher(SETTINGS.skip))
            log.info("scan done: %s", stats)
            for item_id in stats.get("renamed_ids", []):  # art is cached by id; the file changed
                for stale in (*(CACHE / "art").glob(f"{item_id}.*"), *AUDIO_DIR.glob(f"{item_id}.*")):
                    stale.unlink(missing_ok=True)
            load_library()
            load_audio_copies()  # stale / removed copies drop out of the badge set
            for s in SESSIONS.values():
                s.prune()
                s.save()
            await audio_cache_check()  # copies of removed files, and the size limit
        except Exception:
            log.exception("scan failed")
        finally:
            SCANNING = False
            await broadcast_all()
    await run_lyrics()
    await run_loudness()

# ---------------------------------------------------------------- settings, status, backup (web remote: Settings)
# Every change below is open on the home network; with an admin password set (optional, Settings -> Password) it needs
# an unlocked browser (cookie with a server-side token). Playback, queues and playlists never need it.

APP_REF: dict = {}
RESCAN_WAKE = asyncio.Event()
ADMIN_COOKIE = "atv_admin"


def server_name():
    return SETTINGS.server_name(socket.gethostname().split(".")[0])


def admin_ok(request):
    return SETTINGS.authorized(request.cookies.get(ADMIN_COOKIE))


def need_admin(request):
    if not admin_ok(request):
        raise web.HTTPForbidden(text="locked: enter the admin password in Settings")


def settings_error(e):
    return web.HTTPBadRequest(text=str(e))


def apply_roots():
    """settings.json -> ROOTS / ROOT_NAMES (in place: the scanner, loudness and lyrics workers hold these dicts)."""
    ROOTS.clear()
    ROOTS.update(SETTINGS.roots())
    ROOT_NAMES.clear()
    ROOT_NAMES.update(SETTINGS.root_names())


def root_usage():
    """Per root key: items, how many playlist entries and hearts point at them (what removing it would affect)."""
    by_root: dict = {}
    for it in LIB.values():
        by_root.setdefault(it["root"], set()).add(it["id"])
    out = {}
    for key in set(ROOTS) | set(by_root):
        ids = by_root.get(key, set())
        out[key] = {"items": len(ids),
                    "playlist_entries": sum(1 for pl in PLAYLISTS.values() for i in pl["items"] if i in ids),
                    "loved": sum(1 for i in LOVED if i in ids)}
    return out


def settings_view(request):
    v = SETTINGS.public()
    usage = root_usage()
    for r in v["roots"]:
        r.update(usage.get(r["key"], {"items": 0, "playlist_entries": 0, "loved": 0}))
        r["online"] = os.path.isdir(r["path"])
    v.update({"unlocked": admin_ok(request), "server_name_default": socket.gethostname().split(".")[0],
              "next_rescan": settings_mod.next_rescan(SETTINGS.rescan, LAST_SCAN.get("finished_at")),
              "scanning": SCANNING})
    v["shares"], v["mount_helper"] = shares_view()
    return v


def shares_view():
    """Each network share with its mount state and the library folders on it; and whether a mount helper runs."""
    status = shares_mod.read_status()
    out = []
    for s in SETTINGS.shares():
        out.append({**s, **shares_mod.share_state(status, s["key"]), "mount": shares_mod.mount_point(s["key"]),
                    "roots": [r["key"] for r in SETTINGS.data["roots"]
                              if shares_mod.share_of_path(r["path"]) == s["key"]]})
    return out, status is not None


async def wait_share(key, since, timeout=35.0):
    """The helper's report on one share written after `since` (mounted / failed), or None after `timeout`."""
    end = time.time() + timeout
    while time.time() < end:
        status = shares_mod.read_status()
        if status is not None and float(status.get("at") or 0) >= since:
            s = (status.get("shares") or {}).get(key)
            if isinstance(s, dict) and s.get("state") in ("mounted", "failed"):
                return s
        await asyncio.sleep(0.4)
    return None


def publish_shares(secrets=None):
    SPOOL.publish(SETTINGS.shares(), secrets)
    return time.time() - 0.01


def share_roots(key):
    return [r for r in SETTINGS.data["roots"] if shares_mod.share_of_path(r["path"]) == key]


async def api_settings_share_add(request):
    """Mount a network share and add it (or a folder in it) to the library in one step."""
    need_admin(request)
    body = await _json_body(request)
    try:
        spec = shares_mod.clean_share(body)
        sub = shares_mod.clean_subpath(body.get("path"))
    except shares_mod.ShareError as e:
        raise settings_error(e)
    if shares_mod.read_status() is None:
        raise web.HTTPBadRequest(text="this server cannot mount network shares: the mount helper (atv-mountd) is not "
                                      "installed here (an unprivileged container cannot mount them at all)")
    password = str(body.get("password") or "")
    same = next((s for s in SETTINGS.shares() if s["server"].lower() == spec["server"].lower()
                 and s["share"].lower() == spec["share"].lower()), None)
    new = same is None
    key = SETTINGS.add_share(spec, body.get("share_name") or spec["share"]) if new else same["key"]
    if not new and password:
        SETTINGS.update_share(key, spec)
    since = publish_shares({key: password} if (new or password) else None)
    res = await wait_share(key, since)
    if not res or res.get("state") != "mounted":
        if new:
            SETTINGS.remove_share(key)
            publish_shares()
        msg = (res or {}).get("error") or "no answer from the mount helper within 35 s"
        log.warning("settings: share //%s/%s did not mount: %s", spec["server"], spec["share"], msg)
        raise web.HTTPBadRequest(text=f"could not mount //{spec['server']}/{spec['share']}: {msg}")
    target = os.path.join(shares_mod.mount_point(key), sub) if sub else shares_mod.mount_point(key)
    name = str(body.get("name") or "").strip() or (sub.rsplit("/", 1)[-1] if sub else spec["share"])
    try:
        root_key = SETTINGS.add_root(target, name, share=key)
    except settings_mod.SettingsError as e:
        if new and not share_roots(key):
            SETTINGS.remove_share(key)
            publish_shares()
        raise settings_error(e)
    log.info("settings: share //%s/%s mounted at %s, library folder %s added (%s)", spec["server"], spec["share"],
             shares_mod.mount_point(key), root_key, target)
    await library_changed(wait=False)
    return web.json_response(settings_view(request))


async def api_settings_share_update(request):
    """New user name / password / SMB version for a share (e.g. the NAS password changed)."""
    need_admin(request)
    key = request.match_info["key"]
    old = SETTINGS.share(key)
    if old is None:
        raise web.HTTPNotFound(text="no such network share")
    body = await _json_body(request)
    try:
        spec = shares_mod.clean_share({**old, **{k: body[k] for k in ("username", "domain", "vers") if k in body}})
    except shares_mod.ShareError as e:
        raise settings_error(e)
    SETTINGS.update_share(key, spec)
    password = body.get("password")
    since = publish_shares({key: str(password)} if password is not None else None)
    res = await wait_share(key, since)
    log.info("settings: share %s updated -> %s", key, (res or {}).get("state", "no answer"))
    if not res or res.get("state") != "mounted":
        raise web.HTTPBadRequest(text=f"saved, but the share does not mount: "
                                      f"{(res or {}).get('error') or 'no answer from the mount helper'}")
    await library_changed(wait=False)
    return web.json_response(settings_view(request))


async def api_settings_share_delete(request):
    need_admin(request)
    key = request.match_info["key"]
    used = share_roots(key)
    if used:
        raise web.HTTPBadRequest(text="remove its library folder first: " + ", ".join(r.get("name") or r["key"]
                                                                                    for r in used))
    try:
        SETTINGS.remove_share(key)
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    publish_shares()
    log.info("settings: share %s removed", key)
    return web.json_response(settings_view(request))


async def api_settings(request):
    return web.json_response(settings_view(request))


async def api_settings_unlock(request):
    body = await _json_body(request)
    token = SETTINGS.unlock(str(body.get("password") or ""))
    if token is None:
        await asyncio.sleep(1.0)  # slows down guessing
        log.warning("settings: wrong admin password from %s", request.remote)
        raise web.HTTPForbidden(text="wrong password")
    resp = web.json_response({"ok": True})
    resp.set_cookie(ADMIN_COOKIE, token, max_age=settings_mod.TOKEN_SECONDS, httponly=True, samesite="Strict",
                    secure=request.secure)
    return resp


async def api_settings_lock(request):
    SETTINGS.tokens.pop(request.cookies.get(ADMIN_COOKIE) or "", None)
    resp = web.json_response({"ok": True})
    resp.del_cookie(ADMIN_COOKIE)
    return resp


async def api_settings_password(request):
    need_admin(request)
    body = await _json_body(request)
    password = str(body.get("password") or "")
    if password and len(password) < 6:
        raise web.HTTPBadRequest(text="at least 6 characters")
    SETTINGS.set_password(password)
    log.info("settings: admin password %s", "set" if password else "removed")
    resp = web.json_response({"ok": True, "admin": SETTINGS.has_password})
    if password:  # this browser stays unlocked
        resp.set_cookie(ADMIN_COOKIE, SETTINGS.unlock(password), max_age=settings_mod.TOKEN_SECONDS, httponly=True,
                        samesite="Strict", secure=request.secure)
    return resp


async def api_settings_browse(request):
    need_admin(request)
    try:
        return web.json_response(SETTINGS.browse(request.query.get("path")))
    except settings_mod.SettingsError as e:
        raise settings_error(e)


async def library_changed(wait):
    """After a library-folder / skip change: rescan (now and waited for, or in the background) and tell every page."""
    apply_roots()
    if wait:
        await run_scan(wait=True)
    else:
        asyncio.create_task(run_scan())
    await broadcast_all()


async def api_settings_root_add(request):
    need_admin(request)
    body = await _json_body(request)
    try:
        key = SETTINGS.add_root(str(body.get("path") or ""), str(body.get("name") or ""))
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    log.info("settings: library folder %s added (%s)", key, ROOTS.get(key) or SETTINGS.roots()[key])
    await library_changed(wait=False)  # a new folder may take minutes to read: in the background
    return web.json_response(settings_view(request))


async def api_settings_root_update(request):
    need_admin(request)
    key = request.match_info["key"]
    body = await _json_body(request)
    old_path = ROOTS.get(key)
    try:
        SETTINGS.update_root(key, body.get("name"), body.get("path"))
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    moved = SETTINGS.roots().get(key) != old_path
    log.info("settings: library folder %s -> name %r, path %s", key, SETTINGS.root_names()[key], SETTINGS.roots()[key])
    await library_changed(wait=moved)
    return web.json_response(settings_view(request))


async def api_settings_root_delete(request):
    need_admin(request)
    key = request.match_info["key"]
    on_share = shares_mod.share_of_path(ROOTS.get(key, ""))
    try:
        SETTINGS.remove_root(key)
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    log.info("settings: library folder %s removed", key)
    await library_changed(wait=True)  # its items go now: no request may still look for its path
    if on_share and SETTINGS.share(on_share) and not share_roots(on_share):  # its share was only there for it
        SETTINGS.remove_share(on_share)
        publish_shares()
        log.info("settings: share %s removed with its last library folder", on_share)
    return web.json_response(settings_view(request))


async def api_settings_skip(request):
    need_admin(request)
    body = await _json_body(request)
    try:
        SETTINGS.set_skip(body.get("skip") if isinstance(body.get("skip"), list) else [])
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    log.info("settings: skip %s", SETTINGS.skip)
    await library_changed(wait=True)
    return web.json_response(settings_view(request))


async def api_settings_rescan(request):
    need_admin(request)
    body = await _json_body(request)
    try:
        SETTINGS.set_rescan({k: body[k] for k in ("mode", "hours", "at") if k in body})
    except settings_mod.SettingsError as e:
        raise settings_error(e)
    log.info("settings: rescan %s", SETTINGS.rescan)
    RESCAN_WAKE.set()
    return web.json_response(settings_view(request))


async def api_settings_server(request):
    need_admin(request)
    body = await _json_body(request)
    SETTINGS.set_server_name(body.get("name"))
    log.info("settings: server name %r", server_name())
    asyncio.create_task(readvertise())
    await broadcast_all()
    return web.json_response(settings_view(request))


async def readvertise():
    app = APP_REF.get("app")
    if app is None or "zeroconf" not in app:
        return
    zc, info = app.pop("zeroconf")
    try:
        await zc.async_unregister_service(info)
        await zc.async_close()
    except Exception:
        log.exception("Bonjour: unregister failed")
    await advertise(app)


async def rescan_loop():
    """The library rescan schedule (Settings -> Library). Replaces the old systemd timer."""
    while True:
        due = settings_mod.next_rescan(SETTINGS.rescan, LAST_SCAN.get("finished_at"))
        RESCAN_WAKE.clear()
        timeout = None if due is None else max(1.0, due - time.time())
        try:
            await asyncio.wait_for(RESCAN_WAKE.wait(), timeout)
            continue  # schedule changed: compute again
        except asyncio.TimeoutError:
            pass
        log.info("scheduled rescan (%s)", SETTINGS.rescan)
        try:
            await run_scan()
        except Exception:
            log.exception("scheduled rescan failed")
        await asyncio.sleep(1.0)


def disk_usage():
    """Fill level of the disk(s) under DATA and CACHE (the fullest one): {path, used_pct, free, total, warn}."""
    seen, worst = set(), None
    for p in (DATA, CACHE):
        try:
            dev = os.stat(p).st_dev
            if dev in seen:
                continue
            seen.add(dev)
            u = shutil.disk_usage(p)
        except OSError:
            continue
        pct = round(100.0 * u.used / (u.used + u.free), 1) if (u.used + u.free) else 0.0  # as df shows it
        if worst is None or pct > worst["used_pct"]:
            worst = {"path": str(p), "used_pct": pct, "free": u.free, "total": u.total}
    if worst is None:
        return {}
    worst["warn"] = worst["used_pct"] >= DISK_WARN
    worst["warn_at"] = DISK_WARN
    return worst


async def disk_loop():
    """Refresh DISK every minute; tell the pages when the warning starts/ends or its percent changes."""
    while True:
        await asyncio.sleep(60)
        try:
            new = await asyncio.get_running_loop().run_in_executor(None, disk_usage)
        except Exception:
            log.exception("disk check failed")
            continue
        old = dict(DISK)
        DISK.clear()
        DISK.update(new)
        if new.get("warn") != old.get("warn") or (new.get("warn") and int(new.get("used_pct", 0))
                                                   != int(old.get("used_pct", 0))):
            if new.get("warn"):
                log.warning("disk %s is %.1f %% full (%.1f GB free)", new["path"], new["used_pct"], new["free"] / 1e9)
            await broadcast_all()


def dir_size(path, pattern="*"):
    n = size = 0
    for f in Path(path).glob(pattern):
        try:
            if f.is_file():
                n += 1
                size += f.stat().st_size
        except OSError:
            pass
    return n, size


async def api_status(request):
    loop = asyncio.get_running_loop()
    loud = await loop.run_in_executor(None, loudness.counts, DB)
    lyr = await loop.run_in_executor(None, lyrics.counts, DB)
    audio_n, audio_b = await loop.run_in_executor(None, dir_size, AUDIO_DIR, "*.mka")
    art_n, art_b = await loop.run_in_executor(None, dir_size, CACHE / "art")
    usage = root_usage()
    visible = [it for it in LIB.values() if not it["hidden"]]
    return web.json_response({
        "version": VERSION, "server_name": server_name(), "started": STARTED, "now": time.time(),
        "items": {"songs": sum(1 for it in visible if it["kind"] == "audio"),
                  "videos": sum(1 for it in visible if it["kind"] == "video"),
                  "hidden": len(LIB) - len(visible)},
        "roots": [{"key": k, "name": ROOT_NAMES.get(k, k), "path": p, "online": os.path.isdir(p),
                   "items": usage.get(k, {}).get("items", 0)} for k, p in ROOTS.items()],
        "scanning": SCANNING, "last_scan": LAST_SCAN, "rescan": SETTINGS.rescan,
        "next_rescan": settings_mod.next_rescan(SETTINGS.rescan, LAST_SCAN.get("finished_at")),
        "cache": {"audio_files": audio_n, "audio_bytes": audio_b, "art_files": art_n, "art_bytes": art_b,
                  "copy_job": bool(COPY_JOB["running"])},
        "loudness": loud, "lyrics": lyr, "playlists": len(PLAYLISTS), "loved": len(LOVED),
        "plays": sum(PLAY_COUNT.values()), "sessions": sessions_summary(), "sink": sink_state("tv"),
        "admin": SETTINGS.has_password, "disk": DISK,
    })


RESTART_CODE = 75  # exit status of a requested restart: the unit's Restart=on-failure starts the server again


def save_all():
    """Write every state file now (they are already written on each change; this is the safety net before an exit)."""
    for s in SESSIONS.values():
        s.save()
    save_history()
    save_playlists()
    if LISTEN is not None:
        LISTEN.commit()
        LISTEN.close()


def restart_now():
    log.warning("restart: exiting with status %d, systemd starts the server again", RESTART_CODE)
    logging.shutdown()
    os._exit(RESTART_CODE)


async def api_restart(request):
    """Settings -> Server -> Restart server. Saves the state, answers, then exits with RESTART_CODE half a second later.
    A direct exit on purpose: the normal aiohttp shutdown waits on open players' websockets and streams (systemd had to
    SIGKILL every stop after 90 s); the state is on disk and child ffmpeg jobs die with the unit's cgroup."""
    need_admin(request)
    log.warning("restart requested from %s", request.remote)
    save_all()
    asyncio.get_running_loop().call_later(0.5, restart_now)
    return web.json_response({"ok": True, "started": STARTED, "version": VERSION})


async def api_cache_clear(request):
    """Delete the audio copies (they are made again when needed). Not while the copy job runs."""
    need_admin(request)
    if COPY_JOB["running"]:
        raise web.HTTPConflict(text="audio copies are being made right now: try again when that is done")
    removed = freed = 0
    for f in list(AUDIO_DIR.glob("*.mka")):
        if f.name.endswith(".tmp.mka"):
            continue
        try:
            freed += f.stat().st_size
            f.unlink()
            removed += 1
        except OSError:
            pass
    load_audio_copies()
    PREFETCHED.clear()
    COPY_FAILED.clear()
    await push_copies(force=True)
    log.info("cache: %d audio copies deleted (%.1f MB)", removed, freed / 1e6)
    return web.json_response({"ok": True, "removed": removed, "freed": freed})


# Backup: playlists, mixes, hearts and the play history in one JSON file. Every id is stored with its file (root + path), so
# a restore onto a rebuilt library (new ids) finds the same files again; entries whose file is gone are left out.
BACKUP_FORMAT = "atv-media-backup"


def backup_mixes():
    """Mixes with each playlist source as its position in the exported playlist list (a restore renumbers playlists)."""
    order = {pl["id"]: n for n, pl in enumerate(sorted(PLAYLISTS.values(), key=lambda p: p["id"]))}
    out = []
    for m in MIXES:
        sources = [({"type": "playlist", "at": order[x["id"]]} if x["type"] == "playlist" else dict(x))
                   for x in m["sources"] if x["type"] == "folder" or x["id"] in order]
        out.append({"name": m["name"], "sources": sources})
    return out


def restore_mixes(rows, n_playlists):
    """Backup's mixes (or none: folders stay, playlist sources go) onto the freshly numbered playlists (1..n)."""
    if not isinstance(rows, list):
        for m in MIXES:
            m["sources"] = [x for x in m["sources"] if x["type"] == "folder"]
        return
    MIXES[:] = default_mixes()
    for n, row in enumerate(rows[:MIX_COUNT]):
        if not isinstance(row, dict):
            continue
        sources = []
        for x in row.get("sources") if isinstance(row.get("sources"), list) else []:
            if isinstance(x, dict) and x.get("type") == "playlist":
                try:
                    at = int(x.get("at"))
                except (TypeError, ValueError):
                    continue
                if 0 <= at < n_playlists:
                    sources.append({"type": "playlist", "id": at + 1})
            else:
                sources.append(x)
        MIXES[n] = {"name": clean_mix_name(row.get("name"), f"Mix {n + 1}"), "sources": clean_mix_sources(sources)}


def backup_data():
    con = listening()
    loved = con.execute("SELECT id, at FROM loved ORDER BY at").fetchall()
    plays = con.execute("SELECT id, at FROM plays ORDER BY at").fetchall()
    ids = {i for i, _ in loved} | {i for i, _ in plays} | {i for pl in PLAYLISTS.values() for i in pl["items"]}
    return {"format": BACKUP_FORMAT, "version": 1, "created": time.time(), "server": server_name(),
            "server_version": VERSION,
            "files": {str(i): [LIB[i]["root"], LIB[i]["relpath"]] for i in sorted(ids) if i in LIB},
            "playlists": [{"name": pl["name"], "items": pl["items"], "created": pl["created"]}
                          for pl in sorted(PLAYLISTS.values(), key=lambda p: p["id"])],
            "loved": [[i, at] for i, at in loved], "plays": [[i, at] for i, at in plays],
            "mixes": backup_mixes(),
            "box_sound": SESSIONS["box"].sound, "mtv_sound": SESSIONS["mtv"].sound, "ltv_sound": SESSIONS["ltv"].sound}


async def api_backup_get(request):
    need_admin(request)
    stamp = time.strftime("%Y%m%d-%H%M")
    return web.json_response(backup_data(), headers={
        "Content-Disposition": f'attachment; filename="atv-media-backup-{stamp}.json"'})


async def api_backup_restore(request):
    """Replaces playlists, hearts and the play history with the backup's (ids mapped through the stored file paths)."""
    global NEXT_PLAYLIST_ID
    need_admin(request)
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text="not a JSON file")
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise web.HTTPBadRequest(text="not an ATV Player backup")
    by_path = {(it["root"], it["relpath"]): i for i, it in LIB.items()}
    rel_count: dict = {}
    for it in LIB.values():
        rel_count[it["relpath"]] = rel_count.get(it["relpath"], 0) + 1
    by_rel = {it["relpath"]: i for i, it in LIB.items() if rel_count[it["relpath"]] == 1}  # another root key
    files = data.get("files") if isinstance(data.get("files"), dict) else {}
    lost: set = set()

    def mapped(old):
        try:
            old = int(old)
        except (TypeError, ValueError):
            return None
        f = files.get(str(old))
        new = None
        if isinstance(f, list) and len(f) == 2:
            new = by_path.get((f[0], f[1]))
            if new is None:
                new = by_rel.get(f[1])
        if new is None:
            lost.add(old)
        return new

    def pairs(rows):
        out = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, list) and len(row) == 2:
                new = mapped(row[0])
                try:
                    at = float(row[1])
                except (TypeError, ValueError):
                    continue
                if new is not None:
                    out.append((new, at))
        return out

    loved = pairs(data.get("loved"))
    plays = pairs(data.get("plays"))
    lists = []
    for pl in data.get("playlists") if isinstance(data.get("playlists"), list) else []:
        if isinstance(pl, dict) and str(pl.get("name") or "").strip():
            items = [n for n in (mapped(i) for i in pl.get("items") or []) if n is not None]
            lists.append((str(pl["name"]).strip()[:120], items, pl.get("created")))
    con = listening()
    with con:
        con.execute("DELETE FROM loved")
        con.executemany("INSERT OR REPLACE INTO loved (id, at) VALUES (?, ?)", loved)
        con.execute("DELETE FROM plays")
        con.executemany("INSERT INTO plays (id, at) VALUES (?, ?)", plays)
    load_listening()
    cutoff = time.time() - HISTORY_DAYS * 86400
    PLAYED.clear()
    for i, at in plays:
        if at > cutoff and at > PLAYED.get(i, 0):
            PLAYED[i] = at
    save_history()
    PLAYLISTS.clear()
    now = time.time()
    for n, (name, items, created) in enumerate(lists, start=1):
        PLAYLISTS[n] = {"id": n, "name": name, "items": items, "created": created or now, "updated": now}
    NEXT_PLAYLIST_ID = len(lists) + 1
    save_playlists()
    restore_mixes(data.get("mixes"), len(lists))
    save_mixes()
    for kind in SERVER_SOUND:  # older backups have no "mtv_sound": that session keeps its settings
        if isinstance(data.get(f"{kind}_sound"), dict):
            SESSIONS[kind].sound = box_sound.clean(data[f"{kind}_sound"])
            SESSIONS[kind].save()
    for s in SESSIONS.values():
        s.source, s.source_items = None, []
    log.info("backup restored: %d playlists, %d hearts, %d plays, %d ids without their file",
             len(lists), len(loved), len(plays), len(lost))
    await playlists_changed()
    await loved_changed()
    return web.json_response({"ok": True, "playlists": len(lists), "loved": len(loved), "plays": len(plays),
                              "missing": len(lost)})


async def tv_sink_codec(s, codec):
    """The Apple TV (or LTVPlayer) asks for the headphones' codec (aptx_hd / aptx_adaptive). The app pauses first and
    resumes once state.sink shows the new codec (the switch cuts the sound for 2-4 s); refused (notice) when that player
    does not hold the headphones or something plays through them."""
    box = SESSIONS["box"]
    why = None
    if codec not in ("aptx_hd", "aptx_adaptive"):
        why = "unknown codec"
    elif SINKS.get("tv") is None:
        why = "atv-audio is not connected"
    elif ABTEST["running"]:
        why = "a blind test is running"
    elif sink_owner() is not s or not route_on(s.kind):
        why = f"the headphones are in use by the {KIND_NAMES[sink_owner().kind]}"
    elif s.playing or (box_local() is None and (box.playing or box.want_play)) or any(mtv_routed(k) and SESSIONS[k].playing for k in TV_SCREENS):
        why = "pause first"
    if why:
        log.info("atv-audio: codec %s from the %s refused: %s", codec, KIND_NAMES[s.kind], why)
        await to_players(s, {"type": "notice", "text": f"Codec not changed: {why}"})
        return
    log.info("atv-audio: set_codec %s (%s)", codec, KIND_NAMES[s.kind])
    await send(SINKS["tv"], {"type": "audio_cmd", "op": "set_codec", "output": codec})


async def api_atv_audio(request):
    """Web remote -> the atv-audio program: sound output and headphones (list / scan / pair / connect / disconnect /
    forget). The program answers with an `audio_info` message, shown in the state's sink.audio."""
    need_admin(request)
    body = await _json_body(request)
    op = body.get("op")
    if op == "set_sink":
        sid = clean_sink_id(body.get("sink"))
        if ABTEST["running"]:
            raise web.HTTPConflict(text="a blind test is running")
        if sid not in SINK_POOL:
            raise web.HTTPBadRequest(text="that atv-audio is not connected")
        log.info("atv-audio: switch to %s (web remote)", sid)
        asyncio.create_task(switch_sink(sid))
        return web.json_response({"ok": True})
    if ABTEST["running"]:
        raise web.HTTPConflict(text="a blind test is running")
    if op not in ("refresh", "set_output", "set_codec", "scan", "pair", "connect", "disconnect", "forget"):
        raise web.HTTPBadRequest(text="unknown op")
    if op == "set_codec":
        if body.get("output") not in ("aptx_hd", "aptx_adaptive"):
            raise web.HTTPBadRequest(text="codec must be aptx_hd or aptx_adaptive")
        box = SESSIONS["box"]
        if tv_owns_output() or (box_local() is None and (box.playing or box.want_play)):   # the switch cuts the sound
            raise web.HTTPConflict(text="Pause first: switching the codec cuts the sound for a few seconds")
    sink = SINKS.get("tv")
    if sink is None:
        raise web.HTTPServiceUnavailable(text="atv-audio is not connected")
    msg = {"type": "audio_cmd", "op": op}
    for k in ("address", "output"):
        if isinstance(body.get(k), str):
            msg[k] = body[k][:200]
    log.info("atv-audio: %s %s", op, msg.get("address") or msg.get("output") or "")
    await send(sink, msg)
    return web.json_response({"ok": True})



MTV_REMOTE_OPS = ("learn", "use", "add", "remove", "delete", "cancel", "skip", "keep", "discard", "label")
MTV_REMOTE_NO_NAME = ("cancel", "skip", "keep", "discard")


async def api_mtv_remote(request):
    """Web remote -> the TV Player: remote profiles of its Flirc receiver (learn a new one, use only one / add / remove one of several in use together, delete, cancel, skip a function, keep / discard after a failed test, name a function's button).
    The player answers through its `output` message (state.output.remote)."""
    need_admin(request)
    body = await _json_body(request)
    op = body.get("op")
    if op not in MTV_REMOTE_OPS:
        raise web.HTTPBadRequest(text="unknown op")
    name = body.get("name")
    if op not in MTV_REMOTE_NO_NAME and not (isinstance(name, str) and 0 < len(name.strip()) <= 60):
        raise web.HTTPBadRequest(text="a profile name is needed")
    extra = {}
    if op == "label":   # a button name for one function of a saved profile ("" removes it)
        fn, text = body.get("function"), body.get("text", "")
        if not (isinstance(fn, str) and 0 < len(fn) <= 20) or not isinstance(text, str) or len(text) > 200:
            raise web.HTTPBadRequest(text="a function and a text are needed")
        extra = {"function": fn, "text": text[:60]}
    s = SESSIONS["mtv"]
    if not s.players:
        raise web.HTTPServiceUnavailable(text="the TV Player is not running")
    log.info("tv remote: %s %s%s (web remote)", op, name or "", f" {extra['function']}" if extra else "")
    await to_players(s, {"type": "remote", "op": op, **({"name": name.strip()} if op not in MTV_REMOTE_NO_NAME else {}), **extra})
    return web.json_response({"ok": True})


async def api_mtv_sound(request):
    """Web remote -> the TV Player (or LTVPlayer: {"session": "ltv"}): where its sound goes, `hdmi` (the TV's own) or
    the atv-audio `headphones`. The player keeps the choice, mutes its own sound and routes it (route / clock
    messages); it answers through state.output.sound."""
    need_admin(request)
    body = await _json_body(request)
    mode = body.get("output")
    if mode not in ("hdmi", "headphones"):
        raise web.HTTPBadRequest(text="output must be hdmi or headphones")
    kind = body.get("session", "mtv")
    if kind not in TV_SCREENS:
        raise web.HTTPBadRequest(text="session must be mtv or ltv")
    s = SESSIONS[kind]
    if not s.players:
        raise web.HTTPServiceUnavailable(text=f"the {KIND_NAMES[kind]} is not running")
    log.info("%s sound: %s (web remote)", KIND_NAMES[kind], mode)
    for ws in s.players:
        await send(ws, {"type": "sound_out", "mode": mode})
    return web.json_response({"ok": True})


def advertised_ip():
    """Address the apps should use: ATV_ADVERTISE_IP, else the source address of the default route
    (UDP connect sends no packet)."""
    if os.environ.get("ATV_ADVERTISE_IP"):
        return os.environ["ATV_ADVERTISE_IP"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("192.0.2.1", 9))  # TEST-NET-1, never actually contacted
        return sock.getsockname()[0]


async def advertise(app):
    """Bonjour/mDNS service _atvmedia._tcp so the apps find the server without a configured address.
    Only with ATV_BONJOUR=1 (set in the systemd unit), so throwaway test instances stay invisible."""
    if os.environ.get("ATV_BONJOUR") != "1":
        return
    try:
        from zeroconf import IPVersion
        from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf
    except ImportError:
        log.warning("python3-zeroconf not installed: not advertising over Bonjour")
        return
    try:
        ip = advertised_ip()
        host = socket.gethostname().split(".")[0]
        name = re.sub(r"[.\x00-\x1f]", " ", server_name())[:50]
        info = AsyncServiceInfo("_atvmedia._tcp.local.", f"ATV Player on {name}._atvmedia._tcp.local.",
                                addresses=[socket.inet_aton(ip)], port=PORT, server=f"{host}.local.",
                                properties={"url": f"http://{ip}:{PORT}", "version": VERSION, "name": server_name()})
        zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await zc.async_register_service(info, allow_name_change=True)
        app["zeroconf"] = (zc, info)
        log.info("Bonjour: advertising _atvmedia._tcp at http://%s:%s", ip, PORT)
    except Exception:
        log.exception("Bonjour advertising failed")


async def on_cleanup(app):
    loudness.STOP.set()
    lyrics.STOP.set()
    if LISTEN is not None:
        LISTEN.close()
    if "zeroconf" in app:
        zc, info = app["zeroconf"]
        await zc.async_unregister_service(info)
        await zc.async_close()


async def on_startup(app):
    DATA.mkdir(parents=True, exist_ok=True)
    (CACHE / "art").mkdir(parents=True, exist_ok=True)
    drop_old_art()
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    for f in AUDIO_DIR.glob("*.tmp.mka"):  # partial copies of a server that was stopped mid-copy
        f.unlink(missing_ok=True)
    load_library()
    load_audio_copies()
    for s in SESSIONS.values():
        s.load()
    await audio_cache_check()
    load_playlists()
    load_mixes()
    load_history()
    load_listening()
    APP_REF["app"] = app
    DISK.update(disk_usage())
    asyncio.create_task(run_scan())
    asyncio.create_task(rescan_loop())
    asyncio.create_task(disk_loop())
    await advertise(app)


def make_app():
    app = web.Application(middlewares=[api_no_store], client_max_size=64 * 1024 * 1024)  # backup restore
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/library", api_library)
    app.router.add_get("/api/collection/{name}", api_collection)
    app.router.add_get("/api/offline/{name}", api_offline)
    app.router.add_get("/api/folders", api_folders)
    app.router.add_get("/api/browse", api_browse)
    app.router.add_get("/api/item/{id:\\d+}", api_item)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/auto", api_auto)
    app.router.add_get("/api/playlists", api_playlists)
    app.router.add_post("/api/playlists", api_playlist_create)
    app.router.add_get("/api/playlists/{id:\\d+}", api_playlist_get)
    app.router.add_put("/api/playlists/{id:\\d+}", api_playlist_update)
    app.router.add_post("/api/playlists/{id:\\d+}/items", api_playlist_add)
    app.router.add_delete("/api/playlists/{id:\\d+}", api_playlist_delete)
    app.router.add_get("/api/mixes", api_mixes)
    app.router.add_put("/api/mixes/{n:\\d+}", api_mix_update)
    app.router.add_post("/api/rescan", api_rescan)
    app.router.add_get("/api/settings", api_settings)
    app.router.add_post("/api/settings/unlock", api_settings_unlock)
    app.router.add_post("/api/settings/lock", api_settings_lock)
    app.router.add_post("/api/settings/password", api_settings_password)
    app.router.add_get("/api/settings/browse", api_settings_browse)
    app.router.add_post("/api/settings/roots", api_settings_root_add)
    app.router.add_put("/api/settings/roots/{key}", api_settings_root_update)
    app.router.add_delete("/api/settings/roots/{key}", api_settings_root_delete)
    app.router.add_put("/api/settings/skip", api_settings_skip)
    app.router.add_put("/api/settings/rescan", api_settings_rescan)
    app.router.add_put("/api/settings/server", api_settings_server)
    app.router.add_post("/api/settings/shares", api_settings_share_add)
    app.router.add_put("/api/settings/shares/{key}", api_settings_share_update)
    app.router.add_delete("/api/settings/shares/{key}", api_settings_share_delete)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/cache/clear", api_cache_clear)
    app.router.add_post("/api/restart", api_restart)
    app.router.add_get("/api/backup", api_backup_get)
    app.router.add_post("/api/backup", api_backup_restore)
    app.router.add_post("/api/atv-audio", api_atv_audio)
    app.router.add_post("/api/mtv-remote", api_mtv_remote)
    app.router.add_post("/api/mtv-sound", api_mtv_sound)
    app.router.add_get("/api/abtest", api_abtest)
    app.router.add_post("/api/abtest", api_abtest)
    app.router.add_get("/api/loudness", api_loudness)
    app.router.add_get("/api/audio_copies", api_audio_copies)
    app.router.add_post("/api/audio_copies", api_audio_copies)
    app.router.add_get("/api/lyrics", api_lyrics_status)
    app.router.add_get("/api/lyrics/{id:\\d+}", api_lyrics)
    app.router.add_get("/api/keyframes/{id:\\d+}", api_keyframes)
    app.router.add_post("/api/screenshot", api_screenshot)
    app.router.add_get("/shots/{name}", shot_file)
    app.router.add_get("/media/{id:\\d+}", media)
    app.router.add_get("/art/{id:\\d+}", art)
    app.router.add_static("/static/", STATIC)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    web.run_app(make_app(), port=PORT, access_log=None)
