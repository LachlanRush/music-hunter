<script lang="ts">
  // The playlists, in their sections: my folders and the built-in Playlists (everything in no folder, where new ones
  // go). Each section opens and closes with its arrow (remembered on this device); drag a playlist into a folder, out
  // of one or to a new place, and a section by its name row; a playlist's options by right-click or a held finger.
  import { onMount } from "svelte";
  import { api, busy, cached, keep, type Folder, type Job, type Playlist, type PlaylistSummary } from "../core/api";
  import { learn } from "../core/colour";
  import { playlistModel } from "../core/library";
  import { go, href } from "../core/router";
  import { askText, ask } from "./dialogs";
  import Feedback from "./Feedback.svelte";
  import Notices from "./Notices.svelte";
  import { pressable } from "./gestures";
  import { menuAt, menuPoint, toast } from "./overlay";
  import { deleting, playlistItems } from "./playlistMenu";

  let lists = $state<PlaylistSummary[]>(cached<PlaylistSummary[]>("next:playlists") ?? []);
  let folders = $state<Folder[]>(cached<Folder[]>("next:folders") ?? []);
  let error = $state("");
  let closed = $state(readClosed());
  let link = $state("");
  let importing = $state(false);
  let main: HTMLElement | undefined = $state();
  // Two tabs (§20.11): Playlists and DJ Sets, remembered on this device.
  let tab = $state<"playlists" | "sets">(readTab());
  function readTab(): "playlists" | "sets" {
    try { return localStorage.getItem("homeTab") === "sets" ? "sets" : "playlists"; } catch { return "playlists"; }
  }
  function pickTab(t: "playlists" | "sets") {
    tab = t;
    try { localStorage.setItem("homeTab", t); } catch { /* only a convenience */ }
  }
  // Which tab a playlist is on (§20.15): DJ sets and my own sets on Sets, with their own folders; §21: every folder
  // there is a set folder (its sets, Liked songs and Liked sets; its saved DJ sets show inside Liked sets).
  const tabOf = (kind?: string) => (kind && ["set", "mix", "liked", "likedsets"].includes(kind) ? "sets" : "playlists");
  const fixed = (kind?: string) => kind === "liked" || kind === "likedsets";
  const setStatus = (j: Job) => j.state === "queued" ? "Waiting…"
    : j.progress?.total ? `Finding songs ${j.progress.done ?? 0} of ${j.progress.total}` : "Reading the set…";

  // Dragging: a playlist to a place (section, index), or onto a section's name row; or a section to a new place.
  let cardDrag = $state<{id: number; section: number; index: number; into: number | null; from: number; fromIndex: number} | null>(null);
  let secDrag = $state<{id: number; order: number[]; at: number} | null>(null);   // at: its place among the others
  const set = (c: Partial<NonNullable<typeof cardDrag>>) => {
    if (!cardDrag) return;
    const n = {...cardDrag, ...c};
    if (n.section !== cardDrag.section || n.index !== cardDrag.index || n.into !== cardDrag.into) cardDrag = n;
  };
  let ghost = $state<{x: number; y: number; image: string | null; label: string} | null>(null);

  function readClosed(): Set<string> {
    try { return new Set((JSON.parse(localStorage.getItem("closedFolders") || "[]") as unknown[]).map(String)); }
    catch { return new Set(); }
  }
  function toggle(id: number) {
    const n = new Set(closed), k = String(id);
    if (n.has(k)) n.delete(k); else n.add(k);
    closed = n;
    try { localStorage.setItem("closedFolders", JSON.stringify([...n])); } catch { /* only a convenience */ }
  }

  let timer: ReturnType<typeof setTimeout> | undefined;
  let prefetched = false;
  let saving = 0, edits = 0;                         // moves and deletions shown at once, and the Pi not done yet
  async function load() {
    const at = edits;
    try {
      const [l, f] = await Promise.all([api<PlaylistSummary[]>("/api/playlists"), api<Folder[]>("/api/folders")]);
      if (cardDrag || secDrag) return;                  // not under something being dragged
      if (saving || at !== edits) return;               // (a view from before a move would put it back: #120)
      lists = l.filter((p) => !deleting.has(p.id));
      folders = f;
      keep("next:playlists", l);
      keep("next:folders", f);
      error = "";
      clearTimeout(timer);
      timer = l.some((p) => busy(p.job)) ? setTimeout(load, 3000) : undefined;
      if (!prefetched) {                                // each playlist's data ahead, so opening one is instant
        prefetched = true;
        l.forEach((p, i) => setTimeout(() => {
          void playlistModel(p.id).load();
          void learn(p.image);
          void api(`/api/playlists/${p.id}/find`).then((f) => keep(`next:find:${p.id}`, f)).catch(() => {});
        }, 300 + 150 * i));
      }
    } catch (e) {
      error = `Can't reach the music-hunter server: ${(e as Error).message}`;
    }
  }

  onMount(() => {
    document.title = "Music Hunter";
    void load();
    const poll = setInterval(() => { if (!document.hidden && !timer) void load(); }, 10000);   // imports started elsewhere
    const changed = () => void load();
    window.addEventListener("mh:playlists", changed);
    const stop = pressable(main!, {
      pick: (el) => (el.closest(".folder-more") ? null : (el.closest("[data-card]") || el.closest("[data-head]")) as HTMLElement | null),
      canDrag: (el) => !el.dataset.card || !fixed(lists.find((q) => q.id === Number(el.dataset.card))?.kind),
      menu: (el, x, y) => { if (el.dataset.card) void openMenu(Number(el.dataset.card), x, y); },
      start: (el, x, y) => {
        if (el.dataset.card) {
          const id = Number(el.dataset.card), p = lists.find((q) => q.id === id)!;
          const sec = sections.find((s) => s.lists.some((q) => q.id === id))!;
          const index = sec.lists.findIndex((q) => q.id === id);
          cardDrag = {id, section: sec.id, index, into: null, from: sec.id, fromIndex: index};
          ghost = {x, y, image: p.image, label: p.name};
        } else {
          const id = Number(el.dataset.head);
          const order = sections.map((s) => s.id);
          secDrag = {id, order, at: order.indexOf(id)};
          ghost = {x, y, image: null, label: sections.find((s) => s.id === id)?.name ?? ""};
        }
      },
      move: (x, y) => {
        if (ghost) ghost = {...ghost, x, y};
        const el = document.elementFromPoint(x, y) as HTMLElement | null;
        if (!el) return;
        // Nothing on the page moves while dragging, only a marker where it would go (2026-11-25, #134: cards and
        // sections moved live, which shifted the layout under the pointer, so the target flipped back and forth: the
        // card bounced back to its folder, and on the phone the page slid about).
        if (secDrag) {
          const over = el.closest("[data-section]") as HTMLElement | null;
          const sid = over && Number(over.dataset.section);
          if (over == null || sid == null) return;
          const r = over.getBoundingClientRect(), others = secDrag.order.filter((s) => s !== secDrag!.id);
          const at = sid === secDrag.id ? secDrag.at : others.indexOf(sid) + (y > r.top + r.height / 2 ? 1 : 0);
          if (at !== secDrag.at) secDrag = {...secDrag, at};
          return;
        }
        if (!cardDrag) return;
        const head = el.closest("[data-head]") as HTMLElement | null;
        if (head) { set({into: Number(head.dataset.head)}); return; }                       // into it, at its end
        const over = el.closest("[data-card]") as HTMLElement | null;
        if (over) {
          const sid = Number((over.closest("[data-section]") as HTMLElement).dataset.section);
          if (Number(over.dataset.card) === cardDrag.id) { set({section: cardDrag.from, index: cardDrag.fromIndex, into: null}); return; }
          const i = rest(sid).findIndex((q) => q.id === Number(over.dataset.card));
          const r = over.getBoundingClientRect();
          set({section: sid, index: i + (x > r.left + r.width / 2 ? 1 : 0), into: null});
          return;
        }
        const grid = el.closest("[data-grid]") as HTMLElement | null;                       // empty space: its end
        if (grid) {
          const sid = Number(grid.dataset.grid);
          if (sid !== cardDrag.section) set({section: sid, index: rest(sid).length, into: null});
        } else if (cardDrag.into != null) set({into: null});
      },
      end: () => void finish(),
      cancel: () => { cardDrag = null; secDrag = null; ghost = null; void load(); },
    });
    return () => { stop(); clearInterval(poll); clearTimeout(timer); window.removeEventListener("mh:playlists", changed); };
  });

  // The sections in my order, each with its playlists (a dragged one shown where it would go).
  const base = $derived.by(() => {
    const here = folders.filter((f) => (f.tab ?? "playlists") === tab);
    const mine = new Set(here.filter((f) => !f.builtin).map((f) => f.id));
    return here
      .map((f, i) => ({...f, n: f.builtin ? 1000 : i}))
      .sort((x, y) => (Number(x.position == null) - Number(y.position == null)) || ((x.position ?? 0) - (y.position ?? 0)) || (x.n - y.n))
      .map((f) => ({...f, lists: lists.filter((p) => tabOf(p.kind) === tab
        && (f.builtin ? !mine.has(p.folder_id ?? -999) : p.folder_id === f.id)
        && !(tab === "sets" && !f.builtin && p.kind === "set"))           // (saved DJ sets: inside Liked sets, §21)
        .sort((a, b) => Number(fixed(b.kind)) - Number(fixed(a.kind))       // Liked songs, Liked sets, then my sets
          || Number(b.kind === "liked") - Number(a.kind === "liked"))}));
  });
  const rest = (sid: number) => (base.find((s) => s.id === sid)?.lists ?? []).filter((p) => p.id !== cardDrag?.id);
  const sections = $derived(base);
  // Where a dragged playlist would go: the card it would sit before, or the end of a section.
  const marker = $derived.by(() => {
    const d = cardDrag;
    if (!d || d.into != null || (d.section === d.from && d.index === d.fromIndex)) return null;
    const l = rest(d.section);
    if (!l.length) return {empty: d.section};
    return d.index < l.length ? {before: l[d.index].id} : {after: l[l.length - 1].id};
  });
  const secMarker = $derived.by(() => {
    const d = secDrag;
    if (!d || d.at === d.order.indexOf(d.id)) return null;
    const others = d.order.filter((s) => s !== d.id);
    return d.at < others.length ? {before: others[d.at], after: null} : {before: null, after: others[others.length - 1]};
  });

  async function finish() {
    const c = cardDrag, sd = secDrag;
    ghost = null;
    let order = sections, secIds: number[] = [];
    if (sd) {
      secIds = sd.order.filter((s) => s !== sd.id);
      secIds.splice(sd.at, 0, sd.id);
      const at = new Map(secIds.map((id, i) => [id, i]));
      order = [...order].sort((a, b) => at.get(a.id)! - at.get(b.id)!);
    }
    if (c) {
      const card = lists.find((p) => p.id === c.id)!;
      order = order.map((s) => {
        const l = s.lists.filter((p) => p.id !== c.id);
        if (c.into != null) { if (s.id === c.into) l.push(card); }      // dropped on a section's name row: its end
        else if (s.id === c.section) l.splice(Math.min(c.index, l.length), 0, card);
        return {...s, lists: l};
      });
    }
    // The whole page's order, sections and playlists together (a section's playlists after it).
    const items: {kind: string; id?: number}[] = [];
    for (const s of order) {
      items.push(s.builtin ? {kind: s.id === -1 ? "loose_sets" : "loose"} : {kind: "folder", id: s.id});
      for (const p of s.lists) items.push({kind: "playlist", id: p.id});
    }
    const found = c ? (c.into ?? order.find((s) => s.lists.some((p) => p.id === c.id))?.id ?? 0) : null;
    const target = found != null && found <= 0 ? null : found;      // (a built-in section: in no folder)
    const from = c && c.from > 0 ? c.from : null;
    // Shown in its new place at once; the Pi follows.
    if (c) lists = lists.map((p) => (p.id === c.id ? {...p, folder_id: target} : p));
    const ranked = new Map(items.filter((i) => i.kind === "playlist").map((i, k) => [i.id!, k]));
    lists = [...lists].sort((a, b) => (ranked.get(a.id) ?? 0) - (ranked.get(b.id) ?? 0));
    if (sd) {
      const at = new Map(secIds.map((id, i) => [id, i]));
      folders = folders.map((f) => ({...f, position: at.get(f.id) ?? f.position}));
    }
    cardDrag = null;
    secDrag = null;
    edits++;
    saving++;
    keep("next:playlists", lists);
    try {
      await Promise.all([
        // (compared with where it started: `base` already shows it moved, so comparing with that never sent the
        // move, and the next refresh put the playlist back in its old folder, #134)
        c && target !== from ? api(`/api/playlists/${c.id}/folder`, {folder_id: target}, "PUT") : null,
        api("/api/home-order", {items}, "PUT"),
      ]);
    } catch (e) {
      error = `Couldn't move it: ${(e as Error).message}`;
    }
    saving--;
    void load();
  }

  async function openMenu(id: number, x: number, y: number) {
    const m = playlistModel(id);
    let p: Playlist | null = m.data.get();
    if (!p) { await m.load(); p = m.data.get(); }
    if (!p) return;
    menuPoint(x, y, [{heading: p.name}, ...playlistItems(p, () => {
      const e = m.error.get();
      if (e) toast(e);
      void load();
    }, () => {                                        // deleted: gone from here at once (#115), the Pi follows
      edits++;
      lists = lists.filter((q) => q.id !== id);
      keep("next:playlists", lists);
    })]);
    void m.load();                                    // fresh for next time
  }

  function folderMenu(el: HTMLElement, f: Folder) {
    const setFolder = tab === "sets";
    menuAt(el, [
      ...(setFolder ? [{label: "New set", act: () => newSet(f.id)}] : []),
      {label: "Rename", act: async () => {
        const n = await askText("Rename folder", {value: f.name, ok: "Rename"});
        if (!n) return;
        try { await api(`/api/folders/${f.id}`, {name: n}, "PATCH"); } catch (e) { error = (e as Error).message; }
        void load();
      }},
      {label: "Delete folder", danger: true, act: async () => {
        const detail = setFolder ? "Its sets and saved DJ sets stay; they move to Sets. Its Liked songs (with their Find "
          + "music) and its Liked sets list go, and songs in no other playlist lose their audio. This can't be undone."
          : "Its playlists stay; they move to Playlists.";
        if (!await ask(`Delete the folder "${f.name}"?`, {detail, ok: "Delete", danger: true})) return;
        try { await api(`/api/folders/${f.id}`, undefined, "DELETE"); } catch (e) { error = (e as Error).message; }
        void load();
      }},
    ], false);
  }

  // A folder's songs and their length, counting a song once however many of its playlists have it.
  const totalLine = (f: Folder) => {
    const mins = Math.round((f.duration_s || 0) / 60), k = f.tracks || 0;
    const word = tab === "sets" ? "song" : "track";
    return `${k} ${word}${k === 1 ? "" : "s"} · ${mins >= 60 ? `${Math.floor(mins / 60)} hr ${mins % 60} min` : `${mins} min`}`;
  };
  const jobPct = (j: Job) => (j.progress?.total ? Math.round(100 * (j.progress.done ?? 0) / j.progress.total) : 0);

  async function importLink(e: SubmitEvent) {
    e.preventDefault();
    error = "";
    importing = true;
    try {
      const r = await api<{playlist_id: number}>("/api/playlists", {spotify_url: link.trim()});
      link = "";
      go(`/playlist/${r.playlist_id}`);
    } catch (err) {
      error = `Couldn't import: ${(err as Error).message}`;
    }
    importing = false;
  }
  async function newPlaylist() {
    const name = await askText("New playlist", {placeholder: "Playlist name", ok: "Create"});
    if (!name) return;
    try { go(`/playlist/${(await api<{playlist_id: number}>("/api/playlists", {name})).playlist_id}`); }
    catch (e) { error = `Couldn't create it: ${(e as Error).message}`; }
  }
  async function newFolder() {
    const name = await askText(tab === "sets" ? "New set folder" : "New folder", {placeholder: "Folder name", ok: "Create",
      detail: tab === "sets" ? "It comes with an empty set, Liked songs and Liked sets." : undefined});
    if (!name) return;
    try { await api("/api/folders", {name, tab}); void load(); } catch (e) { error = (e as Error).message; }
  }
  // One of my own sets (§20.15): songs in my order, each mixing into the next.
  async function newSet(folder?: number) {
    const name = await askText("New set", {placeholder: "Set name", ok: "Create"});
    if (!name) return;
    try { go(`/playlist/${(await api<{playlist_id: number}>("/api/mixes", {name, folder_id: folder ?? null})).playlist_id}`); }
    catch (e) { error = `Couldn't create it: ${(e as Error).message}`; }
  }
  const songs = (n: number) => `${n} song${n === 1 ? "" : "s"}`;
  const cardMeta = (p: PlaylistSummary) => {
    if (p.kind === "liked" || p.kind === "mix") return songs(p.tracks);
    if (p.kind === "likedsets") {
      const n = lists.filter((q) => q.kind === "set" && q.folder_id === p.folder_id).length;
      return `${n} set${n === 1 ? "" : "s"}`;
    }
    return p.kind === "set" ? `DJ set · ${songs(p.tracks)}` : "";
  };
