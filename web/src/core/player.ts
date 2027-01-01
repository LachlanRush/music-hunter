// The one player (SPEC.md §20.3): alive for as long as the app is open, whatever screen is showing. Screens read its
// state and call its methods; nothing else plays sound: a playlist's songs, or its Find music's picks (find.ts).
import { eqFromTag, eqTag, FLAT, SWAP, type Eq, type EqConfig, type MixInfo, type Playlist, type Track, type Transition } from "./api";
import type { Engine, EngineEvent, Meta, MixPlan } from "./engine";
import { asTrack, DOWN, FindDriver, findCopies, UP } from "./find";
import { buildQueue, playable, ShuffleRound } from "./queue";
import { Places } from "./places";
import { PlayLog } from "./playlog";
import { current, Retrier } from "./retry";
import { currentLine, setTrack } from "./sets";
import { Store } from "./store";
import { playlistCopies, TempoFollower, type Known, type TempoSource } from "./tempo";

export interface Source {
  kind: "playlist" | "find";
  pid: number;
  name: string;
  image: string | null;
  deleted?: boolean;     // playing through Recently deleted
  pool?: boolean;        // hearing my set's From Liked songs (thread #150): songs not in the set, one after another
  set?: boolean;         // a DJ set's own file (§20.11): the bar names the song playing in it
  mix?: boolean;         // one of my own sets (§20.15): its songs in order, each mixing into the next
  preview?: string;      // a suggested DJ set's downloaded audio (thread #100; its video): played like a set's own file
}

/** How far B's speed may be pushed to keep it on A's beat through a mix (beyond it, the beats drift). */
const MIX_SPEED = [0.8, 1.25];

export interface PlayerState {
  source: Source | null;
  track: Track | null;
  pos: number;
  length: number;
  playing: boolean;
  loading: boolean;
  t: number;
  d: number;
  rate: number;          // what's loaded (1 = the original)
  note: string;          // "Set to 142 BPM", "Switching to 142 BPM…"
  shuffle: boolean;
  prevTrack: Track | null;
  nextTrack: Track | null;
  vote: number | null;   // Find music: the − (1) or + (3) lit for the pick on air
  canBack: boolean;
  skip: boolean;         // a DJ set's own file is playing: back / forward 10 s instead of previous / next (#91)
}

export interface Hooks {
  played(pid: number): void;            // a song of this playlist (or its Find music) started
  added(pid: number): void;             // Find music's + changed the playlist's To rate
  adding?(pid: number, t: Track, on: boolean): void;   // … shown there at once
  notice(text: string): void;           // a short note ("Added to …", a failure)
}

const defaultHooks: Hooks = {
  played: (pid) => void fetch(`/api/playlists/${pid}/played`, {method: "POST"}).catch(() => {}),
  added: () => {},
  notice: () => {},
};

/** Back / forward this far in a DJ set (thread #91). */
export const SKIP_S = 10;

const meta = (t: Track) => ({title: t.title, artist: t.artist, art: t.art});

/** A preview has no copies to ask the Pi about (its own tempo, no EQ). */
const NO_COPIES: TempoSource = {corrects: false, status: async () => ({state: "failed"})};

/** A suggested DJ set to preview (thread #100): its downloaded audio, and its tracklist to name the song playing. */
export interface Preview {
  key: string;           // its YouTube video
  pid: number;           // the Liked sets it's suggested on ("Playing from …" goes back there)
  name: string;
  image: string | null;
  track: Track;
  set: NonNullable<Playlist["set"]>;
}

const EMPTY: PlayerState = {
  source: null, track: null, pos: -1, length: 0, playing: false, loading: false, t: 0, d: 0, rate: 1, note: "",
  shuffle: false, prevTrack: null, nextTrack: null, vote: null, canBack: false, skip: false,
};

export class Player {
  readonly state = new Store<PlayerState>(EMPTY);
  private all: Track[] = [];
  private queue: Track[] = [];
  private pos = -1;
  private upNext: Track[] = [];
  private round: ShuffleRound | null = null;
  private shuffle = false;
  private source: Source | null = null;
  private backRestart = 5;
  private headroom = 6;
  private minStars = 0;
  private order: {pid: number; ids: number[]} | null = null;   // Sort by sound like this: Play follows that order
  private tempo: TempoFollower;
  private fm: FindDriver | null = null;
  // While the next song is being fetched, the bar shows its start, not the song being left: that one's last events
  // (its pause) arrived meanwhile and flashed its old position and length on the slider (2026-11-20).
  private held: {t: number; d: number} | null = null;
  private findTempo: {on: boolean; bpm: number | null; target: number} = {on: false, bpm: null, target: 0};
  private hooks: Hooks;
  // A song's EQ (2026-12-10): rendered into its copies by the Pi; the engine applies only the difference between the
  // song's EQ (or the one being set right now: `live`) and the copy's, so it's heard at once and nothing changes when
  // the copy arrives.
  private live: {id: number; eq: Eq} | null = null;
  private eqCfg: EqConfig = {low_hz: 100, mid_hz: 1000, mid_q: 0.7, high_hz: 8000, max_db: 12, step_db: 0.5};
  private setInfo: Playlist["set"] = null;        // the DJ set playing (its lines name the song at each moment)
  private lineShown: number | null = null;
  private mixInfo: MixInfo | null = null;         // my own set playing: its transitions
  private override: Transition | null = null;     // … one being edited, not saved yet
  // The mix handed to the engine (times in the loaded files): kept while the overlap runs, since the engine carries
  // on with it whatever changes meanwhile.
  private armed: {id: number; rate: number; eq: string; url: string; outAt: number; endAt: number} | null = null;
  private songSeq = 0;                            // a new song started (the playback log's key; the same song again counts)

