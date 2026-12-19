import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PlayLog, type Obs } from "../playlog";

const obs = (key: string, extra: Partial<Obs> = {}): Obs =>
  ({key, data: {track_id: Number(key)}, playing: true, loading: false, pos: 0, d: 300, ...extra});

describe("playback log (thread #109)", () => {
  let sent: [string, Record<string, unknown>][];
  let log: PlayLog;
  beforeEach(() => { vi.useFakeTimers(); sent = []; log = new PlayLog((k, d) => sent.push([k, d])); });
  afterEach(() => vi.useRealTimers());
  const kinds = () => sent.map(([k]) => k);

  it("logs a song once it plays, then pauses and plays, but not a brief pause or the song being left", () => {
    log.observe(obs("1", {playing: false, loading: true}));
    expect(sent).toEqual([]);
    log.observe(obs("1", {pos: 0.2}));
    log.observe(obs("1", {pos: 30}));                     // (time passing: nothing)
    expect(sent).toEqual([["song", {track_id: 1, state: "playing", pos: 0.2}]]);
    log.observe(obs("1", {playing: false, pos: 40}));     // a stall or a copy swapping in…
    vi.advanceTimersByTime(300);
    log.observe(obs("1", {pos: 40.3}));                   // … over within the second
    log.observe(obs("1", {playing: false, pos: 50}));     // a real pause
    vi.advanceTimersByTime(1500);
    log.observe(obs("1", {pos: 50}));
    log.seek(50, 120);
    log.observe(obs("1", {playing: false, pos: 130}));    // pausing to change song
    log.observe(obs("2", {playing: false, loading: true}));
    vi.advanceTimersByTime(1500);
    log.observe(obs("2"));
    expect(kinds()).toEqual(["song", "pause", "play", "seek", "song"]);
    expect(sent[1][1]).toMatchObject({pos: 50});
    expect(sent[3][1]).toMatchObject({from: 50, to: 120});
  });

  it("an end, a song loaded paused, a song skipped before it started, and set lines after their song", () => {
    log.observe(obs("1", {playing: false, loading: true}));
    log.line(0, {line: 1});                                // (shown before the set's own line goes)
    log.observe(obs("1"));
    log.line(400, {line: 2});
    log.observe(obs("1", {playing: false, pos: 299.5}));
    vi.advanceTimersByTime(1500);
    log.observe(obs("2", {playing: false, loading: true}));
    log.observe(obs("3", {playing: false}));               // 2 never started; 3 loaded, left paused
    vi.advanceTimersByTime(1500);
    expect(sent.map(([k, d]) => [k, d.state ?? d.line ?? d.pos])).toEqual([
      ["song", "playing"], ["set_line", 1], ["set_line", 2], ["end", 299.5], ["song", "not started"], ["song", "paused"]]);
    expect(sent[2][1]).toMatchObject({set_pos: 400, track_id: 1});
  });
});
