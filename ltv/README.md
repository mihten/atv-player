# LTVPlayer (LG webOS TV)

A web app for LG webOS TVs that plays the media server's music videos and songs on the TV itself, with the look of the
Apple TV app. It has its own queue on the server (session `ltv`), next to the Apple TV's and the iPhone's.

Two parts:

- **The app**: `server/static/ltv/`, plain ES modules and one CSS file, no framework and no build step. The media server
  hosts it at `/static/ltv/index.html`, so API, WebSocket, media and covers share one origin.
- **The launcher**: `ltv/launcher/`, a small IPK for the TV. It checks that the server answers, then opens the hosted app.

An app update is therefore a normal server deploy. The TV loads the new files at the next start of the app; the launcher
stays installed as it is. A new launcher is needed only when the server's address, the icon or the name changes.

Developed and tested on the Chromium 132 engine. Older TV engines are untested.

## Build and install the launcher

Needs `sh`, `tar`, `gzip` and `ar`; no webOS SDK.

```sh
echo 'LTV_SERVER=http://<server>:8080' >> local.env   # git-ignored, at the repo root
ltv/build-ipk.sh out/                                  # writes out/com.mihten.ltvplayer_<version>_all.ipk
```

The server address is written into the package, so do not publish the built IPK. An existing file is never overwritten:
raise `version` in `launcher/appinfo.json` for a new build.

Install the IPK like any self-made webOS app: switch on LG's Developer Mode on the TV, then use LG's command line tools:

```sh
ares-install --device <tv> com.mihten.ltvplayer_<version>_all.ipk
```

`LTV_VARIANT=4k ltv/build-ipk.sh` builds a second launcher with its own id that draws the interface at 3840x2160. It ran
at clearly fewer frames per second in tests, without a visible gain. The normal build draws the interface at 1920x1080;
4K videos still play in 4K.

## Remote control

The app is operated with keys only. The Magic Remote's pointer and clicks do nothing.

| Key | In the player | In the menus |
| --- | --- | --- |
| OK | play / pause (held: quick menu) | open / start the focused tile |
| ▲ ▼ or CH− CH+ | previous / next | move (▲ ▼) |
| ◀ ▶ | jump back / forward (Settings → Playback) | move |
| Blue | quick menu | |
| Yellow | lyrics screen on / off | |
| Green | play / pause | play / pause |
| Red | stop | stop |
| Wheel | headphones volume (only with atv-audio) | |
| Back | the menu, playback goes on | one level up; twice on Home closes the app |

While the pointer is visible, a held OK does not reach the app: use Blue.

## What it plays

The TV decodes the original files. If one cannot be played, the queue moves on to the next
item; after three failures in a row it stops.

- Works: HEVC (also 4K 10-bit), H.264 and VP9 video; FLAC, Opus, AAC and MP3 sound.
- Does not work on the tested TV: ALAC and WavPack songs, MPEG-4 (DivX) video.
- **Covers inside MKV files must be attachments.** If the cover is stored as a second video track, the TV restarts the
  video near the beginning after a jump into the middle. Remuxing the file with the cover as an attachment fixes it.

## Sound

- **TV** (default): the TV plays the sound itself. An app cannot change it, so there is no equalizer here.
- **Headphones**: the picture stays on the TV, muted, and the sound comes from [atv-audio](../README.md#sound-through-atv-audio-optional)
  in step with it, with equalizer, Boost, Loudness, codec and lip sync. Switch in the quick menu, in Settings → Sound or in the web remote.

The TV reports its playback position only about every 200 ms and says "playing" before the picture moves.
`mediaclock.js` turns that into a steady clock for the headphones.

## Tests

The tests run in desktop Chromium against a throwaway server with a generated library; no TV is needed.

- `test_ltv_app.py`: engine, Home, lists, queue, reconnect
- `test_ltv_p5b.py`: Settings, lyrics, quick menu, Stop, headphones (with a fake atv-audio)
- `test_ltv_looks.py`: the looks Aurora, Noir and Vinyl
- `test_ltv_p6.py`: song player, dimming of still screens
- `test_ltv_release.py`: giving the video decoder back for the TV's screen saver
- `test_ltv_sync.mjs`: the clock the headphones follow (Node only)
- `server/test_ltv.py`, `server/test_ltv_sink.py`: the server side

```sh
SERVER_PY=<python with aiohttp, mutagen, pillow> python3 ltv/test_ltv_app.py [screenshot-dir]
node ltv/test_ltv_sync.mjs
```

The Python tests need `ffmpeg`, `aiohttp` and Playwright with Chromium. `LTV_TEST_PORT` changes the port. Desktop Chromium does not
play every format the TV plays (e.g. HEVC), so check codecs on the TV itself.

## Log lines

The app writes its log into the media server's log, marked `player[ltv]`: every start, load, jump, stall and end of an
item, key actions and frame rates.

```sh
journalctl -u atv-media | grep 'player\[ltv\]'
```
