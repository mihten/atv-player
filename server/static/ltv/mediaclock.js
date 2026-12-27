// LTVPlayer: where the picture really is, for the headphones' clock.
// Measured on the LG C4 (2026-12-27): video.currentTime moves only every ~200 ms (in steps of ~0.2 s), and the element says
// "playing" 0.5-1 s before it moves at all. Sent as it is, the headphones start too early and see errors of up to 0.2 s
// that are not there: a jump at every start. So: note the moment of every step, lay the line "position = now + base"
// through the steps of the last 2 s, and call it steady only after three steps on one line.

const STEPS = 10;         // steps kept (~2 s)
const NEED = 3;           // steps on one line before it counts as running
const TOLERANCE = 0.12;   // s a step may lie off the line
const GAP = 60;           // ms between two looks: longer = the page was busy, a step seen now is seen late
const STOPPED = 700;      // ms without a step: the picture stands

export class MediaClock {
  constructor() { this.reset(); }

  reset() {
    this.last = null;      // currentTime at the last look
    this.lookAt = null;
    this.stepAt = null;
    this.bases = [];       // position - now (s) of the last steps
    this.off = 0;          // steps in a row that do not fit the line
  }

  /** One look at the element (every ~20 ms). now in ms (performance.now), t = currentTime in s. */
  look(now, t) {
    const late = this.lookAt !== null && now - this.lookAt > GAP;
    this.lookAt = now;
    if (this.last === null) { this.last = t; return; }
    if (t === this.last) {
      if (this.stepAt !== null && now - this.stepAt > STOPPED) { this.reset(); this.last = t; this.lookAt = now; }
      return;
    }
    this.last = t;
    this.stepAt = now;
    if (late) return;
    const base = t - now / 1000;
    if (this.bases.length && Math.abs(base - this.base()) > TOLERANCE) {
      this.off += 1;
      if (this.off < 2) return;   // one odd step alone does not count
      this.bases = [];
    }
    this.off = 0;
    this.bases.push(base);
    if (this.bases.length > STEPS) this.bases.shift();
  }

  /** The step seen with the least delay gives the line. */
  base() { return Math.max(...this.bases); }

  get steady() { return this.bases.length >= NEED; }

  position(now) { return now / 1000 + this.base(); }
}
