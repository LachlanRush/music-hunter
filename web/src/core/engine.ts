import { SWAP, type BassSwap, type Eq, type EqConfig } from "./api";

// What actually makes the sound. The player talks to one of these; in a browser it's the BrowserEngine below, in the
// phone app (milestone 4) the native player behind a bridge.

export type EngineEvent =
  | {type: "playing"}
  | {type: "pause"}
  | {type: "waiting"}
  | {type: "time"}
  | {type: "loaded"}
  | {type: "ended"}
  | {type: "error"; message: string}
  | {type: "mixed"}           // a mix finished (§20.15): the next song took over, already playing (the old one stopped)
  | {type: "action"; name: "nexttrack" | "previoustrack" | "vote_up" | "vote_down"};   // the phone's notification

/** A mix into the next song (§20.15, my own sets), done by the engine itself so it stays on the beat (and, in the app,
 *  works with the screen off). Times are in the files as loaded: A's (the song playing) and B's (the one coming in). */
export interface MixPlan {
  url: string;          // B
  meta?: Meta;
  gainDb: number;       // B's levelling, dB (as setGain's)
  outAt: number;        // A's time where B comes in
  endAt: number;        // A's time where the overlap ends: A stops there, B carries on
  inAt: number;         // where B is at outAt
  speed: number;        // B's speed through the overlap (on A's beat); back to 1 at its end
  swap?: BassSwap;
}

/** The high-pass filter on A, `f` of the way through the overlap: its cutoff (Hz), none (0) until `out_from`, then
 *  sweeping up evenly in pitch until the end. */
export function sweepHz(f: number, s: BassSwap = SWAP): number {
  if (f < s.out_from) return 0;
  return s.sweep_from_hz * Math.pow(s.sweep_to_hz / s.sweep_from_hz, Math.min(1, (f - s.out_from) / Math.max(0.01, 1 - s.out_from)));
}

/** The bass swap (thread #225), `f` of the way through the overlap (0–1): B in at `inLevel` without its bass, at full
 *  from halfway, and at the end its bass in and A gone. */
export function levels(f: number, inLevel = SWAP.in_level): {a: number; b: number; bass: number} {
  if (f >= 1) return {a: 0, b: 1, bass: 1};
  return {a: 1, b: f < 0 ? 0 : f < 0.5 ? inLevel : 1, bass: 0};
}

/** Where a bass can't be held back (Chrome on a phone, whose sound goes round Web Audio): plain fades instead, B in over
 *  the overlap's first half, A out over its second (equal power). */
export function fades(f: number): {a: number; b: number} {
  const x = Math.max(0, Math.min(1, f));
  return {b: x < 0.5 ? Math.sin((x / 0.5) * Math.PI / 2) : 1, a: x < 0.5 ? 1 : Math.cos(((x - 0.5) / 0.5) * Math.PI / 2)};
}

/** What the phone's notification and lock screen show for a song. */
export interface Meta {
  title: string;
  artist: string;
  art: string | null;
}

export interface Engine {
  /** Start a new song (or a copy of the same one) from `at` seconds; a song fetched ahead with preload starts at once. */
  load(url: string, at?: number, meta?: Meta): void;
  play(): Promise<void>;
  pause(): void;
  seek(seconds: number): void;
  readonly time: number;
  readonly duration: number;
  readonly paused: boolean;
  /** Loudness levelling: the song's gain in dB (computers: Web Audio; phones: the element's volume, `headroom` dB
   *  quieter so quiet songs can still be raised). */
  setGain(db: number, headroomDb: number): void;
  /** The volume slider (computers), applied after the levelling. */
  setVolume(v: number): void;
  /** What's most likely next: fetched ahead so it starts at once (the app's player also goes on to it by itself when
   *  a song ends, with the screen off). */
  preload(url: string | null, meta?: Meta): void;
  /** EQ applied live on top of what's loaded (2026-12-10): the difference between the song's EQ and the one rendered
   *  into its copy. `live`: it's being set right now (a phone's browser then switches to Web Audio to be heard). */
  setEq?(eq: Eq, cfg: EqConfig, live: boolean): void;
  /** Find music's − / + in the phone's notification: null = not Find music, 0 = neither chosen, 1 = −, 3 = +. */
  setVotes?(v: number | null): void;
  /** The phone app's notification: back / forward this many seconds (0: none), while a DJ set plays (#91). */
  setSkip?(seconds: number): void;
  /** The mix into the next song (null: none, the next song starts when this one ends). */
  setMix?(plan: MixPlan | null): void;
  on(listener: (e: EngineEvent) => void): () => void;
}

