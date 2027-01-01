import { afterEach, describe, expect, it, vi } from "vitest";
import type { Playlist, Track } from "../api";
import type { Engine, EngineEvent } from "../engine";
import { Player } from "../player";
import { PlayLog } from "../playlog";
import { buildQueue, playable, ShuffleRound, type KeyValue } from "../queue";

// A stand-in for the sound: records what it was asked to do, and lets a test end a song.
class FakeEngine implements Engine {
  loaded: string[] = [];
  preloaded: (string | null)[] = [];
  paused = true;
  time = 0;
  duration = 200;
  private ls = new Set<(e: EngineEvent) => void>();
  load(url: string) { this.loaded.push(url); this.time = 0; }
  async play() { this.paused = false; this.emit({type: "playing"}); }
  pause() { this.paused = true; }
  seek(s: number) { this.time = s; }
  setGain(_db?: number) {}
  setVolume() {}
  preload(url: string | null) { this.preloaded.push(url); }
  on(l: (e: EngineEvent) => void) { this.ls.add(l); return () => this.ls.delete(l); }
  emit(e: EngineEvent) { for (const l of this.ls) l(e); }
}

const track = (id: number, extra: Partial<Track> = {}): Track => ({
  id, artist: `A${id}`, title: `T${id}`, duration_s: 200, gain_db: 0, bpm: 140, bpm_shown: 140, stars: 3,
  status: "member", audio: `/audio/${id}`, art: null, rate: 1, tempo_note: "", starred_at: null, added_at: null,
  position: null, bpm_override: null, ...extra,
});
const playlist = (tracks: Track[], extra: Partial<Playlist> = {}): Playlist => ({
  id: 7, name: "No More", description: null, image: null, tracks, min_stars: 0, back_restart_s: 5,
  phone_headroom_db: 6, folder_id: null, tempo: {on: false, bpm: null, target: 140, auto: 140, max_stretch: 1}, ...extra,
});
const memory = (): KeyValue => { const m = new Map<string, string>(); return {getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, v)}; };
const flush = () => new Promise((r) => setTimeout(r, 0));

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe("queue", () => {
  it("plays To rate first, then the list, and leaves out songs without audio or below the star filter", () => {
    const ts = [track(1), track(2, {status: "added"}), track(3, {audio: null}), track(4, {stars: 1})];
    expect(playable(ts).map((t) => t.id)).toEqual([2, 1, 4]);
    expect(playable(ts, 3).map((t) => t.id)).toEqual([2, 1]);
  });

  it("starts at a tapped song and carries on round the list; Up next comes straight after it", () => {
    const ts = [1, 2, 3, 4].map((i) => track(i));
    expect(buildQueue(ts, ts, {first: 3}).map((t) => t.id)).toEqual([3, 4, 1, 2]);
    expect(buildQueue(ts, ts, {first: 3, upNext: [track(9)]}).map((t) => t.id)).toEqual([3, 9, 4, 1, 2]);
  });

  it("shuffle doesn't repeat a song until the round is over, and the last one heard goes last", () => {
    const ts = [1, 2, 3, 4].map((i) => track(i));
    const r = new ShuffleRound("7", memory());
    const first = r.order(ts);
    first.forEach((t) => r.mark(t.id));
    const again = r.order(ts);
    expect(new Set(again.map((t) => t.id))).toEqual(new Set([1, 2, 3, 4]));
    expect(again[again.length - 1].id).toBe(first[first.length - 1].id);
  });
});

