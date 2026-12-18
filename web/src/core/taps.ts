// Fix grid by tapping (§20.15, 2026-12-18): I tap the first beat of each new 8 bars while the song plays. One tap lines
// the bars up there; more taps (on later 8-bar lines) also give the tempo. Then it plays again with a click on each
// bar (a higher one on each 8) so I can hear it before keeping it.
import type { Grid } from "./api";

export interface TapFit {
  at: number;            // a phrase line (s, in the song's own audio): where the first tap's 8 bars start
  bpm: number | null;    // from the taps (two or more 8-bar lines apart), else null: the grid's own tempo kept
  off: boolean;          // the taps didn't fit 8-bar lines at a tempo near the grid's (only the first is used)
}

const MAX_TEMPO_CHANGE = 0.1;    // a tapped tempo more than ±10% from the grid's: taps that weren't 8 bars apart

/** The phrase line and tempo my taps say: each tap counted in 8-bar steps from the first (at the grid's tempo), then
 *  a straight line through them (least squares). */
export function fitTaps(taps: number[], gridBpm: number): TapFit | null {
  if (!taps.length) return null;
  const t0 = taps[0], phrase = 8 * 240 / gridBpm;
  const pts = taps.map((t) => ({n: Math.round((t - t0) / phrase), t}));
  const ns = new Set(pts.map((p) => p.n));
  if (ns.size < 2) {                                          // one line tapped (maybe more than once): its mean
    const same = pts.filter((p) => p.n === 0);
    return {at: same.reduce((s, p) => s + p.t, 0) / same.length, bpm: null, off: false};
  }
  const k = pts.length, mn = pts.reduce((s, p) => s + p.n, 0) / k, mt = pts.reduce((s, p) => s + p.t, 0) / k;
  const slope = pts.reduce((s, p) => s + (p.n - mn) * (p.t - mt), 0) / pts.reduce((s, p) => s + (p.n - mn) ** 2, 0);
  const bpm = 8 * 240 / slope;
  if (!(slope > 0) || Math.abs(bpm / gridBpm - 1) > MAX_TEMPO_CHANGE) return {at: t0, bpm: null, off: true};
  return {at: mt - slope * mn, bpm: Math.round(bpm * 100) / 100, off: false};
}

/** The bars the fit makes (s, the song's own audio), with which of them start an 8-bar phrase. */
export function tappedBars(fit: TapFit, g: Grid, duration: number): {t: number; phrase: boolean}[] {
  if (fit.bpm) {
    const bar = 240 / fit.bpm, out: {t: number; phrase: boolean}[] = [];
    const first = fit.at - Math.floor(fit.at / bar) * bar;
    for (let t = first, i = Math.round((first - fit.at) / bar); t < duration; t += bar, i++) out.push({t, phrase: ((i % 8) + 8) % 8 === 0});
    return out;
  }
  // the grid's own bars, moved so the nearest one is on the tap
  let near = 0;
  g.bars.forEach((b, i) => { if (Math.abs(b - fit.at) < Math.abs(g.bars[near] - fit.at)) near = i; });
  const shift = fit.at - g.bars[near];
  return g.bars.map((b, i) => ({t: b + shift, phrase: ((i - near) % 8 + 8) % 8 === 0})).filter((x) => x.t >= 0);
}

/** A click on each of `clicks` as the song plays past it (Web Audio, timed from the player's place in the song). */
export class Clicker {
  private ctx: AudioContext | null = null;
  private timer: ReturnType<typeof setInterval> | null = null;
  private done = new Set<number>();
  private last = -1;

  /** `now`: the song playing and its place (own seconds) and rate (own seconds per second), or null. */
  start(id: number, clicks: {t: number; phrase: boolean}[], now: () => {id: number; t: number; rate: number} | null): void {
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
        this.click(ctx, ctx.currentTime + Math.max(0, wait - lat), c.phrase);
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