  constructor(private engine: Engine, hooks: Partial<Hooks> | ((pid: number) => void) = {}, readonly log = new PlayLog(),
              readonly places = new Places()) {
    this.hooks = {...defaultHooks, ...(typeof hooks === "function" ? {played: hooks} : hooks)};
    this.tempo = new TempoFollower(playlistCopies(0), (url, rate, was) => {
      const at = this.engine.time * was / rate, playing = !this.engine.paused;
      const t = this.fm?.onAir() ? asTrack(this.fm.onAir()!) : this.queue[this.pos];
      this.engine.load(url, at, t ? meta(t) : undefined);
      if (playing) void this.engine.play().catch(() => {});
      if (this.source?.mix) { this.armed = null; void this.preloadNext(); }   // (the mix, timed in the new copy)
    }, () => { this.applyEq(); this.publish(); });
    engine.on((e) => this.onEngine(e));
    this.mediaHandlers();
  }

  // --- what screens call -----------------------------------------------------------------------------------------

  /** A playlist's latest data (the playlist screen passes it on every load): rates follow a changed Set to BPM. */
  update(p: Playlist): void {
    if (!this.source || this.source.pid !== p.id) return;
    if (this.fm) {
      const t = p.tempo, was = this.findTempo;
      this.findTempo = {on: t.on, bpm: t.bpm, target: t.target};
      this.headroom = p.phone_headroom_db ?? 6;
      this.backRestart = p.back_restart_s ?? 5;
      this.source = {...this.source, name: p.name, image: p.image};
      if (was.on !== t.on || was.target !== t.target) void this.fm.followTempo(t);
      this.publish();
      return;
    }
    if (this.source.preview) return;                // (a preview isn't one of the Liked sets page's songs)
    const filter = this.minStars;
    this.take(p);
    if (this.source.set) { this.setInfo = p.set ?? null; this.publish(); return; }
    if (this.source.mix) { this.mixInfo = p.mix ?? null; this.rebuildMix(); }
    const t = this.queue[this.pos];
    // (not for a song loaded again from its original: its copy may be what wouldn't play)
    if (t && t.audio && this.plain !== t) void this.tempo.retune(t.id, t.audio, this.rateOf(t), this.eqOf(t));
    this.applyEq();
    if (filter !== this.minStars && !this.source.deleted && !this.source.mix && !this.source.pool) this.rebuildRest();   // the star filter changed
    if (this.source.mix) this.armMix();
    this.publish();
  }

  /** Sort by sound like this (`ids`), or back to normal order (null): Play follows the order shown. */
  setOrder(pid: number, ids: number[] | null): void {
    this.order = ids ? {pid, ids} : null;
    if (this.source?.pid === pid && !this.source.deleted && !this.source.set && !this.source.mix && !this.source.pool) this.rebuildRest();
    this.publish();
  }

  /** A DJ set's own file (§20.11), from `at` seconds, or from where I was last in it (thread #128): the bar and lock
   *  screen name the song playing in it. */
  playSet(p: Playlist, at?: number, opts: {paused?: boolean} = {}): void {
    const t = setTrack(p);
    if (!t) return;
    this.leaveFind();
    if (this.isSet(p.id) && !this.held) return this.setAgain(at);
    this.source = {kind: "playlist", pid: p.id, name: p.name, image: p.image, set: true};
    this.take(p);
    this.setInfo = p.set ?? null;
    this.lineShown = null;
    this.shuffle = false;
    this.tempo.setSource(playlistCopies(p.id));
    this.queue = [t, ...this.upNext];
    this.upNext = [];
    void this.startSet(at, !opts.paused);
  }

  /** The set already loaded: on from where it is, or from `at`. */
  private setAgain(at?: number): void {
    if (at != null) this.seekTo(at);
    if (this.engine.paused) this.carryOn(at != null);
  }

  private startSet(at: number | undefined, autoplay = true): Promise<void> {
    const key = this.source?.preview ?? this.setInfo?.key;  // (not setKey: nothing is loaded yet)
    if (at != null || !key) return this.playAt(0, autoplay, at ?? 0);
    return this.playAt(0, autoplay, this.places.known(key), undefined, this.places.find(key));
  }

  /** The DJ set whose own file is loaded (saved or a preview), as its place is kept. */
  private setKey(): string | null {
    return !this.fm && this.inSetFile() ? this.source!.preview ?? this.setInfo!.key ?? null : null;
  }

  /** A suggested DJ set's preview (thread #100), from `at` seconds or where I was last in it: played like a saved set's
   *  own file (the bar names the song playing in it, back / forward 10 s), without saving it. */
  playPreview(pv: Preview, at?: number): void {
    this.leaveFind();
    if (this.isPreview(pv.key) && !this.held) return this.setAgain(at);
    this.source = {kind: "playlist", pid: pv.pid, name: pv.name, image: pv.image, set: true, preview: pv.key};
    this.all = [pv.track];
    this.setInfo = pv.set;
    this.lineShown = null;
    this.shuffle = false;
    this.round = null;
    this.tempo.setSource(NO_COPIES);
    this.queue = [pv.track, ...this.upNext];
    this.upNext = [];
    void this.startSet(at);
  }

  /** The preview playing was added: it carries on as that saved set's own file (the Pi kept the same file). */
  previewSaved(key: string, pid: number, name: string): void {
    if (!this.isPreview(key) || !this.source) return;
    this.source = {...this.source, pid, name, preview: undefined};
    if (this.setInfo) this.setInfo = {...this.setInfo, key};          // (its place goes on being kept)
    this.publish();
    this.hooks.played(pid);                                           // (reopening the app comes back to it)
  }

  /** Whether this suggested set's preview is what's playing (or loaded). */
  isPreview(key: string): boolean {
    return this.source?.preview === key && this.pos === 0 && !!this.queue[0];
  }

