// A song that won't play is loaded again, and again, until it does: never skipped, nothing said about it (thread #127).
// Used by the player for a playlist's songs and DJ sets, and by Find music for its picks.

/** Seconds before each try after an error: the first straight away. */
const ERROR_WAITS = [0, 2, 5, 10, 20, 30];
/** Seconds of silence before a song that was started is loaded again (a slow network needs longer than a bad file). */
const SILENT_WAITS = [6, 20, 70];
/** Played this far past the place it failed: over it. */
const CLEAR_S = 5;

export interface RetryHost {
  /** Still meant to be playing (not paused)? */
  wanted(): boolean;
  /** Load the song again from `at` (its own audio's seconds) and play it. `again`: for its address, so nothing kept
   *  from the last try is used. `plain`: the song's original file, not a stretched copy (that may be what fails). */
  load(at: number, again: string, plain: boolean): void;
  report(kind: "audio_error" | "autoplay_stuck", data: Record<string, unknown>): void;
}

/** A song's address without which file it was given for: the Pi's file as it is now. */
export function current(url: string, again: string): string {
  return url.split("?")[0] + again;
}

export class Retrier {
  private on = false;
  private at = 0;
  private tries = 0;
  private silences = 0;
  private waiting = false;      // started, no sound yet
  private failing = false;      // failed, and not yet played past that place
  private down = false;         // stopped on an error, not loaded again yet
  private stamp = "";
  private timer: ReturnType<typeof setTimeout> | undefined;

  constructor(private host: RetryHost) {}

  /** A song was loaded, to play from `at` (`playing`: at once). */
  begin(at: number, playing: boolean): void {
    this.stop();
    this.on = true;
    this.at = at;
    this.waiting = playing;
    if (playing) this.watch();
  }

  /** Another song is coming, or nothing. */
  stop(): void {
    this.clear();
    this.on = this.waiting = this.failing = this.down = false;
    this.tries = this.silences = 0;
    this.stamp = "";
  }

  /** The player reported an error, `at` seconds in. */
  error(at: number, message: string): void {
    if (!this.on) return;
    if (!this.waiting && !this.failing) this.at = at;
    this.clear();
    this.failing = this.waiting = this.down = true;
    this.host.report("audio_error", {tries: this.tries, at: Math.round(this.at), message: message.slice(0, 160)});
    const wait = ERROR_WAITS[Math.min(this.tries, ERROR_WAITS.length - 1)];
    this.tries++;
    if (!wait) this.go(true);
    else this.timer = setTimeout(() => this.go(true), wait * 1000);
  }

  /** There's sound. */
  playing(): void {
    if (!this.on) return;
    this.clear();
    this.waiting = this.down = false;
  }

  time(t: number): void {
    if (!this.failing || this.waiting || t < this.at + CLEAR_S) return;
    this.failing = false;
    this.tries = this.silences = 0;
  }

  /** Play was pressed: true if the song had stopped on an error, and is being loaded again now. */
  resume(): boolean {
    if (!this.on) return false;
    if (this.down) { this.go(true, true); return true; }
    if (this.waiting && this.timer === undefined) this.watch();
    return false;
  }

  /** Moved to another place: a song that isn't playing yet is loaded from there. */
  seek(to: number): void {
    if (!this.on || !(this.waiting || this.failing)) return;
    this.at = to;
    if (this.down) this.go(true);
  }

  private clear(): void {
    clearTimeout(this.timer);
    this.timer = undefined;
  }

  private go(fresh: boolean, pressed = false): void {
    this.clear();
    if (!this.on || (!pressed && !this.host.wanted())) return;       // (paused: when play is pressed)
    this.down = false;
    this.waiting = true;
    // After silence the same address again: what has arrived over a slow network still counts.
    if (fresh || !this.stamp) this.stamp = `${Date.now().toString(36)}${this.tries}`;
    this.host.load(this.at, `?again=${this.stamp}`, this.tries > 1);
    this.watch();
  }

  private watch(): void {
    this.clear();
    this.timer = setTimeout(() => {
      this.timer = undefined;
      if (!this.on || !this.waiting || !this.host.wanted()) return;
      this.failing = true;
      this.host.report("autoplay_stuck", {tries: this.tries, at: Math.round(this.at)});
      this.tries++;
      this.go(false);
    }, SILENT_WAITS[Math.min(this.silences++, SILENT_WAITS.length - 1)] * 1000);
  }
}
