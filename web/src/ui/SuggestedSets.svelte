<script lang="ts">
  // Suggested DJ sets (SPEC.md §20.13): sets the app found on YouTube whose tracklist plays my songs or songs by
  // artists I know, best first. Add makes it a normal set; ✕ dismisses it. §21: per set folder, on its Liked sets
  // page under the saved sets (my songs: the folder's sets and Liked songs); Add saves it in that Liked sets.
  // Thread #87: at most `show` (3) at a time, below my own sets; a dismissed one is replaced from the spares sent
  // with them; the section folds away (remembered on this device).
  import { onMount } from "svelte";
  import { api, cached, keep } from "../core/api";
  import { go } from "../core/router";
  import { clock } from "../core/sets";
  import { toast } from "./overlay";

  type Match = {artist: string; title: string; kind: "song" | "artist" | "add" | "off"; stars?: number | null;
    playlist?: string; start_s?: number | null};
  type Suggestion = {video_id: string; title: string | null; channel: string | null; duration_s: number | null;
    url: string; image: string; songs: number; artist_lines: number; artists: number; fits: string | null;
    matched: Match[]; lines: number; found?: number | null};
  type Answer = {items: Suggestion[]; show?: number; searching: boolean; read: number; started?: boolean};

  let { folder, refresh = 0 }: { folder: number; refresh?: number } = $props();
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
      data = await api<Answer>(`/api/folders/${folder}/suggested-sets`);
      keep(key, data);
      clearTimeout(again);
      if (data.searching && !data.items.length) again = setTimeout(load, 15000);   // the first ones coming in
    } catch { /* the list stays as it was */ }
  }
  let again: ReturnType<typeof setTimeout> | undefined;
  onMount(() => { void load(); return () => clearTimeout(again); });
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

  async function add(s: Suggestion) {
    busy = s.video_id;
    try {
      const r = await api<{playlist_id: number}>(`/api/folders/${folder}/suggested-sets/${s.video_id}/add`, {});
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
        <a class="thumb" href={s.url} target="_blank" rel="noopener" aria-label="Open on YouTube"><img src={s.image} alt="" loading="lazy"></a>
        <div class="text">
          <b title={s.title ?? ""}>{s.title ?? s.video_id}</b>
          <div class="meta">{[s.channel, length(s)].filter(Boolean).join(" · ")}</div>
          <button type="button" class="why" aria-expanded={open === s.video_id}
                  onclick={() => (open = open === s.video_id ? null : s.video_id)}>{why(s)}</button>
          {#if open === s.video_id}
            <ul class="matched">
              {#each s.matched as m, i (i)}
                <li class:song={m.kind === "song"}><span class="t">{m.start_s != null ? clock(m.start_s) : ""}</span>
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
  .thumb { display: block; aspect-ratio: 16 / 9; border-radius: 6px; overflow: hidden; background: var(--raised); }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .text { min-width: 0; display: grid; gap: 2px; }
  .text b { font: 700 15px/1.3 var(--display); display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2;
    -webkit-box-orient: vertical; overflow: hidden; }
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
    .text b { font-size: 14px; }
    .matched li { grid-template-columns: 3.8em minmax(0, 1fr); }
  }
</style>