  /** One of my own sets (§20.15): its songs in order from `first`, each mixing into the next. `at`: where to start in
   *  the first song, in its own audio's seconds (the transition editor's preview starts a few bars before the mix). */
  playMix(p: Playlist, opts: {first?: number | null; at?: number; paused?: boolean} = {}): void {
    this.leaveFind();
    this.source = {kind: "playlist", pid: p.id, name: p.name, image: p.image, mix: true};
    this.setInfo = null;
    this.take(p);
    this.mixInfo = p.mix ?? null;
    this.shuffle = false;
    this.round = null;
    this.tempo.setSource(playlistCopies(p.id));
    const list = this.all.filter((t) => t.audio);
    const i = opts.first != null ? Math.max(0, list.findIndex((t) => t.id === opts.first)) : 0;
    this.queue = [...list.slice(i), ...this.upNext];
    this.upNext = [];
    if (this.queue.length) void this.playAt(0, !opts.paused, 0, opts.at);
  }

  /** The transition editor's unsaved transition, heard at once (null: back to the set's own). */
  previewTransition(tr: Transition | null): void {
    this.override = tr;
    if (this.source?.mix) this.armMix();
  }

  /** The song playing and where it is now, in its own audio's seconds (a stretched copy's time scaled back): the
   *  taps in 8 bars…, and (`paused` too) the line moving through its waveform and the transition editor's. */
  songTime(paused = false): {id: number; t: number; rate: number} | null {
    const t = this.fm || this.pos < 0 || this.held ? null : this.queue[this.pos];
    const rate = this.tempo.loaded || 1;
    return t && (paused || !this.engine.paused) ? {id: t.id, t: this.engine.time * rate, rate} : null;
  }

  /** Whether my own set `pid` is what's playing. */
  isMix(pid: number): boolean {
    return !!this.source?.mix && this.source.pid === pid && this.pos >= 0;
  }

  private inSetFile(): boolean {
    return !!this.source?.set && this.pos === 0 && !!this.setInfo;
  }

  /** Whether this playlist's DJ set file is what's playing (or loaded). */
  isSet(pid: number): boolean {
    return !!this.source?.set && this.source.pid === pid && this.pos === 0 && !!this.queue[0];
  }

  /** A song in Recently deleted: it plays, then the rest of that list (no shuffle, no star filter). */
  playDeleted(p: Playlist, trackId: number): void {
    this.leaveFind();
    const list = (p.deleted ?? []).filter((t) => t.audio).map((t) => ({...t, rate: 1}));
    const i = list.findIndex((t) => t.id === trackId);
    if (i < 0) return;
    this.source = {kind: "playlist", pid: p.id, name: p.name, image: p.image, deleted: true};
    this.setInfo = null;
    this.take(p);
    this.shuffle = false;
    this.tempo.setSource(playlistCopies(p.id));
    this.queue = list.slice(i);
    void this.playAt(0);
  }

  /** A song in my set's From Liked songs (thread #150), from `at` in its own audio's seconds: heard at the set's tempo
   *  without adding it, then the rest of that list as shown (no shuffle, no star filter, no mixing). */
  playPool(p: Playlist, trackId: number, opts: {paused?: boolean; at?: number} = {}): void {
    const list = (p.liked_pool ?? []).filter((t) => t.audio);
    if (!list.some((t) => t.id === trackId)) return;
    this.leaveFind();
    this.source = {kind: "playlist", pid: p.id, name: p.name, image: p.image, pool: true};
    this.setInfo = null;
    this.take(p);
    this.shuffle = false;
    this.round = null;
    this.tempo.setSource(playlistCopies(p.id));
    this.queue = buildQueue(list, list, {first: trackId, upNext: this.upNext});
    this.upNext = [];
    void this.playAt(0, !opts.paused, 0, opts.at);
  }

  /** Play a playlist: from the top, from a tapped song (`first`), shuffled or not. */
  play(p: Playlist, opts: {first?: number | null; shuffle?: boolean; paused?: boolean; at?: number} = {}): void {
    this.leaveFind();
    const same = this.source?.pid === p.id && this.source.kind === "playlist";
    this.source = {kind: "playlist", pid: p.id, name: p.name, image: p.image};
    this.setInfo = null;
    this.take(p);
    this.round = new ShuffleRound(String(p.id));
    this.shuffle = opts.shuffle ?? (same ? this.shuffle : this.round.on);
    this.round.on = this.shuffle;
    this.tempo.setSource(playlistCopies(p.id));
    this.queue = buildQueue(this.all, this.list(), {
      first: opts.first, shuffle: this.shuffle ? this.round : null, upNext: this.upNext,
    });
    this.upNext = [];
    if (this.queue.length) void this.playAt(0, !opts.paused, 0, opts.at);
  }

  /** Whether a song is the one playing (tapping it again doesn't restart it). */
  isCurrent(pid: number, trackId: number): boolean {
    return this.source?.kind === "playlist" && this.source.pid === pid && !this.source.deleted && !this.source.set
      && !this.source.pool && this.queue[this.pos]?.id === trackId;
  }

  isCurrentPool(pid: number, trackId: number): boolean {
    return !!this.source?.pool && this.source.pid === pid && this.queue[this.pos]?.id === trackId;
  }

  // --- Find music ------------------------------------------------------------------------------------------------