describe("player", () => {
  it("plays a playlist, goes on to the next song when one ends, and fetches the one after ahead", async () => {
    const e = new FakeEngine();
    const p = new Player(e, () => {});
    p.play(playlist([1, 2, 3].map((i) => track(i))), {shuffle: false});
    await flush();
    expect(e.loaded).toEqual(["/audio/1"]);
    expect(p.state.get().track?.id).toBe(1);
    expect(e.preloaded).toContain("/audio/2");
    e.emit({type: "ended"});
    await flush();
    expect(e.loaded).toEqual(["/audio/1", "/audio/2"]);
    expect(p.state.get().prevTrack?.id).toBe(1);
    expect(p.state.get().nextTrack?.id).toBe(3);
  });

  it("back restarts a song a few seconds in, else goes to the one before", async () => {
    const e = new FakeEngine();
    const p = new Player(e, () => {});
    p.play(playlist([1, 2].map((i) => track(i))), {shuffle: false});
    await flush();
    p.next();
    await flush();
    e.time = 30;
    p.prev();
    expect(e.time).toBe(0);
    expect(p.state.get().track?.id).toBe(2);
    e.time = 2;
    p.prev();
    await flush();
    expect(p.state.get().track?.id).toBe(1);
  });

  it("asks for the stretched copy under Set to BPM, and plays the original until it's made", async () => {
    const e = new FakeEngine();
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      return {ok: true, json: async () => ({state: url.includes("/tempo/1?") ? "ready" : "rendering",
                                             url: url.includes("/tempo/1?") ? "/tempo/1/audio?rate=1.05&pl=7" : null})};
    }));
    const p = new Player(e, () => {});
    p.play(playlist([track(1, {rate: 1.05}), track(2, {rate: 0.97})]), {shuffle: false});
    await flush(); await flush();
    expect(e.loaded[0]).toBe("/tempo/1/audio?rate=1.05&pl=7");
    expect(p.state.get().rate).toBe(1.05);
    p.next();
    await flush(); await flush();
    expect(e.loaded[1]).toBe("/audio/2");                           // its copy isn't made yet
    expect(calls.some((c) => c.startsWith("/tempo/2?rate=0.97&pl=7"))).toBe(true);
    vi.unstubAllGlobals();
  });
});

describe("player, milestone 2", () => {
  it("follows Sort by sound and the star filter for the rest of the queue, keeping the song playing", async () => {
    const e = new FakeEngine();
    const p = new Player(e, () => {});
    const pl = playlist([track(1, {stars: 5}), track(2, {stars: 1}), track(3, {stars: 4}), track(4, {stars: 2})]);
    p.play(pl, {shuffle: false});
    await flush();
    p.setOrder(7, [1, 4, 3, 2]);
    expect(p.state.get().nextTrack?.id).toBe(4);
    p.update({...pl, min_stars: 3});
    expect(p.state.get().track?.id).toBe(1);
    expect(p.state.get().nextTrack?.id).toBe(3);
    expect(p.state.get().length).toBe(2);
  });

  it("plays through Recently deleted at the songs' own tempo", async () => {
    const e = new FakeEngine();
    const p = new Player(e, () => {});
    const del = [track(8, {rate: 1.1}), track(9, {audio: null}), track(10)].map((t) => ({...t, deleted_at: "2026-11-20 10:00:00"}));
    p.playDeleted(playlist([track(1)], {deleted: del}), 8);
    await flush();
    expect(e.loaded).toEqual(["/audio/8"]);
    expect(p.isCurrentDeleted(7, 8)).toBe(true);
    expect(p.isCurrent(7, 8)).toBe(false);
    expect(p.state.get().nextTrack?.id).toBe(10);
  });

  it("hears a set's From Liked songs one after another, at the set's tempo, and keeps going when one is added", async () => {
    const e = new FakeEngine();
    vi.stubGlobal("fetch", vi.fn(async (url: string) => ({ok: true, json: async () =>
      (url.startsWith("/tempo/20") ? {state: "ready", rate: 1.1, url: "/copy/20"} : {state: "ready", rate: 1, url: null})})));
    const p = new Player(e, {played: () => {}, added: () => {}, notice: () => {}});
    const pool = [track(20, {rate: 1.1}), track(21, {audio: null}), track(22)];
    const mix = {transitions: [], grids: {}, preview_bars: 4};
    const before = playlist([track(1)], {kind: "mix", mix, liked_pool: pool});
    p.playPool(before, 20);
    await vi.waitFor(() => expect(e.loaded).toEqual(["/copy/20"]));
    expect(p.isCurrentPool(7, 20)).toBe(true);
    expect(p.isCurrent(7, 20)).toBe(false);
    expect(p.isMix(7)).toBe(false);
    expect(p.state.get().nextTrack?.id).toBe(22);
    p.update(playlist([track(1), track(20, {rate: 1.1})], {kind: "mix", mix, liked_pool: pool.slice(1)}));   // + tapped
    await flush();
    expect(e.loaded).toEqual(["/copy/20"]);
    expect(p.state.get().track?.id).toBe(20);
    e.emit({type: "ended"});
    await vi.waitFor(() => expect(e.loaded).toEqual(["/copy/20", "/audio/22"]));
    vi.unstubAllGlobals();
  });

  it("a song queued from another playlist plays next, at the playing playlist's Set to BPM", async () => {
    const e = new FakeEngine();
    vi.stubGlobal("fetch", vi.fn(async (url: string) => ({ok: true, json: async () =>
      (url.startsWith("/api/playlists/7/rate/50") ? {rate: 1, tempo_note: "Own tempo"} : {state: "failed"})})));
    const p = new Player(e, () => {});
    p.play(playlist([1, 2].map((i) => track(i))), {shuffle: false});
    await flush();
    await p.enqueue(track(50, {rate: 0.9}), 3);
    expect(p.state.get().nextTrack?.id).toBe(50);
    expect(p.state.get().nextTrack?.rate).toBe(1);
    vi.unstubAllGlobals();
  });
});

