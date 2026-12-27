<script lang="ts">
  // A song's beat grid (2026-12-18), a setting of the song like its EQ: used wherever it's mixed. Play it and tap on the
  // first beat of each new 8 bars; one tap lines the bars up, two or more 8-bar lines apart give its tempo too. Check
  // plays it again with a click on every bar (a higher one every 8), then Save.
  import { untrack } from "svelte";
  import { player } from "../app";
  import { api, type Grid } from "../core/api";
  import { playlistModel } from "../core/library";
  import { Clicker, fitTaps, tappedBars } from "../core/taps";
  import { gridEdit, toast } from "./overlay";

  type Song = {id: number; artist: string; title: string; duration_s: number | null; grid: Grid | null};
  let dlg: HTMLDialogElement | undefined = $state();
  let song = $state<Song | null>(null);
  let taps = $state<number[]>([]);
  let stage = $state<"tap" | "check">("tap");
  let hit = $state(false);
  let busy = $state(false);
  const clicker = new Clicker();
  const s = player.state;
  const playing = $derived(!!song && $s.playing && $s.track?.id === song.id && $s.source?.kind === "playlist");
  const fit = $derived(song?.grid ? fitTaps(taps, song.grid.bpm) : null);
  const fixed = $derived(!!song?.grid && (song.grid.fix.tap != null || !!song.grid.fix.beats || !!song.grid.fix.ms));

  $effect(() => {
    const e = $gridEdit, el = dlg;
    if (!e || !el) return;
    untrack(() => { void open(e.trackId); if (!el.open) el.showModal(); });
  });

  async function open(id: number) {
    taps = []; stage = "tap"; song = null;
    try { song = await api<Song>(`/api/tracks/${id}/grid`); }
    catch (e) { toast(`Couldn't open its beat grid: ${(e as Error).message}`); dlg?.close(); }
  }

  /** The song from `at` (its own seconds), in the playlist it was opened from. */
  function playFrom(at: number) {
    const e = gridEdit.get(), p = e && playlistModel(e.pid).data.get();
    if (!p || !song) return;
    if (p.liked_pool?.some((t) => t.id === song!.id)) player.playPool(p, song.id, {at});
    else if (p.kind === "mix") player.playMix(p, {first: song.id, at});
    else if (p.tracks.some((t) => t.id === song!.id)) player.play(p, {first: song.id, at});
  }

  function tap() {
    const now = player.songTime();
    if (!song || !now || now.id !== song.id) return;
    taps = [...taps, now.t];
    hit = true;
    setTimeout(() => (hit = false), 150);
  }

  function check() {
    if (!song?.grid || !fit) return;
    stage = "check";
    const bar = 240 / (fit.bpm ?? song.grid.bpm);
    playFrom(Math.max(0, fit.at - 4 * bar));
    clicker.start(song.id, tappedBars(fit, song.grid, song.duration_s || fit.at + 600), () => player.songTime());
  }

  function again() {
    clicker.stop();
    taps = [];
    stage = "tap";
  }

  async function put(body: {tap?: number; bpm?: number | null}, done: string) {
    if (!song) return;
    busy = true;
    try {
      await api(`/api/tracks/${song.id}/grid-fix`, body, "PUT");
      // the set playing (and the one it was opened from) mix on the new bars
      const e = gridEdit.get();
      for (const pid of new Set([e?.pid, player.state.get().source?.pid])) {
        if (pid == null) continue;
        const m = playlistModel(pid);
        await m.load(true);
        const d = m.data.get();
        if (d) player.update(d);
      }
      toast(done);
      dlg?.close();
    } catch (e) { toast(`Couldn't save it: ${(e as Error).message}`); }
    busy = false;
  }

  function closed() {
    clicker.stop();
    gridEdit.set(null);
    song = null;
    taps = [];
  }

  const note = (g: Grid | null | undefined) => !g ? "No beat grid yet: the PC works it out next time it's on."
    : `${Math.round(g.bpm * 100) / 100} BPM · ${g.fix.tap != null ? (g.fix.bpm ? "tapped (tempo too)" : "tapped") : g.fix.beats || g.fix.ms ? "fixed" : g.source === "rekordbox" ? "Rekordbox's grid" : "our grid"}`
      + (g.fix.tap == null && g.phrase === "cues" ? " · 8 bars from my Rekordbox cues" : "");
  const status = $derived(!taps.length ? "" : `${taps.length} ${taps.length === 1 ? "tap" : "taps"}`
    + (fit?.bpm ? ` · ${fit.bpm} BPM` : "") + (fit?.off ? " · not 8 bars apart: only the first counts" : ""));
</script>

<dialog class="gridp" bind:this={dlg} onclose={closed}>
  <h3>Beat grid</h3>
  {#if song}
    <p class="song">{song.title} · {song.artist}</p>
    <p class="faint small">{note(song.grid)}</p>
    {#if song.grid}
      {#if stage === "tap"}
        <p class="how">Play it and tap on the first beat of each new 8 bars. One tap lines the bars up; tap the next
          8 bars too and it gets the tempo.</p>
        <div class="taprow">
          {#if !playing}<button class="btn" onclick={() => playFrom(0)}>Play</button>{/if}
          <button class="tap" class:hit disabled={!playing} onpointerdown={(e) => { e.preventDefault(); tap(); }}>Tap</button>
          <span class="faint small">{status}</span>
        </div>
      {:else}
        <p class="how">A click on every bar, a higher one every 8 bars{fit?.bpm ? ` (${fit.bpm} BPM)` : ""}.</p>
        <div class="taprow"><button class="btn" onclick={check}>Play again</button></div>
      {/if}
    {/if}
    <div class="row">
      {#if stage === "check"}<button class="btn" onclick={again}>Tap again</button>
      {:else}<button class="btn" disabled={!fit} onclick={check}>Check</button>{/if}
      {#if fixed}<button class="btn" disabled={busy} onclick={() => put({}, "Back to its own grid")}>Undo fix</button>{/if}
      <span class="grow"></span>
      <button class="btn" onclick={() => dlg?.close()}>Cancel</button>
      <button class="btn primary" disabled={busy || !fit} onclick={() => fit && put({tap: Math.round(fit.at * 1000) / 1000, bpm: fit.bpm}, "Beat grid saved")}>Save</button>
    </div>
  {:else}
    <p class="faint">Loading…</p>
  {/if}
</dialog>

<style>
  dialog.gridp { width: min(460px, calc(100vw - 24px)); }
  .song { margin: -8px 0 4px; color: var(--muted); font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .how { font-size: 14px; margin: 10px 0; }
  .taprow { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; flex-wrap: wrap; }
  .tap { border: 0; border-radius: 999px; padding: 14px 40px; font: 700 16px var(--body); cursor: pointer;
    background: var(--accent); color: #111; touch-action: manipulation; user-select: none; }
  .tap:disabled { opacity: .35; cursor: default; }
  .tap.hit { background: var(--fg); }
  .faint { color: var(--faint); }
  .small { font-size: 12px; margin: 0; }
  .row { align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
</style>
