// Where I was last in each DJ set (thread #128): playing a set again carries on from there, on any device. Kept on the
// device every few seconds (it works offline too) and on the Pi less often; the one saved last wins. A set is known by
// its key (its YouTube video, or its Mixcloud show), so a preview's place carries over once the set is added.

export interface Place {
  t: number;       // seconds into the set
  d: number;       // the set's length
  at: number;      // when (ms, the device's clock)
}

export interface PlaceStore {
  read(): Record<string, Place>;
  write(all: Record<string, Place>): void;
}

const LOCAL_MS = 3000, PI_MS = 10_000;
const END_S = 30;              // this near the end it was heard out: from the start again
const AWAY_MS = 60_000;        // paused longer than this: another device may have carried on meanwhile
const KEEP = 200;

const device: PlaceStore = {
  read: () => { try { return JSON.parse(localStorage.getItem("setPlaces") || "{}") ?? {}; } catch { return {}; } },
  write: (all) => { try { localStorage.setItem("setPlaces", JSON.stringify(all)); } catch { /* the Pi has it */ } },
};

export class Places {
  private cur: (Place & {key: string}) | null = null;
  private keptAt = 0;
  private sentAt = 0;
  private unsent = false;

  constructor(private store: PlaceStore = device) {}

  /** What's playing now, after every update: a set (its key) and where it is, or null for anything else. `sounding`:
   *  really playing there (not paused, being fetched or loaded again, when the player's time can't be trusted). */
  note(key: string | null, t = 0, d = 0, sounding = false): void {
    if (this.cur && this.cur.key !== key) { this.flush(); this.cur = null; }
    if (!key) return;
    if (!sounding) { if (this.unsent) this.flush(); return; }
    if (t <= 0) return;
    const now = Date.now();
    this.cur = {key, t, d, at: now};
    this.unsent = true;
    if (now - this.keptAt >= LOCAL_MS) this.keep();
    if (now - this.sentAt >= PI_MS) this.send();
  }

  /** Moved there (playing or paused). */
  moved(key: string, t: number, d: number): void {
    this.cur = {key, t, d, at: Date.now()};
    this.flush();
  }

  /** Saves what hasn't been yet (paused, another song, the page going away). */
  flush(): void {
    if (!this.cur) return;
    this.keep();
    this.send();
  }

  /** Where to carry on as far as this device knows. */
  known(key: string): number {
    return from(this.store.read()[key]);
  }

  /** Where to carry on: the Pi's place or this device's, whichever was saved last. Without a place here the Pi gets
   *  longer to answer (a busy Pi). */
  async find(key: string): Promise<number> {
    const mine = this.store.read()[key];
    const pi = await this.ask(key, mine ? 1000 : 4000);
    return from(pi && (!mine || pi.at > mine.at) ? pi : mine);
  }

  /** Paused here for a while (or only loaded): `newer` is worth asking before playing on. */
  away(key: string): boolean {
    return this.cur?.key !== key || Date.now() - this.cur.at > AWAY_MS;
  }

  /** Where another device has got to since, or null. */
  async newer(key: string): Promise<number | null> {
    const mine = this.store.read()[key];
    const pi = await this.ask(key, 1000);
    return pi && (!mine || pi.at > mine.at) ? from(pi) : null;
  }

  private async ask(key: string, ms: number): Promise<Place | null> {
    const asked = (async () => {
      const r = await fetch(`/api/set-place?key=${encodeURIComponent(key)}`);
      return r.ok ? (await r.json()) as Place | null : null;
    })().catch(() => null);
    return Promise.race([asked, new Promise<null>((ok) => setTimeout(() => ok(null), ms))]);
  }

  private keep(): void {
    if (!this.cur) return;
    const {key, ...p} = this.cur, all = this.store.read();
    all[key] = p;
    const old = Object.keys(all).sort((a, b) => all[b].at - all[a].at).slice(KEEP);
    for (const k of old) delete all[k];
    this.store.write(all);
    this.keptAt = Date.now();
  }

  private send(): void {
    if (!this.cur) return;
    this.sentAt = Date.now();
    this.unsent = false;
    void fetch("/api/set-place", {method: "POST", headers: {"Content-Type": "application/json"}, keepalive: true,
      body: JSON.stringify(this.cur)}).catch(() => {});
  }
}

function from(p: Place | null | undefined): number {
  return !p || (p.d > 0 && p.t >= p.d - END_S) ? 0 : p.t;
}
