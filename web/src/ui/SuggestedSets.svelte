<script lang="ts">
  // Suggested DJ sets (SPEC.md §20.13): sets the app found on YouTube whose tracklist plays my songs or songs by
  // artists I know, best first. Add makes it a normal set; ✕ dismisses it. §21: per set folder, on its Liked sets
  // page under the saved sets (my songs: the folder's sets and Liked songs); Add saves it in that Liked sets.
  // Thread #87: at most `show` (3) at a time, below my own sets; a dismissed one is replaced from the spares sent
  // with them; the section folds away (remembered on this device).
  // Thread #100: each one shown is downloaded before I listen (YouTube doesn't play on my phone): tapping its picture,
  // its title or a song's time plays it in the app, like a saved set; Add keeps that file.
  import { onMount } from "svelte";
  import { player } from "../app";
  import { api, cached, keep, type SetInfo, type Track } from "../core/api";
  import { steady } from "../core/reconnect";
  import { go } from "../core/router";
  import { clock } from "../core/sets";
  import { toast } from "./overlay";
  import { PAUSE, PLAY } from "./icons";

  type Match = {artist: string; title: string; kind: "song" | "artist" | "add" | "off"; stars?: number | null;
    playlist?: string; start_s?: number | null};
  type Preview = {state: "ready" | "downloading" | "waiting" | "failed" | "off"; track_id?: number; audio?: string;
    gain_db?: number | null; duration_s?: number | null; error?: string};
  type Suggestion = {video_id: string; title: string | null; channel: string | null; duration_s: number | null;
    url: string; image: string; songs: number; artist_lines: number; artists: number; fits: string | null;
    matched: Match[]; lines: number; found?: number | null; preview?: Preview;
    tl?: {s: number; a: string | null; t: string | null}[]};
  type Answer = {items: Suggestion[]; show?: number; searching: boolean; read: number; started?: boolean};

  let { folder, refresh = 0, pid = 0, name = "Liked sets" }: { folder: number; refresh?: number; pid?: number;
    name?: string } = $props();
  const ps = player.state;
  // svelte-ignore state_referenced_locally
  const key = `next:suggested-sets:${folder}`;
  // svelte-ignore state_referenced_locally
  let data = $state<Answer | null>(cached<Answer>(key));
  let open = $state<string | null>(null);
  let busy = $state<string | null>(null);
  let hidden = $state(readHidden());
  const visible = $derived(data ? data.items.slice(0, data.show ?? 3) : []);

  function readHidden(): boolean {
    try { return localStorage.getItem("suggestedHidden") === "1"; } catch { return false; }
  }
  function toggle() {
    hidden = !hidden;
    try { localStorage.setItem("suggestedHidden", hidden ? "1" : "0"); } catch { /* only a convenience */ }
  }

  async function load() {
    try {
      data = await steady(() => api<Answer>(`/api/folders/${folder}/suggested-sets`));
      keep(key, data);
      clearTimeout(again);
      const fetching = data.items.slice(0, data.show ?? 3).some((x) => x.preview && ["waiting", "downloading"].includes(x.preview.state));
      if (!left && ((data.searching && !data.items.length) || fetching)) again = setTimeout(load, 15000);   // the first ones, or previews, coming in
    } catch { /* the list stays as it was */ }
  }
  let again: ReturnType<typeof setTimeout> | undefined;
  let left = false;
  onMount(() => { void load(); return () => { left = true; clearTimeout(again); }; });
  $effect(() => { if (refresh) void load(); });

  const mine = (s: Suggestion) => s.matched.filter((m) => m.kind === "song").length;
  function why(s: Suggestion): string {
    const out: string[] = [];
    const n = mine(s);
    if (n) out.push(`${n} of your songs`);
    if (s.artist_lines) out.push(`${s.artist_lines} by artists you know`);
    if (s.found != null) out.push(`${s.found} of ${s.lines} on YouTube Music`);
    return out.join(" · ");
  }
  const length = (s: Suggestion) => s.duration_s ? (s.duration_s >= 3600
    ? `${Math.floor(s.duration_s / 3600)} hr ${Math.round((s.duration_s % 3600) / 60)} min`
    : `${Math.round(s.duration_s / 60)} min`) : "";
  const note = (m: Match) => m.kind === "song" ? (m.stars ? "★".repeat(m.stars) : "yours")
    : m.kind === "add" ? "added in Find music" : m.kind === "off" ? "Off in Find music" : "artist you know";

  // --- previews (thread #100) ---
  const ready = (x: Suggestion) => x.preview?.state === "ready" && !!x.preview.track_id;
  const playingThis = (x: Suggestion) => $ps.source?.preview === x.video_id;
  function previewNote(x: Suggestion): string {
    const st = x.preview?.state;
    return st === "downloading" ? "Downloading to preview…" : st === "waiting" ? "Waiting to download"
      : st === "failed" ? "Couldn't download it (tried again later)" : "";
  }
  function listen(x: Suggestion, at?: number) {
    if (!ready(x)) {
      toast(x.preview?.state === "failed" ? "Couldn't download this set; it's tried again later"
        : x.preview?.state === "off" ? "Previews are off" : "Still downloading; it plays once it's here");
      return;
    }
    if (playingThis(x) && at == null) {                // its picture again: pause / carry on
      player.toggle();
      return;
    }
    const id = x.preview!.track_id!, title = x.title ?? "DJ set";
    const track: Track = {
      id, artist: x.channel ?? "", title, duration_s: x.preview!.duration_s ?? x.duration_s, gain_db: x.preview!.gain_db ?? 0,
      bpm: null, bpm_shown: null, stars: null, status: "member", audio: x.preview!.audio ?? `/audio/${id}`, art: x.image, rate: 1,
      tempo_note: "", starred_at: null, added_at: null, position: null, bpm_override: null, eq: null, copy: null,
    };
    const set: SetInfo = {
      source: "youtube", url: x.url, title, channel: x.channel, duration_s: x.duration_s, track_id: id,
      gain_db: x.preview!.gain_db ?? 0, tracklist: null, info: {}, overlap_s: 0,
      lines: (x.tl ?? []).map((l, i) => ({position: i, start_s: l.s, estimated: false, raw: "", artist: l.a, title: l.t,
        status: "pending", reason: null, track_id: null, similarity: null, heard: false, suggestion: null})),
    };
    player.playPreview({key: x.video_id, pid, name, image: x.image, track, set}, at);
  }

  async function add(s: Suggestion) {
    busy = s.video_id;
    try {
      const r = await api<{playlist_id: number}>(`/api/folders/${folder}/suggested-sets/${s.video_id}/add`, {});
      player.previewSaved(s.video_id, r.playlist_id, s.title ?? "DJ set");   // (a preview playing carries on)
      window.dispatchEvent(new Event("mh:playlists"));
      go(`/playlist/${r.playlist_id}`);
    } catch (e) {
      toast(`Couldn't add it: ${(e as Error).message}`);
      busy = null;
    }
  }
  async function dismiss(s: Suggestion) {
    if (data) data = {...data, items: data.items.filter((x) => x.video_id !== s.video_id)};   // gone at once
    try { await api(`/api/sets/suggested/${s.video_id}/dismiss`, {}); } catch { /* reloaded below */ }
    void load();   // spares topped up
  }
