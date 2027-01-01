// The Pi's API (unchanged from the multi-page app), and what it returns.

export interface Track {
  id: number;
  artist: string;
  title: string;
  duration_s: number | null;
  gain_db: number | null;
  bpm: number | null;
  bpm_shown: number | null;
  stars: number | null;
  status: "member" | "added";
  audio: string | null;     // "/audio/<id>?v=<file>", or null while it has none
  art: string | null;
  rate: number;             // what it plays at under the playlist's Set to BPM (1 = its own tempo)
  tempo_note: string;
  starred_at: string | null;
  added_at: string | null;
  position: number | null;
  bpm_override: number | null;
  kbps?: number | null;     // a song from SoundCloud: its rate (160 or 96)
  quality?: number | null;  // 2: ~256 kbps M4A (signed in); 1 or none: ~128
  eq?: Eq | null;           // the song's EQ (every playlist), dB; null = flat
  copy?: {url: string; rate: number; eq: string} | null;   // its stretched copy, if the Pi had already made it
  // #112: in more than 2 of the set folder's sets (or would be). In liked_pool (#222): how many other sets have it, any
  // number from 1; `over`: adding it here would make more than 2.
  in_sets?: {count: number; names: string[]; over?: boolean} | null;
}

/** #112: how unique one of my sets is within its set folder. */
export interface Uniqueness {
  songs: number;
  unique_pct: number;        // share of its songs in no other set of the folder
  overlaps: {id: number; name: string; shared: number; pct: number; tracks: number[]}[];   // 20%+ the same, over 20 songs
}

export interface Eq {
  low: number;
  mid: number;
  high: number;
}

/** The EQ's bands (config [eq]). */
export interface EqConfig {
  low_hz: number;
  mid_hz: number;
  mid_q: number;
  high_hz: number;
  max_db: number;
  step_db: number;
}

export const FLAT: Eq = {low: 0, mid: 0, high: 0};

/** As the Pi names a copy's EQ ("3_0_-1.5"; "" for flat). */
export function eqTag(e: Eq | null | undefined): string {
  if (!e || (!e.low && !e.mid && !e.high)) return "";
  return [e.low, e.mid, e.high].map((v) => String(v + 0)).join("_");
}

export function eqFromTag(t: string | null | undefined): Eq {
  if (!t) return FLAT;
  const [low, mid, high] = t.split("_").map(Number);
  return {low: low || 0, mid: mid || 0, high: high || 0};
}

export interface Tempo {
  on: boolean;
  bpm: number | null;
  target: number;
  auto: number | null;
  max_stretch: number;
}

export interface Failure {
  artist: string;
  title: string;
  reason: string;
}

export interface Job {
  id: number;
  kind: string;                // "import", "add", …
  state: "queued" | "running" | "done" | "failed";
  progress: {done?: number; total?: number; message?: string; failures?: Failure[];
             position?: number | null; known?: boolean} | null;   // a DJ set's: the line being worked on; every song left already found
  error: string | null;
  payload_link?: string | null;
}

export interface DeletedTrack extends Track {
  deleted_at: string;
}

export interface Playlist {
  id: number;
  name: string;
  description: string | null;
  image: string | null;
  tracks: Track[];
  deleted?: DeletedTrack[];
  tempo: Tempo;
  min_stars: number;
  back_restart_s: number;
  phone_headroom_db: number;
  eq?: EqConfig;
  folder_id: number | null;
  folders?: Folder[];
  others?: {id: number; name: string}[];
  job?: Job | null;
  can_refresh?: boolean;
  sync?: {on: boolean; tracks: number; ready: number; laptop?: {done: number; connected: boolean} | null};
  kind?: Kind;
  set?: SetInfo | null;      // a DJ set (§20.11): the set on top, its tracklist
  mix?: MixInfo | null;      // one of my own sets (§20.15): the transitions between its songs
  // §21: set folders
  locked?: boolean;          // my set is complete: no adding, removing or reordering
  set_folder?: {id: number; name: string; liked: number | null; likedsets: number | null};
  up?: number;               // a saved DJ set: its Liked sets (back goes there)
  liked_pool?: Track[];      // my unlocked set: the folder's Liked songs not in it, those in the fewest other sets first
  uniqueness?: Uniqueness;   // my set in a set folder with other sets (#112)
  djsets?: DjSetSummary[];   // Liked sets: the folder's saved DJ sets
  find_sets?: boolean;       // Liked sets: Find sets started for the folder
  folder_songs?: number;     // Liked sets: songs in the folder's sets and Liked songs (Find sets needs one)
}

/** playlist · DJ set · my own set · a set folder's Liked songs · its Liked sets (§21) */
export type Kind = "playlist" | "set" | "mix" | "liked" | "likedsets";

/** Shown with the heart cover while it has no picture: a set folder's Liked songs, and a playlist I named Liked (#148). */
export const hearted = (p: {name: string; kind?: Kind}) =>
  p.kind === "liked" || ((p.kind ?? "playlist") === "playlist" && /^liked( songs)?$/i.test(p.name.trim()));

export interface DjSetSummary {
  id: number;
  name: string;
  image: string | null;
  channel: string | null;
  duration_s: number | null;
  source: string;
  lines: number;
  found: number;
}

