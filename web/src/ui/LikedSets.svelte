<script lang="ts">
  // A set folder's Liked sets (SPEC.md §21): the DJ sets I've saved in this folder, as rows (tap: the set's page), a
  // link to add one, and Find sets — suggested sets for this folder, under the saved ones (Add / ✕). Find sets is
  // greyed until the folder's sets or Liked songs hold a song.
  import { api, type Playlist } from "../core/api";
  import { go } from "../core/router";
  import { ask } from "./dialogs";
  import { toast } from "./overlay";
  import SuggestedSets from "./SuggestedSets.svelte";

  let { p, onchange }: { p: Playlist; onchange: () => void } = $props();
  const folder = $derived(p.set_folder?.id ?? 0);
  let link = $state("");
  let adding = $state(false);
  let starting = $state(false);
  let refresh = $state(0);

  async function addSet(e: SubmitEvent) {
    e.preventDefault();
    adding = true;
    try {
      const r = await api<{playlist_id: number}>("/api/sets", {link: link.trim(), folder_id: folder});
      link = "";
      window.dispatchEvent(new Event("mh:playlists"));
      go(`/playlist/${r.playlist_id}`);
    } catch (err) {
      toast(`Couldn't add the set: ${(err as Error).message}`);
    }
    adding = false;
  }

  async function findSets() {
    if (!p.find_sets && !await ask(`Find sets for "${p.set_folder?.name}"?`, {ok: "Find sets",
        detail: "YouTube is searched for DJ sets with the artists and songs in this folder's sets and Liked songs; "
          + "sets whose tracklist fits show here. The first can take a while (the PC does the searching)."})) return;
    starting = true;
    try {
      await api(`/api/folders/${folder}/find-sets`, {});
      refresh++;
      onchange();
    } catch (e) { toast(`Couldn't start Find sets: ${(e as Error).message}`); }
    starting = false;
  }
  const length = (secs: number | null) => {
    if (!secs) return "";
    const m = Math.round(secs / 60);
    return m >= 60 ? `${Math.floor(m / 60)} hr ${m % 60} min` : `${m} min`;
  };
  const songsLine = (d: NonNullable<Playlist["djsets"]>[number]) => d.lines ? `${d.found} of ${d.lines} songs found` : "";
</script>

<section class="actions">
  <button class="find" class:ready={p.find_sets} disabled={starting || !p.folder_songs}
          title={!p.folder_songs ? "Add a song to a set or Liked songs first" : ""} onclick={findSets}>
    {starting ? "Starting…" : p.find_sets ? "Find more sets" : "Find sets"}</button>
</section>

<section>
  <h2>Saved sets</h2>
  {#if p.djsets?.length}
    <ol class="djsets">
      {#each p.djsets as d (d.id)}
        <li>
          <button class="row" onclick={() => go(`/playlist/${d.id}`)}>
            {#if d.image}<img class="art" src={d.image} alt="" loading="lazy">{:else}<span class="art">♪</span>{/if}
            <span class="t"><b>{d.name}</b>
              <span>{[d.channel, length(d.duration_s)].filter(Boolean).join(" · ")}</span>
              <span class="sub">{songsLine(d)}</span></span>
          </button>
        </li>
      {/each}
    </ol>
  {:else}
    <p class="meta">No sets saved yet. Add one by its link, or from the suggestions{p.find_sets ? " below" : " once you start Find sets"}.</p>
  {/if}
  <form class="add-set" onsubmit={addSet}>
    <input type="url" bind:value={link} placeholder="DJ set — YouTube, Mixcloud or SoundCloud link" aria-label="DJ set link" required>
    <button class="btn" type="submit" disabled={adding}>{adding ? "Adding…" : "Add"}</button>
  </form>
</section>

{#if p.find_sets && folder}
  <SuggestedSets {folder} {refresh} pid={p.id} name={p.name} />
{/if}

<style>
  .actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .find { border: 0; border-radius: 999px; background: rgba(255, 255, 255, 0.07); padding: 7px 14px; font: 600 13px var(--body); color: var(--fg); cursor: pointer; }
  .find:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
  .find:disabled { opacity: .4; cursor: default; }
  .find.ready { background: var(--accent-soft); color: var(--accent); }
  h2 { font: 700 20px/1.2 var(--display); margin: 0 0 8px; letter-spacing: -0.01em; }
  ol { list-style: none; margin: 0 0 12px; padding: 0; display: grid; }
  .row { display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 12px; align-items: center; width: 100%;
    padding: 6px 8px; margin-inline: -8px; border: 0; border-radius: 6px; background: none; color: var(--fg);
    text-align: left; cursor: pointer; font: inherit; }
  @media (hover: hover) { .row:hover { background: rgba(255, 255, 255, 0.07); } }
  .art { width: 96px; aspect-ratio: 16 / 9; height: auto; border-radius: 4px; background: var(--raised); object-fit: cover;
    display: grid; place-items: center; color: var(--faint); }
  .t { display: grid; min-width: 0; }
  .t b { font: 600 15px/1.3 var(--display); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .t span { color: var(--muted); font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .t .sub { color: var(--faint); font-size: 12px; }
  .add-set { display: flex; gap: 8px; margin-top: 4px; }
  .add-set input { flex: 1 1 auto; min-width: 0; border-radius: 999px; }
  @media (max-width: 600px) { .row { grid-template-columns: 80px minmax(0, 1fr); } .art { width: 80px; } }
</style>
