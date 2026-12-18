<script lang="ts">
  // A transition in one of my sets (§20.15): both songs' waveforms on one bar ruler, lined up where the next song
  // comes in. Drag either song (it snaps to bars), choose 8, 16, 24 or 32 bars, Play to hear it from a few bars before
  // (whatever's playing jumps there; while it's heard, each change jumps back there again), then Save it for this pair of songs (used wherever they follow each other), or Reset to the automatic one.
  // A fade for now: the next song comes in over the first half, this one goes out over the second.
  // Fix grid: play the song and tap on the first beat of a new 8 bars; its bars line up there (2026-12-18).
  import { untrack } from "svelte";
  import { player } from "../app";
  import { api, type EditorData, type EditorSong } from "../core/api";
  import { playlistModel } from "../core/library";
  import { atBar, clampBars, decodePeaks, times } from "../core/mix";
  import { toast, transitionEdit } from "./overlay";

  const PRE = 16, POST = 16;                      // bars shown before and after the overlap
  let dlg: HTMLDialogElement | undefined = $state();
  let d = $state<EditorData | null>(null);
  let aOut = $state(0), bIn = $state(0), bars = $state(16);
  let peaks = $state<Record<number, {per_s: number; data: Uint8Array}>>({});
  let busy = $state(false);
  let fixing = $state<number | null>(null);      // the song whose beat grid is being fixed
  let canvases: Record<"a" | "b", HTMLCanvasElement | undefined> = $state({a: undefined, b: undefined});
  let width = $state(600);
  const s = player.state;

  const changed = $derived(!!d && d.transition.ok && (aOut !== d.transition.a_out_bar || bIn !== d.transition.b_in_bar || bars !== d.transition.bars));
  const previewing = $derived(!!d && $s.source?.mix && $s.source.pid === $transitionEdit?.pid
    && ($s.track?.id === d.a.id || $s.track?.id === d.b.id) && $s.playing);

  $effect(() => {
    const e = $transitionEdit, el = dlg;
    if (!e || !el) return;
    untrack(() => { void open(e.a, e.b); if (!el.open) el.showModal(); });
  });

  async function open(a: number, b: number, keep = false) {
    try {
      const got = await api<EditorData>(`/api/mix/transition?a=${a}&b=${b}`);
      d = got;
      if (!keep && got.transition.ok) { aOut = got.transition.a_out_bar!; bIn = got.transition.b_in_bar!; bars = got.transition.bars!; }
      for (const id of [a, b]) if (!peaks[id]) void loadPeaks(id);
    } catch (e) {
      toast(`Couldn't open the transition: ${(e as Error).message}`);
      dlg?.close();
    }
  }
  async function loadPeaks(id: number) {
    try {
      const r = await api<{per_s: number; peaks: string}>(`/api/tracks/${id}/peaks`);
      peaks = {...peaks, [id]: {per_s: r.per_s, data: decodePeaks(r.peaks)}};
    } catch { /* drawn without a waveform */ }
  }

  // --- drawing -----------------------------------------------------------------------------------------------------
  const slots = $derived(PRE + bars + POST);
  const slotW = $derived(width / slots);
  $effect(() => {
    void [d, aOut, bIn, bars, peaks, width, canvases.a, canvases.b];
    if (d) { draw("a", d.a, aOut); draw("b", d.b, bIn); }
  });

  function colour(name: string, fallback: string): string {
    const v = getComputedStyle(document.body).getPropertyValue(name).trim();
    return v || fallback;
  }

  function draw(lane: "a" | "b", song: EditorSong, start: number) {
    const c = canvases[lane], g = song.grid;
    if (!c) return;
    const dpr = devicePixelRatio || 1, h = 72;
    c.width = Math.round(width * dpr); c.height = h * dpr;
    const x = c.getContext("2d")!;
    x.setTransform(dpr, 0, 0, dpr, 0, 0);
    x.clearRect(0, 0, width, h);
    const accent = colour("--accent", "#9ad"), fg = "rgba(255,255,255,0.75)";
    // the overlap, shaded
    x.fillStyle = "rgba(255,255,255,0.06)";
    x.fillRect(PRE * slotW, 0, bars * slotW, h);
    if (!g) return;
    const pk = peaks[song.id], last = song.last_bar ?? g.bars.length - 1;
    for (let k = 0; k < slots; k++) {
      const i = start - PRE + k;                          // the song's bar in this slot
      if (i < 0 || i > last) continue;
      const t0 = atBar(g, i), t1 = atBar(g, i + 1), x0 = k * slotW;
      // its fade at this point of the overlap (the waveform drawn at the level heard)
      if (pk) {
        x.fillStyle = lane === "a" ? fg : accent;
        const cols = Math.max(1, Math.floor(slotW));
        for (let col = 0; col < cols; col++) {
          const f = (k - PRE + (col + 0.5) / cols) / bars;
          const lvl = f < 0 || f > 1 ? (lane === "a" ? (f < 0 ? 1 : 0) : (f < 0 ? 0 : 1))
            : lane === "a" ? (f < 0.5 ? 1 : Math.cos((f - 0.5) / 0.5 * Math.PI / 2))
            : (f < 0.5 ? Math.sin(f / 0.5 * Math.PI / 2) : 1);
          const a = Math.floor((t0 + (t1 - t0) * col / cols) * pk.per_s), b = Math.ceil((t0 + (t1 - t0) * (col + 1) / cols) * pk.per_s);
          let m = 0;
          for (let j = a; j < b && j < pk.data.length; j++) if (pk.data[j] > m) m = pk.data[j];
          const amp = (m / 255) * (h / 2 - 4);
          x.globalAlpha = 0.35 + 0.65 * lvl;
          x.fillRect(x0 + col * (slotW / cols), h / 2 - amp, Math.max(1, slotW / cols - 0.5), amp * 2);
        }
        x.globalAlpha = 1;
      }
      // bar lines; every 8 bars from the song's phrase anchor, a thick one
      const phrase = (((i - g.anchor) % 8) + 8) % 8 === 0;
      x.fillStyle = phrase ? "rgba(255,255,255,0.7)" : "rgba(255,255,255,0.12)";
      x.fillRect(x0, 0, phrase ? 2 : 1, h);
    }
    // where the overlap starts and ends
    x.fillStyle = accent;
    x.fillRect(PRE * slotW - 1, 0, 2, h);
    x.fillRect((PRE + bars) * slotW - 1, 0, 2, h);
  }

  // --- dragging: either song moves under the overlap, a bar at a time ---------------------------------------------
  let dragging: {lane: "a" | "b"; x0: number; from: number} | null = null;
  function down(lane: "a" | "b", e: PointerEvent) {
    if (!d?.transition.ok) return;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    dragging = {lane, x0: e.clientX, from: lane === "a" ? aOut : bIn};
  }
  function move(e: PointerEvent) {
    if (!dragging || !d) return;
    const shift = Math.round((e.clientX - dragging.x0) / slotW);
    const want = dragging.from - shift;                 // dragged right: an earlier bar under the overlap
    const [a, b] = clampBars(d, dragging.lane === "a" ? want : aOut, dragging.lane === "b" ? want : bIn, bars);
    if (a !== aOut || b !== bIn) { aOut = a; bIn = b; retime(); }
  }
  function up() {
    const was = dragging;
    dragging = null;
    if (was && (was.lane === "a" ? aOut : bIn) !== was.from) again();
  }
  function nudge(lane: "a" | "b", by: number) {
    if (!d) return;
    [aOut, bIn] = clampBars(d, lane === "a" ? aOut + by : aOut, lane === "b" ? bIn + by : bIn, bars);
    retime(); again();
  }
  function length(n: number) {
    if (!d) return;
    // (the overlap keeps its end in this song, so the outro still lines up)
    const end = aOut + bars;
    [aOut, bIn, bars] = clampBars(d, end - n, bIn, n);
    retime(); again();
  }

  // --- hearing it ----------------------------------------------------------------------------------------------------
  function retime() {
    if (d) player.previewTransition(times(d, aOut, bIn, bars));
  }
  // Play: from a few bars before the overlap, whatever was playing (the song on now jumps there too).
  function play() {
    clearTimeout(soon);
    const e = transitionEdit.get(), p = e && playlistModel(e.pid).data.get();
    if (!d || !p || !d.a.grid) return;
    player.previewTransition(times(d, aOut, bIn, bars));
    const pre = p.mix?.preview_bars ?? 4;
    player.playMix(p, {first: d.a.id, at: Math.max(0, atBar(d.a.grid, aOut - pre))});
  }
  // While it's being heard, a change is heard at once: back to before the overlap (once the taps stop).
  let soon: ReturnType<typeof setTimeout> | undefined;
  function again() {
    clearTimeout(soon);
    if (previewing) soon = setTimeout(() => { if (previewing) play(); }, 450);
  }

  // --- saving --------------------------------------------------------------------------------------------------------
  async function refreshSet() {
    const e = transitionEdit.get();
    if (!e) return;
    const m = playlistModel(e.pid);
    await m.load(true);
    const p = m.data.get();
    if (p) player.update(p);
  }
  async function save() {
    if (!d) return;
    busy = true;
    try {
      await api("/api/mix/transition", {a: d.a.id, b: d.b.id, a_out_bar: aOut, b_in_bar: bIn, bars}, "PUT");
      await refreshSet();
      dlg?.close("saved");
    } catch (e) { toast(`Couldn't save it: ${(e as Error).message}`); }
    busy = false;
  }
  async function reset() {
    if (!d) return;
    busy = true;
    try {
      await api(`/api/mix/transition?a=${d.a.id}&b=${d.b.id}`, undefined, "DELETE");
      await refreshSet();
      await open(d.a.id, d.b.id);
      retime(); again();
    } catch (e) { toast(`Couldn't reset it: ${(e as Error).message}`); }
    busy = false;
  }
  // Fix grid: the song from a few bars before where it's lined up, and a tap on the first beat of a phrase.
  function hearSong(l: {lane: "a" | "b"; song: EditorSong; at: number}) {
    const e = transitionEdit.get(), p = e && playlistModel(e.pid).data.get();
    if (!p || !l.song.grid) return;
    player.previewTransition(d ? times(d, aOut, bIn, bars) : null);
    player.playMix(p, {first: l.song.id, at: Math.max(0, atBar(l.song.grid, l.at - (l.lane === "a" ? 8 : 0)))});
  }
  const hearing = (song: EditorSong) => $s.playing && $s.track?.id === song.id && $s.source?.pid === $transitionEdit?.pid;
  let tapped = $state<number | null>(null);
  async function tap(song: EditorSong) {
    const now = player.songTime();
    if (!now || now.id !== song.id) return;
    tapped = song.id;
    setTimeout(() => { if (tapped === song.id) tapped = null; }, 600);
    await fix(song, {tap: Math.round(now.t * 1000) / 1000});
  }
  // My fix to a song's beat grid: a tapped phrase start ({} = none, the grid as worked out).
  async function fix(song: EditorSong, body: {tap?: number}) {
    try {
      await api(`/api/tracks/${song.id}/grid-fix`, body, "PUT");
      if (d) await open(d.a.id, d.b.id, true);
      retime();                                   // (the song carries on: more taps can follow)
      await refreshSet();
    } catch (e) { toast(`Couldn't change it: ${(e as Error).message}`); }
  }

  function closed() {
    clearTimeout(soon);
    transitionEdit.set(null);
    player.previewTransition(null);
    d = null;
    fixing = null;
  }

  const gridNote = (g: EditorSong["grid"]) => !g ? "no beat grid yet"
    : `${Math.round(g.bpm * 10) / 10} BPM · ${g.source === "rekordbox" ? "Rekordbox's grid" : "our grid"}`
      + (g.fix.tap != null ? " · fixed by tap" : g.fix.beats || g.fix.ms ? ` · fixed ${g.fix.beats ? `${g.fix.beats > 0 ? "+" : ""}${g.fix.beats} beat` : ""}${g.fix.beats && g.fix.ms ? ", " : ""}${g.fix.ms ? `${g.fix.ms > 0 ? "+" : ""}${g.fix.ms} ms` : ""}` : "");
  const ticks = $derived(Array.from({length: Math.floor(slots / 8) + 1}, (_, k) => k * 8 - PRE).filter((b) => b >= -PRE && b <= bars + POST));