</script>

<main bind:this={main} class:dragging-card={!!cardDrag || !!secDrag}>
  <Notices />
  <div class="tabs" role="tablist">
    <button role="tab" aria-selected={tab === "playlists"} class:on={tab === "playlists"} onclick={() => pickTab("playlists")}>Playlists</button>
    <button role="tab" aria-selected={tab === "sets"} class:on={tab === "sets"} onclick={() => pickTab("sets")}>Sets</button>
  </div>
  <section class="home" aria-label={tab === "sets" ? "Your sets and folders" : "Your playlists and folders"}>
    {#each sections as f (f.id)}
      <div class="folder" class:closed={closed.has(String(f.id))} class:dragging={secDrag?.id === f.id}
           class:drop-here={cardDrag?.into === f.id || marker?.empty === f.id}
           class:drop-above={secMarker?.before === f.id} class:drop-below={secMarker?.after === f.id} data-section={f.id}>
        <div class="folder-head" data-head={f.id}>
          <span class="folder-toggle" role="button" tabindex="0" aria-expanded={!closed.has(String(f.id))}
                onclick={() => toggle(f.id)} onkeydown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(f.id); } }}>
            <svg class="chev" viewBox="0 0 24 24"><path d="M7 9.5l5 5 5-5z"/></svg><b>{f.name}</b>
            {#if !f.builtin}<span class="meta">{totalLine(f)}</span>{/if}</span>
          {#if !f.builtin}
            <div class="folder-more"><button class="icon-btn" aria-label={`More for ${f.name}`} onclick={(e) => folderMenu(e.currentTarget, f)}>⋯</button></div>
          {/if}
        </div>
        <div class="grid" data-grid={f.id}>
          {#each f.lists as p (p.id)}
            <a class="card" class:dragging={cardDrag?.id === p.id}
               class:drop-before={marker?.before === p.id} class:drop-after={marker?.after === p.id} href={href(`/playlist/${p.id}`)} data-card={p.id} draggable="false"
               onclick={(e) => { e.preventDefault(); go(`/playlist/${p.id}`); }}>
              <div class="cover" class:liked={fixed(p.kind)}>{#if p.image}<img src={p.image} alt="" draggable="false">{:else if p.kind === "liked"}♥{:else if p.kind === "likedsets" || p.kind === "set"}♪{:else}{(p.name || "?")[0].toUpperCase()}{/if}</div>
              <b>{p.name}</b>
              {#if p.description}<div class="desc">{p.description}</div>{/if}
              {#if p.job && busy(p.job)}
                <div class="bar live" role="progressbar" aria-valuenow={jobPct(p.job)} aria-valuemin={0} aria-valuemax={100}><i style:width={`${jobPct(p.job)}%`}></i></div>
                <div class="meta">{p.kind === "set" ? setStatus(p.job) : p.job.state === "queued" ? "Waiting to import…" : `Importing ${p.job.progress?.done ?? 0} of ${p.job.progress?.total || "?"}`}</div>
              {:else if cardMeta(p)}
                <div class="meta">{cardMeta(p)}</div>
              {/if}
            </a>
          {/each}
        </div>
      </div>
    {:else}
      {#if !error}<div class="empty">Loading…</div>{/if}
    {/each}
  </section>
  {#if tab === "sets"}
  <section class="add" aria-label="Add a set">
    <div class="new-row"><button class="btn" onclick={newFolder}>New set folder</button><button class="btn" onclick={() => newSet()}>New set</button></div>
    {#if error}<div class="error">{error}</div>{/if}
  </section>
  {:else}
  <section class="add" aria-label="Add a playlist">
    <form onsubmit={importLink}>
      <input type="url" bind:value={link} placeholder="Spotify playlist link — https://open.spotify.com/playlist/…" aria-label="Spotify playlist link" required>
      <button type="submit" class="btn" disabled={importing}>{importing ? "Reading…" : "Import"}</button>
    </form>
    <div class="new-row"><button class="btn" onclick={newPlaylist}>New playlist</button><button class="btn" onclick={newFolder}>New folder</button></div>
    {#if error}<div class="error">{error}</div>{/if}
  </section>
  {/if}
  <Feedback />
</main>

{#if ghost}
  <div class="ghost" class:folder-ghost={!!secDrag} style:left={`${ghost.x}px`} style:top={`${ghost.y}px`}>
    {#if secDrag}<b>{ghost.label}</b>{:else if ghost.image}<img src={ghost.image} alt="">{:else}<div>{ghost.label[0]?.toUpperCase() ?? "?"}</div>{/if}
  </div>
{/if}

<style>
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 16px; padding: 6px 0 18px; }
  .card { display: grid; gap: 4px; align-content: start; text-decoration: none; color: inherit; min-width: 0;
    -webkit-touch-callout: none; user-select: none; -webkit-user-select: none; }
  .card:hover .cover { filter: brightness(1.08); }
  .cover { aspect-ratio: 1; border-radius: 6px; background: var(--raised); display: grid; place-items: center;
    overflow: hidden; font: 800 42px var(--display); color: var(--faint); margin-bottom: 8px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45); }
  .cover img { width: 100%; height: 100%; object-fit: cover; }
  .cover.liked { background: linear-gradient(135deg, #3b2a6b, #1f5d64); color: rgba(255, 255, 255, 0.85); }
  .card b { font: 700 15px/1.3 var(--display); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .card .desc { font-size: 12px; line-height: 1.35; color: var(--muted); display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2;
    -webkit-box-orient: vertical; overflow: hidden; }
  .card .bar { margin-top: 6px; }
  .card.dragging { opacity: .25; }
  .card { position: relative; }
  .card.drop-before::before, .card.drop-after::after { content: ""; position: absolute; top: 0; bottom: 0; width: 4px;
    border-radius: 2px; background: var(--accent, #fff); box-shadow: 0 0 10px rgba(255, 255, 255, 0.4); }
  .card.drop-before::before { left: -10px; }
  .card.drop-after::after { right: -10px; }
  @media (max-width: 600px) { .card.drop-before::before { left: -6px; } .card.drop-after::after { right: -6px; } }
  .folder { position: relative; }
  .folder.drop-above::before, .folder.drop-below::after { content: ""; position: absolute; left: 0; right: 0; height: 4px;
    border-radius: 2px; background: var(--accent, #fff); box-shadow: 0 0 10px rgba(255, 255, 255, 0.4); }
  .folder.drop-above::before { top: -4px; }
  .folder.drop-below::after { bottom: -4px; }
  .card:global(.held) { transform: scale(.96); transition: transform .15s; }
  @media (max-width: 600px) {
    .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
    .card { gap: 2px; }
    .cover { margin-bottom: 6px; font-size: 28px; box-shadow: 0 6px 16px rgba(0, 0, 0, 0.4); }
    .card b { font-size: 13px; }
    .card .meta { font-size: 11px; }
  }
  .home { display: grid; gap: 6px; }
  .tabs { display: flex; gap: 8px; margin: 4px 0 14px; }
  .tabs button { border: 0; border-radius: 999px; padding: 7px 16px; font: 600 14px var(--body); cursor: pointer;
    background: rgba(255, 255, 255, 0.07); color: var(--fg); }
  .tabs button:hover { background: rgba(255, 255, 255, 0.12); }
  .tabs button.on { background: var(--fg); color: #111; }
  .folder-head { display: flex; align-items: center; gap: 6px; padding: 6px 0; cursor: grab; user-select: none;
    -webkit-user-select: none; -webkit-touch-callout: none; border-radius: 6px; }
  .folder-toggle { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; min-width: 0; }
  .chev { width: 20px; height: 20px; fill: var(--muted); transition: transform .2s; flex: none; }
  .folder.closed .chev { transform: rotate(-90deg); }
  .folder-toggle b { font: 700 16px/1.3 var(--display); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .folder-toggle .meta { margin-left: 4px; }
  .folder-toggle:hover b { text-decoration: underline; text-underline-offset: 3px; }
  .folder-more { margin-left: 2px; }
  .folder-more .icon-btn { width: 32px; height: 32px; }
  .folder.closed .grid { display: none; }
  .folder.dragging { opacity: .3; }
  .dragging-card .folder:not(.closed) .grid:empty { display: block; min-height: 80px; border: 2px dashed rgba(255, 255, 255, 0.18); border-radius: 8px; margin-bottom: 12px; }
  .folder.drop-here .grid:empty { border-color: rgba(255, 255, 255, 0.5); background: var(--accent-soft); }
  .folder.drop-here > .folder-head { background: var(--accent-soft); outline: 2px solid rgba(255, 255, 255, 0.35); outline-offset: -2px; }
  .dragging-card { cursor: grabbing; }
  .ghost { position: fixed; z-index: 50; pointer-events: none; width: 120px; border-radius: 6px; overflow: hidden;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.6); transform: translate(-50%, -60%) scale(1.04); opacity: .95; }
  .ghost img, .ghost div { width: 120px; height: 120px; object-fit: cover; display: grid; place-items: center;
    background: var(--raised); font: 800 36px var(--display); color: var(--faint); }
  .ghost.folder-ghost { width: auto; display: flex; align-items: center; gap: 10px; padding: 10px 16px; background: var(--raised);
    font: 700 15px var(--display); transform: translate(-50%, -50%); }
  .add { display: grid; gap: 12px; padding-top: 12px; }
  form { display: flex; flex-wrap: wrap; gap: 8px; }
  form input { flex: 1 1 260px; min-width: 0; }
  .add .btn { padding: 9px 18px; }
  .new-row { display: flex; gap: 8px; flex-wrap: wrap; }
</style>