  /** Find music for a playlist, in the bar: the song that was on air when it was left (the Pi knows it), else a pick. */
  startFind(p: Playlist, autoplay = true): void {
    this.leaveFind();
    this.retry.stop();
    this.engine.pause();
    this.queue = []; this.pos = -1; this.upNext = [];
    this.source = {kind: "find", pid: p.id, name: p.name, image: p.image};
    this.setInfo = null;
    this.headroom = p.phone_headroom_db ?? 6;
    this.backRestart = p.back_restart_s ?? 5;
    this.findTempo = {on: p.tempo.on, bpm: p.tempo.bpm, target: p.tempo.target};
    this.tempo.setSource(findCopies(p.id));
    const fm = this.fm = new FindDriver(p.id, p.name, {
      engine: this.engine, tempo: this.tempo,
      headroom: () => this.headroom, backRestart: () => this.backRestart, restart: () => this.seekTo(0),
      targetBpm: () => this.findTempo.target || null,
      publish: (extra) => { if (this.fm === fm) this.publish(extra); },
      media: (t) => this.media(t),
      hold: (h) => { if (this.fm === fm) this.held = h; },
      preload: (id, audio, rate, m, still) => this.preloadFor(id, audio, rate, m, still),
      played: (pid) => this.hooks.played(pid),
      added: (pid) => this.hooks.added(pid),
      adding: (pid, t, on) => this.hooks.adding?.(pid, t, on),
      notice: (text) => this.hooks.notice(text),
      ended: () => { if (this.fm === fm) this.leaveFind(); },
    });
    this.publish({loading: true});
    void fm.start(p.tempo, autoplay);
  }

  /** Leaving Find music (Play, a song, Find music again): it stops; coming back plays the pick that was on air. */
  leaveFind(): void {
    if (!this.fm) return;
    this.held = null;
    this.fm.stop();
    this.fm = null;
    this.engine.pause();
    this.source = null;
    this.publish({playing: false, loading: false});
  }

  isFinding(pid: number): boolean {
    return this.source?.kind === "find" && this.source.pid === pid;
  }

  /** − (Off: moves on at once) or + (Add: into To rate, plays on); the lit one again takes it back to heard. */
  vote(r: "down" | "up"): void {
    void this.fm?.rate(r === "down" ? DOWN : UP);
  }

  isCurrentDeleted(pid: number, trackId: number): boolean {
    return this.source?.pid === pid && !!this.source.deleted && this.queue[this.pos]?.id === trackId;
  }

  toggle(): void {
    if (this.pos < 0 && !this.fm?.onAir()) return;
    if (this.held && !this.fm) return;                    // (still being fetched: the engine has the song being left)
    if (this.engine.paused) this.carryOn();
    else { this.pauses++; this.engine.pause(); }
  }

  next(): void {
    if (this.fm) { void this.fm.skip(); return; }
    if (this.inSetFile()) {                           // a DJ set: on to the next song in it
      const t = this.engine.time;
      const nxt = this.setInfo!.lines.map((l) => l.start_s).filter((x): x is number => x != null && x > t + 1);
      if (nxt.length) { this.seekTo(Math.min(...nxt)); this.publish(); return; }
    }
    if (this.pos + 1 < this.queue.length) void this.playAt(this.pos + 1);
  }

  /** Back: a few seconds in, the song restarts; before that, the song before it. `force`: always the song before
   *  (swiping the cover). */
  prev(force = false): void {
    if (this.fm) { void this.fm.back(force); return; }
    if (this.pos < 0) return;
    if (this.inSetFile()) {                           // a DJ set: the song playing from its start, or the one before
      const t = this.engine.time, cur = currentLine(this.setInfo!.lines, t);
      const back = cur && (force || t - cur.start_s! < this.backRestart) ? currentLine(this.setInfo!.lines, cur.start_s! - 1) : cur;
      this.seekTo(back?.start_s ?? 0);
      this.publish();
      return;
    }
    if (this.pos === 0 || (!force && this.engine.time >= this.backRestart)) this.seekTo(0);
    else void this.playAt(this.pos - 1);
  }

  seek(seconds: number): void {
    if (this.pos >= 0 || this.fm) this.seekTo(seconds);
  }

  /** A seek asked for (not a copy swapping in): to the playback log, in the song's own seconds. */
  private seekTo(seconds: number): void {
    const rate = this.tempo.loaded || 1;
    this.log.seek(this.engine.time * rate, seconds * rate);
    this.engine.seek(seconds);
    const key = this.held ? null : this.setKey();
    if (key) this.places.moved(key, seconds * rate, this.length(this.queue[0]) * rate);
    (this.fm?.retry ?? this.retry).seek(seconds * rate);
  }

  /** Back or forward a few seconds in a DJ set, like a podcast player (thread #91). */
  skipBy(seconds: number): void {
    if (!this.inSetFile()) return;
    const end = this.engine.duration || this.setInfo?.duration_s || Infinity;
    this.seekTo(Math.max(0, Math.min(this.engine.time + seconds, end - 1)));
    this.publish();
  }

  /** Shuffle on or off: the song playing stays, the rest is reshuffled (or put back in order). */
  setShuffle(on: boolean): void {
    if (this.fm || this.source?.mix || this.source?.pool) return;
    this.shuffle = on;
    if (this.round) this.round.on = on;
    if (this.pos >= 0 && this.round && !this.source?.deleted && !this.source?.set) {
      if (on) this.round.mark(this.queue[this.pos].id);
      this.rebuildRest();
    }
    this.publish();
  }

  /** Add to queue: after the song playing, ahead of the rest, first added first; while nothing plays, first. A song
   *  from another playlist's page plays at the playing playlist's Set to BPM (#63). */
  async enqueue(t: Track, fromPid?: number): Promise<"queued" | "find"> {
    if (this.fm) return "find";                         // Find music picks its own next track
    const item = {...t};
    const pid = this.source?.pid;
    if (pid != null && fromPid != null && pid !== fromPid && !this.all.some((x) => x.id === t.id)) {
      try {
        const r = await fetch(`/api/playlists/${pid}/rate/${t.id}`);
        if (r.ok) Object.assign(item, await r.json());
      } catch { /* its own tempo, then */ }
    }
    if (this.pos >= 0) this.queue.splice(this.pos + 1 + this.pendingQueued(), 0, item);
    else this.upNext.push(item);
    this.queued.add(item);
    this.preloadNext();
    this.publish();
    return "queued";
  }

