#!/usr/bin/env python3
"""The audio copy cache (CACHE/audio, server 0.34.3) stays under ATV_AUDIO_CACHE_MB: copies of items that left the library go
first, then the least recently used (atime or mtime, whichever is newer); never an id in use (current / next items, the copy
queue); .tmp.mka files of a running copy are not touched; deleted main copies leave the badge set.
Deterministic: calls the functions on hand-built state; no server process, no network, temp dirs only.
    python3 test_audio_cache.py
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="atv-audio-cache-"))
os.environ.update(ATV_ROOTS=json.dumps({"music": str(TMP / "lib")}), ATV_DATA=str(TMP / "data"),
                  ATV_CACHE=str(TMP / "cache"), ATV_AUDIO_CACHE_MB="")
sys.path.insert(0, str(HERE))
import server  # noqa: E402

failed = 0
MB = 1024 * 1024


def check(cond, label):
    global failed
    print(("PASS " if cond else "FAIL ") + label)
    failed += 0 if cond else 1


def reset(lib_ids):
    server.AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    for f in server.AUDIO_DIR.iterdir():
        f.unlink()
    server.LIB.clear()
    for i in lib_ids:
        server.LIB[i] = {"id": i, "kind": "video", "title": f"v{i}", "hidden": False, "mtime": 0, "acodec": "aac"}
    server.COPY_QUEUE.clear()
    server.PREFETCHED.clear()
    server.AUDIO_COPIES.clear()
    server.SESSIONS.clear()


def put(name, size_mb, used_ago):
    """A copy of size_mb MB last used used_ago seconds ago (mtime older, atime = last read)."""
    f = server.AUDIO_DIR / name
    with open(f, "wb") as fh:
        fh.truncate(int(size_mb * MB))
    now = time.time()
    os.utime(f, (now - used_ago, now - used_ago - 100000))
    return f


def names():
    return sorted(f.name for f in server.AUDIO_DIR.iterdir())


check(server.AUDIO_CACHE_BYTES == 15360 * MB, f"default limit 15 GB ({server.AUDIO_CACHE_BYTES // MB} MB)")

# 1. under the limit: nothing goes, except copies of items that left the library
server.AUDIO_CACHE_BYTES = 100 * MB
reset([1, 2, 3])
put("1.main.mka", 10, 50)
put("2.mka", 10, 40)
put("9.main.mka", 10, 30)  # item 9 is no longer in the library
put("9.main.123.456.tmp.mka", 10, 1000)  # a copy being written right now (id not in the library either)
removed = server.audio_cache_trim()
check(names() == ["1.main.mka", "2.mka", "9.main.123.456.tmp.mka"], f"orphan 9 deleted, the rest (incl. the .tmp) kept: {names()}")
check(removed == {9}, f"returns the deleted main copy ids: {removed}")

# 2. an empty LIB (library not loaded yet) never deletes copies as orphans
reset([])
put("5.main.mka", 1, 10)
server.audio_cache_trim()
check(names() == ["5.main.mka"], f"empty library: nothing deleted as orphan: {names()}")

# 3. over the limit: least recently used first (atime counts, not the creation time)
server.AUDIO_CACHE_BYTES = 25 * MB
reset([1, 2, 3, 4])
put("1.main.mka", 10, 400)  # oldest use
put("2.mka", 10, 10)  # newest use
put("3.main.mka", 10, 300)
put("4.main.mka", 10, 200)
f2 = server.AUDIO_DIR / "2.mka"
os.utime(f2, (time.time() - 10, time.time() - 900000))  # created long ago, read 10 s ago -> must stay
removed = server.audio_cache_trim()
check(names() == ["2.mka", "4.main.mka"], f"LRU: 1 and 3 deleted, recently read 2 and 4 kept: {names()}")
check(removed == {1, 3}, f"removed main ids {removed}")

# 4. keep wins over age; the trim stops once under the limit
reset([1, 2, 3])
put("1.main.mka", 10, 900)
put("2.main.mka", 10, 800)
put("3.main.mka", 10, 700)
server.audio_cache_trim(keep={1})
check(names() == ["1.main.mka", "3.main.mka"], f"kept id 1 survives, only 2 deleted: {names()}")

# 5. audio_cache_check keeps what the sessions play now / next and the copy queue, and updates the badge set
server.AUDIO_CACHE_BYTES = 15 * MB
reset([1, 2, 3, 4, 5, 6])
for i, ago in zip(range(1, 7), (900, 800, 700, 600, 500, 400)):
    put(f"{i}.main.mka", 5, ago)
server.AUDIO_COPIES.update(range(1, 7))
s = server.Session("tv")
s.queue, s.index = [1, 2, 3], 1  # plays 2, next 3 (PREFETCH covers 4 ids from the current one)
server.SESSIONS["tv"] = s
server.COPY_QUEUE.append(4)
asyncio.run(server.audio_cache_check(extra={6}))
check(names() == ["2.main.mka", "3.main.mka", "4.main.mka", "6.main.mka"],
      f"in use (2, 3 playing/next, 4 queued, 6 extra) kept although still over the limit: {names()}")
check("1.main.mka" not in names() and "5.main.mka" not in names(), f"unused 1 and 5 deleted: {names()}")
check(server.AUDIO_COPIES == {2, 3, 4, 6}, f"badge set follows: {sorted(server.AUDIO_COPIES)}")

# 6. mark_used: serving a copy marks it used (atime) without touching mtime (= the freshness check), at most once an hour
reset([1])
f = put("1.main.mka", 1, 7200)
os.utime(f, ns=(f.stat().st_atime_ns, 1_700_000_000_123_456_789))  # an mtime with sub-microsecond digits
mtime = f.stat().st_mtime_ns
server.mark_used(f)
st = f.stat()
check(time.time() - st.st_atime < 5, f"served copy: atime is now ({time.time() - st.st_atime:.0f} s ago)")
check(st.st_mtime_ns == mtime, f"served copy: mtime unchanged to the nanosecond ({st.st_mtime_ns} vs {mtime})")
os.utime(f, ns=(time.time_ns() - 600 * 10**9, mtime))
server.mark_used(f)
check(time.time() - f.stat().st_atime > 500, "used 10 min ago: not written again (once an hour)")

print("ALL PASS" if not failed else f"{failed} FAILED")
sys.exit(1 if failed else 0)
