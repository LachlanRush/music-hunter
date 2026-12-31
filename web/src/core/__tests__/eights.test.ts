import { describe, expect, it } from "vitest";
import { eightLines, mark, marksOf, nearestBar, parts, shift } from "../eights";

describe("the 8 bars I mark", () => {
  it("one mark counts through the whole song, both ways", () => {
    expect(eightLines(30, [10])).toEqual([2, 10, 18, 26]);
    expect(eightLines(10, [])).toEqual([]);
  });

  it("another later counts from its own place on; one on the count changes nothing", () => {
    expect(eightLines(50, [10, 36])).toEqual([2, 10, 18, 26, 34, 36, 44]);      // (as mix.py: tests/test_mix.py)
    expect(eightLines(50, [10, 34])).toEqual([2, 10, 18, 26, 34, 42]);
    expect(parts([36, 10, 10, 18])).toEqual([10, 36]);
    expect(marksOf([2, 10, 18, 26, 34, 36, 44])).toEqual([2, 36]);
  });

  it("a tap goes to the nearest bar", () => {
    const bars = [0.25, 2.25, 4.25, 6.25];
    expect(nearestBar(bars, 4.6)).toBe(2);
    expect(nearestBar(bars, 0)).toBe(0);
    expect(nearestBar(bars, 99)).toBe(3);
  });

  const auto = [0, 8, 16, 24, 32, 40];
  it("the first tap off the lines moves the whole song; on them, nothing", () => {
    expect(mark(48, [], auto, 16, null)).toEqual([]);
    expect(mark(48, [], auto, 17, null)).toEqual([17]);
  });
  it("tapping again within 8 bars corrects the last tap; further on, it counts from there", () => {
    expect(mark(48, [17], auto, 19, 17)).toEqual([19]);
    expect(mark(48, [17], auto, 35, 17)).toEqual([17, 35]);
    expect(mark(48, [17], auto, 19, null)).toEqual([17, 19]);                   // (a mark saved earlier isn't a slip)
    expect(mark(48, [20], auto, 3, 20)).toEqual([3, 20]);                       // before it: the start counts from 3
  });

  it("the arrows move the part I'm in", () => {
    expect(eightLines(48, shift(48, [], auto, 5, 1))).toEqual([1, 9, 17, 25, 33, 41]);
    expect(eightLines(48, shift(48, [], auto, 5, -1))).toEqual([7, 15, 23, 31, 39, 47]);
    expect(shift(48, [2, 36], auto, 40, 1)).toEqual([2, 37]);
    expect(shift(48, [2, 36], auto, 20, 1)).toEqual([3, 36]);
    expect(shift(48, [2, 3], auto, 5, -1)).toEqual([2, 3]);                     // (not past the part before)
  });
});
