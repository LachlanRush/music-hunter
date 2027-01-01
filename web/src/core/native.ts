// The phone app's player (SPEC.md §20.3): Media3 in a foreground service, behind the app's `MHApp` bridge. The page
// says what plays now and what's next; the player goes on to the next song by itself when one ends (with the screen
// off the page can be slow to hear about it, #72), and the page then confirms it. Events come back through
// window.__mhNative(type, data).
import { SWAP, type Eq, type EqConfig } from "./api";
import type { Engine, EngineEvent, Meta, MixPlan } from "./engine";

export interface AppBridge {
  load(url: string, atMs: number, title: string, artist: string, art: string): void;
  setNext(url: string, title: string, artist: string, art: string): void;
  play(): void;
  pause(): void;
  seek(ms: number): void;
  setVolume(v: number): void;
  setVotes(v: number): void;
  setSkip?(seconds: number): void;
  offlineState(pid: number): string;
  offlineSet(pid: number, on: boolean): void;
  /** The live EQ (app 0.5.2+): JSON {low, mid, high, pre (dB, ≤ 0), low_hz, mid_hz, mid_q, high_hz}. */
  setEq?(json: string): void;
  /** The mix into the next song (app 0.5.6+, §20.15): JSON {url, title, artist, art, volume, outMs, endMs, inMs,
   *  speed, inLevel, bassHz, bassDb, outFrom, sweepFrom, sweepTo, sweepQ}, or "" for none. The player brings the next
   *  song in on A's beat by itself: a bass swap from app 0.5.10 (thread #225; the sweep from 0.5.12), before that a
   *  plain fade. */
  setMix?(json: string): void;
}

declare global {
  interface Window {
    MHApp?: AppBridge;
    __mhNative?: (type: string, data: Record<string, unknown>) => void;
  }
}

const absolute = (u: string) => new URL(u, location.href).href;
const absArt = (m?: Meta) => (m?.art ? absolute(m.art) : "");

export class NativeEngine implements Engine {
  private listeners = new Set<(e: EngineEvent) => void>();
  private t = 0;
  private at = 0;                 // when `t` was last heard (performance.now)
  private d = 0;
  private isPaused = true;
  private loaded = "";
  private advanced: string | null = null;   // went on to it by itself; not confirmed by the page yet
  private gainDb = 0;
  private headroom = 6;
  private vol = 1;
  private mixGiven = false;       // the app's player has a mix (§20.15) that may be running
  private settling = false;       // a song was just loaded: the last one's late events still carry its place
  private eqLift = 0;             // dB the EQ's boost is taken down by in the app's player, given back in the volume

  constructor(private bridge: AppBridge) {
    window.__mhNative = (type, data) => this.event(type, data ?? {});
  }

  /** The last few calls and events, for looking into a problem (window.__mhTrace, read over the debug port). */
  private trace(...a: unknown[]): void {
    const t = ((window as unknown as {__mhTrace?: unknown[]}).__mhTrace ??= []);
    t.push([Math.round(performance.now()), ...a]);
    if (t.length > 60) t.shift();
  }

