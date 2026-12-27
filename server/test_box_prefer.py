#!/usr/bin/env python3
"""The Web Player queue (session "box") may play songs as their music videos (server 0.33.1, the page shows the picture now):
the "prefer_videos" command works there, the flag and its swaps survive a restart, off gives the songs back, and the Apple TV's
queue keeps its own flag. Throwaway temp library, data dir and port only.
    python3 test_box_prefer.py   (needs ffmpeg + the server's deps)
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import aiohttp

HERE = Path(__file__).resolve().parent
PORT = 18121
BASE = f"http://127.0.0.1:{PORT}"
failed = 0


def check(cond, label):
    global failed
    print(("PASS " if cond else "FAIL ") + label)
    failed += 0 if cond else 1


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def make_library(lib):
    album = lib / "music" / "Lumen Drift" / "Afterglow"
    album.mkdir(parents=True)
    for name, title, freq in (("01 Afterglow.flac", "Afterglow", 440), ("02 Kite.flac", "Kite", 600)):
        ff("-f", "lavfi", "-i", f"sine=frequency={freq}:duration=6", "-metadata", f"title={title}",
           "-metadata", "artist=Lumen Drift", str(album / name))
    vids = lib / "videos"
    vids.mkdir(parents=True)
    ff("-f", "lavfi", "-i", "testsrc=size=160x90:rate=25:duration=7", "-f", "lavfi", "-i", "sine=frequency=330:duration=7",
       "-c:v", "libx264", "-c:a", "aac", str(vids / "Lumen Drift - Afterglow (Official Video).mkv"))


async def next_msg(ws, types, timeout=8):
    while True:
        msg = await asyncio.wait_for(ws.receive_json(), timeout)
        if msg.get("type") in types:
            return msg


async def state(http, session):
    async with http.get(f"{BASE}/api/state?session={session}") as r:
        return await r.json()


def start(tmp, env):
    return subprocess.Popen([sys.executable, str(HERE / "server.py")], env=env,
                            stdout=open(tmp / "server.log", "a"), stderr=subprocess.STDOUT)


def stop(proc):
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def wait_up(http, count):
    for _ in range(150):
        try:
            async with http.get(f"{BASE}/api/library?all=1") as r:
                items = (await r.json())["items"]
                if len(items) == count:
                    return items
        except (aiohttp.ClientError, KeyError, ValueError):
            pass
        await asyncio.sleep(0.2)
    return []


async def e2e(tmp):
    lib = tmp / "lib"
    make_library(lib)
    env = dict(os.environ, ATV_ROOTS=json.dumps({"music": str(lib)}), ATV_DATA=str(tmp / "data"),
               ATV_CACHE=str(tmp / "cache"), ATV_PORT=str(PORT))
    env.pop("ATV_BONJOUR", None)
    proc = start(tmp, env)
    try:
        async with aiohttp.ClientSession() as http:
            items = await wait_up(http, 3)
            check(len(items) == 3, f"library of 3 items ({len(items)})")
            ids = {(it["kind"], it["title"]): it["id"] for it in items}
            S, K, VO = ids[("audio", "Afterglow")], ids[("audio", "Kite")], ids[("video", "Afterglow (Official Video)")]

            player = await http.ws_connect(f"{BASE}/ws?role=player&kind=box")  # the server's own player (no sink here)
            await next_msg(player, {"state"})
            remote = await http.ws_connect(f"{BASE}/ws?role=remote&session=box")  # the web page on the Web Player queue
            await next_msg(remote, {"state"})

            async def cmd(name, **args):
                await remote.send_json({"type": "cmd", "cmd": name, **args})

            st = await state(http, "box")
            check(st["prefer_videos"] is False, "a fresh Web Player queue: prefer videos off")
            await cmd("play_ids", ids=[S, K])
            m = await next_msg(player, {"load"})
            check(m["item"]["id"] == S, "flag off: the song plays")
            await cmd("prefer_videos", on=True)
            await asyncio.sleep(0.4)
            st = await state(http, "box")
            check(st["prefer_videos"] is True, "the Web Player queue takes prefer videos on")
            await cmd("play_ids", ids=[S, K])
            m = await next_msg(player, {"load"})
            check(m["item"]["id"] == VO, f"flag on: a new queue starts with the song's music video ({m['item']['id']})")
            await cmd("play_ids", ids=[K, S])
            m = await next_msg(player, {"load"})
            st = await state(http, "box")
            check(m["item"]["id"] == K and st["queue"] == [K, VO],
                  f"queue: an upcoming song -> its video, a song without a video stays ({st['queue']})")
            check((await state(http, "tv"))["prefer_videos"] is False, "the Apple TV's queue keeps its own flag (off)")

            # the flag and the swap survive a restart (before 0.33.1 a restart switched the Web Player's flag off)
            await player.close()
            await remote.close()
            stop(proc)
            saved = json.loads((tmp / "data" / "state-box.json").read_text())
            check(saved.get("prefer_videos") is True and str(VO) in saved.get("swapped", {}), "flag and swap saved")
            proc = start(tmp, env)
            await wait_up(http, 3)
            st = await state(http, "box")
            check(st["prefer_videos"] is True and st["queue"] == [K, VO], f"after a restart: flag on, queue kept ({st['queue']})")

            remote = await http.ws_connect(f"{BASE}/ws?role=remote&session=box")
            await next_msg(remote, {"state"})
            await cmd("prefer_videos", on=False)
            await asyncio.sleep(0.4)
            st = await state(http, "box")
            check(st["prefer_videos"] is False and st["queue"] == [K, S], f"off: the upcoming song is back ({st['queue']})")
            await cmd("prefer_videos")  # missing on = toggle, as in the other queues
            await asyncio.sleep(0.4)
            check((await state(http, "box"))["prefer_videos"] is True, "toggle without 'on' works on the Web Player queue")
            await remote.close()
            log = (tmp / "server.log").read_text()
            check("Traceback" not in log, "no tracebacks in the server log")
    finally:
        stop(proc)


if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp(prefix="atv-boxprefer-"))
    try:
        asyncio.run(e2e(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASS" if not failed else f"{failed} FAILED")
    sys.exit(1 if failed else 0)