  setVolume(v: number): void {
    this.engine.setVolume(v);
  }

  /** The EQ being set for a song (heard live if it's the one playing), or null when that's done. */
  previewEq(id: number | null, eq?: Eq): void {
    this.live = id != null && eq ? {id, eq} : null;
    this.applyEq();
  }

  /** The song playing in a playlist (not Find music), for the EQ. */
  playingId(): number | null {
    return this.fm || this.pos < 0 ? null : this.queue[this.pos]?.id ?? null;
  }

  // --- inside -------------------------------------------------------------------------------------------------------

  private queued = new WeakSet<Track>();

  /** The playable songs in the order shown (sorted by sound, if it is), star filter applied. */
  private list(): Track[] {
    const ids = this.order && this.order.pid === this.source?.pid ? this.order.ids : undefined;
    return playable(this.all, this.minStars, ids);
  }

  /** The song playing stays, then any songs added with Add to queue; the rest follows the filter, order and shuffle. */
  private rebuildRest(): void {
    if (this.pos < 0) return;
    const cur = this.queue[this.pos];
    const waiting = this.queue.slice(this.pos + 1, this.pos + 1 + this.pendingQueued());
    const rest = this.list().filter((t) => t.id !== cur.id && !waiting.some((w) => w.id === t.id));
    this.queue = [cur, ...waiting, ...(this.shuffle && this.round ? this.round.order(rest) : rest)];
    this.pos = 0;
    this.preloadNext();
  }

  private pendingQueued(): number {
    let n = 0;
    while (this.queue[this.pos + 1 + n] && this.queued.has(this.queue[this.pos + 1 + n])) n++;
    return n;
  }

  private take(p: Playlist): void {
    this.all = this.source?.pool ? [...p.tracks, ...(p.liked_pool ?? [])] : p.tracks;   // (added to the set: still known)
    if (p.eq) this.eqCfg = p.eq;
    this.backRestart = p.back_restart_s ?? 5;
    this.headroom = p.phone_headroom_db ?? 6;
    this.minStars = p.kind === "mix" ? 0 : p.min_stars || 0;
    if (this.source) this.source = {...this.source, name: p.name, image: p.image};
  }

  private fresh(t: Track): Track {
    if (this.source?.deleted) return t;
    return this.all.find((x) => x.id === t.id) ?? t;
  }

  private rateOf(t: Track): number {
    return this.fresh(t).rate || 1;
  }

  private eqOf(t: Track): string {
    return eqTag(this.fresh(t).eq);
  }

  private applyEq(): void {
    const t = this.fm || this.pos < 0 ? null : this.queue[this.pos];
    const want = t ? (this.live?.id === t.id ? this.live.eq : this.fresh(t).eq ?? FLAT) : FLAT;
    const baked = t ? eqFromTag(this.tempo.loadedEq) : FLAT;
    const lift = Math.max(0, baked.low, baked.mid, baked.high);   // a copy with a boost is rendered that much quieter
    if (t) this.engine.setGain((t.gain_db || 0) + lift, this.headroom);
    this.engine.setEq?.({low: want.low - baked.low, mid: want.mid - baked.mid, high: want.high - baked.high}, this.eqCfg,
                        !!this.live && this.live.id === t?.id);
  }

  private async playAt(i: number, autoplay = true, from = 0, orig?: number, place?: Promise<number>): Promise<void> {
    this.pos = i;
    this.armed = null;
    const t = this.queue[i];
    if (!t) return;
    if (!t.audio) {                                       // (no audio: on to the next song, not stuck here)
      if (i + 1 < this.queue.length) return this.playAt(i + 1, autoplay);
      return;
    }
    if (this.shuffle) this.round?.mark(t.id);
    this.songSeq++;
    this.retry.stop();
    const t0 = performance.now();
    const audio = this.fresh(t).audio ?? t.audio;         // (its address changes when its file does)
    this.engine.pause();                                  // the song being left stops now (#53)
    this.held = {t: from, d: t.duration_s || 0};
    if (i > 0 && this.source?.set) { this.source = {...this.source, set: false, preview: undefined}; this.setInfo = null; }   // (queued after it)
    this.publish({loading: true});
    this.engine.setGain(t.gain_db || 0, this.headroom);
    this.media(t);
    if (this.source && !this.source.preview) this.hooks.played(this.source.pid);
    this.engine.setEq?.(FLAT, this.eqCfg, false);        // (the song being left's EQ isn't this one's)
    const src = await this.tempo.start(t.id, audio, this.rateOf(t), this.eqOf(t), this.fresh(t).copy);
    if (place) from = await place;                       // (a DJ set: where I was last, as the Pi knows it)
    if (this.queue[this.pos] !== t) return;              // another song was chosen meanwhile
    if (orig != null) from = Math.max(0, orig / (this.tempo.loaded || 1));   // (a place in the song's own audio)
    // How long it takes to start (logged on the Pi once it plays): the wait for the copy's status, then the engine's.
    this.starting = {pid: this.source?.pid ?? null, track_id: t.id, t0, status_ms: Math.round(performance.now() - t0),
                     copy: src !== audio, ahead: !!this.ahead && this.aheadUrl === src};
    this.engine.load(src, from, meta(t));
    this.applyEq();
    this.held = null;
    this.plain = null;
    this.retry.begin(from * (this.tempo.loaded || 1), autoplay);
    if (!autoplay) this.publish({loading: false, playing: false});
    else {
      try {
        await this.engine.play();
      } catch {
        this.publish({loading: !this.engine.paused});
      }
    }
    this.preloadNext();
  }