</script>

{#if data && (data.items.length || data.searching)}
<section class="suggested" class:hidden aria-label="Suggested sets">
  <h2><button type="button" class="head" aria-expanded={!hidden} onclick={toggle}>
    <svg class="chev" viewBox="0 0 24 24"><path d="M7 9.5l5 5 5-5z"/></svg>Suggested</button></h2>
  {#if !hidden}
  {#if !data.items.length}<div class="meta">Looking for sets with your songs… (this can take a while: the PC searches YouTube)</div>{/if}
  <div class="list">
    {#each visible as s (s.video_id)}
      <article class="sug">
        <button type="button" class="thumb" class:ready={ready(s)} class:on={playingThis(s)}
                aria-label={playingThis(s) && $ps.playing ? "Pause" : "Listen"} onclick={() => listen(s)}>
          <img src={s.image} alt="" loading="lazy">
          <span class="play" class:wait={!ready(s)}>
            {#if ready(s)}<svg viewBox="0 0 24 24"><path d={playingThis(s) && $ps.playing ? PAUSE : PLAY}/></svg>
            {:else if s.preview?.state === "downloading" || s.preview?.state === "waiting"}<span class="ring"></span>{/if}
          </span>
        </button>
        <div class="text">
          <button type="button" class="title" title={s.title ?? ""} onclick={() => listen(s)}>{s.title ?? s.video_id}</button>
          <div class="meta">{[s.channel, length(s), previewNote(s)].filter(Boolean).join(" · ")}</div>
          <button type="button" class="why" aria-expanded={open === s.video_id}
                  onclick={() => (open = open === s.video_id ? null : s.video_id)}>{why(s)}</button>
          {#if open === s.video_id}
            <ul class="matched">
              {#each s.matched as m, i (i)}
                <li class:song={m.kind === "song"}>{#if m.start_s != null && ready(s)}<button type="button" class="t at"
                    title="Listen from here" onclick={() => listen(s, m.start_s!)}>{clock(m.start_s)}</button>{:else}<span
                    class="t">{m.start_s != null ? clock(m.start_s) : ""}</span>{/if}
                  <span>{m.artist} – {m.title} <span class="k">· {note(m)}</span></span></li>
              {/each}
            </ul>
          {/if}
        </div>
        <div class="actions">
          <button type="button" class="btn primary" disabled={busy === s.video_id} onclick={() => add(s)}>{busy === s.video_id ? "Adding…" : "Add"}</button>
          <button type="button" class="icon-btn" aria-label="Dismiss" title="Dismiss" onclick={() => dismiss(s)}>
            <svg viewBox="0 0 24 24"><path d="M6.4 5 5 6.4 10.6 12 5 17.6 6.4 19l5.6-5.6 5.6 5.6 1.4-1.4-5.6-5.6L19 6.4 17.6 5 12 10.6z"/></svg>
          </button>
        </div>
      </article>
    {/each}
  </div>
  {/if}
</section>
{/if}

<style>
  .suggested { display: grid; gap: 10px; }
  h2 { font: 700 16px/1.3 var(--display); margin: 0; }
  .head { display: inline-flex; align-items: center; gap: 6px; border: 0; background: none; padding: 6px 0; color: var(--fg);
    font: inherit; cursor: pointer; }
  .head:hover { text-decoration: underline; text-underline-offset: 3px; }
  .chev { width: 20px; height: 20px; fill: var(--muted); transition: transform .2s; flex: none; }
  .hidden .chev { transform: rotate(-90deg); }
  .list { display: grid; gap: 10px; }
  .sug { display: grid; grid-template-columns: 160px minmax(0, 1fr) auto; gap: 14px; align-items: start; }
  .thumb { position: relative; display: block; aspect-ratio: 16 / 9; border-radius: 6px; overflow: hidden;
    background: var(--raised); border: 0; padding: 0; cursor: pointer; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb:not(.ready) img { opacity: .55; }
  .play { position: absolute; right: 6px; bottom: 6px; width: 34px; height: 34px; border-radius: 50%;
    display: grid; place-items: center; background: #fff; color: #000; box-shadow: 0 2px 8px rgba(0,0,0,.4); }
  .play svg { width: 18px; height: 18px; fill: currentColor; }
  .play.wait { background: rgba(0, 0, 0, .55); }
  .play:empty { display: none; }
  .ring { width: 16px; height: 16px; border-radius: 50%; border: 2px solid rgba(255,255,255,.35);
    border-top-color: #fff; animation: spin 1s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .text { min-width: 0; display: grid; gap: 2px; }
  .title { justify-self: start; text-align: left; border: 0; background: none; padding: 0; color: var(--fg); cursor: pointer;
    font: 700 15px/1.3 var(--display); display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2;
    -webkit-box-orient: vertical; overflow: hidden; }
  .at { border: 0; background: none; padding: 0; font: inherit; text-align: left; cursor: pointer; }
  .at:hover { color: var(--fg); text-decoration: underline; text-underline-offset: 3px; }
  .why { justify-self: start; text-align: left; border: 0; background: none; padding: 0; color: var(--fg);
    font: 400 13px/1.4 var(--body); cursor: pointer; }
  .why:hover { text-decoration: underline; text-underline-offset: 3px; }
  .matched { list-style: none; margin: 6px 0 0; padding: 0; display: grid; gap: 2px; font-size: 13px; color: var(--muted); }
  .matched li { display: grid; grid-template-columns: 4.5em minmax(0, 1fr); gap: 8px; }
  .matched li.song { color: var(--fg); }
  .matched .t { font-variant-numeric: tabular-nums; color: var(--faint); }
  .matched .k { color: var(--faint); }
  .actions { display: flex; align-items: center; gap: 2px; }
  .actions .btn { padding: 6px 14px; }
  @media (max-width: 600px) {
    .sug { grid-template-columns: 112px minmax(0, 1fr); gap: 10px; }
    .actions { grid-column: 2; }
    .title { font-size: 14px; }
    .matched li { grid-template-columns: 3.8em minmax(0, 1fr); }
  }
</style>
