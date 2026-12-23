import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Playlist, Track } from "../api";
import type { Engine, EngineEvent } from "../engine";
import { Places, type Place, type PlaceStore } from "../places";
import { Player } from "../player";
import { PlayLog } from "../playlog";

class FakeEngine implements Engine {
  loaded: {url: string; at: number}[] = [];
  paused = true;
  time = 0;
  duration = 3600;
  plays = 0;
  private ls = new Set<(e: EngineEvent) => void>();
  load(url: string, at = 0) { this.loaded.push({url, at}); this.time = at; }
  async play() { this.plays++; this.paused = false; this.emit({type: "playing"}); }
  pause() { if (this.paused) return; this.paused = true; this.emit({type: "pause"}); }
  seek(s: number) { this.time = s; }
  setGain() {}
  setVolume() {}
  preload() {}
  on(l: (e: EngineEvent) => void) { this.ls.add(l); return () => this.ls.delete(l); }
  emit(e: EngineEvent) { for (const l of this.ls) l(e); }
}

const song: Track = {
  id: 100, artist: "A", title: "T", duration_s: 200, gain_db: 0, bpm: 120, bpm_shown: 120, stars: null, status: "member",
  audio: "/audio/100", art: null, rate: 1, tempo_note: "", starred_at: null, added_at: null, position: 0, bpm_override: null,
};
const set = (id = 9, key = "vid"): Playlist => ({
  id, name: "Set", description: null, image: null, tracks: [song], min_stars: 0, back_restart_s: 5, phone_headroom_db: 6,
  folder_id: null, kind: "set", tempo: {on: false, bpm: null, target: 120, auto: 120, max_stretch: 1},
  set: {source: "youtube", key, url: "", title: "Set", channel: "C", duration_s: 3600, track_id: 50 + id, gain_db: 0,
        tracklist: null, info: {}, overlap_s: 30, lines: []},
} as Playlist);

// The Pi: places by key, `down` while it can't be reached.
let pi: Record<string, Place>, down: boolean;
const memory = (all: Record<string, Place> = {}): PlaceStore => ({read: () => structuredClone(all), write: (a) => { all = structuredClone(a); }});
const settle = () => vi.advanceTimersByTimeAsync(1);

function device(store = memory()) {
  const engine = new FakeEngine();
  return {engine, store, player: new Player(engine, () => {}, new PlayLog(() => {}), new Places(store))};
}
function hear(engine: FakeEngine, t: number) { engine.time = t; engine.emit({type: "time"}); }

beforeEach(() => {
  vi.useFakeTimers();
  pi = {}; down = false;
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (down) throw new Error("no connection");
    if (url === "/api/set-place") {
      const {key, ...p} = JSON.parse(String(init!.body));
      if (!pi[key] || p.at >= pi[key].at) pi[key] = p;
      return {ok: true, json: async () => ({})};
    }
    if (url.startsWith("/api/set-place?key=")) {
      return {ok: true, json: async () => pi[decodeURIComponent(url.split("=")[1])] ?? null};
    }
    return {ok: false, json: async () => ({})};
  });
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe("a DJ set carries on where I was (thread #128)", () => {
  it("after a song or another set, and a time tapped (0:00 too) plays from there", async () => {
    const {engine, player} = device();
    player.playSet(set());
    await settle();
    expect(engine.loaded.at(-1)).toEqual({url: "/audio/59", at: 0});       // never heard: the start
    hear(engine, 1500);
    player.play(set(), {first: 100});
    await settle();
    expect(engine.loaded.at(-1)!.url).toBe("/audio/100");
    hear(engine, 90);
    player.playSet(set(10, "other"));
    await settle();
    expect(engine.loaded.at(-1)).toEqual({url: "/audio/60", at: 0});
    player.playSet(set());
    await settle();
    expect(engine.loaded.at(-1)).toEqual({url: "/audio/59", at: 1500});
    player.playSet(set(), 0);
    expect(engine.time).toBe(0);
    player.seek(700);
    expect(pi.vid.t).toBe(700);
    player.playSet(set());                                                 // already playing: no jump
    expect(engine.time).toBe(700);
  });

  it("on another device, and there after a long pause", async () => {
    const phone = device(), pc = device();
    phone.player.playSet(set());
    await settle();
    hear(phone.engine, 600);
    phone.player.toggle();
    pc.player.playSet(set());
    await settle();
    expect(pc.engine.loaded.at(-1)!.at).toBe(600);
    await vi.advanceTimersByTimeAsync(300_000);
    hear(pc.engine, 900);
    pc.player.toggle();
    phone.player.toggle();                                                 // paused at 600 on the phone
    await settle();
    expect([phone.engine.time, phone.engine.paused]).toEqual([900, false]);
  });

  it("without a connection, from the device's own place, newer than the Pi's", async () => {
    const {engine, player, store} = device();
    pi.vid = {t: 100, d: 3600, at: Date.now() - 1000};
    player.playSet(set());
    await settle();
    expect(engine.loaded.at(-1)!.at).toBe(100);
    down = true;
    hear(engine, 2000);
    player.toggle();
    down = false;
    const again = device(store);
    again.player.playSet(set(), undefined, {paused: true});                // the app reopened: loaded there, paused
    await settle();
    expect([again.engine.loaded.at(-1)!.at, again.engine.plays]).toEqual([2000, 0]);
  });

  it("starts over once it was heard to the end, and never takes a place from a set still loading", async () => {
    const {engine, player} = device();
    pi.vid = {t: 3590, d: 3600, at: 1};
    player.playSet(set());
    await settle();
    expect(engine.loaded.at(-1)!.at).toBe(0);
    pi.other = {t: 1200, d: 3600, at: 1};
    player.playSet(set(10, "other"));
    hear(engine, 5);                                                       // (the set being left, still reporting)
    player.toggle();                                                       // … and it isn't started again
    expect(engine.plays).toBe(1);
    await settle();
    expect(engine.loaded.at(-1)!.at).toBe(1200);
    expect(pi.other.t).toBe(1200);
  });

  it("keeps a preview's place once the set is added", async () => {
    const {engine, player} = device();
    const p = set();
    player.playPreview({key: "vid", pid: 3, name: "Liked sets", image: null, track: {...song, id: 59, audio: "/audio/59"},
                        set: {...p.set!, key: undefined}});
    await settle();
    hear(engine, 450);
    player.previewSaved("vid", 9, "Set");
    hear(engine, 460);
    player.play(p, {first: 100});
    await settle();
    player.playSet(p);
    await settle();
    expect(engine.loaded.at(-1)).toEqual({url: "/audio/59", at: 460});
  });
});
