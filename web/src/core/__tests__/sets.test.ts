import { describe, expect, it } from "vitest";
import type { Playlist, SetLine, Track } from "../api";
import type { Engine, EngineEvent } from "../engine";
import { Player } from "../player";
import { PlayLog } from "../playlog";
import { clock, currentLine, litLines } from "../sets";

const line = (position: number, start_s: number | null, extra: Partial<SetLine> = {}): SetLine => ({
  position, start_s, estimated: false, raw: "", artist: `A${position}`, title: `T${position}`, status: "found",
  reason: null, track_id: 100 + position, similarity: null, heard: false, suggestion: null, ...extra,
});

class FakeEngine implements Engine {
  loaded: {url: string; at: number}[] = [];
  paused = true;
  time = 0;
  duration = 3600;
  private ls = new Set<(e: EngineEvent) => void>();
  load(url: string, at = 0) { this.loaded.push({url, at}); this.time = at; }
  async play() { this.paused = false; this.emit({type: "playing"}); }
  pause() { this.paused = true; }
  seek(s: number) { this.time = s; }
  setGain() {}
  setVolume() {}
  preload() {}
  on(l: (e: EngineEvent) => void) { this.ls.add(l); return () => this.ls.delete(l); }
  emit(e: EngineEvent) { for (const l of this.ls) l(e); }
}

const song = (id: number): Track => ({
  id, artist: `A${id - 100}`, title: `T${id - 100}`, duration_s: 200, gain_db: 0, bpm: 120, bpm_shown: 120, stars: null,
  status: "member", audio: `/audio/${id}`, art: `/art/${id}`, rate: 1, tempo_note: "", starred_at: null, added_at: null,
  position: id - 100, bpm_override: null,
});

describe("set lines", () => {
  const lines = [line(0, 0), line(1, 240), line(2, 240, {title: "with"}), line(3, null), line(4, 600, {status: "id", track_id: null})];

  it("finds the line playing and lights the outgoing one for the overlap", () => {
    expect(currentLine(lines, 100)?.position).toBe(0);
    expect(currentLine(lines, 700)?.position).toBe(4);
    expect([...litLines(lines, 250, 30)].sort()).toEqual([0, 1, 2]);    // just after the change: both, and the "w/"
    expect([...litLines(lines, 300, 30)].sort()).toEqual([1, 2]);
    expect(litLines([line(0, 60)], 10, 30).size).toBe(0);              // before the first song
  });

  it("formats times", () => {
    expect(clock(65)).toBe("1:05");
    expect(clock(3723)).toBe("1:02:03");
  });
});

describe("playing a set", () => {
  it("plays the set's file from a time, names the song playing, and a tapped song plays on its own", async () => {
    const engine = new FakeEngine();
    const player = new Player(engine, () => {});
    const p: Playlist = {
      id: 9, name: "Big Set", description: "Boiler Room", image: "/cover/9", tracks: [song(100), song(101)], min_stars: 0,
      back_restart_s: 5, phone_headroom_db: 6, folder_id: null, kind: "set",
      tempo: {on: false, bpm: null, target: 120, auto: 120, max_stretch: 1},
      set: {source: "youtube", url: "", title: "Big Set", channel: "Boiler Room", duration_s: 3600, track_id: 50,
            gain_db: -2, tracklist: "comment", info: {}, overlap_s: 30, lines: [line(0, 0), line(1, 240)]},
    } as Playlist;
    player.playSet(p, 250);
    await new Promise((r) => setTimeout(r, 0));
    expect(engine.loaded.at(-1)).toEqual({url: "/audio/50", at: 250});
    expect(player.isSet(9)).toBe(true);
    engine.emit({type: "time"});
    let s = player.state.get();
    expect(s.source?.set).toBe(true);
    expect([s.track?.title, s.track?.artist, s.track?.art]).toEqual(["T1", "A1", "/art/101"]);
    player.next();                                                       // the last song: nothing after it
    expect(engine.time).toBe(250);
    engine.time = 100;
    player.next();                                                       // next: the next song in the set
    expect(engine.time).toBe(240);
    engine.time = 300;
    player.prev();                                                       // a while in: back to its start
    expect(engine.time).toBe(240);
    player.prev();                                                       // at its start: the song before
    expect(engine.time).toBe(0);
    player.playSet(p, 10);                                               // a time in the same set: a seek
    expect(engine.time).toBe(10);
    engine.emit({type: "time"});
    expect(player.state.get().track?.title).toBe("T0");
    expect(player.state.get().skip).toBe(true);                          // ±10 s in place of previous / next (#91)
    player.skipBy(10);
    expect(engine.time).toBe(20);
    player.skipBy(-30);                                                  // not before the start
    expect(engine.time).toBe(0);
    engine.time = 3595;
    player.skipBy(10);                                                   // nor past the end
    expect(engine.time).toBe(3599);
    player.playSet(p, 10);
    player.play(p, {first: 101});
    await new Promise((r) => setTimeout(r, 0));
    s = player.state.get();
    expect(engine.loaded.at(-1)?.url).toBe("/audio/101");
    expect(s.source?.set).toBeFalsy();
    expect(s.skip).toBe(false);                                          // a song from the set: previous / next again
    player.skipBy(10);
    expect(engine.time).toBe(0);
    expect(player.isCurrent(9, 101)).toBe(true);
  });
});

