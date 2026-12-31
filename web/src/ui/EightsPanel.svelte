<script lang="ts">
  // Where a song's 8 bars start (§20.21, 2026-12-31), a setting of the song like its EQ: used wherever it's mixed and for
  // its cues in Rekordbox. Its tempo, beats and bars are Rekordbox's and stay. The waveform shows every 8 in turns of two
  // shades; Tap while it plays (or tap the waveform) on the first beat of a new 8, and the lines go to that bar.
  import { untrack } from "svelte";
  import { player } from "../app";
  import { api, type Grid } from "../core/api";
  import { Clicker, eightLines, mark, marksOf, nearestBar, parts, shift } from "../core/eights";
  import { playlistModel } from "../core/library";
  import { atBar, barAt, decodePeaks } from "../core/mix";
  import { eightsEdit, toast } from "./overlay";

  type Song = {id: number; artist: string; title: string; duration_s: number | null; grid: Grid | null; auto: number[] | null};
  const H = 96, H_ALL = 34;                               // the close-up's and the whole song's heights
  let dlg: HTMLDialogElement | undefined = $state();
  let song = $state<Song | null>(null);
  let marks = $state<number[]>([]);                       // the bars I've marked
  let last: number | null = null;                         // the one made just now: tapped again nearby, it's corrected
  let peaks = $state<{per_s: number; data: Uint8Array} | null>(null);
  let close: HTMLCanvasElement | undefined = $state(), all: HTMLCanvasElement | undefined = $state();
  let width = $state(420);
  let left = $state(0);                                   // the close-up's first bar (a fraction while it moves)
  let follow = true;                                      // it keeps the place playing in view, until I drag it
  let here = $state(0);                                   // the bar at the place playing, else in the middle of the view
  let clicks = $state(true);
  let hit = $state(false), busy = $state(false);
  const clicker = new Clicker();
  const s = player.state;

  const mine = $derived(!!song && $s.track?.id === song.id && $s.source?.kind === "playlist");
  const playing = $derived(mine && $s.playing);
  const n = $derived(song?.grid?.bars.length ?? 0);
  const auto = $derived(song?.auto ?? []);
  const lines = $derived(marks.length ? eightLines(n, marks) : auto);
  const changed = $derived(!!song?.grid && parts(marks).join() !== parts(song.grid.marks).join());
  const slots = $derived(Math.max(16, Math.min(48, Math.round(width / 15))));   // bars in the close-up
  const starts = $derived(marks.length ? parts(marks) : []);

  $effect(() => {
    const e = $eightsEdit, el = dlg;
    if (!e || !el) return;
    untrack(() => { void open(e.trackId); if (!el.open) el.showModal(); });
  });

  async function open(id: number) {
    song = null; peaks = null; last = null; left = 0; follow = true;
    try {
      song = await api<Song>(`/api/tracks/${id}/grid`);
      marks = [...(song.grid?.marks ?? [])];
    } catch (e) { toast(`Couldn't open its bars: ${(e as Error).message}`); dlg?.close(); return; }
    try {
      const r = await api<{per_s: number; peaks: string}>(`/api/tracks/${id}/peaks`);
      if (song?.id === id) peaks = {per_s: r.per_s, data: decodePeaks(r.peaks)};
    } catch { /* drawn without a waveform */ }
  }

  // --- playing -------------------------------------------------------------------------------------------------------
  /** The song from `at` (its own seconds), in the playlist it was opened from. */
  function playFrom(at: number) {
    follow = true;
    const now = mine ? player.songTime(true) : null;
    if (now) { player.seek(at / now.rate); if (!playing) player.toggle(); return; }
    const e = eightsEdit.get(), p = e && playlistModel(e.pid).data.get();
    if (!p || !song) return;
    if (p.liked_pool?.some((t) => t.id === song!.id)) player.playPool(p, song.id, {at});
    else if (p.kind === "mix") player.playMix(p, {first: song.id, at});
    else if (p.tracks.some((t) => t.id === song!.id)) player.play(p, {first: song.id, at});
  }
  function play() {
    if (playing || (mine && player.songTime(true))) { follow = true; player.toggle(); }
    else playFrom(song?.grid ? atBar(song.grid, Math.max(0, left)) : 0);
  }

  // A click on every bar while it plays, a higher one where a new 8 starts; changed lines are heard at once.
  $effect(() => {
    const g = song?.grid, id = song?.id, on = new Set(lines);
    if (!g || id == null || !clicks || !playing) { clicker.stop(); return; }
    clicker.start(id, g.bars.map((t, i) => ({t, eight: on.has(i)})), () => player.songTime());
    return () => clicker.stop();
  });

  // --- marking -------------------------------------------------------------------------------------------------------
  function put(bar: number) {
    const was = marks;
    marks = mark(n, marks, auto, bar, last);
    if (marks !== was) last = bar;
    hit = true;
    setTimeout(() => (hit = false), 150);
  }
  function tap() {
    const now = player.songTime();
    if (song?.grid && now && now.id === song.id) put(nearestBar(song.grid.bars, now.t));
  }
  function move(by: number) { marks = shift(n, marks, auto, here, by); last = null; }
  function drop(at: number) { marks = marks.filter((m) => m !== at); last = null; }

  async function save() {
    if (!song?.grid) return;
    busy = true;
    try {
      const bars = song.grid.bars;
      await api(`/api/tracks/${song.id}/eights`, {at: parts(marks).map((b) => bars[b])}, "PUT");
      // the set playing (and the one it was opened from) mix on the new lines
      const e = eightsEdit.get();
      for (const pid of new Set([e?.pid, player.state.get().source?.pid])) {
        if (pid == null) continue;
        const m = playlistModel(pid);
        await m.load(true);
        const d = m.data.get();
        if (d) player.update(d);
      }
      toast(marks.length ? "8 bars saved" : "8 bars back to automatic");
      dlg?.close();
    } catch (e) { toast(`Couldn't save it: ${(e as Error).message}`); }
    busy = false;
  }

  function closed() {
    clicker.stop();
    eightsEdit.set(null);
    song = null;
    marks = [];
  }

  // --- drawing -------------------------------------------------------------------------------------------------------
  function level(a: number, b: number): number {          // the loudest peak between two places (s), 0–1
    if (!peaks) return 0;
    let m = 0;
    for (let j = Math.floor(a * peaks.per_s), e = Math.ceil(b * peaks.per_s); j < e && j < peaks.data.length; j++) if (peaks.data[j] > m) m = peaks.data[j];
    return m / 255;
  }
  function ready(c: HTMLCanvasElement, h: number): CanvasRenderingContext2D {
    const dpr = devicePixelRatio || 1, w = Math.round(width * dpr);
    if (c.width !== w || c.height !== h * dpr) { c.width = w; c.height = h * dpr; }
    const x = c.getContext("2d")!;
    x.setTransform(dpr, 0, 0, dpr, 0, 0);
    x.clearRect(0, 0, width, h);
    return x;
  }
  /** Every other 8 shaded, over bars `from` … `to` drawn from x = 0 at `w` pixels a bar. */
  function shade(x: CanvasRenderingContext2D, from: number, to: number, w: number, h: number, accent: string) {
    x.fillStyle = accent;
    x.globalAlpha = 0.22;
    lines.forEach((at, k) => {
      const end = lines[k + 1] ?? n;
      if (k % 2 || end < from || at > to) return;
      x.fillRect((at - from) * w, 0, (end - at) * w, h);
    });
    x.globalAlpha = 1;
  }
  let drawnAll = "";
  function draw(head: number | null) {
    const g = song?.grid;
    if (!g || !close || !all) return;
    const accent = getComputedStyle(document.body).getPropertyValue("--accent").trim() || "#9ad";
    const x = ready(close, H), w = width / slots, on = new Set(lines), marked = new Set(marks);
    shade(x, left, left + slots, w, H, accent);
    x.fillStyle = "rgba(255,255,255,0.75)";
    const cols = Math.floor(width / 2);
    for (let c = 0; c < cols; c++) {
      const a = left + (c * slots) / cols, b = left + ((c + 1) * slots) / cols;
      if (a < 0 || b > n) continue;
      const amp = level(atBar(g, Math.floor(a)) + (a % 1) * 240 / g.bpm, atBar(g, Math.floor(b)) + (b % 1) * 240 / g.bpm) * (H / 2 - 12);
      x.fillRect(c * 2, H / 2 + 6 - amp, 1.4, amp * 2);
    }
    x.font = "600 11px system-ui, sans-serif";
    for (let i = Math.max(0, Math.floor(left)); i <= Math.min(n - 1, left + slots); i++) {
      const px = (i - left) * w;
      x.fillStyle = on.has(i) ? accent : "rgba(255,255,255,0.18)";
      x.fillRect(px - (on.has(i) ? 1 : 0), on.has(i) ? 0 : 16, on.has(i) ? 3 : 1, H);
      if (on.has(i)) { x.fillStyle = marked.has(i) ? "#fff" : "rgba(255,255,255,0.65)"; x.fillText(`${i + 1}`, px + 5, 11); }
    }
    // the whole song (only when something changed)
    const key = [song!.id, lines.join(), !!peaks, width].join("|");
    if (key !== drawnAll) {
      drawnAll = key;
      const y = ready(all, H_ALL), wa = width / n;
      shade(y, 0, n, wa, H_ALL, accent);
      y.fillStyle = "rgba(255,255,255,0.55)";
      for (let c = 0; c < width; c += 2) {
        const amp = level(atBar(g, Math.floor((c / width) * n)), atBar(g, Math.floor(((c + 2) / width) * n) + (n > width / 2 ? 1 : 0)) || 0) * (H_ALL / 2 - 3);
        y.fillRect(c, H_ALL / 2 - amp, 1.2, Math.max(0.5, amp * 2));
      }
    }
    headAt = head;
  }
  let headAt = $state<number | null>(null);               // the bar being heard
  $effect(() => {
    if (!song?.grid) return;
    let frame = 0;
    const step = () => {
      const g = song?.grid;
      if (g) untrack(() => {
        const now = player.songTime(true), head = now && now.id === song!.id && mine ? barAt(g, now.t) : null;
        if (follow && !drag && head != null) left = Math.max(-1, Math.min(n - slots * 0.6, head - slots * 0.35));
        here = Math.max(0, Math.floor(head ?? left + slots / 2));
        draw(head);
      });
      frame = requestAnimationFrame(step);
    };
    drawnAll = "";
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  });

  // --- the waveform: drag it along, or tap a bar --------------------------------------------------------------------
  let drag: {x0: number; from: number; moved: boolean} | null = null;
  function down(e: PointerEvent) {
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    drag = {x0: e.clientX, from: left, moved: false};
  }
  function dragged(e: PointerEvent) {
    if (!drag) return;
    const dx = e.clientX - drag.x0;
    if (!drag.moved && Math.abs(dx) < 6) return;
    drag.moved = true;
    follow = false;
    left = Math.max(-1, Math.min(n - slots * 0.6, drag.from - (dx / width) * slots));
  }
  function up(e: PointerEvent) {
    const d = drag;
    drag = null;
    if (!d || d.moved || e.type === "pointercancel") return;
    const bar = Math.round(left + ((e.clientX - (e.currentTarget as HTMLElement).getBoundingClientRect().left) / width) * slots);
    if (bar >= 0 && bar < n) put(bar);
  }
  function jump(e: MouseEvent) {
    if (!song?.grid) return;
    const f = (e.clientX - (e.currentTarget as HTMLElement).getBoundingClientRect().left) / width;
    playFrom(Math.max(0, atBar(song.grid, Math.floor(f * n))));
  }

  const clock = (t: number) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
