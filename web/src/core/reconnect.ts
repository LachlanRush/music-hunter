// The Pi away for a moment (it restarts for a few seconds after every change to the app, or the network drops): what
// a screen shows is asked for again by itself, and nothing is said unless it lasts (thread #146: a playlist opened in
// those seconds said "Couldn't load the playlist: Error" until it was left and opened again).
import { ApiError } from "./api";

/** Seconds before each new try (the last one from then on). */
const WAITS = [1, 2, 3, 5, 10, 15];
/** Away this long, while there is something to show: say so. */
const QUIET_MS = 8000;

/** Worth asking again: no answer at all, or an error on the way (Cloudflare's 502) or on the Pi. Not a refusal (404…). */
export const away = (e: unknown): boolean => !(e instanceof ApiError) || e.status >= 500;

export class Reconnect {
  private since = 0;
  private tries = 0;
  private timer: ReturnType<typeof setTimeout> | undefined;

  constructor(private again: () => void) {}

  /** It answered (or nobody is looking any more). */
  stop(): void {
    clearTimeout(this.timer);
    this.timer = undefined;
    this.since = this.tries = 0;
  }

  /** A load failed: it's tried again in a while. The message to show meanwhile ("" = none yet; at once with nothing
   *  on screen). */
  failed(e: unknown, empty: boolean): string {
    const now = Date.now();
    this.since ||= now;
    if (this.timer === undefined) {
      this.timer = setTimeout(() => { this.timer = undefined; this.again(); },
                              1000 * WAITS[Math.min(this.tries++, WAITS.length - 1)]);
    }
    if (!empty && now - this.since < QUIET_MS) return "";
    return e instanceof ApiError && e.status === 500 ? "The Pi ran into an error. Trying again…" : "Can't reach the Pi. Trying again…";
  }
}

/** For something opened once (Results, a panel): asked for again for a few seconds before it counts as failed. */
export async function steady<T>(ask: () => Promise<T>): Promise<T> {
  for (let i = 0; ; i++) {
    try { return await ask(); }
    catch (e) {
      if (!away(e) || i >= 3) throw e;
      await new Promise((r) => setTimeout(r, 1000 * WAITS[i]));
    }
  }
}
