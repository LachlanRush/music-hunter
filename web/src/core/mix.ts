// My own sets (§20.15): a transition counted in each song's bars, turned into seconds the way the Pi does (mix.py),
// so the editor can preview a change before it's saved.
import type { EditorData, Grid, Transition } from "./api";

/** Where bar `i` starts (beyond the grid, counted on from its ends). */
export function atBar(g: Grid, i: number): number {
  const bars = g.bars, bar = 240 / g.bpm;
  if (i >= 0 && i < bars.length) return bars[i];
  return i >= bars.length ? bars[bars.length - 1] + (i - bars.length + 1) * bar : bars[0] + i * bar;
}

/** The bar a place in the song falls in, with how far through it (atBar's other way round). */
export function barAt(g: Grid, t: number): number {
  const bars = g.bars, bar = 240 / g.bpm, last = bars.length - 1;
  if (t < bars[0]) return (t - bars[0]) / bar;
  if (t >= bars[last]) return last + (t - bars[last]) / bar;
  let lo = 0, hi = last;                         // bars[lo] ≤ t < bars[hi]
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (bars[m] <= t) lo = m; else hi = m; }
  return lo + (t - bars[lo]) / (bars[hi] - bars[lo]);
}

/** Kept inside both songs: the overlap can run to the end of each one's last whole bar at most. */
export function clampBars(d: EditorData, aOut: number, bIn: number, bars: number): [number, number, number] {
  const endA = (d.a.last_bar ?? 0) + 1, endB = (d.b.last_bar ?? 0) + 1;
  if (endA < bars || endB < bars) bars = Math.min(bars, Math.max(1, endA), Math.max(1, endB));
  return [Math.max(0, Math.min(Math.round(aOut), endA - bars)), Math.max(0, Math.min(Math.round(bIn), endB - bars)), bars];
}

/** The transition for these bars, as the player wants it (seconds in each song's own audio). */
export function times(d: EditorData, aOut: number, bIn: number, bars: number, saved = false): Transition {
  const ga = d.a.grid, gb = d.b.grid;
  if (!ga || !gb || !d.a.duration_s || !d.b.duration_s) return {a: d.a.id, b: d.b.id, ok: false, reason: "grid"};
  [aOut, bIn, bars] = clampBars(d, aOut, bIn, bars);
  const a_out_s = atBar(ga, aOut), a_end_s = Math.min(atBar(ga, aOut + bars), d.a.duration_s);
  const b_in_s = atBar(gb, bIn), b_end_s = Math.min(atBar(gb, bIn + bars), d.b.duration_s);
  return {a: d.a.id, b: d.b.id, ok: a_end_s > a_out_s && b_end_s > b_in_s, saved, a_out_bar: aOut, b_in_bar: bIn, bars,
          a_out_s, a_end_s, b_in_s, b_end_s, a_bpm: ga.bpm, b_bpm: gb.bpm};
}

/** Where a transition's preview starts: `pre` bars before the overlap, in the first song's own audio (seconds). */
export function previewAt(tr: Transition, pre: number): number {
  return Math.max(0, (tr.a_out_s ?? 0) - pre * 240 / (tr.a_bpm || 120));
}

/** A song's waveform: one peak (0–255) every 1/per_s seconds, from the Pi's base64. */
export function decodePeaks(b64: string): Uint8Array {
  const s = atob(b64), out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}