// §20.15: one of my own sets. Each song mixes into the next; the transition is counted in each song's bars.
export interface Transition {
  a: number;
  b: number;
  ok: boolean;
  reason?: string;           // "grid": a song's beat grid isn't ready yet
  saved?: boolean;
  a_out_bar?: number;
  b_in_bar?: number;
  bars?: number;
  a_out_s?: number;          // in each song's own audio (seconds)
  a_end_s?: number;
  b_in_s?: number;
  b_end_s?: number;
  a_bpm?: number;
  b_bpm?: number;
}

export interface MixInfo {
  transitions: Transition[];
  grids: Record<string, {source: "rekordbox" | "ours"; bpm: number} | null>;
  preview_bars: number;
  swap?: BassSwap;
}

/** How the next song comes in (thread #225, config [mix]): its level in the overlap's first half, and the low cut that
 *  holds its bass back until the end; and from where (0–1) a high-pass filter
 *  sweeps up on this song until the end, between which cutoffs, and its resonance. */
export interface BassSwap { in_level: number; bass_hz: number; bass_cut_db: number;
  out_from: number; sweep_from_hz: number; sweep_to_hz: number; sweep_q: number }
export const SWAP: BassSwap = {in_level: 0.5, bass_hz: 110, bass_cut_db: -32,
  out_from: 0.75, sweep_from_hz: 30, sweep_to_hz: 1500, sweep_q: 2.5};

export interface Grid {
  bpm: number;
  bars: number[];            // where each bar starts (s)
  eights: number[];          // the bars that start a new 8
  marks: number[];           // the ones I marked (none: found by the PC)
  source: "rekordbox" | "ours";
}

export interface EditorSong {
  id: number;
  artist: string;
  title: string;
  duration_s: number | null;
  grid: Grid | null;
  last_bar: number | null;
}

export interface EditorData {
  a: EditorSong;
  b: EditorSong;
  transition: Transition;
  lengths: number[];
}

// §20.11: a DJ set's tracklist line. Found songs are the set playlist's tracks (track_id); the rest show as text.
export interface SetLine {
  position: number;
  start_s: number | null;
  estimated: boolean;        // placed by the sound check (the tracklist gave no time)
  raw: string;
  artist: string | null;
  title: string | null;
  status: "pending" | "found" | "id" | "not_found";
  reason: string | null;
  known?: boolean;           // its YouTube Music video is found already: only the download is left (thread #126)
  track_id: number | null;
  similarity: number | null;
  heard: boolean;            // the sound check heard it in the set
  unreleased?: boolean;      // the tracklist says it is unreleased (thread #91)
  suggestion: {track_id: number; artist: string; title: string; similarity: number} | null;
  shazam?: {a: string | null; t: string; isrc?: string | null; n?: number} | null;   // named by Shazam (§20.17)
}

export interface SetInfo {
  key?: string;              // its video or show: my place in it is kept under this (thread #128)
  source: "youtube" | "mixcloud" | "soundcloud";
  url: string;
  title: string | null;
  channel: string | null;
  duration_s: number | null;
  track_id: number | null;   // the set's own audio (null until downloaded)
  audio?: string | null;     // … its address
  gain_db: number | null;
  tracklist: string | null;  // pasted | chapters | description | comment | none
  info: {author?: string; likes?: number; uploader?: boolean; lines?: number};
  overlap_s: number;
  lines: SetLine[];
}

export const busy = (j: Job | null | undefined): boolean => !!j && (j.state === "queued" || j.state === "running");

export interface PlaylistSummary {
  id: number;
  name: string;
  description: string | null;
  image: string | null;
  folder_id: number | null;
  position: number | null;
  tracks: number;
  job?: Job | null;
  kind?: Kind;
  locked?: number | boolean;   // my set, complete (§21)
}

export interface Folder {
  id: number;
  name: string;
  position: number | null;
  builtin?: boolean;
  tab?: "playlists" | "sets";
  tracks?: number;
  duration_s?: number;
}

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

/** Why a request failed, in words: the Pi's own message, else what its status means (the phone app and Cloudflare send
 *  no message of their own: it used to read just "Error"). */
export async function failure(r: Response): Promise<ApiError> {
  const d = (await r.json().catch(() => null)) as {detail?: unknown} | null;
  return new ApiError(typeof d?.detail === "string" && d.detail ? d.detail
    : r.status > 500 ? "can't reach the Pi" : `error ${r.status}`, r.status);
}

export async function api<T>(path: string, body?: unknown, method?: string): Promise<T> {
  const init: RequestInit = body === undefined && !method ? {} : {
    method: method ?? "POST",
    headers: body === undefined ? undefined : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  };
  const r = await fetch(path, init);
  if (!r.ok) throw await failure(r);
  return (r.status === 204 ? null : await r.json()) as T;
}

// Shown at once from what was seen last (kept on the device), then refreshed from the Pi.
export function cached<T>(key: string): T | null {
  try {
    const v = localStorage.getItem(key);
    return v ? (JSON.parse(v) as T) : null;
  } catch {
    return null;
  }
}

export function keep(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage full or blocked: only a speed-up */
  }
}
