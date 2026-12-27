"""Library scanner for the ATV Player media server.

Walks the read-only library roots, reads tags (mutagen) and video stream info (ffprobe),
and keeps a SQLite table of playable items. Unchanged files (same size + mtime) are skipped,
so a rescan only touches new or modified files.
"""
import base64
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path

import mutagen

log = logging.getLogger("atv-media.scan")

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".wv", ".ogg", ".opus", ".wav", ".aac", ".ape", ".aiff", ".aif"}
VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi"}
LOSSLESS_EXT = {".flac", ".wv", ".wav", ".ape", ".aiff", ".aif"}
LOSSLESS_CODECS = {"flac", "alac", "wavpack", "truehd", "pcm_s16le", "pcm_s24le", "pcm_s32le"}
FOLDER_ART = ("cover", "folder", "front", "albumart")
IMAGE_EXT = (".jpg", ".jpeg", ".png")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  root TEXT NOT NULL,
  relpath TEXT NOT NULL,
  folder TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  artist TEXT,
  album TEXT,
  albumartist TEXT,
  track INTEGER,
  disc INTEGER,
  year TEXT,
  duration REAL,
  codec TEXT,
  acodec TEXT,
  fps REAL,
  dyn TEXT,
  lossless INTEGER NOT NULL DEFAULT 0,
  channels INTEGER,
  bitrate INTEGER,
  srate INTEGER,
  bdepth INTEGER,
  vlead REAL,
  width INTEGER,
  height INTEGER,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  has_art INTEGER NOT NULL DEFAULT 0,
  audio_track TEXT,
  audio_ord INTEGER,
  sub_track TEXT,
  sub_ord INTEGER,
  subs TEXT,
  lufs REAL,
  tpeak REAL,
  loud_fail INTEGER NOT NULL DEFAULT 0,
  lyr INTEGER,
  hidden INTEGER NOT NULL DEFAULT 0,
  dup_of INTEGER,
  added REAL NOT NULL,
  UNIQUE(root, relpath)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS lyrics (item_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
-- Default audio track details for the offline "best version" pick (server.py audio_info); valid while mtime matches.
CREATE TABLE IF NOT EXISTS audio_probe (item_id INTEGER PRIMARY KEY, mtime REAL NOT NULL, audio_ord INTEGER,
  codec TEXT, bits INTEGER, rate INTEGER, bitrate INTEGER);
"""

COLUMNS = (
    "root", "relpath", "folder", "kind", "title", "artist", "album", "albumartist", "track", "disc",
    "year", "duration", "codec", "acodec", "fps", "dyn", "lossless", "channels", "bitrate", "srate", "bdepth", "vlead", "width", "height", "size",
    "mtime", "has_art", "audio_track", "audio_ord", "sub_track", "sub_ord", "subs", "added",
)


def connect(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(items)")}
    if "subs" not in cols:  # added 2026-10-19 (subtitle language choice); NULL = videos get re-probed once
        con.execute("ALTER TABLE items ADD COLUMN subs TEXT")
        con.commit()
    if "lufs" not in cols:  # added 2026-10-20 (loudness leveling; filled by loudness.py)
        con.execute("ALTER TABLE items ADD COLUMN lufs REAL")
        con.execute("ALTER TABLE items ADD COLUMN tpeak REAL")
        con.execute("ALTER TABLE items ADD COLUMN loud_fail INTEGER NOT NULL DEFAULT 0")
        con.commit()
    if "lyr" not in cols:  # added 2026-10-20 (embedded lyrics; filled by lyrics.py). NULL = not looked at yet
        con.execute("ALTER TABLE items ADD COLUMN lyr INTEGER")
        con.commit()
    if "acodec" not in cols:  # added 2026-10-31 (codec badges). Songs: = codec; videos: NULL = re-probed once
        con.execute("ALTER TABLE items ADD COLUMN acodec TEXT")
        con.execute("UPDATE items SET acodec = codec WHERE kind = 'audio'")
        con.commit()
    if "fps" not in cols:  # added 2026-11-01 (frame rate matching, HDR badge). Songs: 0 / ''; videos: NULL = re-probed once
        con.execute("ALTER TABLE items ADD COLUMN fps REAL")
        con.execute("ALTER TABLE items ADD COLUMN dyn TEXT")
        con.execute("UPDATE items SET fps = 0, dyn = '' WHERE kind = 'audio'")
        con.commit()
    if "srate" not in cols:  # added 2026-11-14 (badges: sample rate + bit depth). NULL = re-read once; 0 = unknown
        con.execute("ALTER TABLE items ADD COLUMN srate INTEGER")
        con.execute("ALTER TABLE items ADD COLUMN bdepth INTEGER")
        con.commit()
    if "vlead" not in cols:  # added 2026-12-27 (picture starts after the sound). Songs: 0; videos: NULL = re-probed once
        con.execute("ALTER TABLE items ADD COLUMN vlead REAL")
        con.execute("UPDATE items SET vlead = 0 WHERE kind = 'audio'")
        con.commit()
    return con


def parse_filename(stem):
    """'01 - Artist - Title' / 'Artist - Title' -> (artist, title)."""
    s = re.sub(r"^\s*\d{1,3}\s*[-._)]\s*", "", stem)
    for sep in (" - ", " – ", " — "):
        if sep in s:
            artist, title = s.split(sep, 1)
            return artist.strip() or None, title.strip() or s.strip()
    return None, s.strip()


def _first(tags, *keys):
    if not tags:
        return None
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:  # some tag classes raise on odd keys
            value = None
        if value:
            if isinstance(value, (list, tuple)):
                value = value[0]
            value = str(value).strip()
            if value:
                return value
    return None


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _num(value):
    if not value:
        return None
    m = re.match(r"\s*(\d+)", str(value))
    return int(m.group(1)) if m else None


def read_audio(path):
    f = mutagen.File(path, easy=True)
    if f is None:
        return None
    info, tags = f.info, f.tags
    ext = os.path.splitext(path)[1].lower()
    # Ogg info classes have no codec attribute: the container class tells Opus / FLAC / Vorbis apart
    ogg = {"OggOpus": "opus", "OggFLAC": "flac", "OggVorbis": "vorbis"}.get(type(f).__name__)
    codec = getattr(info, "codec", None) or ogg or ext.lstrip(".")
    return {
        "title": _first(tags, "title"),
        "artist": _first(tags, "artist"),
        "album": _first(tags, "album"),
        "albumartist": _first(tags, "albumartist", "album artist"),
        "track": _num(_first(tags, "tracknumber", "track")),
        "disc": _num(_first(tags, "discnumber", "disc")),
        "year": _first(tags, "date", "year"),
        "duration": getattr(info, "length", None),
        "channels": getattr(info, "channels", None),
        "bitrate": getattr(info, "bitrate", None) or None,
        # 0 = the format has none (MP3, Opus): stored so the file is not re-read for it
        "srate": int(getattr(info, "sample_rate", 0) or 0),
        "bdepth": int(getattr(info, "bits_per_sample", 0) or 0),
        "codec": str(codec),
        "acodec": str(codec),
        "lossless": 1 if ext in LOSSLESS_EXT or str(codec).lower() == "alac" else 0,
    }


def embedded_art(path):
    """Embedded front cover bytes, or None."""
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    pictures = getattr(f, "pictures", None)  # FLAC
    if pictures:
        front = [p for p in pictures if p.type == 3] or pictures
        return front[0].data
    tags = f.tags
    if tags is None:
        return None
    if hasattr(tags, "getall"):  # ID3
        apic = tags.getall("APIC")
        if apic:
            front = [p for p in apic if p.type == 3] or apic
            return front[0].data
        return None
    for key in ("covr", "Cover Art (Front)", "metadata_block_picture"):
        try:
            value = tags.get(key)
        except Exception:
            value = None
        if not value:
            continue
        if key == "covr":  # MP4
            return bytes(value[0])
        if key == "metadata_block_picture":  # Ogg/Opus
            from mutagen.flac import Picture
            try:
                return Picture(base64.b64decode(value[0])).data
            except Exception:
                return None
        data = getattr(value, "value", None) or bytes(value)  # APEv2 binary: "name\0<data>"
        i = data.find(b"\x00")
        return data[i + 1:] if 0 <= i < 256 else data
    return None


def folder_art(dirpath):
    """Path of cover/folder/front image in the directory, or None."""
    try:
        names = os.listdir(dirpath)
    except OSError:
        return None
    for preferred in FOLDER_ART:
        for name in names:
            stem, ext = os.path.splitext(name.lower())
            if ext in IMAGE_EXT and stem == preferred:
                return os.path.join(dirpath, name)
    return None


STILL_CODECS = {"mjpeg", "png", "bmp", "gif", "webp", "tiff"}


def _picture_rank(name):
    """Lower = better: Matroska's cover names first (cover > cover_land > small_cover), then any cover-like name."""
    stem = os.path.splitext((name or "").lower())[0]
    order = ("cover", "cover_land", "small_cover", "small_cover_land")
    if stem in order:
        return order.index(stem)
    if any(w in stem for w in ("cover", "front", "poster", "folder", "thumb")):
        return 5
    return 6


# Every ffmpeg / ffprobe run that is not playback goes behind this prefix (scans, thumbnails, audio copies, keyframe index,
# probes): lowest CPU priority and idle disk priority, so the Bluetooth player and the web streams never wait for them.
LOW_PRIORITY = ["nice", "-n", "19"] + (["ionice", "-c", "3"] if shutil.which("ionice") else [])


def video_pictures(path):
    """Pictures stored INSIDE a video file, best first: [(kind, stream index, name)]. Kinds:
    'attachment' (Matroska attachment with an image mimetype that ffmpeg does not expose as a picture stream),
    'picture' (attached picture: Matroska image attachments as ffmpeg exposes them, MP4/MOV cover atoms),
    'still' (a second, still-image video track such as an Apple Music V_MJPEG cover track). Reads headers only."""
    out = subprocess.run([*LOW_PRIORITY, "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", path],
                         capture_output=True, text=True, timeout=60)
    streams = json.loads(out.stdout or "{}").get("streams") or []
    found = []
    for s in streams:
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        name = tags.get("filename") or tags.get("comment") or tags.get("title") or ""
        area = (s.get("width") or 0) * (s.get("height") or 0)
        if s.get("codec_type") == "attachment" and (tags.get("mimetype") or "").lower().startswith("image/"):
            found.append((_picture_rank(name), 0, -area, "attachment", s["index"], name))
        elif s.get("codec_type") == "video" and disp.get("attached_pic"):
            # MP4 cover atoms carry the comment "Cover (front)" / "Cover (back)"
            rank = _picture_rank(name) if "back" not in name.lower() else 7
            found.append((rank, 0, -area, "picture", s["index"], name))
        elif s.get("codec_type") == "video" and s.get("codec_name") in STILL_CODECS:
            found.append((8, 1, -area, "still", s["index"], name))
    return [(kind, index, name) for *_, kind, index, name in sorted(found)]


def video_picture_bytes(path, kind, index):
    """Bytes of one picture from video_pictures(); no decoding (a stream copy of one packet / an attachment dump)."""
    if kind == "attachment":
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "pic")
            # ffmpeg dumps the attachment while opening the input and then complains about the missing output
            subprocess.run([*LOW_PRIORITY, "ffmpeg", "-v", "quiet", "-y", f"-dump_attachment:{index}", dst, "-i", path],
                           capture_output=True, timeout=60)
            try:
                return Path(dst).read_bytes() or None
            except OSError:
                return None
    res = subprocess.run([*LOW_PRIORITY, "ffmpeg", "-v", "error", "-i", path, "-map", f"0:{index}", "-frames:v", "1", "-c", "copy",
                          "-f", "image2pipe", "pipe:1"], capture_output=True, timeout=60)
    return res.stdout or None


