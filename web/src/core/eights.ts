// Where a song's 8 bars start (§20.21, 2026-12-31): the tempo, beats and bars are Rekordbox's own and stay as they are; I
// only mark which bar starts a new 8. One mark sets them for the whole song; another later, where bars were added in the
// middle, counts from there on. The same rules as the Pi's (mix.py, eight_lines).

/** The bar (its number, from 0) that starts nearest to `t`. */
export function nearestBar(bars: number[], t: number): number {
  let best = 0;
  bars.forEach((b, i) => { if (Math.abs(b - t) < Math.abs(bars[best] - t)) best = i; });
  return best;
}

/** The marks that change the count: one that falls on the 8s already counted from the mark before adds nothing. */
export function parts(marks: number[]): number[] {
  const m = [...new Set(marks)].sort((a, b) => a - b);
  return m.filter((x, i) => !i || (x - m[i - 1]) % 8 !== 0);
}

/** The bars that start a new 8, of a song with `n` bars: counted from each mark on to the next, from the first back to
 *  the song's start too. */
export function eightLines(n: number, marks: number[]): number[] {
  const starts = parts(marks), out: number[] = [];
  starts.forEach((at, k) => {
    for (let i = k ? at : at % 8; i < (starts[k + 1] ?? n); i += 8) out.push(i);
  });
  return out;
}

/** The marks that would give these lines (the ones the PC found, before I change them). */
export function marksOf(lines: number[]): number[] {
  return lines.filter((x, i) => !i || (x - lines[i - 1]) !== 8);
}

/** A bar marked as the start of a new 8. On the lines already: nothing changes. Within 8 bars of the mark made just
 *  before (`last`): I'm correcting that one. The first of all: the whole song counts from it. */
export function mark(n: number, marks: number[], auto: number[], bar: number, last: number | null): number[] {
  if (eightLines(n, marks.length ? marks : marksOf(auto)).includes(bar)) return marks;
  const kept = last != null && Math.abs(bar - last) < 8 ? marks.filter((m) => m !== last) : marks;
  return [...kept, bar].sort((a, b) => a - b);
}

/** The lines moved by a bar (`by` ±1), in the part of the song that `bar` is in. */
export function shift(n: number, marks: number[], auto: number[], bar: number, by: number): number[] {
  const m = marks.length ? [...marks] : marksOf(auto);
  if (!m.length) return m;
  let k = 0;
  m.forEach((x, i) => { if (i && x <= bar) k = i; });
  let to = m[k] + by;
  if (k === 0) to = ((to % 8) + 8) % 8 + Math.floor(m[0] / 8) * 8;     // (it counts back to the start: any of its lines will do)
  if (to >= n) to -= 8;
  if (k > 0 && to <= m[k - 1]) return m;
  m[k] = to;
  return m.sort((a, b) => a - b);
}

/** A click on each of `clicks` as the song plays past it (Web Audio, timed from the player's place in the song). */
export class Clicker {
  private ctx: AudioContext | null = null;
  private timer: ReturnType<typeof setInterval> | null = null;
  private done = new Set<number>();
  private last = -1;

  /** `now`: the song playing and its place (own seconds) and rate (own seconds per second), or null. */
  start(id: number, clicks: {t: number; eight: boolean}[], now: () => {id: number; t: number; rate: number} | null): void {
    this.stop();
    const ctx = this.ctx ??= new AudioContext();
    void ctx.resume();
    this.done.clear();
    this.last = -1;
    this.timer = setInterval(() => {
      const s = now();
      if (!s || s.id !== id) return;
      if (s.t < this.last - 0.3) this.done.clear();            // played again from earlier
      this.last = s.t;
      const lat = (ctx as AudioContext & {outputLatency?: number}).outputLatency || ctx.baseLatency || 0;
      clicks.forEach((c, i) => {
        const wait = (c.t - s.t) / (s.rate || 1);
        if (this.done.has(i) || wait < 0 || wait > 0.3) return;
        this.done.add(i);
        this.click(ctx, ctx.currentTime + Math.max(0, wait - lat), c.eight);
      });
    }, 25);
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  private click(ctx: AudioContext, at: number, high: boolean): void {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.frequency.value = high ? 1760 : 1100;
    g.gain.setValueAtTime(0, at);
    g.gain.linearRampToValueAtTime(high ? 0.5 : 0.3, at + 0.002);
    g.gain.exponentialRampToValueAtTime(0.001, at + 0.06);
    o.connect(g).connect(ctx.destination);
    o.start(at);
    o.stop(at + 0.07);
  }
}