const absolute = (u: string) => new URL(u, location.href).href;

export class BrowserEngine implements Engine {
  private els: HTMLAudioElement[];
  private active = 0;
  private listeners = new Set<(e: EngineEvent) => void>();
  private ctx: AudioContext | null = null;
  private gains: GainNode[] = [];
  private eqNodes: BiquadFilterNode[][] = [];
  private cuts: BiquadFilterNode[][] = [];        // each element's low cut, for the song coming in
  private eq: Eq = {low: 0, mid: 0, high: 0};
  private eqCfg: EqConfig | null = null;
  private volume: GainNode | null = null;
  private gainDb = 0;
  private headroom = 6;
  private vol = 1;
  readonly desktop = typeof matchMedia !== "undefined" && matchMedia("(hover: hover) and (pointer: fine)").matches;
  // A mix into the next song (§20.15): armed until A reaches its out point, then running (both playing) until A's end.
  private plan: MixPlan | null = null;
  private mixing = false;
  private mixTimer: ReturnType<typeof setInterval> | undefined;
  private fade = {a: 1, b: 0};
  private bass = 0;                               // how much of B's bass is let through (0 until the overlap's end)
  private sweeps: BiquadFilterNode[][] = [];      // each element's high-pass, for the song going out (0 Hz: lets all through)
  private sweep = 0;                              // its cutoff now (Hz), up over the last quarter
  private startLag = 0.03;                        // how long an element takes to start (s; learnt as it goes)
  private startAt = 0;
  private starting: ReturnType<typeof setTimeout> | undefined;

  constructor() {
    this.els = [new Audio(), new Audio()];
    this.els.forEach((el, i) => {
      el.preload = "auto";
      const fwd = (e: EngineEvent) => {
        if (i !== this.active) return;
        if (e.type === "ended" && this.mixing) { this.endMix(); return; }   // (A ran out during the overlap)
        this.emit(e);
      };
      el.addEventListener("playing", () => fwd({type: "playing"}));
      el.addEventListener("pause", () => fwd({type: "pause"}));
      el.addEventListener("waiting", () => fwd({type: "waiting"}));
      el.addEventListener("timeupdate", () => fwd({type: "time"}));
      el.addEventListener("loadedmetadata", () => fwd({type: "loaded"}));
      el.addEventListener("ended", () => fwd({type: "ended"}));
      el.addEventListener("error", () => fwd({type: "error", message: el.error?.message || `code ${el.error?.code}`}));
    });
  }

  private get el(): HTMLAudioElement {
    return this.els[this.active];
  }

  private get spare(): HTMLAudioElement {
    return this.els[1 - this.active];
  }

  private emit(e: EngineEvent): void {
    for (const l of [...this.listeners]) l(e);
  }

