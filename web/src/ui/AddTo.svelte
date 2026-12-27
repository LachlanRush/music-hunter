<script lang="ts">
  // Add to… (thread #143, was Add to playlist… and Add to set…): Home's folders first, the current playlist's on top;
  // tapping one shows what's inside (a playlist folder's playlists; a set folder's Liked songs and my sets) to tick and
  // untick, then Done. For one song, or for all of a playlist's songs (`trackId` null: nothing ticked to begin with,
  // and the playlist stays as it is). For a Find music pick (`find`, thread #155) its own playlist isn't listed (that's
  // its +), and adding it elsewhere gives it no − or + there. Locked sets aren't offered (§21).
  import { untrack } from "svelte";
  import { api, cached, hearted, type Folder, type Kind, type Playlist, type PlaylistSummary, type Track } from "../core/api";
  import { steady } from "../core/reconnect";
  import { playlistModel } from "../core/library";
  import { askText } from "./dialogs";
  import { CHEVRON } from "./icons";
  import { sheet, toast, type AddSheet } from "./overlay";

  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

  interface Pick { id: number; name: string; image: string | null; folder_id: number | null; has: boolean; kind?: Kind; locked?: number | boolean; }

  let dlg: HTMLDialogElement | undefined = $state();
  let lists = $state<Pick[] | null>(null);
  let folders = $state<Folder[]>([]);
  let ticked = $state(new Set<number>());
  let inside = $state<number | null>(null);      // the folder open (null: the folders)
  let was = new Set<number>();
  let here = false;                              // a Find music pick already in the playlist it's found for
  let error = $state("");
  let done = false;
  const whole = $derived($sheet?.trackId === null);

  $effect(() => {
    const s = $sheet;
    if (!s || !dlg) return;
    lists = null;
    error = "";
    done = false;
    inside = null;
    if (!dlg.open) dlg.showModal();
    untrack(() => void load(s));        // (what load reads mustn't re-run this)
  });

  const target = (p: {kind?: Kind}) => !p.kind || p.kind === "playlist" || p.kind === "liked" || p.kind === "mix";

  // Shown at once from what the device already knows (Home's playlists and each playlist's songs, kept as they were
  // last seen; feedback #119: it sometimes sat loading), then checked with the Pi; ticks I've changed meanwhile stay.
  function local(s: AddSheet): boolean {
    const l = cached<PlaylistSummary[]>("next:playlists"), f = cached<Folder[]>("next:folders");
    if (!l || !f) return false;
    // (a pick isn't known here by its number, only by its names)
    const same = (t: Track) => (s.find ? t.artist === s.artist && t.title === s.title : t.id === s.trackId);
    const has = (id: number) => s.trackId !== null && !!cached<Playlist>(`next:playlist:${id}`)?.tracks.some(same);
    show(l.filter(target).map((p) => ({...p, has: has(p.id)})), f, s);
    ticked = new Set(was);
    return true;
  }

  function show(l: Pick[], f: Folder[], s: AddSheet) {
    here = !!s.find && l.some((p) => p.id === s.pid && p.has);
    lists = s.trackId === null || s.find ? l.filter((p) => p.id !== s.pid) : l;
    was = new Set(lists.filter((p) => p.has).map((p) => p.id));
    folders = f;
  }

  async function load(s: AddSheet) {
    const {trackId, pid} = s;
    const shown = local(s);
    try {
      const [l, f] = await steady(() => Promise.all([
        trackId === null ? api<PlaylistSummary[]>("/api/playlists").then((x) => x.filter(target).map((p) => ({...p, has: false})))
          : api<Pick[]>(s.find ? `/find/${pid}/api/where/${trackId}` : `/api/tracks/${trackId}/playlists`),
        api<Folder[]>("/api/folders")]));
      if (done || $sheet !== s) return;
      const on = [...ticked].filter((id) => !was.has(id)), off = [...was].filter((id) => !ticked.has(id));
      show(l, f, s);
      ticked = new Set([...was, ...on].filter((id) => !off.includes(id)));   // (toggled while the Pi answered: kept)
    } catch (e) {
      if (!shown) error = `Couldn't load the playlists: ${(e as Error).message}`;
    }
  }

  const sections = $derived.by(() => {
    const s = $sheet;
    if (!lists || !s) return [];
    const mine = new Set(folders.filter((f) => !f.builtin).map((f) => f.id));
    const sec = (fid: number | null) => (fid != null && mine.has(fid) ? fid : 0);
    const here = sec(s.folderId);
    return folders.filter((f) => !f.builtin || f.id === 0).map((f, i) => ({...f, n: f.builtin ? 1000 : i}))
      .sort((x, y) => (Number(x.id !== here) - Number(y.id !== here)) || (Number(x.position == null) - Number(y.position == null))
        || ((x.position ?? 0) - (y.position ?? 0)) || (x.n - y.n))
      .map((f) => ({...f, lists: lists!.filter((p) => sec(p.folder_id) === f.id && !p.locked)
        .sort((x, y) => Number(y.kind === "liked") - Number(x.kind === "liked"))}))      // Liked songs on top
      .filter((f) => f.lists.length || f.tab === "sets");
  });
  // Nothing to choose between: straight into the only one.
  const open = $derived(sections.find((f) => f.id === inside) ?? (sections.length === 1 ? sections[0] : null));

  function inFolder(l: Pick[]): string {
    const on = l.filter((p) => ticked.has(p.id));
    if (on.length) return `✓ ${on.map((p) => p.name).join(", ")}`;
    const n = (k: Kind) => l.filter((p) => (p.kind ?? "playlist") === k).length;
    return [n("liked") ? "Liked songs" : "", n("playlist") ? plural(n("playlist"), "playlist") : "",
            n("mix") ? plural(n("mix"), "set") : ""].filter(Boolean).join(" · ");
  }

  function toggle(id: number) {
    const n = new Set(ticked);
    if (n.has(id)) n.delete(id); else n.add(id);
    ticked = n;
  }

  /** A new set in the open set folder (or in no folder, from Playlists), ticked. */
  async function newSet(folder: Folder) {
    const name = await askText("New set", {placeholder: "Set name", ok: "Create"});
    if (!name || !lists) return;
    const folder_id = folder.tab === "sets" ? folder.id : null;
    try {
      const {playlist_id} = await api<{playlist_id: number}>("/api/mixes", {name, folder_id});
      lists = [...lists, {id: playlist_id, name, image: null, folder_id, has: false, kind: "mix"}];
      toggle(playlist_id);
      window.dispatchEvent(new Event("mh:playlists"));
    } catch (e) { toast(`Couldn't create it: ${(e as Error).message}`); }
  }

  // Esc, or the phone's back button: from inside a folder, up to the folders; from there it closes.
  function cancel(e: Event) {
    if (e.target !== dlg || inside === null || sections.length < 2) return;
    e.preventDefault();
    inside = null;
  }

  function finish() {
    done = true;
    dlg?.close();
  }

  async function closed() {
    const s = sheet.get(), names = new Map((lists ?? []).map((p) =>
      [p.id, p.kind === "liked" ? `${folders.find((f) => f.id === p.folder_id)?.name ?? ""} · ${p.name}` : p.name]));
    sheet.set(null);
    if (!done || !s || !lists) return;
    const add = [...ticked].filter((id) => !was.has(id)), drop = [...was].filter((id) => !ticked.has(id));
    if (!add.length && !drop.length) return;
    const where = add.length === 1 ? names.get(add[0]) : `${add.length} places`;
    if (s.trackId === null) {
      let added = 0, had = 0;
      try {
        for (const id of add) {
          const r = await api<{added: number; had: number}>(`/api/playlists/${id}/all-songs`, {source: s.pid});
          added += r.added;
          had += r.had;
        }
        toast(!added ? `Already in ${where}` : add.length > 1 ? `Added to ${where}`
          : `Added ${plural(added, "song")} to ${where}${had ? ` · ${had} already there` : ""}`);
      } catch (e) { toast(`Couldn't add them: ${(e as Error).message}`); }
      window.dispatchEvent(new Event("mh:playlists"));       // Home's counts
    } else {
      // Still ticked somewhere: a move, not a delete — it just leaves the unticked ones (#76).
      let id = s.trackId;
      if (s.find) {                                          // saved to the library first; it plays on, with no − or +
        try { id = (await api<{track_id: number}>(`/find/${s.pid}/api/keep/${s.trackId}`, {})).track_id; }
        catch (e) { toast(`Couldn't add it: ${(e as Error).message}`); return; }
      }
      const ok = await playlistModel(s.pid).changePlaylists(id, add, drop, ticked.size > 0 || here);
      if (!ok) toast("Couldn't change where it is");
      else if (add.length) toast(`Added to ${where}`);
    }
    for (const id of [...add, ...drop]) if (id !== s.pid) void playlistModel(id).load();
  }