  // A song that won't play is loaded again from where it had got to, until it does (retry.ts; thread #127: it used to be
  // skipped after one more try). Its stretched copy is asked for again first; if that fails too, its original.
  private plain: Track | null = null;                   // playing its original because its copy may be what failed
  private readonly retry = new Retrier({
    wanted: () => !this.fm && this.pos >= 0 && !this.engine.paused,
    load: (at, again, plain) => void this.reload(at, again, plain),
    report: (kind, data) => this.event(kind, {pid: this.source?.pid ?? null, track_id: this.queue[this.pos]?.id, ...data}),
  });

  private async reload(at: number, again: string, plain: boolean): Promise<void> {
    const t = this.queue[this.pos];
    if (!t || !t.audio || this.fm) return;
    const seq = this.songSeq, pauses = this.pauses, url = current(t.audio, again);
    const copy = !plain && (this.tempo.loaded !== 1 || !!this.tempo.loadedEq);
    this.plain = plain ? t : null;
    this.armed = null;
    this.publish({loading: true});
    let src = url;
    if (copy) {
      src = await this.tempo.start(t.id, url, this.rateOf(t), this.eqOf(t));
      if (this.fm || seq !== this.songSeq) return;
    } else {
      this.tempo.cancel();                               // (no swapping back to a copy that may be what failed)
      this.tempo.loaded = 1;
      this.tempo.loadedEq = "";
    }
    this.engine.load(src, at > 2 ? at / (this.tempo.loaded || 1) : 0, meta(t));
    this.applyEq();
    if (pauses === this.pauses) void this.engine.play().catch(() => this.publish({loading: !this.engine.paused}));
    void this.preloadNext();                             // (loading cleared what comes next)
  }

  private pauses = 0;                                    // pause pressed (a reload under way then doesn't play)

  /** Play (after a pause, or a song that had stopped on an error). `here`: from this very place (just moved to). */
  private carryOn(here = false): void {
    if ((this.fm?.retry ?? this.retry).resume()) return;
    const key = here ? null : this.setKey();
    if (key && this.places.away(key)) void this.catchUp(key);
    else void this.engine.play().catch(() => {});
  }

  /** A DJ set paused here for a while: on from where another device has got to since, if one has. */
  private async catchUp(key: string): Promise<void> {
    const seq = this.songSeq;
    const at = await this.places.newer(key);
    if (seq !== this.songSeq || this.fm || !this.engine.paused) return;
    if (at != null && Math.abs(at - this.engine.time) > 2) this.seekTo(at);
    void this.engine.play().catch(() => {});
  }