describe("naming the song playing in a set (thread #104)", () => {
  it("uses the found song's own names, and Unreleased for an artist's unreleased song", async () => {
    const engine = new FakeEngine();
    const player = new Player(engine, () => {});
    const p = {
      id: 25, name: "Paradise City", description: null, image: null, tracks: [song(100)], min_stars: 0,
      back_restart_s: 5, phone_headroom_db: 6, folder_id: null, kind: "set",
      tempo: {on: false, bpm: null, target: 120, auto: 120, max_stretch: 1},
      set: {source: "youtube", url: "", title: "Paradise City", channel: "Radio", duration_s: 3600, track_id: 50,
            gain_db: 0, tracklist: "comment", info: {}, overlap_s: 30,
            lines: [line(0, 0, {artist: "T0", title: "A0"}),                         // written title first
                    line(1, 565, {artist: "Bryson Hill", title: null, status: "id", track_id: null, unreleased: true})]},
    } as Playlist;
    player.playSet(p, 10);
    await new Promise((r) => setTimeout(r, 0));
    engine.emit({type: "time"});
    let s = player.state.get();
    expect([s.track?.title, s.track?.artist]).toEqual(["T0", "A0"]);
    player.seek(1002);
    engine.emit({type: "time"});
    s = player.state.get();
    expect([s.track?.title, s.track?.artist]).toEqual(["Unreleased", "Bryson Hill"]);
  });
});

describe("a set in the playback log (thread #109)", () => {
  it("logs the set's song, then each change of the song shown with its line and the place in the set", async () => {
    const sent: [string, Record<string, unknown>][] = [];
    const engine = new FakeEngine();
    const player = new Player(engine, () => {}, new PlayLog((k, d) => sent.push([k, d])));
    const p = {
      id: 701, name: "Paradise City", description: null, image: null, tracks: [song(100), song(101)], min_stars: 0,
      back_restart_s: 5, phone_headroom_db: 6, folder_id: null, kind: "set",
      tempo: {on: false, bpm: null, target: 120, auto: 120, max_stretch: 1},
      set: {source: "youtube", url: "", title: "Paradise City", channel: "Sam Alfred", duration_s: 3600, track_id: 50,
            gain_db: 0, tracklist: "comment", info: {}, overlap_s: 30, lines: [line(0, 0), line(1, 565)]},
    } as Playlist;
    player.playSet(p, 500);
    await new Promise((r) => setTimeout(r, 0));
    engine.time = 566;
    engine.emit({type: "time"});
    player.seek(1002);
    engine.emit({type: "time"});
    expect(sent.map(([k, d]) => [k, d.line ?? d.state ?? d.to])).toEqual(
      [["song", "playing"], ["set_line", 0], ["set_line", 1], ["seek", 1002]]);
    expect(sent[0][1]).toMatchObject({src: "set", pid: 701, track_id: 50, pos: 500});
    expect(sent[2][1]).toMatchObject({set_pos: 566, line_start: 565, line_title: "T1", line_artist: "A1", line_track_id: 101});
  });
});