</script>

<dialog class="trans" bind:this={dlg} onclose={closed}>
  <h3>Transition</h3>
  {#if d}
    {#if !d.transition.ok}
      <p class="note">{d.transition.reason === "grid"
        ? `Waiting for the beat grid of ${[!d.a.grid ? d.a.title : "", !d.b.grid ? d.b.title : ""].filter(Boolean).join(" and ")}: the PC works it out next time it's on.`
        : "One of these songs has no audio."}</p>
    {/if}
    {#each [{lane: "a" as const, song: d.a, at: aOut, label: "Out of"}, {lane: "b" as const, song: d.b, at: bIn, label: "Into"}] as l (l.lane)}
      <div class="lane">
        <div class="lane-head">
          <span class="who"><span class="faint">{l.label}</span> <b>{l.song.title}</b> <span class="faint">· {l.song.artist}</span></span>
          {#if d.transition.ok}
            <span class="moves">
              <button class="mini" aria-label="8 bars earlier" onclick={() => nudge(l.lane, -8)}>«</button>
              <button class="mini" aria-label="A bar earlier" onclick={() => nudge(l.lane, -1)}>‹</button>
              <span class="barno">bar {l.at + 1}</span>
              <button class="mini" aria-label="A bar later" onclick={() => nudge(l.lane, 1)}>›</button>
              <button class="mini" aria-label="8 bars later" onclick={() => nudge(l.lane, 8)}>»</button>
            </span>
          {/if}
        </div>
        <div class="wave" bind:clientWidth={width}>
          <canvas bind:this={canvases[l.lane]} style:height="72px" style:width="100%"
                  onpointerdown={(e) => down(l.lane, e)} onpointermove={move} onpointerup={up} onpointercancel={up}></canvas>
        </div>
        <div class="grid-line">
          <span class="faint">{gridNote(l.song.grid)}</span>
          {#if l.song.grid}<button class="link" onclick={() => (fixing = fixing === l.song.id ? null : l.song.id)}>
            {fixing === l.song.id ? "Done" : "Fix grid"}</button>{/if}
        </div>
        {#if fixing === l.song.id}
          <div class="fix">
            <span>Play it and tap on the first beat of a new 8 bars (a thick line).</span>
            <button class="mini" onclick={() => hearSong(l)}>{hearing(l.song) ? "Play again" : "Play"}</button>
            <button class="tap" class:hit={tapped === l.song.id} disabled={!hearing(l.song)}
                    onpointerdown={(e) => { e.preventDefault(); void tap(l.song); }}>Tap</button>
            {#if l.song.grid?.fix.tap != null || l.song.grid?.fix.beats || l.song.grid?.fix.ms}
              <button class="mini" onclick={() => fix(l.song, {})}>Undo fix</button>
            {/if}
          </div>
        {/if}
      </div>
    {/each}
    <div class="ruler" aria-hidden="true">
      {#each ticks as b (b)}<span style:left={`${((b + PRE) / slots) * 100}%`}>{b === 0 ? "in" : b === bars ? "out" : b > 0 ? `+${b}` : b}</span>{/each}
    </div>
    <div class="lengths" role="group" aria-label="Length">
      {#each d.lengths as n (n)}
        <button class:on={bars === n} disabled={!d.transition.ok} onclick={() => length(n)}>{n} bars</button>
      {/each}
    </div>
    <p class="faint small">{d.transition.saved && !changed ? "Saved for these two songs." : changed ? "Not saved yet." : "Automatic: the overlap ends on the last 8-bar line before this song ends."}</p>
    <div class="row">
      <button class="btn" disabled={!d.transition.ok || !d.a.grid} onclick={play}>{previewing ? "Play again" : "Play"}</button>
      {#if previewing}<button class="btn" onclick={() => player.toggle()}>Pause</button>{/if}
      <button class="btn" disabled={busy || !d.transition.saved} onclick={reset}>Reset</button>
      <span class="grow"></span>
      <button class="btn" onclick={() => dlg?.close()}>Close</button>
      <button class="btn primary" disabled={busy || !d.transition.ok || (!changed && d.transition.saved)} onclick={save}>Save</button>
    </div>
  {:else}
    <p class="faint">Loading…</p>
  {/if}
</dialog>

<style>
  dialog.trans { width: min(980px, calc(100vw - 24px)); }
  .note { margin: -6px 0 12px; color: var(--muted); font-size: 14px; }
  .lane { display: grid; gap: 4px; margin-bottom: 10px; }
  .lane-head { display: flex; align-items: center; gap: 8px; justify-content: space-between; min-width: 0; }
  .who { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 14px; }
  .moves { display: inline-flex; align-items: center; gap: 2px; flex: none; }
  .barno { font: 600 12px var(--body); color: var(--muted); min-width: 52px; text-align: center; font-variant-numeric: tabular-nums; }
  .wave { border-radius: 6px; background: rgba(0, 0, 0, 0.25); overflow: hidden; }
  canvas { display: block; touch-action: none; cursor: grab; }
  canvas:active { cursor: grabbing; }
  .grid-line { display: flex; gap: 10px; align-items: center; font-size: 12px; }
  .fix { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 12px; color: var(--muted); }
  .tap { border: 0; border-radius: 999px; padding: 10px 28px; font: 700 14px var(--body); cursor: pointer;
    background: var(--accent); color: #111; touch-action: manipulation; }
  .tap:disabled { opacity: .35; cursor: default; }
  .tap.hit { background: var(--fg); }
  .mini { border: 1px solid rgba(255, 255, 255, 0.22); background: none; color: var(--fg); border-radius: 999px;
    padding: 3px 10px; font: 600 12px var(--body); cursor: pointer; }
  .mini:hover { background: rgba(255, 255, 255, 0.08); }
  .link { border: 0; background: none; color: var(--accent); font: 600 12px var(--body); cursor: pointer; padding: 0; }
  .ruler { position: relative; height: 16px; margin: -4px 0 8px; font: 600 11px var(--body); color: var(--faint); }
  .ruler span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
  .lengths { display: flex; gap: 6px; flex-wrap: wrap; }
  .lengths button { border: 0; border-radius: 999px; padding: 6px 14px; font: 600 13px var(--body); cursor: pointer;
    background: rgba(255, 255, 255, 0.07); color: var(--fg); }
  .lengths button.on { background: var(--fg); color: #111; }
  .lengths button:disabled { opacity: .4; cursor: default; }
  .faint { color: var(--faint); }
  .small { font-size: 12px; margin: 8px 0 0; }
  .row { align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
</style>