  private event(kind: string, data: Record<string, unknown>): void {
    void fetch("/api/player-event", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({kind, data})}).catch(() => {});
  }

  private async preloadNext(): Promise<void> {
    const n = this.queue[this.pos + 1];
    if (!n || !n.audio) { if (this.source?.mix) this.armMix(); return; }
    await this.preloadFor(n.id, this.fresh(n).audio ?? n.audio, this.rateOf(n), meta(n), () => this.queue[this.pos + 1] === n, this.eqOf(n),
                          this.fresh(n).copy);
    if (this.source?.mix && this.queue[this.pos + 1] === n) this.armMix();
  }

  // --- my own sets (§20.15) -----------------------------------------------------------------------------------------

  /** The set's latest order: the song playing stays, the songs after it in the set follow (then Add to queue's). */
  private rebuildMix(): void {
    if (this.pos < 0) return;
    const cur = this.queue[this.pos];
    const list = this.all.filter((t) => t.audio);
    const i = list.findIndex((t) => t.id === cur.id);
    const waiting = this.queue.slice(this.pos + 1).filter((t) => this.queued.has(t));
    this.queue = [cur, ...(i >= 0 ? list.slice(i + 1) : []), ...waiting];
    this.pos = 0;
  }

  /** Hands the mix from the song playing into the next to the engine: the pair's saved transition, else the automatic
   *  one, timed in the files as loaded (a stretched copy's seconds differ from the song's). Through the overlap the
   *  next song plays at the speed that keeps it on this one's beat; at its end it's back at its own. */
  private armMix(): void {
    const a = this.queue[this.pos], b = this.queue[this.pos + 1];
    const o = this.override;
    const tr = !a || !b ? undefined : o && o.a === a.id && o.b === b.id ? o
      : this.mixInfo?.transitions.find((x) => x.a === a.id && x.b === b.id);
    const ah = this.ahead;
    if (this.overlapping()) return;
    if (!a || !b || !tr || !tr.ok || !ah || ah.id !== b.id || !this.aheadUrl) {
      if (this.armed) { this.armed = null; this.engine.setMix?.(null); }
      return;
    }
    const rA = this.tempo.loaded || 1, rB = ah.got || 1;
    const outAt = tr.a_out_s! / rA, endAt = tr.a_end_s! / rA, inAt = tr.b_in_s! / rB;
    const span = Math.max(0.5, endAt - outAt);
    const speed = Math.max(MIX_SPEED[0], Math.min(MIX_SPEED[1], ((tr.b_end_s! - tr.b_in_s!) / rB) / span));
    const baked = eqFromTag(ah.gotEq);
    const plan: MixPlan = {
      url: this.aheadUrl, meta: meta(b), outAt, endAt, inAt, speed,
      gainDb: (b.gain_db || 0) + Math.max(0, baked.low, baked.mid, baked.high), swap: {...SWAP, ...this.mixInfo?.swap},
    };
    this.armed = {id: b.id, rate: rB, eq: ah.gotEq, url: this.aheadUrl, outAt, endAt};
    this.engine.setMix?.(plan);
  }

  /** Whether the engine may be mixing now (or about to: it starts the next song a moment early, silent). */
  private overlapping(): boolean {
    const a = this.armed, t = this.engine.time;
    return !!a && t >= a.outAt - 1 && t < a.endAt;
  }

  /** The engine finished a mix: the next song is playing (already loaded, at the place the overlap ended). */
  private mixed(): void {
    const arm = this.armed;
    this.armed = null;
    if (!arm) return;
    let i = this.queue.findIndex((t, k) => k > this.pos && t.id === arm.id);
    if (i < 0) {                                          // (the set was re-ordered meanwhile)
      const t = this.all.find((x) => x.id === arm.id);
      if (!t) return;
      this.queue.splice(this.pos + 1, 0, t);
      i = this.pos + 1;
    }
    this.pos = i;
    this.songSeq++;
    const t = this.queue[i];
    this.tempo.adopt(arm.rate, arm.eq);
    this.starting = null;
    this.plain = null;
    this.retry.begin(0, false);
    this.ahead = null;
    this.aheadUrl = null;
    this.media(t);
    if (this.source && !this.source.preview) this.hooks.played(this.source.pid);
    this.applyEq();
    this.publish({playing: true, loading: false});
    // (its copy at the set's Set to BPM wasn't made in time: it swaps in at the same place once it is)
    if (t.audio && (arm.rate !== this.rateOf(t) || arm.eq !== this.eqOf(t))) {
      void this.tempo.retune(t.id, t.audio, this.rateOf(t), this.eqOf(t));
    }
    void this.preloadNext();
  }

  // What was fetched ahead. If that was the original because the song's stretched copy wasn't made yet, it's checked
  // again near the end of the song playing, so the app's player goes on to the copy (else the page would swap to the
  // copy a moment after the song started, starting it again).
  private ahead: {id: number; audio: string; rate: number; got: number; eq: string; gotEq: string; at: number; meta: Meta;
                  still: () => boolean} | null = null;

  private starting: {pid: number | null; track_id: number; t0: number; status_ms: number; copy: boolean; ahead: boolean} | null = null;
  private aheadUrl: string | null = null;

  private reportStart(): void {
    const s = this.starting;
    if (!s) return;
    this.starting = null;
    const {t0, ...rest} = s;
    void fetch("/api/player-event", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({kind: "start", data: {...rest, latency_ms: Math.round(performance.now() - t0)}})}).catch(() => {});
  }

  private async preloadFor(id: number, audio: string, rate: number, m: Meta, still: () => boolean, eq = "",
                           known?: Known): Promise<void> {
    const at = Date.now();
    const p = await this.tempo.peek(id, audio, rate, eq, known);
    if (!still()) return;
    this.engine.preload(p.url, m);
    this.aheadUrl = p.url;
    this.ahead = {id, audio, rate, got: p.rate, eq, gotEq: p.eq, at, meta: m, still};
  }

  private checkAhead(): void {
    const a = this.ahead, left = this.engine.duration - this.engine.time;
    if (!a || (a.got === a.rate && a.gotEq === a.eq) || !a.still() || !(left < 45) || Date.now() - a.at < 10_000) return;
    a.at = Date.now();
    void this.preloadFor(a.id, a.audio, a.rate, a.meta, a.still, a.eq);
  }

  private onEngine(e: EngineEvent): void {
    if (e.type === "action") {
      if (e.name === "nexttrack") this.next();
      else if (e.name === "previoustrack") this.prev();
      else this.vote(e.name === "vote_up" ? "up" : "down");
      return;
    }
    if (this.fm) {
      if (e.type === "ended") return this.fm.ended();
      if (e.type === "playing") this.fm.playing();
      if (e.type === "time") this.fm.time();
      if (e.type === "error") this.fm.error(e.message);
    }
    switch (e.type) {
      case "mixed":
        this.mixed();
        return;
      case "time":
        this.checkAhead();
        this.retry.time(this.engine.time * (this.tempo.loaded || 1));
        this.publish();
        return;
      case "ended":
        if (this.pos + 1 < this.queue.length) void this.playAt(this.pos + 1);
        else this.publish({playing: false});
        return;
      case "playing":
        this.retry.playing();
        this.reportStart();
        this.publish({playing: true, loading: false});
        return;
      case "pause":
        this.publish({playing: false, loading: false});
        return;
      case "waiting":
        this.publish({loading: true});
        return;
      case "error":
        if (!this.fm) this.retry.error(this.engine.time * (this.tempo.loaded || 1), e.message);
        this.publish({loading: !this.engine.paused});
        return;
      default:
        this.publish();
    }
  }

  private votesShown: number | null | undefined;
  private skipShown = false;

  /** The song's length as it plays: the engine's once it knows, else the song's own over the copy's rate (a stretched
   *  copy is shorter or longer), so the slider doesn't shift when the engine's figure arrives. */
  private length(f: Track | null): number {
    return this.engine.duration || (f?.duration_s ? f.duration_s / (this.tempo.loaded || 1) : 0);
  }

  private publish(extra: Partial<PlayerState> = {}): void {
    const v = this.fm ? this.fm.vote() ?? 0 : null;
    if (v !== this.votesShown) { this.votesShown = v; this.engine.setVotes?.(v); }
    const skip = !this.fm && this.inSetFile();
    if (skip !== this.skipShown) { this.skipShown = skip; this.engine.setSkip?.(skip ? SKIP_S : 0); this.mediaHandlers(); }
    if (this.fm) return this.publishFind(extra);
    const t = this.pos >= 0 ? this.queue[this.pos] : null;
    const f = t ? this.inSet(this.fresh(t), extra.t ?? this.held?.t ?? this.engine.time) : null;
    const prev = this.state.get();
    const want = f ? f.rate || 1 : 1;
    const note = f && f.tempo_note
      ? (want !== 1 && !this.held && this.tempo.loaded !== want ? f.tempo_note.replace("Set to", "Switching to") + "…" : f.tempo_note) : "";
    this.state.set({
      ...prev,
      source: this.source, track: f, pos: this.pos, length: this.queue.length,
      playing: extra.playing ?? (t ? !this.engine.paused : false),
      loading: extra.loading ?? prev.loading,
      t: extra.t ?? this.held?.t ?? this.engine.time, d: extra.d ?? this.held?.d ?? this.length(f),
      rate: this.tempo.loaded, note, shuffle: this.shuffle,
      prevTrack: this.queue[this.pos - 1] ?? null, nextTrack: this.queue[this.pos + 1] ?? null,
      vote: null, canBack: this.pos > 0, skip: this.inSetFile(),
    });
    this.observe(t ? {key: `${this.source?.pid}:${this.songSeq}:${t.id}`, track_id: t.id, artist: t.artist,
                      title: t.title} : null);
    const l = this.lineToLog;                     // (after the song: its key is known to the log by now)
    if (l) { this.lineToLog = null; this.log.line(l.at, l.line); }
  }

  private lineToLog: {at: number; line: Record<string, unknown>} | null = null;

  /** What's showing now, to the playback log (it works out song changes, plays, pauses and ends from it). */
  private observe(song: {key: string; track_id: number; artist: string; title: string; play_id?: number | null} | null): void {
    const s = this.state.get(), src = this.source, rate = s.rate || 1;
    this.places.note(song ? this.setKey() : null, s.t * rate, s.d * rate, s.playing && !s.loading && !this.held);
    if (!song || !src) return this.log.observe(null);
    const {key, ...rest} = song;
    const kind = this.fm ? "find" : src.preview ? "preview" : src.set && this.pos === 0 ? "set" : src.mix ? "mix"
      : src.deleted ? "deleted" : src.pool ? "liked_pool" : "playlist";
    this.log.observe({key: `${kind}:${key}`, playing: s.playing, loading: s.loading, pos: s.t * rate, d: s.d * rate,
      data: {src: kind, pid: src.pid, playlist: src.name, ...rest, ...(rate !== 1 ? {rate} : {})}});
  }

  /** The set's file named after the song playing in it (its tracklist line), for the bar and the lock screen. */
  private inSet(f: Track, at: number): Track {
    if (!this.source?.set || this.pos !== 0 || !this.setInfo) return f;
    const line = currentLine(this.setInfo.lines, at);
    const song = line?.track_id != null ? this.all.find((x) => x.id === line.track_id) : undefined;
    // (a found song by its own name: the tracklist may have it "Title - Artist" or misspelt, thread #104)
    const shown = song ? {...f, title: song.title, artist: song.artist, art: song.art ?? f.art}
      : line && (line.title || line.artist)
        ? {...f, title: line.title || (line.unreleased ? "Unreleased" : "ID"), artist: line.artist || ""} : f;
    const key = line ? line.position : -1;
    if (key !== this.lineShown) {
      this.lineShown = key;
      this.media(shown);
      if (line) this.lineToLog = {at, line: {line: line.position, line_start: line.start_s, line_artist: line.artist,
                                  line_title: line.title, line_track_id: line.track_id, line_status: line.status}};
    }
    return shown;
  }

  private publishFind(extra: Partial<PlayerState>): void {
    const fm = this.fm!, p = fm.onAir(), prev = this.state.get();
    const f = p ? asTrack(p) : null;
    const want = f ? f.rate || 1 : 1;
    const note = f && f.tempo_note
      ? (want !== 1 && !this.held && this.tempo.loaded !== want ? f.tempo_note.replace("Set to", "Switching to") + "…" : f.tempo_note) : "";
    const {older, newer} = fm.neighbours();
    this.state.set({
      ...prev,
      source: this.source, track: f, pos: f ? 1 : -1, length: 0,
      playing: extra.playing ?? (f ? !this.engine.paused : false),
      loading: extra.loading ?? prev.loading,
      t: extra.t ?? this.held?.t ?? this.engine.time, d: extra.d ?? this.held?.d ?? this.length(f),
      rate: this.tempo.loaded, note, shuffle: false,
      prevTrack: older ? asTrack(older) : null, nextTrack: newer ? asTrack(newer) : null,
      vote: fm.vote(), canBack: fm.canBack(), skip: false,
    });
    this.observe(p ? {key: `${fm.pid}:${p.track_id}`, track_id: p.track_id, artist: p.artist ?? "",
                      title: p.title ?? "", play_id: p.play_id} : null);
  }

  // Lock screen / notification controls (Chrome on the phone, and computers' media keys).
  private media(t: Track): void {
    if (!("mediaSession" in navigator)) return;
    navigator.mediaSession.metadata = new MediaMetadata({
      title: t.title, artist: t.artist, artwork: t.art ? [{src: new URL(t.art, location.href).href}] : [],
    });
  }

  private mediaHandlers(): void {
    if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;
    const ms = navigator.mediaSession;
    ms.setActionHandler("play", () => this.toggle());
    ms.setActionHandler("pause", () => this.toggle());
    // A DJ set: back / forward 10 s on the lock screen, like a podcast (#91); else previous / next
    const skip = this.skipShown;
    ms.setActionHandler("nexttrack", skip ? null : () => this.next());
    ms.setActionHandler("previoustrack", skip ? null : () => this.prev());
    try {
      ms.setActionHandler("seekbackward", skip ? (d) => this.skipBy(-(d.seekOffset || SKIP_S)) : null);
      ms.setActionHandler("seekforward", skip ? (d) => this.skipBy(d.seekOffset || SKIP_S) : null);
    } catch { /* old browsers */ }
    try { ms.setActionHandler("seekto", (d) => { if (d.seekTime != null) this.seek(d.seekTime); }); } catch { /* old browsers */ }
  }
}

