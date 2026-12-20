#!/usr/bin/env python3
""""This browser" on the web page: the page itself plays the Web Player queue (server 0.34.0).

THROWAWAY server with a fake sink + its box player (the server's player), a fake Apple TV and fake browser players
(role=player&kind=box&local=1). Checks: a browser joining takes the queue paused at the server player's position and
the server player is paused; the remote's commands, the browser's status / end of track drive only the browser while
the server player gets nothing and its reports are ignored; the Apple TV playing on the headphones neither pauses the
browser nor refuses its Play; the volume goes to the browser (not the headphones) and its reported volume shows in
the state; headphone buttons do not touch the browser's queue; a server player that reconnects stays parked; a second
browser replaces the first (told, dropped); the browser leaving gives the queue back to the server player, paused at
the browser's position; /media/<id>?web=1 serves WavPack as FLAC and everything else unchanged.
    python3 test_box_local.py   (needs ffmpeg with the wavpack encoder + the server's deps)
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
sys.path.insert(0, str(HERE))
import test_atv_audio as H  # noqa: E402
from test_box import until, of_type  # noqa: E402

PORT = 18111
H.PORT, H.BASE = PORT, f"http://127.0.0.1:{PORT}"
H.WS = H.BASE.replace("http", "ws")
failed = 0

READY = {"kind": "bluetooth", "name": "Headphones X", "codec": "aptx_hd", "ready": True, "volume": 40, "muted": False}


def check(cond, label):
    global failed
    print(("PASS " if cond else "FAIL ") + label)
    failed += 0 if cond else 1


def types(msgs):
    return [m["type"] for m in msgs]


def plays(msgs):
    return [m for m in msgs if m["type"] in ("load", "control")]


async def main(tmp):
    lib = tmp / "lib"
    for n in range(1, 5):
        H.tone(lib / "songs" / f"0{n} Song{n}.flac", 4, 300 + 40 * n)
    wv = lib / "songs" / "05 Packed.wv"
    H.ff("-f", "lavfi", "-i", "sine=frequency=500:duration=4", "-c:a", "wavpack", "-metadata", "title=Packed",
         "-metadata", "artist=Tester", str(wv))
    env = dict(os.environ, ATV_ROOTS=json.dumps({"music": str(lib)}), ATV_DATA=str(tmp / "data"),
               ATV_CACHE=str(tmp / "cache"), ATV_PORT=str(PORT))
    env.pop("ATV_BONJOUR", None)
    proc = subprocess.Popen([sys.executable, str(HERE / "server.py")], env=env,
                            stdout=open(tmp / "server.log", "a"), stderr=subprocess.STDOUT)
    try:
        async with aiohttp.ClientSession() as http:
            check(len(await H.wait_up(http, 5)) == 5, "throwaway library has 5 songs (one WavPack)")
            items = {it["id"]: it for it in (await H.library(http)).values()}
            ids = sorted(i for i, it in items.items() if not str(it.get("title")).startswith("Packed"))
            wv_id = next(i for i, it in items.items() if str(it.get("title")).startswith("Packed"))

            sink = await http.ws_connect(f"{H.WS}/ws?role=sink&id=atv-audio")
            await H.drain(sink)
            await sink.send_json({"type": "sink", "name": "atv-audio", "output": READY})
            box = await H.connect(http, "role=player&kind=box&sink=atv-audio")
            remote = await H.connect(http, "role=remote&session=box")
            for ws in (sink, box):
                await H.drain(ws)

            # ---- the server's player plays the Web Player queue
            await remote.send_json({"type": "cmd", "cmd": "play_ids", "ids": ids})
            ld, _ = await until(box, "load")
            check(ld and ld["item"]["id"] == ids[0] and ld["autoplay"] is True, "server's player plays the queue")
            await box.send_json({"type": "status", "item": ids[0], "playing": True, "position": 1.5, "duration": 4})
            await H.drain(box)
            st = await H.state(http, "box")
            check(st["local"] is None and st["players"] == 1, f"state: local None, one player ({st.get('local')})")

            # ---- a browser chooses "This browser"
            web1 = await http.ws_connect(f"{H.WS}/ws?role=player&kind=box&local=1")
            got = await H.drain(web1)
            loads = of_type(got, "load")
            check(of_type(got, "state") and loads and loads[-1]["item"]["id"] == ids[0] and loads[-1]["autoplay"] is False
                  and 1.5 <= loads[-1]["position"] < 2.3,
                  f"browser joins: state + the current item, paused, at the server player's position ({loads[-1:]})")
            got = await H.drain(box)
            check({"type": "control", "action": "pause"} in got and not of_type(got, "load"),
                  f"... the server's player is paused, nothing loaded ({types(got)})")
            st = await H.state(http, "box")
            check(st["local"] is not None and st["players"] == 1 and st["playing"] is False,
                  f"state: local set, one player (the browser), paused ({st['local']}, {st['players']})")

            # ---- the remote and the end of a track drive only the browser
            await remote.send_json({"type": "cmd", "cmd": "play"})
            got = await H.drain(web1)
            check({"type": "control", "action": "play"} in got, f"remote Play -> the browser ({types(got)})")
            check(not plays(await H.drain(box)), "... the server's player gets nothing")
            await web1.send_json({"type": "status", "item": ids[0], "playing": True, "position": 2.0, "duration": 4})
            await box.send_json({"type": "status", "item": ids[0], "playing": False, "position": 0.1, "duration": 4})
            await asyncio.sleep(0.3)
            st = await H.state(http, "box")
            check(st["playing"] is True and abs(st["position"] - 2.0) < 0.01,
                  f"the browser's status counts, the server player's is ignored ({st['playing']}, {st['position']})")
            await box.send_json({"type": "ended", "item": ids[0]})
            check(not plays(await H.drain(web1, 0.6)), "an `ended` from the parked server player is ignored")
            await web1.send_json({"type": "ended", "item": ids[0]})
            ld, _ = await until(web1, "load")
            check(ld and ld["item"]["id"] == ids[1] and ld["autoplay"] is True, "browser track end: the next plays there")
            check(not plays(await H.drain(box)), "... not on the server's player")
            await web1.send_json({"type": "status", "item": ids[1], "playing": True, "position": 0.3, "duration": 4})
            await remote.send_json({"type": "cmd", "cmd": "seek", "position": 2.5})
            got = await H.drain(web1)
            check({"type": "control", "action": "seek", "position": 2.5} in got, "remote seek -> the browser")

            # ---- the Apple TV on the headphones: the browser is not paused, its Play is not refused
            tv = await H.connect(http, "role=player&kind=tv")
            await tv.send_json({"type": "route", "sink": True})
            await tv.send_json({"type": "cmd", "cmd": "play_ids", "ids": [ids[3]]})
            await tv.send_json({"type": "status", "item": ids[3], "playing": True, "position": 0.2, "duration": 4})
            await H.drain(tv)
            got = await H.drain(web1, 0.6)
            check({"type": "control", "action": "pause"} not in got, f"Apple TV plays on the headphones: the browser keeps playing ({types(got)})")
            st = await H.state(http, "box")
            check(not st.get("notice"), f"... no 'in use' notice ({st.get('notice')})")
            await remote.send_json({"type": "cmd", "cmd": "pause"})
            await H.drain(web1)
            await web1.send_json({"type": "status", "item": ids[1], "playing": False, "position": 2.5, "duration": 4})
            await remote.send_json({"type": "cmd", "cmd": "play"})
            got = await H.drain(web1)
            check({"type": "control", "action": "play"} in got, f"... and its Play is not refused ({types(got)})")
            await remote.send_json({"type": "cmd", "cmd": "play_ids", "ids": ids})
            ld, _ = await until(web1, "load")
            check(ld and ld["autoplay"] is True, "... a new start plays in the browser (autoplay true)")
            await web1.send_json({"type": "status", "item": ids[0], "playing": True, "position": 0.5, "duration": 4})
            await H.drain(web1)

            # ---- volume: the browser's own, not the headphones'
            await H.drain(sink)
            await remote.send_json({"type": "volume", "percent": 55, "muted": False})
            got = await H.drain(web1)
            check({"type": "volume", "percent": 55, "muted": False} in got, "remote volume -> the browser")
            check(not of_type(await H.drain(sink), "volume"), "... not the headphones")
            await web1.send_json({"type": "output", "percent": 55, "muted": True})
            await asyncio.sleep(0.3)
            st = await H.state(http, "box")
            check(st["local"] == {"percent": 55, "muted": True}, f"the browser's volume shows in the state ({st['local']})")

            # ---- headphone buttons leave the browser's queue alone
            await tv.send_json({"type": "route", "sink": False})
            await H.drain(tv)
            await H.drain(web1)
            await sink.send_json({"type": "button", "cmd": "next", "session": "box"})
            check(not plays(await H.drain(web1, 0.6)), "headphone Next does not move the browser's queue")

            # ---- the server's player reconnects: it stays parked
            await box.close()
            box = await http.ws_connect(f"{H.WS}/ws?role=player&kind=box&sink=atv-audio")  # its first messages count
            check(not plays(await H.drain(box, 0.6)), "a reconnecting server player gets no load (parked)")
            st = await H.state(http, "box")
            check(st["local"] is not None and st["players"] == 1, f"... the browser still plays ({st['players']})")

            # ---- a second browser replaces the first
            await web1.send_json({"type": "status", "item": ids[0], "playing": True, "position": 3.0, "duration": 4})
            await asyncio.sleep(0.2)
            web2 = await http.ws_connect(f"{H.WS}/ws?role=player&kind=box&local=1")
            got = await H.drain(web1)
            check(of_type(got, "local_replaced"), f"the first browser is told it was replaced ({types(got)})")
            check(web1.closed or (await web1.receive(timeout=2)).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                                                            aiohttp.WSMsgType.CLOSING),
                  "... and its socket is closed")
            got = await H.drain(web2)
            loads = of_type(got, "load")
            check(loads and loads[-1]["item"]["id"] == ids[0] and loads[-1]["autoplay"] is False
                  and abs(loads[-1]["position"] - 3.0) < 0.5, f"the second browser gets the item, paused ({loads[-1:]})")
            st = await H.state(http, "box")
            check(st["players"] == 1 and st["local"] is not None, f"one player: the second browser ({st['players']})")
            check(not plays(await H.drain(box)), "... the server's player still gets nothing")

            # ---- the browser leaves: back to the server's player, paused at the browser's position
            await web2.send_json({"type": "status", "item": ids[0], "playing": True, "position": 3.2, "duration": 4})
            await asyncio.sleep(0.2)
            await web2.close()
            got = await H.drain(box)
            loads = of_type(got, "load")
            check(of_type(got, "sound") and loads and loads[-1]["item"]["id"] == ids[0] and loads[-1]["autoplay"] is False
                  and abs(loads[-1]["position"] - 3.2) < 0.6,
                  f"browser gone: the server's player gets sound + the item, paused, at the browser's position ({loads[-1:]})")
            st = await H.state(http, "box")
            check(st["local"] is None and st["players"] == 1 and st["playing"] is False,
                  f"state: local None, the server's player, paused ({st['local']}, {st['playing']})")
            await remote.send_json({"type": "cmd", "cmd": "play"})
            got = await H.drain(box)
            check({"type": "control", "action": "play"} in got, f"remote Play -> the server's player again ({types(got)})")
            await box.send_json({"type": "status", "item": ids[0], "playing": True, "position": 3.3, "duration": 4})
            await asyncio.sleep(0.3)
            st = await H.state(http, "box")
            check(abs(st["position"] - 3.3) < 0.01, "... its status counts again")
            await remote.send_json({"type": "volume", "percent": 44, "muted": False})
            got = await H.drain(sink)
            check({"type": "volume", "percent": 44, "muted": False} in got, "... and the volume is the headphones' again")

            # ---- /media/<id>?web=1: WavPack as FLAC for a browser; everything else unchanged
            async with http.get(f"{H.BASE}/media/{wv_id}?web=1") as r:
                body = await r.read()
                check(r.status == 200 and r.headers.get("Content-Type") == "audio/flac" and r.headers.get("X-Web-Copy") == "flac"
                      and body[:4] == b"fLaC", f"?web=1 on WavPack: a FLAC copy ({r.status}, {r.headers.get('Content-Type')})")
            copy = tmp / "cache" / "web" / f"{wv_id}.flac"
            check(copy.is_file(), "... cached in the cache's web folder")
            mt = copy.stat().st_mtime
            async with http.get(f"{H.BASE}/media/{wv_id}?web=1", headers={"Range": "bytes=4-99"}) as r:
                await r.read()
                check(r.status == 206, f"... Range works (seekable in a browser) ({r.status})")
            check(copy.stat().st_mtime == mt, "... built once")
            async with http.get(f"{H.BASE}/media/{wv_id}") as r:
                await r.read()
                check(r.headers.get("Content-Type") == "audio/x-wavpack" and "X-Web-Copy" not in r.headers,
                      f"without ?web=1: the WavPack file as before ({r.headers.get('Content-Type')})")
            async with http.get(f"{H.BASE}/media/{ids[0]}?web=1") as r:
                body = await r.read()
                check(r.status == 200 and "X-Web-Copy" not in r.headers and body[:4] == b"fLaC",
                      "?web=1 on a FLAC song: the original file")

            for ws in (sink, box, remote, tv):
                await ws.close()
        log = (tmp / "server.log").read_text()
        check("Traceback" not in log, "no traceback in the server log")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        sys.exit("needs ffmpeg")
    tmp = Path(tempfile.mkdtemp(prefix="atv-boxlocal-"))
    try:
        asyncio.run(main(tmp))
    finally:
        if failed:
            print(f"server log kept: {tmp / 'server.log'}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'FAILED' if failed else 'OK'}: {failed} failure(s)")
    sys.exit(1 if failed else 0)