</script>

<dialog class="sheet" bind:this={dlg} onclose={closed} oncancel={cancel}>
  <h3>{whole ? "Add all songs to" : "Add to"}</h3>
  {#if $sheet}<div class="sheet-song">{$sheet.title}{whole ? ` · ${plural($sheet.count ?? 0, "song")}` : ` · ${$sheet.artist}`}</div>{/if}
  {#if open && sections.length > 1}
    <button class="up" onclick={() => (inside = null)}>
      <svg viewBox="0 0 24 24"><path d={CHEVRON} transform="rotate(90 12 12)"/></svg>{open.name}</button>
  {/if}
  <ul>
    {#if error}<li class="error">{error}</li>
    {:else if !lists}<li class="empty">Loading…</li>
    {:else if open}
      {#each open.lists as p (p.id)}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_to_interactive_role -->
        <li class:on={ticked.has(p.id)} role="checkbox" aria-checked={ticked.has(p.id)} tabindex="0" onclick={() => toggle(p.id)}>
          {#if p.image}<img class="pic" src={p.image} alt="">{:else if hearted(p)}<span class="pic liked">♥</span>{:else}<span class="pic">{(p.name || "?")[0].toUpperCase()}</span>{/if}
          <b>{p.name}</b><span class="tick"></span>
        </li>
      {/each}
      {#if open.tab === "sets" || open.builtin}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_to_interactive_role -->
        <li role="button" tabindex="0" onclick={() => newSet(open!)}><span class="pic">+</span><b>New set…</b></li>
      {/if}
    {:else}
      {#each sections as f (f.id)}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_to_interactive_role -->
        <li class="folder" class:has={f.lists.some((p) => ticked.has(p.id))} role="button" tabindex="0" onclick={() => (inside = f.id)}>
          <span class="pic"><svg viewBox="0 0 24 24"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5h4.6l2 2.2h8.4A1.5 1.5 0 0 1 21 8.7v8.8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5z"/></svg></span>
          <span class="t"><b>{f.name}</b><span class="sub">{inFolder(f.lists)}</span></span>
          <svg class="chev" viewBox="0 0 24 24"><path d={CHEVRON} transform="rotate(-90 12 12)"/></svg>
        </li>
      {/each}
    {/if}
  </ul>
  <div class="row"><button class="btn" onclick={() => dlg?.close()}>Cancel</button><button class="btn primary"
    disabled={whole && !ticked.size} onclick={finish}>{whole ? "Add" : "Done"}</button></div>
</dialog>

<style>
  .sheet { padding: 18px 16px; }
  .sheet-song { color: var(--muted); font-size: 13px; margin: -8px 0 10px; }
  ul { list-style: none; margin: 0; padding: 0; min-height: 180px; max-height: 60vh; overflow: auto; }
  li { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; gap: 12px; align-items: center; padding: 6px;
    margin: 0; border-radius: 6px; cursor: pointer; }
  li:hover { background: rgba(255, 255, 255, 0.06); }
  li.empty, li.error { display: block; padding: 12px 6px 4px; cursor: default; }
  li.empty:hover, li.error:hover { background: none; }
  .pic { width: 44px; height: 44px; border-radius: 4px; background: var(--surface); object-fit: cover; display: grid;
    place-items: center; color: var(--faint); font: 800 18px var(--display); }
  .pic.liked { background: linear-gradient(135deg, #3b2a6b, #1f5d64); color: rgba(255, 255, 255, 0.85); }
  .pic svg { width: 22px; height: 22px; fill: var(--muted); }
  b { font: 500 15px var(--body); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .t { display: grid; gap: 2px; min-width: 0; }
  .sub { font-size: 13px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  li.has .sub { color: var(--fg); }
  .chev, .up svg { width: 20px; height: 20px; fill: none; stroke: var(--muted); stroke-width: 2.2; stroke-linecap: round;
    stroke-linejoin: round; }
  .up { display: flex; align-items: center; gap: 6px; width: 100%; min-height: 40px; padding: 4px 6px; margin: 0 0 4px;
    background: none; border: 0; border-radius: 6px; color: var(--fg); font: 700 15px var(--body); cursor: pointer; text-align: left; }
  .up:hover { background: rgba(255, 255, 255, 0.06); }
  .tick { width: 24px; height: 24px; border-radius: 50%; border: 2px solid rgba(255, 255, 255, 0.4); display: grid; place-items: center; }
  li.on .tick { background: var(--accent); border-color: var(--accent); }
  li.on .tick::after { content: ""; width: 6px; height: 11px; border: solid #111; border-width: 0 2px 2px 0; transform: translateY(-1px) rotate(45deg); }
</style>