describe("Find music", () => {
  const pick = (id: number, play: number | null, extra: Record<string, unknown> = {}) => ({
    play_id: play, track_id: id, artist: `A${id}`, title: `T${id}`, art: null, rating: null, duration_s: 200, gain_db: 0,
    bpm: 140, rate: 1, tempo_note: "", audio: `/find/7/audio/${id}`, ...extra});

  it("resumes, fetches the next pick ahead, − moves on to it at once, and + adds", async () => {
    const e = new FakeEngine();
    const calls: string[] = [];
    let next = 0;
    const recentPicks = [pick(9, 9, {rating: 3})];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${url}`);
      const body = (v: unknown) => ({ok: true, status: 200, json: async () => v});
      if (url.endsWith("/api/resume")) return body(pick(1, 10));
      if (url.includes("/api/recent")) return body(recentPicks);
      if (url.endsWith("/api/upcoming")) return body(pick(2 + next, null));
      if (url.endsWith("/api/next")) { next++; return body(pick(1 + next, 10 + next)); }
      if (url.endsWith("/api/rate")) { const b = JSON.parse(String(init!.body)); return body(pick(b.play_id === 10 ? 1 : 2, b.play_id, {rating: b.rating})); }
      return body({ok: true});
    }));
    const added: number[] = [], notes: string[] = [], logged: [string, Record<string, unknown>][] = [];
    const p = new Player(e, {played: () => {}, added: (pid) => added.push(pid), notice: (t) => notes.push(t)},
                         new PlayLog((k, d) => logged.push([k, d])));
    p.startFind(playlist([track(1)]));
    for (let i = 0; i < 6; i++) await flush();
    expect(p.state.get().source?.kind).toBe("find");
    expect(p.state.get().track?.id).toBe(1);
    expect(e.preloaded).toContain("/find/7/audio/2");
    expect(p.state.get().nextTrack?.id).toBe(2);
    expect(p.state.get().prevTrack?.id).toBe(9);              // the previous pick, for swiping back (#87)
    p.vote("down");
    for (let i = 0; i < 3; i++) await flush();
    expect(p.state.get().track?.id).toBe(2);                   // started before the Pi confirmed
    expect(calls).toContain("POST /find/7/api/rate");
    for (let i = 0; i < 6; i++) await flush();
    p.vote("up");
    for (let i = 0; i < 6; i++) await flush();
    expect(p.state.get().vote).toBe(3);
    expect(notes).toContain("Added to No More");
    expect(added).toContain(7);
    expect(await p.enqueue(track(5), 7)).toBe("find");
    p.play(playlist([track(1)]));                              // Play leaves Find music
    expect(p.state.get().source?.kind).toBe("playlist");
    // The playback log (thread #109): each pick as it started, with its play once the Pi has confirmed it.
    const songs = logged.filter(([k]) => k === "song").map(([, d]) => [d.src, d.track_id]);
    expect(songs.slice(0, 2)).toEqual([["find", 1], ["find", 2]]);
    expect(logged[0][1]).toMatchObject({pid: 7, play_id: 10});
    vi.unstubAllGlobals();
  });

  it("a pick that won't play is loaded again until it does, and never counted as heard (#127)", async () => {
    vi.useFakeTimers();
    const e = new FakeEngine();
    e.play = async () => { e.paused = false; };
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      const body = (v: unknown) => ({ok: true, status: 200, json: async () => v});
      if (url.endsWith("/api/resume")) return body(pick(1, 10));
      if (url.includes("/api/recent")) return body([]);
      if (url.endsWith("/api/upcoming")) return body(pick(2, null));
      return body({ok: true});
    }));
    const p = new Player(e, {});
    p.startFind(playlist([track(1)]));
    await vi.advanceTimersByTimeAsync(100);
    for (let i = 0; i < 10; i++) {
      e.emit({type: "error", message: "404"});
      await vi.advanceTimersByTimeAsync(31000);
    }
    expect(p.state.get().track?.id).toBe(1);
    const n = e.loaded.length;
    expect(n).toBeGreaterThan(10);
    expect(e.loaded.every((u) => u.startsWith("/find/7/audio/1"))).toBe(true);
    expect(calls.some((u) => u.endsWith("/api/skip") || u.endsWith("/api/next"))).toBe(false);
    p.leaveFind();
    await vi.advanceTimersByTimeAsync(300000);
    expect(e.loaded.length).toBe(n);
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("keeps the started pick, and a back pressed while the Pi confirms it stays back (#139, #140)", async () => {
    const e = new FakeEngine();
    const nextBodies: unknown[] = [];
    let release: (() => void) | null = null;
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = (v: unknown) => ({ok: true, status: 200, json: async () => v});
      if (url.endsWith("/api/resume")) return body(pick(1, 10));
      if (url.includes("/api/recent")) return body([]);
      if (url.endsWith("/api/upcoming")) return body(pick(2, null));
      if (url.endsWith("/api/next")) {
        nextBodies.push(JSON.parse(String(init!.body)));
        await new Promise<void>((r) => (release = r));          // the Pi is slow to confirm
        return body(pick(2, 11));
      }
      return body({ok: true});
    }));
    const p = new Player(e, {played: () => {}, added: () => {}, notice: () => {}});
    p.startFind(playlist([track(1)]));
    for (let i = 0; i < 6; i++) await flush();
    p.next();                                                  // heard: the fetched-ahead pick starts at once
    for (let i = 0; i < 3; i++) await flush();
    expect(p.state.get().track?.id).toBe(2);
    expect(nextBodies[0]).toEqual({track_id: 2});              // the Pi is told which song started
    p.prev(true);                                              // back to the song before, while confirming
    for (let i = 0; i < 3; i++) await flush();
    expect(p.state.get().track?.id).toBe(1);
    release!();
    for (let i = 0; i < 6; i++) await flush();
    expect(p.state.get().track?.id).toBe(1);                   // stays back
    vi.unstubAllGlobals();
  });
});

describe("Set to BPM copies", () => {
  it("a playlist refresh while a song starts doesn't make it give up its ready copy", async () => {
    const { TempoFollower } = await import("../tempo");
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const swaps: string[] = [];
    const f = new TempoFollower({status: async () => { await gate; return {state: "ready", url: "/copy"}; }},
                                (url) => swaps.push(url));
    const started = f.start(1, "/orig", 1.06);
    void f.retune(1, "/orig", 1.06);              // the playlist's data arriving meanwhile
    release();
    expect(await started).toBe("/copy");
    expect(f.loaded).toBe(1.06);
    expect(swaps).toEqual([]);
  });
});

describe("tempo note", () => {
  it("a song whose copy is ready never says Switching, even for a frame while it starts", async () => {
    const e = new FakeEngine();
    vi.stubGlobal("fetch", vi.fn(async (url: string) => ({ok: true, json: async () =>
      ({state: "ready", url: url.replace("?", "/audio?")})})));
    const p = new Player(e, () => {});
    const notes: string[] = [];
    p.state.subscribe((s) => notes.push(s.note));
    p.play(playlist([track(1, {rate: 1.06, tempo_note: "Set to 140 BPM"}), track(2, {rate: 1.05, tempo_note: "Set to 140 BPM"})]), {shuffle: false});
    for (let i = 0; i < 4; i++) await flush();
    p.next();
    for (let i = 0; i < 4; i++) await flush();
    expect(notes.filter((n) => n.startsWith("Switching"))).toEqual([]);
    vi.unstubAllGlobals();
  });
});

describe("EQ", () => {
  class EqEngine extends FakeEngine {
    eqs: {eq: {low: number; mid: number; high: number}; live: boolean}[] = [];
    gains: number[] = [];
    setEq(eq: {low: number; mid: number; high: number}, _c: unknown, live: boolean) { this.eqs.push({eq, live}); }
    setGain(db?: number) { this.gains.push(db ?? 0); }
  }
  const last = (e: EqEngine) => e.eqs[e.eqs.length - 1];

  it("plays the Pi's EQ'd copy as it is (its boost given back), and only the difference while it's being set", async () => {
    const e = new EqEngine();
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () =>
      ({state: "ready", url: "/tempo/1/audio?rate=1&pl=7&eq=6_0_-3", rate: 1, eq: "6_0_-3"})})));
    const p = new Player(e, () => {});
    p.play(playlist([track(1, {eq: {low: 6, mid: 0, high: -3}, gain_db: -4})]), {shuffle: false});
    for (let i = 0; i < 3; i++) await flush();
    expect(e.loaded[0]).toBe("/tempo/1/audio?rate=1&pl=7&eq=6_0_-3");
    expect(last(e).eq).toEqual({low: 0, mid: 0, high: 0});
    expect(e.gains[e.gains.length - 1]).toBe(2);                   // -4 + the copy's 6 dB headroom
    p.previewEq(1, {low: 9, mid: 0, high: -3});
    expect(last(e)).toEqual({eq: {low: 3, mid: 0, high: 0}, live: true});
    p.previewEq(null);
    expect(last(e)).toEqual({eq: {low: 0, mid: 0, high: 0}, live: false});
    vi.unstubAllGlobals();
  });

  it("applies the whole EQ live while the copy is still being made", async () => {
    const e = new EqEngine();
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => { calls.push(url); return {ok: true, json: async () =>
      ({state: "rendering", url: null, rate: 1, eq: "6_0_-3"})}; }));
    const p = new Player(e, () => {});
    p.play(playlist([track(1, {eq: {low: 6, mid: 0, high: -3}})]), {shuffle: false});
    for (let i = 0; i < 3; i++) await flush();
    expect(e.loaded[0]).toBe("/audio/1");
    expect(last(e)).toEqual({eq: {low: 6, mid: 0, high: -3}, live: false});
    vi.unstubAllGlobals();
  });
});

describe("player, 2026-12-13 (#153)", () => {
  it("starts on a copy the playlist says is made, without asking the Pi first", async () => {
    const e = new FakeEngine();
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      await new Promise((r) => setTimeout(r, 1000));             // a busy Pi: longer than a start waits
      return {ok: true, json: async () => ({state: "ready", url: "/tempo/1/audio?rate=1.05&pl=7", rate: 1.05})};
    }));
    const p = new Player(e, () => {});
    const copy = {url: "/tempo/1/audio?rate=1.05&pl=7", rate: 1.05, eq: ""};
    p.play(playlist([track(1, {rate: 1.05, copy}), track(2)]), {shuffle: false});
    await flush(); await flush();
    expect(e.loaded[0]).toBe("/tempo/1/audio?rate=1.05&pl=7");
    expect(p.state.get().rate).toBe(1.05);
    expect(calls.some((c) => c.startsWith("/tempo/1?"))).toBe(false);
    vi.unstubAllGlobals();
  });

  it("ignores a copy made for another tempo", async () => {
    const e = new FakeEngine();
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () => ({state: "rendering"})})));
    const p = new Player(e, () => {});
    p.play(playlist([track(1, {rate: 1.1, copy: {url: "/tempo/1/audio?rate=1.05&pl=7", rate: 1.05, eq: ""}})]),
           {shuffle: false});
    await new Promise((r) => setTimeout(r, 400));
    expect(e.loaded[0]).toBe("/audio/1");
    vi.unstubAllGlobals();
  });

  it("a song that won't play is loaded again until it does: never skipped, nothing said (#127)", async () => {
    vi.useFakeTimers();
    const e = new FakeEngine();
    e.play = async () => { e.paused = false; };
    const events: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/player-event") events.push(JSON.parse(String(init!.body)).kind);
      return {ok: true, json: async () => ({state: "ready", url: "/tempo/1/audio?rate=1.05&pl=7&v=new", rate: 1.05, eq: ""})};
    }));
    const notes: string[] = [];
    const p = new Player(e, {played: () => {}, added: () => {}, notice: (t) => notes.push(t)});
    const copy = {url: "/tempo/1/audio?rate=1.05&pl=7&v=old", rate: 1.05, eq: ""};
    p.play(playlist([track(1, {rate: 1.05, copy, audio: "/audio/1?v=5"}), track(2), track(3)]), {shuffle: false});
    await vi.advanceTimersByTimeAsync(10);
    expect(e.loaded).toEqual(["/tempo/1/audio?rate=1.05&pl=7&v=old"]);
    e.emit({type: "error", message: "410"});
    await vi.advanceTimersByTimeAsync(10);
    expect(e.loaded[1]).toBe("/tempo/1/audio?rate=1.05&pl=7&v=new");      // its copy, as it is now
    e.emit({type: "error", message: "404"});
    await vi.advanceTimersByTimeAsync(2100);
    expect(e.loaded[2]).toMatch(/^\/audio\/1\?again=/);                    // then its original
    for (let i = 0; i < 30; i++) {
      e.emit({type: "error", message: "404"});
      await vi.advanceTimersByTimeAsync(31000);
    }
    expect(p.state.get().track?.id).toBe(1);
    expect(new Set(e.loaded).size).toBeGreaterThan(32);                   // a new address after each error
    expect(notes).toEqual([]);
    expect(events).not.toContain("skipped");
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("carries on from where it failed; paused meanwhile, it waits for play", async () => {
    vi.useFakeTimers();
    const e = new FakeEngine();
    const at: number[] = [];
    e.load = (url: string, t = 0) => { e.loaded.push(url); at.push(t); e.time = t; };
    e.play = async () => { e.paused = false; };
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () => ({})})));
    const p = new Player(e, {});
    p.play(playlist([track(1), track(2)]), {shuffle: false});
    await vi.advanceTimersByTimeAsync(10);
    e.emit({type: "playing"});
    e.time = 159;
    e.emit({type: "error", message: "x"});
    await vi.advanceTimersByTimeAsync(10);
    expect(at[1]).toBe(159);
    e.time = 160;                                                // (the app's clock runs on while it loads)
    e.emit({type: "error", message: "x"});
    p.toggle();                                                  // paused
    await vi.advanceTimersByTimeAsync(60000);
    expect(e.loaded.length).toBe(2);
    p.seek(100);
    expect(e.loaded.length).toBe(2);
    p.toggle();                                                  // play: loaded again, from the place chosen
    await vi.advanceTimersByTimeAsync(10);
    expect(at[2]).toBe(100);
    e.emit({type: "playing"});
    await vi.advanceTimersByTimeAsync(200000);
    expect(e.loaded.length).toBe(3);
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("a song that stays silent is loaded again, more patiently each time, and not skipped", async () => {
    vi.useFakeTimers();
    const e = new FakeEngine();
    e.play = async () => { e.paused = false; };                  // started, but no sound ever comes
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () => ({})})));
    const p = new Player(e, {});
    p.play(playlist([track(1), track(2)]), {shuffle: false});
    await vi.advanceTimersByTimeAsync(10);
    expect(e.loaded).toEqual(["/audio/1"]);
    await vi.advanceTimersByTimeAsync(6100);
    expect(e.loaded.length).toBe(2);
    await vi.advanceTimersByTimeAsync(6100);
    expect(e.loaded.length).toBe(2);
    await vi.advanceTimersByTimeAsync(300000);
    expect(e.loaded.length).toBe(7);
    expect(new Set(e.loaded.slice(1)).size).toBe(1);             // the same address: what has arrived counts
    expect(p.state.get().track?.id).toBe(1);
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("a song paused before it starts isn't loaded again", async () => {
    vi.useFakeTimers();
    const e = new FakeEngine();
    e.play = async () => { e.paused = false; };
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () => ({})})));
    const p = new Player(e, {played: () => {}, added: () => {}, notice: () => {}});
    p.play(playlist([track(1), track(2)]), {shuffle: false});
    await vi.advanceTimersByTimeAsync(10);
    e.pause();
    await vi.advanceTimersByTimeAsync(20000);
    expect(e.loaded).toEqual(["/audio/1"]);
    expect(p.state.get().track?.id).toBe(1);
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
});

describe("my own sets (§20.15)", () => {
  class MixEngine extends FakeEngine {
    plans: (import("../engine").MixPlan | null)[] = [];
    setMix(p: import("../engine").MixPlan | null) { this.plans.push(p); }
  }
  const tr = {a: 1, b: 2, ok: true, saved: false, a_out_bar: 40, b_in_bar: 0, bars: 16,
              a_out_s: 150, a_end_s: 180, b_in_s: 2, b_end_s: 34, a_bpm: 128, b_bpm: 120};
  const set = (extra: Partial<Playlist> = {}) => playlist([track(1), track(2), track(3)], {
    kind: "mix", mix: {transitions: [tr, {a: 2, b: 3, ok: false, reason: "grid"}], grids: {}, preview_bars: 4}, ...extra});

  it("hands the engine the mix into the next song, on this one's beat, then carries on from it without a load", async () => {
    const e = new MixEngine();
    vi.stubGlobal("fetch", vi.fn(async () => ({ok: true, json: async () => ({state: "ready", rate: 1, url: null})})));
    const p = new Player(e, {played: () => {}, added: () => {}, notice: () => {}});
    p.playMix(set());
    await vi.waitFor(() => expect(e.plans.at(-1)).toBeTruthy());
    const plan = e.plans.at(-1)!;
    expect(plan.url).toBe("/audio/2");
    expect([plan.outAt, plan.endAt, plan.inAt]).toEqual([150, 180, 2]);
    expect(plan.speed).toBeCloseTo(32 / 30);                  // B's 32 s over A's 30 s: on A's beat
    e.time = 182;
    e.emit({type: "mixed"});
    await flush();
    expect(e.loaded).toEqual(["/audio/1"]);                   // no load: the engine already had it playing
    expect(p.state.get().track?.id).toBe(2);
    const n = e.plans.length;
    await vi.waitFor(() => expect(e.preloaded).toContain("/audio/3"));
    expect(e.plans.length).toBe(n);                           // 2 → 3 has no grid yet: no mix, it just follows
    vi.unstubAllGlobals();
  });

  it("times the mix in stretched copies' seconds under Set to BPM, and starts a preview a few bars before", async () => {
    const e = new MixEngine();
    vi.stubGlobal("fetch", vi.fn(async (url: string) => ({ok: true, json: async () =>
      url.includes("/tempo/1") ? {state: "ready", rate: 1.25, url: "/copy/1"} : {state: "ready", rate: 1.25 * 128 / 120, url: "/copy/2"}})));
    const p = new Player(e, {played: () => {}, added: () => {}, notice: () => {}});
    const tracks = [track(1, {rate: 1.25}), track(2, {rate: 1.25 * 128 / 120}), track(3)];   // both at 160
    p.playMix(set({tracks}), {first: 1, at: 135});
    await vi.waitFor(() => expect(e.plans.at(-1)).toBeTruthy());
    expect(e.loaded).toEqual(["/copy/1"]);
    expect(e.time).toBe(0);                                  // (the fake's load resets it; the real one starts at 108)
    const plan = e.plans.at(-1)!;
    expect(plan.url).toBe("/copy/2");
    expect(plan.outAt).toBeCloseTo(120);
    expect(plan.endAt).toBeCloseTo(144);
    expect(plan.inAt).toBeCloseTo(2 / (1.25 * 128 / 120));
    expect(plan.speed).toBeCloseTo(1, 3);                    // both copies at the same tempo: no speed change
    vi.unstubAllGlobals();
  });
});

describe("the bass swap (thread #225)", () => {
  it("brings B in at half without its bass, at full from halfway, then its bass in and A cut", async () => {
    const { levels } = await import("../engine");
    expect(levels(-0.01)).toEqual({a: 1, b: 0, bass: 0});
    expect(levels(0)).toEqual({a: 1, b: 0.5, bass: 0});
    expect(levels(0.49)).toEqual({a: 1, b: 0.5, bass: 0});
    expect(levels(0.5)).toEqual({a: 1, b: 1, bass: 0});
    expect(levels(0.99)).toEqual({a: 1, b: 1, bass: 0});
    expect(levels(1)).toEqual({a: 0, b: 1, bass: 1});
  });

  it("sweeps a high-pass up on A, evenly in pitch, over the last quarter", async () => {
    const { sweepHz } = await import("../engine");
    expect([0, 0.5, 0.749].map((f) => sweepHz(f))).toEqual([0, 0, 0]);
    expect(sweepHz(0.75)).toBeCloseTo(30);
    expect(sweepHz(0.875)).toBeCloseTo(Math.sqrt(30 * 1500));
    expect(sweepHz(1)).toBeCloseTo(1500);
  });

  it("fades instead where a bass can't be held back (Chrome on a phone)", async () => {
    const { fades } = await import("../engine");
    expect(fades(0)).toEqual({a: 1, b: 0});
    expect(fades(0.5).b).toBeCloseTo(1);
    expect(fades(0.5).a).toBeCloseTo(1);
    expect(fades(1).a).toBeCloseTo(0);
  });

  it("tells the phone app the levels in config", async () => {
    vi.stubGlobal("window", {});
    vi.stubGlobal("location", {href: "http://x/"});
    const { NativeEngine } = await import("../native");
    let got: Record<string, number> = {};
    const nothing = () => {};
    const e = new NativeEngine({load: nothing, setNext: nothing, play: nothing, pause: nothing, seek: nothing, setVolume: nothing,
      setVotes: nothing, setMix: (j: string) => { got = JSON.parse(j); }} as unknown as import("../native").AppBridge);
    e.setMix({url: "/audio/2", gainDb: 0, outAt: 150, endAt: 180, inAt: 2, speed: 1,
              swap: {in_level: 0.4, bass_hz: 180, bass_cut_db: -30, out_from: 0.7, sweep_from_hz: 40, sweep_to_hz: 900, sweep_q: 2}});
    expect(got).toMatchObject({outMs: 150000, endMs: 180000, inMs: 2000, inLevel: 0.4, bassHz: 180, bassDb: -30,
                               outFrom: 0.7, sweepFrom: 40, sweepTo: 900, sweepQ: 2});
    vi.unstubAllGlobals();
  });
});

describe("player and the playback log (thread #109)", () => {
  it("logs the song with its playlist, then a pause, a seek in the song's own seconds and the next song", async () => {
    vi.useFakeTimers();
    const sent: [string, Record<string, unknown>][] = [];
    const e = new FakeEngine();
    const p = new Player(e, () => {}, new PlayLog((k, d) => sent.push([k, d])));
    p.play(playlist([1, 2].map((i) => track(i))), {shuffle: false});
    await vi.advanceTimersByTimeAsync(10);
    e.time = 30; e.pause(); e.emit({type: "pause"});
    await vi.advanceTimersByTimeAsync(1500);
    p.seek(60);
    e.emit({type: "ended"});
    await vi.advanceTimersByTimeAsync(10);
    vi.useRealTimers();
    expect(sent.map(([k]) => k)).toEqual(["song", "pause", "seek", "song"]);
    expect(sent[0][1]).toMatchObject({src: "playlist", pid: 7, playlist: "No More", track_id: 1, title: "T1", state: "playing"});
    expect(sent[1][1]).toMatchObject({pos: 30});
    expect(sent[2][1]).toMatchObject({from: 30, to: 60});
    expect(sent[3][1]).toMatchObject({track_id: 2});
  });
});

describe("the phone app's player (thread #151)", () => {
  const app = () => {
    const calls: string[] = [];
    const b = Object.fromEntries(["load", "setNext", "play", "pause", "seek", "setVolume", "setVotes", "setMix"].map((n) =>
      [n, (...a: unknown[]) => { calls.push(n === "seek" ? `seek ${a[0]}` : n); }])) as unknown as import("../native").AppBridge;
    return {calls, b};
  };
  const plan = {url: "/audio/2", gainDb: 0, outAt: 150, endAt: 180, inAt: 2, speed: 1};

  it("stops a mix that may be running before loading another song, and only then", async () => {
    vi.stubGlobal("window", {});
    vi.stubGlobal("location", {href: "http://x/"});
    const { NativeEngine } = await import("../native");
    const {calls, b} = app();
    const e = new NativeEngine(b);
    e.load("/audio/1");
    e.setMix(plan);
    e.setMix(null);                                          // (doesn't stop one under way in the app)
    e.load("/audio/1", 140);
    e.load("/audio/3");
    expect(calls).toEqual(["load", "setMix", "setMix", "seek 0", "load", "load"]);
    e.setMix(plan);
    window.__mhNative!("mixed", {url: "http://x/audio/2", t: 32});
    expect(e.time).toBeCloseTo(32, 0);
    e.load("/audio/3");
    expect(calls.filter((c) => c === "seek 0").length).toBe(1);   // the mix had finished
  });

  it("a song just loaded doesn't take the last one's place from its late events", async () => {
    vi.stubGlobal("window", {});
    vi.stubGlobal("location", {href: "http://x/"});
    const { NativeEngine } = await import("../native");
    const e = new NativeEngine(app().b);
    e.load("/audio/1");
    window.__mhNative!("pause", {t: 358, d: 400});
    expect(e.time).toBe(0);
    expect(e.duration).toBe(0);
    window.__mhNative!("loaded", {t: 0, d: 200});
    window.__mhNative!("time", {t: 3, d: 200});
    expect(e.time).toBeCloseTo(3, 0);
    expect(e.duration).toBe(200);
  });
});

describe("barAt", () => {
  it("is atBar the other way round, before and after the grid too", async () => {
    const { atBar, barAt } = await import("../mix");
    const g = {bpm: 120, bars: [1, 3, 5.2, 7.2]} as import("../api").Grid;
    for (const i of [-2, 0, 1, 2, 3, 6]) expect(barAt(g, atBar(g, i))).toBeCloseTo(i);
    expect(barAt(g, 4.1)).toBeCloseTo(1.5);
  });
});