  on(listener: (e: EngineEvent) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  load(url: string, at = 0, _meta?: Meta): void {
    this.cancelMix();
    const want = absolute(url);
    const old = this.el;
    if (this.spare.src === want && !this.spare.error) {   // fetched ahead: swap to it
      this.active = 1 - this.active;
      old.pause();
    } else {
      old.pause();
      this.el.src = want;
    }
    this.applyLevel();
    if (at) {
      const el = this.el;
      const set = () => { el.currentTime = at; };
      if (el.readyState >= 1) set(); else el.addEventListener("loadedmetadata", set, {once: true});
    } else if (this.el.currentTime) {
      this.el.currentTime = 0;
    }
  }

  async play(): Promise<void> {
    if (this.desktop) this.wire();
    if (this.ctx && this.ctx.state === "suspended") await this.ctx.resume();
    await this.el.play();
    if (this.mixing) void this.spare.play().catch(() => {});
    this.tickMix();
  }

  pause(): void {
    this.el.pause();
    if (this.mixing) this.spare.pause();
  }

  seek(seconds: number): void {
    if (this.mixing) this.stopB();            // (started again on the beat if it's still inside the overlap)
    this.el.currentTime = seconds;
    this.tickMix();
  }

  // --- mixing (§20.15) ------------------------------------------------------------------------------------------

  setMix(plan: MixPlan | null): void {
    if (this.mixing) {
      if (plan && this.plan && absolute(plan.url) === absolute(this.plan.url)) this.plan = {...plan};   // (re-timed)
      return;                                  // (a mix under way carries on as it was)
    }
    this.plan = plan ? {...plan} : null;
    if (plan) {
      const want = absolute(plan.url);
      if (this.spare.src !== want) this.spare.src = want;
      this.mixTimer ??= setInterval(() => this.tickMix(), 40);
    } else {
      clearInterval(this.mixTimer);
      this.mixTimer = undefined;
    }
  }

  private cancelMix(): void {
    if (this.mixing) this.stopB();
    this.plan = null;
    clearInterval(this.mixTimer);
    this.mixTimer = undefined;
  }

  private stopB(): void {
    const b = this.spare;
    clearTimeout(this.starting);
    b.pause();
    b.playbackRate = 1;
    this.mixing = false;
    this.fade = {a: 1, b: 0};
    this.bass = 0;
    this.sweep = 0;
    this.applyLevel();
  }

  private tickMix(): void {
    const p = this.plan, a = this.el, b = this.spare;
    if (!p || a.paused) return;
    const t = a.currentTime;
    if (!this.mixing) {
      // B starts early, silent, to be on the beat by the time it's heard: up to 2 s, or as much as there is of it
      // before it comes in (often nothing: then it starts just when it's due).
      const early = Math.min(2, p.inAt / p.speed) + this.startLag;
      if (t < p.outAt - early - 0.1 || t >= p.endAt - 0.05) return;
      this.mixing = true;
      this.fade = {a: 1, b: 0};
      this.bass = 0;
      b.preservesPitch = true;
      b.playbackRate = p.speed;
      this.applyLevel();
      const wait = Math.max(0, p.outAt - early - t);
      b.currentTime = Math.max(0, p.inAt + (t + wait + this.startLag - p.outAt) * p.speed);
      this.startAt = 0;
      this.starting = setTimeout(() => {
        if (!this.mixing || this.plan !== p || a.paused) return;
        this.startAt = performance.now();
        void b.play().catch(() => {});
      }, wait * 1000);
      return;
    }
    if (t >= p.endAt) { this.endMix(); return; }
    const span = Math.max(0.01, p.endAt - p.outAt), f = (t - p.outAt) / span;
    if (this.ctx) {
      // The next step is set a moment ahead, for its exact time: a 40 ms tick is too coarse for a beat.
      const now = levels(f, p.swap?.in_level), soon = levels((t + 0.12 - p.outAt) / span, p.swap?.in_level);
      const step = [p.outAt, p.outAt + span / 2, p.endAt].find((x) => x > t) ?? t;
      const later = soon.a !== now.a || soon.b !== now.b;
      this.fade = {a: soon.a, b: soon.b};
      this.bass = soon.bass;
      this.sweep = sweepHz(f, p.swap);
      this.applyLevel(later ? step - t : 0);
    } else {
      this.fade = t < p.outAt ? {a: 1, b: 0} : fades(f);
      this.applyLevel();
    }
    // Kept on A's beat: a jump while B is still silent, small speed nudges after.
    if (!b.paused && b.readyState >= 2) {
      const want = p.inAt + (t - p.outAt) * p.speed, err = b.currentTime - want;
      if (this.startAt && b.currentTime > 0.05 && performance.now() - this.startAt > 250) {
        this.startLag = Math.max(0, Math.min(0.3, this.startLag - err / p.speed / 2));
        this.startAt = 0;
      }
      // (a jump only when far out: each one stalls the element a moment, which put it out again)
      if (Math.abs(err) > 0.12 && want >= 0) b.currentTime = want + 0.02;
      else b.playbackRate = p.speed * (1 - Math.max(-0.05, Math.min(0.05, Math.abs(err) > 0.004 ? err * 1.5 : 0)));
    }
  }

  /** The overlap is over: A stops, B (already playing) is the song now, back at its own speed. */
  private endMix(): void {
    const p = this.plan;
    if (!p) return;
    const old = this.el;
    this.active = 1 - this.active;
    old.pause();
    this.el.playbackRate = 1;
    this.mixing = false;
    this.plan = null;
    clearInterval(this.mixTimer);
    this.mixTimer = undefined;
    this.gainDb = p.gainDb;
    this.fade = {a: 1, b: 0};
    this.bass = 0;
    this.sweep = 0;
    clearTimeout(this.starting);
    this.applyLevel();
    if (this.el.paused) void this.el.play().catch(() => {});
    this.emit({type: "mixed"});
  }

  get time(): number {
    return this.el.currentTime || 0;
  }

  get duration(): number {
    return this.el.duration || 0;
  }

  get paused(): boolean {
    return this.el.paused;
  }

  setGain(db: number, headroomDb: number): void {
    this.gainDb = db || 0;
    this.headroom = headroomDb;
    this.applyLevel();
  }

  setVolume(v: number): void {
    this.vol = Math.max(0, Math.min(1, v));
    if (this.volume) this.volume.gain.value = this.vol;
  }

  preload(url: string | null, _meta?: Meta): void {
    if (!url || this.plan) return;            // (a mix's next song is already there)
    const want = absolute(url);
    if (this.spare.src !== want && this.el.src !== want) this.spare.src = want;
  }

  setEq(eq: Eq, cfg: EqConfig, live: boolean): void {
    this.eq = eq;
    this.eqCfg = cfg;
    const on = !!(eq.low || eq.mid || eq.high);
    if (!this.ctx && live && on && !this.desktop) {    // (a phone: only while it's being set; stays for the visit)
      this.wire();
      if (this.ctx!.state === "suspended") void this.ctx!.resume().catch(() => {});
    }
    this.applyEq();
  }

  private applyEq(): void {
    const c = this.eqCfg;
    if (!c) return;
    for (const [low, mid, high] of this.eqNodes) {
      low.frequency.value = c.low_hz; low.gain.value = this.eq.low;
      mid.frequency.value = c.mid_hz; mid.Q.value = c.mid_q; mid.gain.value = this.eq.mid;
      high.frequency.value = c.high_hz; high.gain.value = this.eq.high;
    }
  }

  // Computers level through Web Audio (one gain per element, then the volume); phones use the element's own volume,
  // so the browser treats it as ordinary playback and shows its lock-screen controls (a phone switches to Web Audio
  // only while a song's EQ is being set). Each element: its EQ (low shelf, bell, high shelf), its gain, the volume.
  private wire(): void {
    if (this.ctx) return;
    this.ctx = new AudioContext();
    this.volume = this.ctx.createGain();
    this.volume.gain.value = this.vol;
    this.volume.connect(this.ctx.destination);
    this.eqNodes = [];
    this.cuts = [];
    this.sweeps = [];
    this.gains = this.els.map((el) => {
      const ctx = this.ctx!;
      const g = ctx.createGain();
      const low = ctx.createBiquadFilter(), mid = ctx.createBiquadFilter(), high = ctx.createBiquadFilter();
      low.type = "lowshelf"; mid.type = "peaking"; high.type = "highshelf";
      [low, mid, high].forEach((f) => { f.gain.value = 0; });
      this.eqNodes.push([low, mid, high]);
      const cut = [ctx.createBiquadFilter(), ctx.createBiquadFilter()];
      cut.forEach((f) => { f.type = "lowshelf"; f.gain.value = 0; });
      this.cuts.push(cut);
      const sweep = [ctx.createBiquadFilter(), ctx.createBiquadFilter()];
      sweep.forEach((f) => { f.type = "highpass"; f.frequency.value = 0; });
      this.sweeps.push(sweep);
      el.volume = 1;
      ctx.createMediaElementSource(el).connect(low).connect(mid).connect(high).connect(cut[0]).connect(cut[1])
        .connect(sweep[0]).connect(sweep[1]).connect(g).connect(this.volume!);
      return g;
    });
    this.applyEq();
    this.applyLevel();
  }

  private applyLevel(inS = 0): void {
    // (while mixing, each song at its own level times its fade: A the song playing, B the one coming in; `inS`: a step
    // of the bass swap, that many seconds from now)
    const bDb = this.plan?.gainDb ?? 0;
    if (this.ctx) {
      const room = this.desktop ? 0 : this.headroom;                 // (a phone keeps its headroom: no jump)
      const swap = this.plan?.swap ?? SWAP;
      this.gains.forEach((g, i) => {
        const incoming = i !== this.active && this.mixing;
        if (i === this.active) this.set(g.gain, Math.pow(10, (this.gainDb - room) / 20) * this.fade.a, inS);
        else if (incoming) this.set(g.gain, Math.pow(10, (bDb - room) / 20) * this.fade.b, inS);
        for (const f of this.cuts[i]) {
          if (incoming) f.frequency.value = swap.bass_hz;
          this.set(f.gain, incoming ? swap.bass_cut_db / 2 * (1 - this.bass) : 0, inS);
        }
        this.sweeps[i].forEach((f, n) => {
          if (i === this.active && this.mixing && this.sweep) {
            f.Q.value = 20 * Math.log10(n ? swap.sweep_q : 0.5412);      // (a high-pass's Q is in dB here)
            this.glide(f.frequency, this.sweep);
          } else this.set(f.frequency, 0, 0);
        });
      });
    } else {
      this.el.volume = Math.min(1, Math.pow(10, (this.gainDb - this.headroom) / 20)) * this.fade.a;
      if (this.mixing) this.spare.volume = Math.min(1, Math.pow(10, (bDb - this.headroom) / 20)) * this.fade.b;
    }
  }

  /** A level that keeps moving: smoothly there by the next tick or so. */
  private glide(p: AudioParam, v: number): void {
    const now = this.ctx!.currentTime;
    this.wanted.set(p, {v, at: now});
    p.cancelScheduledValues(0);
    p.setTargetAtTime(v, now, 0.02);
  }

  /** A level now, or reached `inS` seconds from now over its last 10 ms. Asked for again, it's left alone. */
  private wanted = new Map<AudioParam, {v: number; at: number}>();
  private set(p: AudioParam, v: number, inS: number): void {
    const was = this.wanted.get(p), now = this.ctx!.currentTime;
    if (was && Math.abs(was.v - v) < 1e-6 && (inS > 0 || was.at <= now)) return;
    this.wanted.set(p, {v, at: now + inS});
    p.cancelScheduledValues(0);
    if (inS <= 0) { p.value = v; return; }
    const from = was?.v ?? p.value;
    p.setValueAtTime(from, now);
    p.setValueAtTime(from, now + Math.max(0, inS - 0.01));
    p.linearRampToValueAtTime(v, now + inS);
  }
}
