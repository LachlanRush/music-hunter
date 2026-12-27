<script lang="ts">
  // A song's EQ (2026-12-10): lows, mids and highs, the same in every playlist the song is in. Heard live while it's
  // set (if the song is playing), then saved: the Pi renders it into the song's copies and the laptop's files.
  import { untrack } from "svelte";
  import { player } from "../app";
  import { FLAT, type Eq, type EqConfig, type Track } from "../core/api";
  import { playlistModel } from "../core/library";
  import { eqEdit } from "./overlay";

  let dlg: HTMLDialogElement | undefined = $state();
  let eq = $state<Eq>({...FLAT});
  let track = $state<Track | null>(null);
  let cfg = $state<EqConfig>({low_hz: 100, mid_hz: 1000, mid_q: 0.7, high_hz: 8000, max_db: 12, step_db: 0.5});
  const s = player.state;
  const playing = $derived(!!track && player.playingId() === track.id && $s.source?.kind === "playlist");

  $effect(() => {
    const e = $eqEdit, d = dlg;
    if (!e || !d) return;
    untrack(() => {
      const p = playlistModel(e.pid).data.get();
      const t = p?.tracks.find((x) => x.id === e.trackId) ?? p?.deleted?.find((x) => x.id === e.trackId)
        ?? p?.liked_pool?.find((x) => x.id === e.trackId) ?? null;
      if (!t) { eqEdit.set(null); return; }
      track = t;
      if (p?.eq) cfg = p.eq;
      eq = {...FLAT, ...(t.eq ?? {})};
      if (!d.open) d.showModal();
    });
  });

  const hz = (f: number) => (f >= 1000 ? `${f / 1000 % 1 ? (f / 1000).toFixed(1) : f / 1000} kHz` : `${f} Hz`);
  const db = (v: number) => `${v > 0 ? "+" : ""}${v} dB`;
  const bands = $derived([
    {key: "low" as const, name: "Lows", at: hz(cfg.low_hz)},
    {key: "mid" as const, name: "Mids", at: hz(cfg.mid_hz)},
    {key: "high" as const, name: "Highs", at: hz(cfg.high_hz)},
  ]);

  function set(key: keyof Eq, v: number) {
    eq = {...eq, [key]: v};
    if (track) player.previewEq(track.id, eq);
  }

  function play() {
    const e = eqEdit.get(), p = e && playlistModel(e.pid).data.get();
    if (!p || !track) return;
    if (p.tracks.some((t) => t.id === track!.id)) player.play(p, {first: track.id});
    else if (p.liked_pool?.some((t) => t.id === track!.id)) player.playPool(p, track.id);
    else player.playDeleted(p, track.id);
    player.previewEq(track.id, eq);
  }

  async function closed() {
    const e = eqEdit.get();
    eqEdit.set(null);
    const t = track;
    if (!e || !t) return;
    if (dlg?.returnValue !== "save") { player.previewEq(null); return; }
    // The preview stays on until the player has the saved EQ, so nothing jumps back meanwhile.
    const model = playlistModel(e.pid);
    if (await model.setEq(t.id, eq)) {
      const playingFrom = player.state.get().source?.pid;
      for (const pid of new Set([e.pid, playingFrom])) {
        if (pid == null) continue;
        if (pid !== e.pid) await playlistModel(pid).load(true);
        const d = playlistModel(pid).data.get();
        if (d) player.update(d);
      }
    }
    player.previewEq(null);
  }
</script>

<dialog class="eq" bind:this={dlg} onclose={closed}>
  <h3>EQ</h3>
  {#if track}<p class="song">{track.title} · {track.artist}</p>{/if}
  <form method="dialog">
    {#each bands as b (b.key)}
      <div class="band">
        <button type="button" class="name" title="Back to 0" ondblclick={() => set(b.key, 0)}>
          <b>{b.name}</b><span>{b.at}</span></button>
        <input type="range" min={-cfg.max_db} max={cfg.max_db} step={cfg.step_db} value={eq[b.key]} aria-label={b.name}
               oninput={(e) => set(b.key, Number(e.currentTarget.value))}>
        <span class="val" class:off={!eq[b.key]}>{db(eq[b.key])}</span>
      </div>
    {/each}
    {#if !playing && track?.audio}<p class="hint"><button type="button" class="btn" onclick={play}>Play</button>
      to hear it while you set it</p>{/if}
    <div class="row">
      <button type="button" class="btn" onclick={() => { set("low", 0); set("mid", 0); set("high", 0); }}
              disabled={!eq.low && !eq.mid && !eq.high}>Reset</button>
      <span class="grow"></span>
      <button class="btn" value="cancel" formnovalidate>Cancel</button><button class="btn primary" value="save">Save</button>
    </div>
  </form>
</dialog>

<style>
  .song { margin: -8px 0 14px; color: var(--muted); font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .band { display: grid; grid-template-columns: 64px minmax(0, 1fr) 62px; gap: 12px; align-items: center; }
  .name { border: 0; background: none; padding: 0; text-align: left; color: var(--fg); display: grid; cursor: pointer; }
  .name b { font-size: 14px; }
  .name span { font-size: 11px; color: var(--faint); }
  .val { text-align: right; font-variant-numeric: tabular-nums; font-size: 14px; }
  .val.off { color: var(--faint); }
  input[type="range"] { width: 100%; accent-color: var(--accent); }
  .hint { margin: 4px 0 0; color: var(--muted); font-size: 13px; display: flex; gap: 8px; align-items: center; }
  .row { align-items: center; }
  .grow { flex: 1; }
</style>
