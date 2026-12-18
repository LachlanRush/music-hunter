import { describe, expect, it } from "vitest";
import { fitTaps, tappedBars } from "../taps";
import type { Grid } from "../api";

describe("tapping a beat grid", () => {
  const grid: Grid = {bpm: 120, bars: Array.from({length: 50}, (_, i) => 0.25 + 2 * i), anchor: 0, source: "ours", fix: {beats: 0, ms: 0}};

  it("one tap lines the bars up there and keeps the tempo", () => {
    const f = fitTaps([19.15], 120)!;
    expect(f).toEqual({at: 19.15, bpm: null, off: false});
    const bars = tappedBars(f, grid, 100);
    expect(bars[0].t).toBeCloseTo(1.15);
    expect(bars.find((b) => Math.abs(b.t - 19.15) < 1e-9)?.phrase).toBe(true);
    expect(bars.find((b) => Math.abs(b.t - 21.15) < 1e-9)?.phrase).toBe(false);
  });

  it("taps on later 8-bar lines give the tempo (one skipped is fine)", () => {
    // really 121 BPM: 8 bars = 15.868 s; taps a little off, the third line skipped
    const p = 8 * 240 / 121;
    const f = fitTaps([10, 10 + p + 0.01, 10 + 3 * p - 0.01], 120)!;
    expect(f.off).toBe(false);
    expect(f.bpm!).toBeCloseTo(121, 0);
    const bars = tappedBars(f, grid, 100);
    expect(bars[1].t - bars[0].t).toBeCloseTo(240 / f.bpm!);
    expect(bars.filter((b) => b.phrase).some((b) => Math.abs(b.t - f.at) < 1e-6)).toBe(true);
  });

  it("taps that aren't 8 bars apart count only the first", () => {
    expect(fitTaps([10, 18], 120)).toEqual({at: 10, bpm: null, off: true});   // 4 bars: rounds to 8 at a far tempo
  });
});
