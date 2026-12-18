// Set to BPM: songs play at the playlist's tempo, pitch kept, from stretched copies the Pi renders (Rubber Band).
// Until a song's copy is ready the original plays, and the copy swaps in at the same point in the music.

// A playlist's copies also carry the song's EQ (2026-12-10): the Pi renders it in, and says which EQ (`eq`, a tag like
// "3_0_-1.5"; "" for none) the copy has, so the player only applies the difference live.
export type CopyState = {state: "ready" | "rendering" | "failed"; url?: string | null; rate?: number; eq?: string};

export interface TempoSource {
  /** Is the copy of `id` at `rate` ready? Asks the Pi to make it if not (`ahead`: after the playing song's). */
  status(id: number, rate: number, ahead?: boolean): Promise<CopyState>;
  /** The Pi answers with the rate the song plays at now, if the page's was out of date (a playlist's copies). */
  corrects?: boolean;
}

// The playlist's copies (`/tempo/<id>?rate=…&pl=<playlist>`); Find music's live under /find/<playlist>/ (milestone 3).
export function playlistCopies(pid: number, base = ""): TempoSource {
  return {
    corrects: true,
    async status(id, rate, ahead = false) {
      try {
        const r = await fetch(`${base}/tempo/${id}?rate=${rate}&pl=${pid}${ahead ? "&ahead=1" : ""}`);
        return r.ok ? ((await r.json()) as CopyState) : {state: "failed"};
      } catch {
        return {state: "failed"};
      }
    },
  };
}

/** A copy the playlist's data says is already made. */
export type Known = {url: string; rate: number; eq: string} | null | undefined;

function matches(k: Known, rate: number, eq: string): boolean {
  return !!k && !!k.url && k.rate === (rate || 1) && (k.eq || "") === eq && (k.rate !== 1 || !!k.eq);
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const START_WAIT_MS = 350;      // how long a song's start waits to hear whether its copy is ready

/** Follows one song's copy: where to start, and when to swap to the copy once it's made. */
export class TempoFollower {
  /** The rate of what's loaded now (1 = the original). */
  loaded = 1;
  /** The EQ rendered into what's loaded ("" = none). */
  loadedEq = "";
  private song = 0;            // which song this is about (a new song or a stop cancels everything before it)
  private op = 0;              // the latest change for this song (a newer setting overrides an older one)
  private starting = false;    // a song's start is still asking for its copy

  constructor(private source: TempoSource, private swap: (url: string, rate: number, loadedRate: number) => void,
              private changed: (rate: number) => void = () => {}) {}

  setSource(source: TempoSource): void {
    this.source = source;
  }

  /** The address to start a song with: its copy if ready, else `original` (the copy follows when it's ready).
   *  (2026-11-20, "Switching to 140 BPM…" while Bang's copy was ready: a playlist refresh during the start counted as
   *  a newer change, so the start gave up on the copy it had been told was ready; and a failed check was never
   *  repeated. Now only a new song cancels a start, and a failed check is tried again.) */
  async start(id: number, original: string, rate: number, eq = "", known?: Known): Promise<string> {
    const song = ++this.song, op = ++this.op;
    this.loaded = 1;
    this.loadedEq = "";
    if (matches(known, rate, eq)) {
      // The playlist says the copy is already made: start on it, without waiting for the Pi (2026-12-13, #153: a busy
      // Pi took longer than START_WAIT_MS, so songs set to a BPM days before started on the original and switched).
      // If it has gone meanwhile, the player's error handling loads the original.
      this.loaded = known!.rate;
      this.loadedEq = known!.eq;
      this.changed(known!.rate);
      return known!.url;
    }
    if ((rate && rate !== 1) || eq || this.source.corrects) {
      this.starting = true;
      // The Pi normally answers in ~10 ms, but a busy Pi took 1.5 s (Surrender, 2026-11-20): after a moment the song
      // starts on the original and the copy takes over at the same place once the Pi has answered. A playlist's Pi
      // also says which rate the song plays at now (#107: an out-of-date rate started a song on the original, which
      // then switched).
      const asked = this.source.status(id, rate || 1);
      const s = await Promise.race([asked, sleep(START_WAIT_MS).then(() => null)]);
      if (song === this.song) this.starting = false;
      const want = s?.rate || rate || 1, wantEq = s ? s.eq ?? eq : eq;
      if (song === this.song && s && s.state === "ready" && s.url) {
        this.loaded = want;
        this.loadedEq = s.eq ?? "";
        this.changed(want);
        return s.url;
      }
      if (song === this.song && !s) {
        void asked.then((late) => {                 // (after the caller has loaded the original)
          const w = late.rate || rate || 1, we = late.eq ?? eq;
          if (song !== this.song || op !== this.op || (w === 1 && !we)) return;
          if (late.state === "ready" && late.url) this.doSwap(late.url, w, late.eq ?? "");
          else void this.follow(song, op, id, w);
        });
      } else if (song === this.song && (want !== 1 || wantEq)) void this.follow(song, op, id, want);
    }
    this.changed(1);
    return original;
  }

  /** What the next song would start with now (asks for its copy ahead if it isn't made yet). */
  async peek(id: number, original: string, rate: number, eq = "", known?: Known): Promise<{url: string; rate: number; eq: string}> {
    if (matches(known, rate, eq)) return {url: known!.url, rate: known!.rate, eq: known!.eq};
    if ((rate && rate !== 1) || eq) {
      const s = await this.source.status(id, rate || 1, true);
      if (s.state === "ready" && s.url) return {url: s.url, rate: s.rate || rate || 1, eq: s.eq ?? ""};
    }
    return {url: original, rate: 1, eq: ""};
  }

  /** The setting changed while a song plays: change copies, keeping the place in the music. */
  async retune(id: number, original: string, rate: number, eq = ""): Promise<void> {
    rate = rate || 1;
    if (this.starting || (rate === this.loaded && eq === this.loadedEq)) return;   // (its start is still sorting out its copy)
    const song = this.song, op = ++this.op;
    if (rate === 1 && !eq) return this.doSwap(original, 1, "");
    const s = await this.source.status(id, rate);
    if (song !== this.song || op !== this.op) return;
    if (s.state === "ready" && s.url) this.doSwap(s.url, s.rate || rate, s.eq ?? "");
    else void this.follow(song, op, id, rate);
  }

  /** The next song took over without a load (a mix in my own sets, §20.15): it's playing `rate` (with `eq` in it). */
  adopt(rate: number, eq: string): void {
    this.song++;
    this.op++;
    this.starting = false;
    this.loaded = rate || 1;
    this.loadedEq = eq;
    this.changed(this.loaded);
  }

  /** Nothing to follow any more (another song, or stopped). */
  cancel(): void {
    this.song++;
    this.starting = false;
  }

  private doSwap(url: string, rate: number, eq = ""): void {
    const was = this.loaded;
    this.loaded = rate;
    this.loadedEq = eq;
    this.swap(url, rate, was);
    this.changed(rate);
  }

  private async follow(song: number, op: number, id: number, rate: number): Promise<void> {
    let failures = 0;
    for (let i = 0; i < 300; i++) {                 // up to ~10 minutes (a queue of renders on the Pi)
      await sleep(2000);
      if (song !== this.song || op !== this.op) return;
      const s = await this.source.status(id, rate);
      if (song !== this.song || op !== this.op) return;
      if (s.state === "ready" && s.url) return this.doSwap(s.url, s.rate || rate, s.eq ?? "");
      if (s.state !== "rendering" && ++failures > 5) return;   // (a check that failed, e.g. the network: again)
    }
  }
}