def frame_rate(s):
    """ffprobe rational ("24000/1001") -> float; 0.0 = unknown."""
    try:
        num, _, den = (s or "0/1").partition("/")
        num, den = float(num), float(den or 1)
        rate = num / den if num > 0 and den > 0 else 0.0
        return rate if math.isfinite(rate) else 0.0
    except ValueError:
        return 0.0


def dynamic_range(video):
    """'dv' / 'pq' / 'hlg' / 'sdr' of a video stream ('' = no video stream)."""
    if not video:
        return ""
    if any(sd.get("side_data_type") == "DOVI configuration record" for sd in video.get("side_data_list") or []):
        return "dv"
    trc = (video.get("color_transfer") or "").lower()
    return {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(trc, "sdr")


def video_lead(path, video, fmt):
    """Seconds the picture starts after the start of the file (LTVPlayer: the LG TV counts time from the first picture).
    From the first packets: the stream's own start_time says 0 for some files whose first picture comes after 6 s."""
    if not video:
        return 0.0
    out = subprocess.run(
        [*LOW_PRIORITY, "ffprobe", "-v", "error", "-select_streams", str(video["index"]), "-read_intervals", "%+#8",
         "-show_entries", "packet=pts_time", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=120)
    times = [float(m) for m in re.findall(r"^(-?[0-9.]+)", out.stdout, re.M)]
    try:
        return round(max(0.0, min(times) - float(fmt.get("start_time") or 0)), 3)
    except ValueError:
        return 0.0


def probe_video(path):
    out = subprocess.run(
        [*LOW_PRIORITY, "ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
        capture_output=True, text=True, timeout=120,
    )
    data = json.loads(out.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}

    def is_default(s):
        return (s.get("disposition") or {}).get("default") == 1

    def title_of(s):
        t = s.get("tags") or {}
        return t.get("title") or t.get("TITLE")

    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    audio_def = next((s for s in audios if is_default(s)), audios[0] if audios else None)
    sub_def = next((s for s in subs if is_default(s)), None)
    try:
        duration = float(fmt.get("duration") or 0) or None
    except ValueError:
        duration = None
    return {
        "title": tags.get("title"),
        "artist": tags.get("artist"),
        "album": tags.get("album"),
        "year": tags.get("date") or tags.get("year"),
        "duration": duration,
        "codec": (video or {}).get("codec_name"),
        # Codec of the audio track the app plays; "" = no audio (so the file is not re-probed again).
        "acodec": (audio_def or {}).get("codec_name") or "",
        # Average rate (r_frame_rate is a timebase guess for VFR clips); 0 = unknown, so not re-probed again.
        "fps": round(frame_rate((video or {}).get("avg_frame_rate"))
                     or frame_rate((video or {}).get("r_frame_rate")), 3),
        "dyn": dynamic_range(video),
        "vlead": video_lead(path, video, fmt),
        "width": (video or {}).get("width"),
        "height": (video or {}).get("height"),
        "channels": (audio_def or {}).get("channels"),
        "srate": _int((audio_def or {}).get("sample_rate")),
        "bdepth": _int((audio_def or {}).get("bits_per_raw_sample")) or _int((audio_def or {}).get("bits_per_sample")),
        "lossless": 1 if audio_def and audio_def.get("codec_name") in LOSSLESS_CODECS else 0,
        "audio_track": title_of(audio_def) if audio_def else None,
        "audio_ord": audios.index(audio_def) if audio_def and len(audios) > 1 else None,
        "sub_track": (title_of(sub_def) or (sub_def.get("tags") or {}).get("language")) if sub_def else None,
        "sub_ord": subs.index(sub_def) if sub_def else None,
        # Every subtitle track in file order (= the player's ordinal), for the app's language choice.
        "subs": json.dumps([{
            "ord": n,
            "lang": ((s.get("tags") or {}).get("language") or (s.get("tags") or {}).get("LANGUAGE") or "").lower(),
            "title": title_of(s) or "",
            "is_default": is_default(s),
            "forced": (s.get("disposition") or {}).get("forced") == 1,
        } for n, s in enumerate(subs)]),
    }


def build_record(root, base, full, st, kind):
    rel = os.path.relpath(full, base)
    stem = os.path.splitext(os.path.basename(full))[0]
    fn_artist, fn_title = parse_filename(stem)
    rec: dict = {k: None for k in COLUMNS}
    rec.update(root=root, relpath=rel, folder=os.path.dirname(rel), kind=kind,
               size=st.st_size, mtime=st.st_mtime, lossless=0, has_art=0, added=time.time())
    if kind == "audio":
        rec.update(fps=0, dyn="", vlead=0)  # no frame rate: never re-probed for it
        info = read_audio(full) or {}
        rec.update({k: v for k, v in info.items() if v is not None})
        art = embedded_art(full) is not None or folder_art(os.path.dirname(full)) is not None
        rec["has_art"] = 1 if art else 0
    else:
        info = probe_video(full)
        rec.update({k: v for k, v in info.items() if v is not None})
        rec["has_art"] = 1  # a frame grab
        if fn_artist:  # file names are curated; embedded titles are raw YouTube titles
            rec["artist"], rec["title"] = fn_artist, fn_title
    rec["title"] = rec.get("title") or fn_title
    rec["artist"] = rec.get("artist") or rec.get("albumartist") or fn_artist
    return rec


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def dedupe(con):
    """Hide audio duplicates: same artist+title, same channels, duration within 3 s.
    The best copy stays visible (lossless > higher bitrate > shorter path)."""
    con.execute("UPDATE items SET hidden = 0, dup_of = NULL")
    rows = con.execute(
        "SELECT id, artist, title, lossless, bitrate, channels, duration, relpath FROM items WHERE kind = 'audio'"
    ).fetchall()
    groups = {}
    for r in rows:
        a, t = norm(r["artist"]), norm(r["title"])
        if a and t:
            groups.setdefault((a, t), []).append(r)
    hidden = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (-r["lossless"], -(r["bitrate"] or 0), len(r["relpath"])))
        keep = []
        for r in members:
            twin = next((k for k in keep if (k["channels"] or 2) == (r["channels"] or 2)
                         and abs((k["duration"] or 0) - (r["duration"] or 0)) <= 3), None)
            if twin is None:
                keep.append(r)
            else:
                con.execute("UPDATE items SET hidden = 1, dup_of = ? WHERE id = ?", (twin["id"], r["id"]))
                hidden += 1
    return hidden


def carry_over_ids(con, gone, new_keys):
    """A file renamed or moved on the NAS shows up as one removed + one added row. Give the new row
    the old id so queues (and the item playing right now) keep working. Match: same root and kind,
    duration within 0.5 s, and either the same size, or the same folder with size within 2 %
    (re-tagged). Only one-to-one matches count. Returns the ids that were carried over."""
    if not gone or not new_keys:
        return set()
    fresh = []
    for root, rel in new_keys:
        row = con.execute("SELECT id, root, relpath, folder, kind, size, duration FROM items "
                          "WHERE root = ? AND relpath = ?", (root, rel)).fetchone()
        if row:
            fresh.append(row)

    def same(old, new):
        if old["root"] != new["root"] or old["kind"] != new["kind"]:
            return False
        if not old["duration"] or not new["duration"] or abs(old["duration"] - new["duration"]) > 0.5:
            return False
        if old["size"] == new["size"]:
            return True
        return old["folder"] == new["folder"] and abs(old["size"] - new["size"]) <= 0.02 * old["size"]

    pairs = {}
    for old in gone:
        candidates = [new for new in fresh if same(old, new)]
        if len(candidates) == 1:
            pairs[old["id"]] = candidates[0]
    claims = {}
    for new in pairs.values():
        claims[new["id"]] = claims.get(new["id"], 0) + 1
    carried = set()
    for old_id, new in pairs.items():
        if claims[new["id"]] != 1:
            continue
        before = con.execute("SELECT added FROM items WHERE id = ?", (old_id,)).fetchone()
        con.execute("DELETE FROM items WHERE id = ?", (old_id,))
        # keeps its "added" time too: a renamed file is not new (server auto-playlist "Recently added")
        con.execute("UPDATE items SET id = ?, added = COALESCE(?, added) WHERE id = ?",
                    (old_id, before["added"] if before else None, new["id"]))
        log.info("renamed: id %s now %s/%s", old_id, new["root"], new["relpath"])
        carried.add(old_id)
    return carried


def scan(db_path, roots, force=False, skip=None):
    """skip: optional skip(relpath) -> True for folders / files to leave out (settings.skip_matcher). Skipped media
    files still count as found, so a root whose files are all skipped is empty, not offline: its items go."""
    started = time.time()
    con = connect(db_path)
    existing = {(r["root"], r["relpath"]): r for r in con.execute(
        "SELECT id, root, relpath, folder, kind, size, mtime, duration, subs, acodec, fps, dyn, vlead, srate FROM items")}
    seen, added, updated, failed = set(), 0, 0, 0
    new_keys = []
    found = {root: 0 for root in roots}
    meta = con.execute("SELECT value FROM meta WHERE key = 'max_id'").fetchone()
    high_water = max([int(meta["value"]) if meta else 0] + [r["id"] for r in existing.values()])
    placeholders = ", ".join("?" for _ in COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS if c not in ("root", "relpath", "added"))
    sql = (f"INSERT INTO items ({', '.join(COLUMNS)}) VALUES ({placeholders}) "
           f"ON CONFLICT(root, relpath) DO UPDATE SET {updates}")
    skipped = 0
    for root, base in roots.items():
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            if skip:
                rel_dir = os.path.relpath(dirpath, base)
                if rel_dir != "." and skip(rel_dir):
                    # a skipped folder: count its media (offline detection) but do not read it
                    for _, _, files in os.walk(dirpath):
                        n = sum(1 for f in files if os.path.splitext(f)[1].lower() in AUDIO_EXT | VIDEO_EXT)
                        found[root] += n
                        skipped += n
                    dirnames[:] = []
                    continue
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                ext = os.path.splitext(name)[1].lower()
                kind = "audio" if ext in AUDIO_EXT else "video" if ext in VIDEO_EXT else None
                if kind is None:
                    continue
                full = os.path.join(dirpath, name)
                key = (root, os.path.relpath(full, base))
                found[root] += 1
                if skip and skip(key[1]):
                    skipped += 1
                    continue
                seen.add(key)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                old = existing.get(key)
                unchanged = old is not None and old["size"] == st.st_size and abs(old["mtime"] - st.st_mtime) < 1
                # one-time re-probe of unchanged files scanned before "subs" / "acodec" / "fps" / "vlead" (videos) / "srate" (all) existed
                backfill = unchanged and (old["srate"] is None or kind == "video" and (
                    old["subs"] is None or old["acodec"] is None or old["fps"] is None or old["dyn"] is None
                    or old["vlead"] is None))
                if not force and unchanged and not backfill:
                    continue
                try:
                    rec = build_record(root, base, full, st, kind)
                except Exception as exc:  # unreadable/corrupt file: skip, keep scanning
                    log.warning("skip %s: %s", full, exc)
                    failed += 1
                    continue
                con.execute(sql, [rec[c] for c in COLUMNS])
                if old is None:
                    added += 1
                    new_keys.append(key)
                elif unchanged and not force:
                    updated += 1  # backfill re-probe: same file, its loudness and lyrics stay valid
                else:
                    # the file changed: its measured loudness is stale
                    con.execute("UPDATE items SET lufs = NULL, tpeak = NULL, loud_fail = 0, lyr = NULL "
                                "WHERE root = ? AND relpath = ?", key)
                    con.execute("DELETE FROM lyrics WHERE item_id = (SELECT id FROM items WHERE root = ? AND relpath = ?)", key)
                    con.execute("DELETE FROM audio_probe WHERE item_id = "
                                "(SELECT id FROM items WHERE root = ? AND relpath = ?)", key)
                    updated += 1
    # A root with no media files at all is a missing/unmounted share, not an empty library: keep its
    # rows (and their ids, which queues and playlists point at) until the files are visible again.
    offline = sorted(root for root, n in found.items() if n == 0 and any(k[0] == root for k in existing))
    for root in offline:
        log.warning("root %s (%s): no media files found, keeping its %d items (share not mounted?)",
                    root, roots[root], sum(1 for k in existing if k[0] == root))
    gone = [row for key, row in existing.items() if key not in seen and key[0] not in offline]
    renamed = carry_over_ids(con, gone, new_keys)
    removed = 0
    for row in gone:
        if row["id"] not in renamed:
            con.execute("DELETE FROM items WHERE id = ?", (row["id"],))
            removed += 1
    added -= len(renamed)
    # Never hand out an id twice: SQLite reuses the highest id after it was deleted, and a playlist
    # entry for a deleted song would then play whatever new file got that id.
    for root, rel in new_keys:
        row = con.execute("SELECT id FROM items WHERE root = ? AND relpath = ?", (root, rel)).fetchone()
        if row is None or row["id"] in renamed:
            continue
        if row["id"] <= high_water:
            top = con.execute("SELECT MAX(id) AS m FROM items").fetchone()["m"] or 0
            new_id = max(high_water, top) + 1
            con.execute("UPDATE items SET id = ? WHERE id = ?", (new_id, row["id"]))
            log.info("id %s was used before, new file %s/%s gets id %s", row["id"], root, rel, new_id)
            high_water = new_id
        else:
            high_water = row["id"]
    top = con.execute("SELECT MAX(id) AS m FROM items").fetchone()["m"] or 0
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('max_id', ?)", (str(max(high_water, top)),))
    con.execute("DELETE FROM lyrics WHERE item_id NOT IN (SELECT id FROM items)")
    con.execute("DELETE FROM audio_probe WHERE item_id NOT IN (SELECT id FROM items)")
    hidden = dedupe(con)
    stats = {"added": added, "updated": updated, "removed": removed, "renamed": len(renamed),
             "renamed_ids": sorted(renamed), "failed": failed, "offline_roots": offline, "skipped": skipped,
             "hidden_duplicates": hidden, "seconds": round(time.time() - started, 1),
             "finished_at": time.time()}
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_scan', ?)", (json.dumps(stats),))
    con.commit()
    con.close()
    return stats