</script>

<dialog class="eights" bind:this={dlg} onclose={closed}>
  <h3>8 bars</h3>
  {#if song}
    <p class="song">{song.title} · {song.artist}</p>
    {#if song.grid}
      <div class="waves" bind:clientWidth={width}>
        <div class="wave">
          <canvas class="close" bind:this={close} style:height={`${H}px`} aria-label="The song's bars: tap one to start an 8 there"
                  onpointerdown={down} onpointermove={dragged} onpointerup={up} onpointercancel={up}></canvas>
          {#if headAt != null && headAt >= left && headAt <= left + slots}
            <i class="head" style:transform={`translateX(${((headAt - left) / slots) * width}px)`}></i>
          {/if}
        </div>
        <div class="wave">
          <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
          <canvas bind:this={all} style:height={`${H_ALL}px`} aria-label="The whole song: tap to play from there" onclick={jump}></canvas>
          {#if headAt != null}<i class="head" style:transform={`translateX(${(headAt / n) * width}px)`}></i>{/if}
        </div>
      </div>
      <div class="taprow">
        <button class="btn" onclick={play}>{playing ? "Pause" : "Play"}</button>
        <button class="tap" class:hit disabled={!playing} onpointerdown={(e) => { e.preventDefault(); tap(); }}>Tap</button>
        <span class="moves">
          <button class="mini" aria-label="A bar earlier" onclick={() => move(-1)}>‹</button>
          <button class="mini" aria-label="A bar later" onclick={() => move(1)}>›</button>
        </span>
        <label class="clicks"><input type="checkbox" bind:checked={clicks}> Clicks</label>
      </div>
      <p class="how">Tap on the first beat of a new 8 bars, here or on the waveform. If bars were added in the middle of the
        song, tap again after them and it counts from there.</p>
      {#if starts.length}
        <div class="parts">
          {#each starts as at, i (at)}
            <button class="mini" aria-label={i ? `Remove the mark at ${clock(atBar(song.grid, at))}` : "Remove the first mark"}
                    onclick={() => drop(at)}>{i ? `From ${clock(atBar(song.grid, at))}` : "From the start"} ✕</button>
          {/each}
        </div>
      {/if}
    {:else}
      <p class="how">No beat grid yet: the PC works it out next time it's on.</p>
    {/if}
    <div class="row">
      {#if marks.length}<button class="btn" disabled={busy} onclick={() => { marks = []; last = null; }}>Automatic</button>{/if}
      <span class="grow"></span>
      <button class="btn" onclick={() => dlg?.close()}>Cancel</button>
      <button class="btn primary" disabled={busy || !changed} onclick={save}>Save</button>
    </div>
  {:else}
    <p class="faint">Loading…</p>
  {/if}
</dialog>

<style>
  dialog.eights { width: min(760px, calc(100vw - 24px)); }
  .song { margin: -8px 0 10px; color: var(--muted); font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .waves { display: grid; gap: 6px; }
  .wave { position: relative; border-radius: 6px; background: rgba(0, 0, 0, 0.25); overflow: hidden; }
  canvas { display: block; width: 100%; cursor: pointer; }
  canvas.close { touch-action: none; }
  .head { position: absolute; top: 0; bottom: 0; left: -1px; width: 3px; border-radius: 2px; background: #ff4d3d;
    box-shadow: 0 0 6px rgba(255, 77, 61, 0.8); pointer-events: none; will-change: transform; }
  .taprow { display: flex; align-items: center; gap: 12px; margin: 12px 0 0; flex-wrap: wrap; }
  .tap { border: 0; border-radius: 999px; padding: 14px 40px; font: 700 16px var(--body); cursor: pointer;
    background: var(--accent); color: #111; touch-action: manipulation; user-select: none; }
  .tap:disabled { opacity: .35; cursor: default; }
  .tap.hit { background: var(--fg); }
  .moves { display: inline-flex; gap: 6px; }
  .moves .mini { padding: 8px 16px; font-size: 16px; }
  .mini { border: 1px solid rgba(255, 255, 255, 0.22); background: none; color: var(--fg); border-radius: 999px;
    padding: 5px 12px; font: 600 12px var(--body); cursor: pointer; }
  .mini:hover { background: rgba(255, 255, 255, 0.08); }
  .clicks { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; color: var(--muted); cursor: pointer; }
  .clicks input { width: auto; margin: 0; }
  .how { font-size: 13px; color: var(--muted); margin: 10px 0; }
  .parts { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px; }
  .faint { color: var(--faint); }
  .row { align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
</style>
