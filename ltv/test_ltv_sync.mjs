// LTVPlayer 0.8.3: the position the headphones follow.   node ltv/test_ltv_sync.mjs
// mediaclock.js against the LG C4's behaviour (currentTime moves every ~200 ms, "playing" long before it moves), engine.js
// with a file whose picture starts late (item.vlead), ws.js choosing the server clock on a Wi-Fi that stalls.
const dir = new URL("../server/static/ltv/", import.meta.url);
let t = 0, failed = 0;
Object.defineProperty(globalThis, "performance", { value: { now: () => t }, configurable: true });
globalThis.setInterval = () => 0;
const { MediaClock } = await import(new URL("mediaclock.js", dir));
const { Engine } = await import(new URL("engine.js", dir));
const { Socket } = await import(new URL("ws.js", dir));
const check = (ok, label) => { console.log((ok ? "PASS " : "FAIL ") + label); if (!ok) failed += 1; };

// a TV: stands until `runs`, then currentTime in steps of 0.2 s
const tv = (from, runs) => (now) => (now < runs ? from : from + Math.floor((now - runs) / 200) * 0.2);
function follow(mc, src, from, to, onLook, every = 20) {
  for (t = from; t <= to; t += every) { mc.look(t, src(t)); onLook?.(t); }
}
{
  const mc = new MediaClock(), src = tv(40, 1000);
  let first = null, worst = 0;
  follow(mc, src, 0, 6000, (now) => {
    if (!mc.steady) return;
    first ??= now;
    worst = Math.max(worst, Math.abs(mc.position(now) - (40 + (now - 1000) / 1000)));
  });
  check(first > 1400 && first < 1800, `steady only after three steps (${first} ms, the picture moves from 1000)`);
  check(worst < 0.03, `position between the steps is right within 30 ms (${Math.round(worst * 1000)} ms)`);
  follow(mc, () => src(6000), 6020, 7000);
  check(!mc.steady, "the picture stands for 0.7 s: not steady");
}
{
  const mc = new MediaClock(), src = tv(0, 0);
  follow(mc, src, 0, 3000);
  t = 3270; mc.look(t, src(t));   // the page was busy: a step seen late
  let ok = true;
  follow(mc, src, 3280, 5000, (now) => { ok &&= mc.steady && Math.abs(mc.position(now) - now / 1000) < 0.03; });
  check(ok, "a busy page (one late look) neither stops nor moves the clock");
  const jump = (now) => src(now) + 60;
  let wrong = false;
  follow(mc, jump, 5020, 8000, (now) => { if (now > 6000 && !(mc.steady && Math.abs(mc.position(now) - 60 - now / 1000) < 0.03)) wrong = true; });
  check(!wrong, "a jump in the file: on the new line within 1 s");
}
{
  const ev = {}, sent = [];
  const v = { currentTime: 0, readyState: 4, duration: 121, paused: false, ended: false, seeking: false, buffered: { length: 0 },
              addEventListener: (n, f) => { ev[n] = f; }, play: () => Promise.resolve(), pause() {}, load() {}, src: "",
              getAttribute() { return this.src; }, removeAttribute() { this.src = ""; } };
  const e = new Engine(v, { log() {}, send: (m) => sent.push(m), cmd() {} }, { item() {}, present() {}, changed() {}, notice() {} });
  const late = { id: 1, kind: "video", title: "Late", duration: 121, vlead: 3.08 };
  e.load({ item: late, position: 0, autoplay: true });
  ev.loadedmetadata();
  check(v.currentTime === 0 && e.L.seeks === 0, "late picture: a start at 0 seeks nowhere");
  v.currentTime = 40;
  check(Math.abs(e.position() - 43.08) < 1e-6, "late picture: file time = currentTime + 3.08");
  e.seekTo(60, "server");
  check(Math.abs(v.currentTime - 56.92) < 1e-6 && Math.abs(e.position() - 60) < 1e-6, "... a seek to 60 lands on 60 of the file");
  e.seekTo(1, "server");
  check(v.currentTime === 0, "... a seek before the first picture goes to the first picture");
  v.currentTime = 121;
  check(e.position() === 121, "... never past the end");
  e.load({ item: late, position: 50, autoplay: true });
  v.currentTime = 0;
  ev.loadedmetadata();
  check(Math.abs(v.currentTime - 46.92) < 1e-6, "... resumed at 50 of the file");
  e.load({ item: { id: 2, kind: "video", title: "Plain", duration: 90, vlead: 0 }, position: 0, autoplay: true });
  v.currentTime = 10;
  check(e.position() === 10, "normal video: unchanged");
}
{
  const s = new Socket({});
  s.openedAt = t = 0;
  check(!s.clockGood(), "no pong yet: the clock is not good");
  s.sentAt.set(1, 0); t = 900; s.pong({ n: 1, t: 500 + 0.89 });      // a stall on the way there: wrong by 0.44 s
  check(!s.clockGood(), "a pong after 900 ms: not good enough to start the sound");
  s.sentAt.set(2, 1000); t = 1006; s.pong({ n: 2, t: 501.003 });
  check(s.clockGood() && Math.abs(s.serverNow() - 501.006) < 0.001, "a 6 ms pong: right and good");
  s.sentAt.set(3, 9000); t = 9500; s.pong({ n: 3, t: 509.4 });
  check(Math.abs(s.serverNow() - 509.5) < 0.001, "a later slow pong changes nothing");
  const w = new Socket({});
  w.openedAt = 0; w.sentAt.set(1, 0); t = 900; w.pong({ n: 1, t: 500.45 });
  t = 4100;
  check(w.clockGood(), "always slow pongs: after 4 s the best one must do");
}
console.log(failed ? `${failed} FAILED` : "all passed");
process.exit(failed ? 1 : 0);