  private event(type: string, data: Record<string, unknown>): void {
    if (type !== "time") this.trace("ev", type, data.url ?? "");
    if (type === "loaded" || type === "playing" || type === "advanced" || type === "mixed") this.settling = false;
    if (!this.settling) {
      if (typeof data.t === "number") { this.t = data.t; this.at = performance.now(); }
      if (typeof data.d === "number" && data.d > 0) this.d = data.d;
    }
    switch (type) {
      case "playing": this.isPaused = false; return this.emit({type: "playing"});
      case "pause": this.isPaused = true; return this.emit({type: "pause"});
      case "waiting": return this.emit({type: "waiting"});
      case "time": return this.emit({type: "time"});
      case "loaded": return this.emit({type: "loaded"});
      case "ended": this.isPaused = true; return this.emit({type: "ended"});
      case "error": return this.emit({type: "error", message: String(data.message ?? "")});
      case "mixed":                                 // a mix finished: the next song is playing, the last one stopped
        this.advanced = null;
        this.mixGiven = false;
        this.loaded = String(data.url ?? "");
        this.isPaused = false;
        return this.emit({type: "mixed"});
      case "mixreport":                             // how a mix went (app 0.5.7): to the Pi's log
        void fetch("/api/player-event", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({kind: "mix", data})}).catch(() => {});
        return;
      case "advanced":                              // the last song ended and the next one is already playing
        this.advanced = String(data.url ?? "");
        this.loaded = this.advanced;
        this.t = 0; this.at = performance.now(); this.d = 0; this.isPaused = false;
        return this.emit({type: "ended"});
      case "action": {
        const name = String(data.name);
        if (name === "nexttrack" || name === "previoustrack" || name === "vote_up" || name === "vote_down") {
          this.emit({type: "action", name});
        }
      }
    }
  }

  private emit(e: EngineEvent): void {
    for (const l of [...this.listeners]) l(e);
  }

  on(listener: (e: EngineEvent) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  load(url: string, at = 0, meta?: Meta): void {
    const want = absolute(url);
    this.trace("load", want.slice(-50), at, this.advanced?.slice(-50) ?? "");
    if (this.advanced && want === this.advanced && !at) {   // the page confirms what's already playing
      this.advanced = null;
      queueMicrotask(() => { if (!this.isPaused) this.emit({type: "playing"}); });   // (it started without the page)
      return;
    }
    this.advanced = null;
    // A mix under way isn't stopped by the app's load, only by a seek (up to app 0.5.8 at least): the next song ran on
    // silently and came in wherever it had got to, near its end, at the next transition heard (thread #151).
    if (this.mixGiven) { this.mixGiven = false; this.bridge.seek(0); }
    this.settling = true;
    this.loaded = want;
    this.t = at; this.at = performance.now(); this.d = 0;
    this.bridge.load(want, Math.round(at * 1000), meta?.title ?? "", meta?.artist ?? "", absArt(meta));
  }

  async play(): Promise<void> {
    this.isPaused = false;
    this.bridge.play();
  }

  pause(): void {
    if (this.advanced) return;     // (the page stopping the song it's leaving, which has already ended)
    this.isPaused = true;
    this.bridge.pause();
  }

  seek(seconds: number): void {
    this.t = seconds; this.at = performance.now();
    this.bridge.seek(Math.round(seconds * 1000));
  }

  get time(): number {
    return this.isPaused ? this.t : this.t + Math.min(1, (performance.now() - this.at) / 1000);
  }

  get duration(): number {
    return this.d;
  }

  get paused(): boolean {
    return this.isPaused;
  }

  // Levelling by the player's volume, a few dB down so quiet songs can still be raised.
  setGain(db: number, headroomDb: number): void {
    this.gainDb = db || 0;
    this.headroom = headroomDb;
    this.applyVolume();
  }

  setVolume(v: number): void {
    this.vol = Math.max(0, Math.min(1, v));
    this.applyVolume();
  }

  private applyVolume(): void {
    this.bridge.setVolume(Math.min(1, Math.pow(10, (this.gainDb + this.eqLift - this.headroom) / 20)) * this.vol);
  }

  // The app's player applies it (16-bit samples: a boost is taken down first so it can't clip, and the volume, which
  // has headroom to spare, gives it back). An older app without it: no live EQ, the rendered copy only.
  setEq(eq: Eq, cfg: EqConfig, _live: boolean): void {
    if (typeof this.bridge.setEq !== "function") return;
    this.eqLift = Math.max(0, eq.low, eq.mid, eq.high);
    if (eq.low || eq.mid || eq.high || this.eqLift) this.trace("eq", eq.low, eq.mid, eq.high);
    this.bridge.setEq(JSON.stringify({...eq, pre: -this.eqLift, low_hz: cfg.low_hz, mid_hz: cfg.mid_hz, mid_q: cfg.mid_q,
                                      high_hz: cfg.high_hz}));
    this.applyVolume();
  }

  preload(url: string | null, meta?: Meta): void {
    this.trace("next", url?.slice(-50) ?? "");
    this.bridge.setNext(url ? absolute(url) : "", meta?.title ?? "", meta?.artist ?? "", absArt(meta));
  }

  /** An older app without mixing: the next song simply follows (setNext). */
  setMix(plan: MixPlan | null): void {
    if (typeof this.bridge.setMix !== "function") return;
    if (plan) this.mixGiven = true;              // (taking it back doesn't stop one under way)
    this.trace("mix", plan ? plan.url.slice(-40) : "", plan?.outAt ?? "");
    const swap = plan?.swap ?? SWAP;
    this.bridge.setMix(plan ? JSON.stringify({
      url: absolute(plan.url), title: plan.meta?.title ?? "", artist: plan.meta?.artist ?? "", art: absArt(plan.meta),
      volume: Math.min(1, Math.pow(10, (plan.gainDb - this.headroom) / 20)) * this.vol,
      outMs: Math.round(plan.outAt * 1000), endMs: Math.round(plan.endAt * 1000), inMs: Math.round(plan.inAt * 1000),
      speed: plan.speed, inLevel: swap.in_level, bassHz: swap.bass_hz, bassDb: swap.bass_cut_db,
      outFrom: swap.out_from, sweepFrom: swap.sweep_from_hz, sweepTo: swap.sweep_to_hz, sweepQ: swap.sweep_q,
    }) : "");
  }

  setSkip(seconds: number): void {
    if (typeof this.bridge.setSkip === "function") this.bridge.setSkip(seconds);   // app 0.5.4 and later
  }

  setVotes(v: number | null): void {
    this.bridge.setVotes(v ?? -1);
  }
}
