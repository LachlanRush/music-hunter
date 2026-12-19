// The playback log (thread #109): one line on the Pi for each song change, play, pause, seek and end, and in a DJ set
// each change of the song shown, so a chat can tell later what was playing when. Nothing per second. The player feeds
// it what it shows (observe) after every update; this works out the events. Brief pauses (a song being left, a
// stretched copy swapping in, a stall) are ignored: a pause is logged once it has lasted `settleMs`.

export type Send = (kind: string, data: Record<string, unknown>) => void;

/** What the player shows at a moment. `key` changes with every new song (the same song played again is a new key). */
export interface Obs {
  key: string;
  data: Record<string, unknown>;   // what's playing: src, pid, playlist, track_id, artist, title (and play_id)
  playing: boolean;
  loading: boolean;
  pos: number;                     // where it is, in the song's own seconds (a stretched copy's time scaled back)
  d: number;                       // its length, the same way
}

const r1 = (x: number) => Math.round(x * 10) / 10;

/** Posts to the Pi; `keepalive` so a line sent as the page goes away still arrives. */
export const sendToPi: Send = (kind, data) => {
  const client = typeof window !== "undefined" && window.MHApp ? "app" : "web";
  void fetch("/api/player-event", {method: "POST", headers: {"Content-Type": "application/json"}, keepalive: true,
    body: JSON.stringify({kind, data: {...data, client, at: new Date().toISOString()}})}).catch(() => {});
};

export class PlayLog {
  private key: string | null = null;
  private data: Record<string, unknown> = {};
  private last: Obs | null = null;
  private started = false;          // the song's line has gone
  private playing = false;          // as last logged
  private startPos = 0;
  private songTimer: ReturnType<typeof setTimeout> | null = null;
  private pauseTimer: ReturnType<typeof setTimeout> | null = null;
  private pausedAt = 0;
  private lines: Record<string, unknown>[] = [];   // set lines shown before the song's own line went

  constructor(private send: Send = sendToPi, private settleMs = 1000) {}

  observe(o: Obs | null): void {
    if (!o) {
      if (this.key && this.started && this.playing) this.emit("stop", {pos: r1(this.last?.pos ?? 0)});
      this.reset(null);
      return;
    }
    if (o.key !== this.key) {
      if (this.key && !this.started) this.emit("song", {state: "not started", pos: r1(this.startPos)});
      this.reset(o);
    }
    this.data = o.data;
    this.last = o;
    if (!this.started) {
      if (o.playing) this.logSong("playing", o.pos);
      else if (!o.loading && !this.songTimer) {
        this.songTimer = setTimeout(() => {
          this.songTimer = null;
          const l = this.last;
          if (l && l.key === this.key && !this.started && !l.playing) this.logSong("paused", l.pos);
        }, this.settleMs);
      }
      return;
    }
    if (o.playing) {
      if (this.pauseTimer) { clearTimeout(this.pauseTimer); this.pauseTimer = null; }
      if (!this.playing) { this.playing = true; this.emit("play", {pos: r1(o.pos)}); }
    } else if (!o.loading && this.playing && !this.pauseTimer) {
      this.pausedAt = o.pos;
      this.pauseTimer = setTimeout(() => {
        this.pauseTimer = null;
        const l = this.last;
        if (!l || l.key !== this.key || l.playing || !this.playing) return;
        this.playing = false;
        this.emit(l.d > 0 && this.pausedAt >= l.d - 2 ? "end" : "pause", {pos: r1(this.pausedAt)});
      }, this.settleMs);
    }
  }

  /** A seek asked for (the slider, ±10 s, back to a song's start, a time in a set's tracklist). */
  seek(from: number, to: number): void {
    if (!this.key) return;
    this.emit("seek", {from: r1(from), to: r1(to)});
  }

  /** A DJ set's song shown changed (its tracklist line), at `setPos` seconds into the set. */
  line(setPos: number, line: Record<string, unknown>): void {
    const l = {set_pos: r1(setPos), ...line};
    if (this.started) this.emit("set_line", l);
    else this.lines.push(l);
  }

  private logSong(state: string, pos: number): void {
    this.started = true;
    this.playing = state === "playing";
    if (this.songTimer) { clearTimeout(this.songTimer); this.songTimer = null; }
    this.emit("song", {state, pos: r1(pos)});
    for (const l of this.lines) this.emit("set_line", l);
    this.lines = [];
  }

  private reset(o: Obs | null): void {
    if (this.songTimer) clearTimeout(this.songTimer);
    if (this.pauseTimer) clearTimeout(this.pauseTimer);
    this.songTimer = this.pauseTimer = null;
    this.key = o?.key ?? null;
    this.data = o?.data ?? {};
    this.last = o;
    this.started = false;
    this.playing = false;
    this.startPos = o?.pos ?? 0;
    this.lines = [];
  }

  private emit(kind: string, extra: Record<string, unknown>): void {
    this.send(kind, {...this.data, ...extra});
  }
}
