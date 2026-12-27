import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, type Playlist } from "../api";
import { PlaylistModel } from "../library";
import { steady } from "../reconnect";

const data = {id: 13, name: "blend", tracks: [], deleted: []} as unknown as Playlist;
const good = {ok: true, status: 200, json: async () => data};
// As the phone app hands on Cloudflare's 502 while the Pi restarts: a web page, and just "Error".
const gateway = {ok: false, status: 502, statusText: "Error", json: async () => { throw new SyntaxError("<"); }};
const gone = {ok: false, status: 404, statusText: "Error", json: async () => ({detail: "No such playlist"})};

describe("the Pi away for a moment (thread #146)", () => {
  let answer: unknown;
  let asked = 0;
  beforeEach(() => {
    vi.useFakeTimers();
    asked = 0;
    vi.stubGlobal("document", {hidden: false});
    vi.stubGlobal("fetch", vi.fn(async () => { asked++; if (answer instanceof Error) throw answer; return answer; }));
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it("a playlist on screen says nothing over a restart, and loads by itself", async () => {
    answer = gateway;
    const m = new PlaylistModel(13);
    m.data.set({...data, name: "old"});
    const leave = m.watch();
    await m.load();
    expect(m.error.get()).toBe("");
    await vi.advanceTimersByTimeAsync(2500);
    answer = good;
    await vi.advanceTimersByTimeAsync(2000);
    expect(m.error.get()).toBe("");
    expect(m.data.get()!.name).toBe("blend");
    const n = asked;
    await vi.advanceTimersByTimeAsync(4000);
    expect(asked).toBeLessThanOrEqual(n + 1);                // (only the 5 s look for work started elsewhere)
    leave();
  });

  it("away for longer: it says so, and the message goes once the Pi answers", async () => {
    answer = new TypeError("Failed to fetch");
    const m = new PlaylistModel(13);
    m.data.set(data);
    const leave = m.watch();
    await m.load();
    await vi.advanceTimersByTimeAsync(12_000);
    expect(m.error.get()).toBe("Can't reach the Pi. Trying again…");
    answer = good;
    await vi.advanceTimersByTimeAsync(16_000);
    expect(m.error.get()).toBe("");
    leave();
  });

  it("nothing kept to show: it says so at once", async () => {
    answer = gateway;
    const m = new PlaylistModel(99);
    const leave = m.watch();
    await m.load();
    expect(m.error.get()).toBe("Can't reach the Pi. Trying again…");
    leave();
    expect(m.error.get()).toBe("");
    const n = asked;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(asked).toBe(n);                                   // off the screen: no more tries
  });

  it("fetched ahead by Home: no message waiting when it's opened", async () => {
    answer = gateway;
    const m = new PlaylistModel(13);
    await m.load();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(m.error.get()).toBe("");
    expect(asked).toBe(1);
  });

  it("a playlist that's gone says so at once, and isn't asked for again", async () => {
    answer = gone;
    const m = new PlaylistModel(13);
    m.data.set(data);
    const leave = m.watch();
    await m.load();
    expect(m.error.get()).toBe("Couldn't load the playlist: No such playlist");
    leave();
  });

  it("a failed change's message isn't replaced, and says why", async () => {
    answer = gateway;
    const m = new PlaylistModel(13);
    m.data.set({...data, tracks: [{id: 1, stars: null, status: "member"} as never]});
    const leave = m.watch();
    m.setStars(1, 4);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(m.error.get()).toBe("Couldn't save the stars: can't reach the Pi");
    leave();
  });

  it("something opened once is asked for again for a few seconds, a refusal isn't", async () => {
    answer = gateway;
    const got = steady(() => api<Playlist>("/x"));
    await vi.advanceTimersByTimeAsync(2000);
    answer = good;
    await vi.advanceTimersByTimeAsync(3000);
    expect((await got).name).toBe("blend");
    answer = gone;
    asked = 0;
    await expect(steady(() => api("/x"))).rejects.toThrow("No such playlist");
    expect(asked).toBe(1);
  });
});
