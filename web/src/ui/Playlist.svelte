<script lang="ts">
  // A playlist: its songs (To rate, Tracks, songs still downloading), stars, menus, dragging within stars, Sort by
  // sound, the star filter, Set to BPM, imports and Add a song, Recently deleted. Find music comes in milestone 3.
  import { onDestroy, onMount, tick } from "svelte";
  import { api, busy, cached, hearted, keep, type Playlist, type Track } from "../core/api";
  import { steady } from "../core/reconnect";
  import { tint, tintLiked } from "../core/colour";
  import { findSimilar, playlistModel } from "../core/library";
  import { go, route, upPath } from "../core/router";
  import { previewAt } from "../core/mix";
  import { clock, litLines } from "../core/sets";
  import { player } from "../app";
  import { ask, askText } from "./dialogs";
  import Feedback from "./Feedback.svelte";
  import Notices from "./Notices.svelte";
  import { pressable } from "./gestures";
  import { PAUSE, PLAY, SHUFFLE } from "./icons";
  import { editing, eqEdit, eightsEdit, menuAt, menuPoint, sheet, toast, transitionEdit, type MenuItem } from "./overlay";
  import { playlistItems } from "./playlistMenu";
  import TrackRow from "./TrackRow.svelte";
  import LikedSets from "./LikedSets.svelte";

  let { id }: { id: number } = $props();
  // svelte-ignore state_referenced_locally
  const model = playlistModel(id);
  const data = model.data;
  const error = model.error;
  const s = player.state;

  let sortOrder = $state<{title: string; ids: number[]} | null>(null);
  let drag = $state<{id: number; stars: number; ids: number[]} | null>(null);
  let found = $state<number | null>(null);
  let link = $state("");
  let deletedOpen = $state(false);
  let bpmTyping = $state<string | null>(null);
  let main: HTMLElement | undefined = $state();

  const p = $derived($data);
  $effect(() => { if (p) player.update(p); });
  // Back (the arrow and the phone's button): a saved DJ set to its folder's Liked sets (§21), the rest to Home.
  const up = $derived(p?.up ? `/playlist/${p.up}` : "/");
  $effect(() => { upPath.set(up); });
  onDestroy(() => upPath.set("/"));
  // §21: a set folder's Liked sets (its saved DJ sets and suggestions), and my set's Liked songs to add from.
  const likedSets = $derived(p?.kind === "likedsets");
  const locked = $derived(!!p?.locked);
  let adding = $state<number | null>(null);
  async function addFromLiked(t: Track) {
    adding = t.id;
    try { await api(`/api/playlists/${id}/mix-songs`, {track_id: t.id}); await model.load(true); }
    catch (e) { toast(`Couldn't add it: ${(e as Error).message}`); }
    adding = null;
  }
  // (before drawing, so a known colour is there at once; the ♥ / ♪ cover's own purple while it's shown)
  $effect.pre(() => { if (p && !p.image && (hearted(p) || likedSets)) tintLiked(); else void tint(p?.image ?? null); });
  $effect(() => { if (p) document.title = `${p.name} · Music Hunter`; });

  const mine = $derived($s.source?.kind === "playlist" && $s.source.pid === id && !$s.source.deleted && !$s.source.pool);
  // A song from my set's From Liked songs playing (thread #150): its id. (Play and the Songs then still start the set.)
  const poolOn = $derived($s.source?.pool && $s.source.pid === id ? $s.track?.id ?? null : null);
  // A DJ set (§20.11): a playlist with the set on top. While its own file plays, the songs playing are lit.
  const st = $derived(p?.kind === "set" ? p.set ?? null : null);
  const setOn = $derived(!!st && mine && !!$s.source?.set && $s.pos === 0);
  const lit = $derived(setOn && st ? litLines(st.lines, $s.t, st.overlap_s) : null);
  // Songs with their video known count as found while they wait to be downloaded (thread #126)
  const foundCount = $derived(st ? st.lines.filter((l) => l.status === "found" || (l.status === "pending" && l.known)).length : 0);
  const SOURCE: Record<string, string> = {pasted: "a pasted tracklist", chapters: "YouTube chapters", description: "the description",
                                          comment: "a comment"};
  const fromLine = $derived.by(() => {
    if (!st) return "";
    if (!st.tracklist || st.tracklist === "none") return st.lines.length ? "" : "No tracklist found: paste one from ⋯";
    const i = st.info;
    if (st.tracklist === "comment") return `From a comment${i.author ? ` by ${i.author}` : ""}${i.likes ? ` (${i.likes.toLocaleString()} likes)` : ""}`;
    return `From ${SOURCE[st.tracklist] ?? st.tracklist}`;
  });
  const isId = (x: string | null | undefined) => !x || /^(id|\?+)$/i.test(x.trim());
  function lineNote(l: NonNullable<typeof st>["lines"][number]): string {
    if (l.status === "pending") {
      if (!busy(p?.job)) return l.known ? "Found · not downloaded" : "Not looked for yet";
      return !l.known ? "Finding…" : p?.job?.progress?.position === l.position ? "Downloading now" : "Found · waiting to download";
    }
    const missing = l.reason?.includes("SoundCloud") ? "on YouTube Music or SoundCloud" : "on YouTube Music";
    if (l.shazam && l.status === "not_found" && l.reason?.startsWith("not on")) return `Named by Shazam · not ${missing}`;
    if (l.status === "id") return l.unreleased ? "Unreleased" : "Unreleased or unknown";
    if (l.status === "not_found" && l.unreleased) return "Unreleased";
    if (l.status === "not_found") return l.reason?.startsWith("not on") ? `Not ${missing}` : (l.reason ?? "Not found");
    return "Removed from the set";
  }
  function playSet(at?: number) {                    // (no time: from where I was last, thread #128)
    if (!p || !st?.track_id) return;
    if (setOn && at == null) return player.toggle();
    player.playSet(p, at);
  }
  // One of my own sets (§20.15): its songs in my order, each mixing into the next (a transition row between them).
  const mixed = $derived(p?.kind === "mix");
  const mixList = $derived.by(() => {
    if (!p || !mixed) return [];
    if (!drag) return p.tracks;
    const at = new Map(drag.ids.map((x, i) => [x, i]));
    return [...p.tracks].sort((a, b) => (at.get(a.id) ?? 1e9) - (at.get(b.id) ?? 1e9));
  });
  // #112: a flagged overlap with another set, tapped: its shared songs are highlighted in the list.
  let sharedWith = $state<number | null>(null);
  const sharedIds = $derived(new Set(p?.uniqueness?.overlaps.find((o) => o.id === sharedWith)?.tracks ?? []));
  const transitionAfter = (t: Track) => p?.mix?.transitions.find((x) => x.a === t.id);
  function transitionLabel(t: Track): string {
    const tr = transitionAfter(t);
    if (!tr) return "";
    if (!tr.ok) return tr.reason === "grid" ? "Waiting for the beat grid" : "No audio";
    return `${tr.bars} bars · ${tr.saved ? "saved" : "auto"}`;
  }
  // A transition's ▶: the set from 4 bars before it, so it's heard straight away (whatever's playing jumps there).
  function hearTransition(a: number) {
    const tr = p?.mix?.transitions.find((x) => x.a === a);
    if (!p || !tr?.ok) return;
    player.playMix(p, {first: a, at: previewAt(tr, p.mix?.preview_bars ?? 4)});
  }
  const finding = $derived($s.source?.kind === "find" && $s.source.pid === id);
  const passes = (t: Track) => !p?.min_stars || (t.stars || 0) >= p.min_stars;
  const ready = $derived(p ? p.tracks.filter((t) => t.audio) : []);
  const waiting = $derived(p ? p.tracks.filter((t) => !t.audio) : []);
  const toRate = $derived(ready.filter((t) => t.status === "added"));
  const tracks = $derived.by(() => {
    const list = ready.filter((t) => t.status !== "added");
    if (!drag) return list;
    // While a song is dragged: its stars' songs in the order being dragged into.
    const d = drag, group = new Map(list.filter((t) => (t.stars ?? 0) === d.stars).map((t) => [t.id, t]));
    let k = 0;
    return list.map((t) => ((t.stars ?? 0) === d.stars ? group.get(d.ids[k++])! : t));
  });
  const sorted = $derived.by(() => {
    if (!sortOrder || !p) return null;
    const at = new Map(sortOrder.ids.map((x, i) => [x, i]));
    return [...p.tracks].sort((a, b) => (at.get(a.id) ?? 1e9) - (at.get(b.id) ?? 1e9));
  });
  const total = $derived(p ? p.tracks.reduce((a, t) => a + (t.duration_s || 0), 0) : 0);
  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const length = (secs: number) => {
    const m = Math.round(secs / 60);
    return m >= 60 ? `${Math.floor(m / 60)} hr ${m % 60} min` : `${m} min`;
  };

  // --- loading, and work started elsewhere ---------------------------------------------------------------------
  let stopWatch = () => {};
  onMount(() => {
    document.body.classList.add("glow");              // the glow behind the header, in the cover's colour
    void model.load().then(() => findSong());
    void loadFind();
    stopWatch = model.watch();
    const stop = pressable(main!, {
      pick: (el) => (el.closest(".stars, .more, .menu") ? null : el.closest("li[data-row]")),
      canDrag: (li) => !!li.closest("ol.tracks") && !sortOrder && !!li.dataset.row && !p?.locked,
      menu: (li, x, y) => { const t = byId(Number(li.dataset.row)); if (t) menuPoint(x, y, trackItems(t)); },
      start: (li) => {
        const sid = Number(li.dataset.row), stars = Number(li.dataset.stars);
        drag = p?.kind === "mix" ? {id: sid, stars: -1, ids: p.tracks.map((t) => t.id)}   // (a set: any order)
          : {id: sid, stars, ids: tracks.filter((t) => (t.stars ?? 0) === stars).map((t) => t.id)};
      },
      move: (x, y) => {
        if (!drag) return;
        const over = (document.elementFromPoint(x, y) as HTMLElement | null)?.closest("ol.tracks li[data-row]") as HTMLElement | null;
        if (!over || Number(over.dataset.row) === drag.id || (drag.stars >= 0 && Number(over.dataset.stars) !== drag.stars)) return;
        const r = over.getBoundingClientRect(), target = Number(over.dataset.row);
        const ids = drag.ids.filter((x) => x !== drag!.id);
        ids.splice(ids.indexOf(target) + (y > r.top + r.height / 2 ? 1 : 0), 0, drag.id);
        drag = {...drag, ids};
      },
      end: () => { const d = drag; drag = null; if (d) model.reorder(d.ids); },
      cancel: () => { drag = null; },
    });
    const clock = setInterval(() => { if (busy(p?.job)) now = Date.now(); }, 1000);
    return () => { stop(); clearInterval(clock); };
  });
  onDestroy(() => { left = true; stopWatch(); clearTimeout(findTimer); document.body.classList.remove("glow"); });

  const byId = (tid: number) => p?.tracks.find((t) => t.id === tid);
  $effect(() => { if ($route) void findSong(); });      // "Playing from …" while already here

  // "Playing from …" in the full view: the song's row, shown and lit up briefly (#38).
  async function findSong() {
    const want = Number(new URLSearchParams(location.search).get("track"));
    if (!want) return;
    history.replaceState(history.state, "", location.pathname);
    await tick();
    const row = main?.querySelector(`li[data-row="${want}"], li[data-pool="${want}"]`);
    if (!row) return;
    row.scrollIntoView({block: "center"});
    found = want;
    setTimeout(() => (found = null), 1500);
  }

  // A change that moves rows (a star): a row on screen, not the one moving, stays exactly where it was.
  async function keepView(except: number | null, change: () => void) {
    const ref = [...(main?.querySelectorAll<HTMLElement>("li[data-row]") ?? [])].find((r) => {
      if (Number(r.dataset.row) === except) return false;
      const b = r.getBoundingClientRect();
      return b.top >= 0 && b.bottom <= innerHeight;
    });
    const before = ref?.getBoundingClientRect().top ?? 0, rid = ref?.dataset.row;
    change();
    await tick();
    const now = rid && main?.querySelector(`li[data-row="${rid}"]`);
    if (now) window.scrollBy(0, now.getBoundingClientRect().top - before);
  }

  // --- playing ---------------------------------------------------------------------------------------------------
  function playAll() {
    if (!p) return;
    if (mine && $s.track) return player.toggle();
    if (st?.track_id) return player.playSet(p);       // a set: on from where I was last
    if (mixed) return player.playMix(p);              // my own set: in order, mixed
    player.play(p, {});
  }
  function shuffleAll() {
    if (!p) return;
    if (mine && $s.playing && !setOn) return player.setShuffle(!$s.shuffle);
    player.play(p, {shuffle: true});
  }
  function playRow(t: Track) {
    if (!p || !t.audio) return;
    if (player.isCurrent(id, t.id)) { if (!$s.playing) player.toggle(); return; }
    if (mixed) return player.playMix(p, {first: t.id});
    player.play(p, {first: t.id});
  }
  function playPooled(t: Track) {
    if (!p || !t.audio) return;
    if (player.isCurrentPool(id, t.id)) { if (!$s.playing) player.toggle(); return; }
    player.playPool(p, t.id);
  }
  function rowClick(e: MouseEvent) {
    if ((e.target as HTMLElement).closest(".stars, .more, .add-one")) return;
    const pooled = (e.target as HTMLElement).closest("[data-pool]") as HTMLElement | null;
    if (pooled) { const t = p?.liked_pool?.find((x) => x.id === Number(pooled.dataset.pool)); if (t) playPooled(t); return; }
    const hear = (e.target as HTMLElement).closest("[data-hear]") as HTMLElement | null;
    if (hear) { hearTransition(Number(hear.dataset.hear)); return; }
    const tr = (e.target as HTMLElement).closest("[data-trans]") as HTMLElement | null;
    if (tr) { const [a, b] = tr.dataset.trans!.split("-").map(Number); transitionEdit.set({pid: id, a, b}); return; }
    const at = (e.target as HTMLElement).closest("[data-at]") as HTMLElement | null;
    if (at) { playSet(Number(at.dataset.at)); return; }   // a set's time: the set from there
    const li = (e.target as HTMLElement).closest("li[data-row]") as HTMLElement | null;
    const t = li && byId(Number(li.dataset.row));
    if (t) playRow(t);
  }
  function setFilter(v: number) {
    model.setFilter(v);
  }

  // --- a song's options ----------------------------------------------------------------------------------------
  function trackItems(t: Track): MenuItem[] {
    const items: MenuItem[] = [
      {label: "Add to…", act: () => sheet.set({trackId: t.id, title: t.title, artist: t.artist, pid: id, folderId: p?.folder_id ?? null})},
      {label: "Add to queue", act: async () => {
        if (!t.audio) return;
        toast(await player.enqueue(t, id) === "find" ? "Find music is playing: it picks its own next track" : `Added to queue: ${t.title}`);
      }},
      {label: "Sort by sound like this", act: async () => {
        const order = await model.soundOrder(t.id);
        if (!order) return;
        sortOrder = {title: t.title, ids: order};
        player.setOrder(id, order);
        await tick();
        window.scrollTo({top: (main?.querySelector(".sortbar") as HTMLElement | null)?.offsetTop ?? 0, behavior: "smooth"});
      }},
      {label: "Find similar", act: async () => {
        try { go(`/playlist/${await findSimilar(t.id)}`); }
        catch (e) { model.error.set(`Couldn't make it: ${(e as Error).message}`); }
      }},
    ];
    if (t.art) items.push({label: "Use as playlist cover", act: () => model.coverFrom(t.id)});
    items.push({label: "EQ…", act: () => eqEdit.set({pid: id, trackId: t.id})});
    if (t.audio) items.push({label: "8 bars…", act: () => eightsEdit.set({pid: id, trackId: t.id})});
    items.push({label: "Play at … BPM", act: async () => {
      // (filled in with the tempo it plays at now: Set to BPM's, if that's on. Set left as it was changes nothing, and
      // Set to BPM's own number just follows Set to BPM: a song set to its own 132 stayed there under Set to 141.)
      const target = p?.tempo.on && p.tempo.target ? Math.round(p.tempo.target * 10) / 10 : null;
      const was = String(t.bpm_override || target || t.bpm_shown || "");
      const v = await askText(`Play "${t.title}" at`, {value: was, placeholder: "BPM", ok: "Set", inputmode: "decimal"});
      if (!v || v === was) return;
      await model.ownBpm(t.id, target != null && Number(v) === target ? null : Number(v));
    }});
    if (t.bpm_override) items.push({label: p?.tempo.on && p.tempo.target ? `Reset BPM (back to ${Math.round(p.tempo.target)})` : "Reset BPM",
                                    act: () => model.ownBpm(t.id, null)});
    if (!(mixed && locked)) items.push("hr", {label: mixed ? "Remove from this set" : "Remove from this playlist", danger: true,
                                              act: () => keepView(null, () => model.remove(t.id))});
    return items;
  }
  function clearSort() {
    sortOrder = null;
    player.setOrder(id, null);
  }

  // --- imports and Add a song ------------------------------------------------------------------------------------
  let now = $state(Date.now());
  let step = {name: "", at: 0};
  function stepLine(message: string | undefined, _now: number): string {
    if (!message || message === "Done" || message === "Reading Spotify") return "";
    const name = message.split(": ")[0];
    if (name !== step.name) step = {name, at: Date.now()};
    const secs = Math.floor((Date.now() - step.at) / 1000);
    return `${name} · ${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
  }
  function rowStatus(t: Track): string {
    const job = p?.job;
    if (!busy(job)) return "No audio";
    return (job!.progress?.message || "").startsWith(`${t.artist} – ${t.title}`) ? "now" : "Waiting to download";
  }
  const job = $derived(p?.job ?? null);
  const fails = $derived(job?.progress?.failures ?? []);
  const retryable = $derived(!!job && (job.kind === "import" || job.kind === "add" || job.kind === "set") && !busy(job)
    && (job.state === "failed" || fails.some((f) => /^(download|analysis) failed/.test(f.reason))));
  async function addSong(e: SubmitEvent) {
    e.preventDefault();
    // (Also said in a toast: the progress and any error show at the top, out of sight from the box below a long list.)
    const what = /\/playlist\//.test(link) ? "Importing the playlist…" : "Adding the song…";
    if (await model.addSong(link.trim())) { link = ""; toast(what); }
    else if (model.error.get()) toast(model.error.get());
  }

  // --- Recently deleted --------------------------------------------------------------------------------------------
  const ago = (stamp: string) => {
    const days = Math.floor((Date.now() - Date.parse(stamp.replace(" ", "T") + "Z")) / 864e5);
    return days ? `${days} day${days > 1 ? "s" : ""} ago` : "today";
  };
  async function forget(t: Track) {
    if (await ask(`Delete "${t.title}" for good?`, {detail: "It can't be restored.", ok: "Delete", danger: true})) model.deleteForever(t.id);
  }
  async function forgetAll() {
    const n = p?.deleted?.length ?? 0;
    if (n && await ask(`Delete all ${n} track${n > 1 ? "s" : ""} for good?`,
        {detail: "Everything in Recently deleted goes. It can't be restored.", ok: "Delete all", danger: true})) model.deleteAllForever();
  }
  function playDeleted(t: Track) {
    if (!p || !t.audio) return;
    if (player.isCurrentDeleted(id, t.id)) { if (!$s.playing) player.toggle(); return; }
    player.playDeleted(p, t.id);
  }

  // --- Find music: its picks play in the bar; tapping it again (or Play, Shuffle, a song) goes back to the playlist ---
  interface FindState { state: "none" | "preparing" | "ready" | "error"; playable?: number; early_start?: number;
                        message?: string; seeds: number; starred: number; }
  // Shown as last seen at once (the button flickered into colour once its state arrived), then refreshed.
  // svelte-ignore state_referenced_locally
  let find = $state<FindState | null>(cached<FindState>(`next:find:${id}`));
  let findTimer: ReturnType<typeof setTimeout> | undefined;
  let left = false;                                 // (off the screen: no more looking)
  async function loadFind() {
    try { find = await steady(() => api<FindState>(`/api/playlists/${id}/find`)); }
    catch {
      clearTimeout(findTimer);
      if (!left && find?.state === "preparing") findTimer = setTimeout(loadFind, 5000);
      return;
    }
    keep(`next:find:${id}`, find);
    clearTimeout(findTimer);
    if (!left && find.state === "preparing") findTimer = setTimeout(loadFind, 3000);
  }
  async function findMusic() {
    if (!p) return;
    if (!find) await loadFind();                    // (tapped before its state had loaded: it did nothing, #88)
    if (!find) return;
    if (find.state === "ready") {
      // Loaded but paused (the app reopening on Find music's pick): it plays; playing: back to the playlist.
      if (finding && !$s.playing) player.toggle();
      else if (finding) player.leaveFind();
      else player.startFind(p);
      return;
    }
    if (find.state === "none" && !await ask(`Find music for "${p.name}"?`, {ok: "Find music",
        detail: `New tracks are found from your ${find.seeds} ${find.starred ? "starred " : ""}track${find.seeds > 1 ? "s" : ""}, `
          + `downloaded and analysed: a few minutes before the first ${find.early_start ?? 20} are ready; the rest keep coming in the background.`})) return;
    try { await api(`/api/playlists/${id}/find`, {}); } catch (e) { model.error.set(`Couldn't start Find music: ${(e as Error).message}`); }
    void loadFind();
  }
  const findPct = $derived(find?.state === "preparing" && find.early_start ? Math.min(100, Math.round(100 * (find.playable ?? 0) / find.early_start)) : 0);
</script>

<main bind:this={main}>
  <Notices />
  {#if p}
    <section class="head">
      <button class="backlink" aria-label="Back" onclick={() => go(up)}>‹</button>
      <div class="cover" class:liked={hearted(p) || likedSets}>{#if p.image}<img src={p.image} alt="">{:else if hearted(p)}♥{:else if likedSets}♪{:else}{p.name.slice(0, 1).toUpperCase()}{/if}</div>
      <div class="head-text">
        {#if p.set_folder}<div class="kicker">{p.set_folder.name}</div>{/if}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
        <h1 onclick={() => { if (p.kind !== "liked" && !likedSets) editing.set({pid: id, name: p.name, description: p.description ?? ""}); }}>{p.name}</h1>
        {#if p.description}
          <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
          <p class="desc" onclick={() => editing.set({pid: id, name: p.name, description: p.description ?? ""})}>{p.description}</p>
        {/if}
        {#if mixed}
          <div class="meta">{[p.set_folder ? "" : "My set", plural(p.tracks.length, "song"), length(total), p.tempo?.on && p.tempo.target ? `${Math.round(p.tempo.target)} BPM` : "", p.uniqueness ? `${p.uniqueness.unique_pct}% unique` : "", locked ? "🔒 Locked" : ""].filter(Boolean).join(" · ")}</div>
          {#each p.uniqueness?.overlaps ?? [] as o (o.id)}
            <button class="overlap" class:on={sharedWith === o.id} onclick={() => (sharedWith = sharedWith === o.id ? null : o.id)}
                    title="Show the songs they share"><i></i>{o.pct}% the same as {o.name} · {plural(o.shared, "song")}</button>
          {/each}
        {:else if likedSets}
          <div class="meta">{plural(p.djsets?.length ?? 0, "set")}</div>
        {:else if st}
          <div class="meta">{["Set", st.duration_s ? length(st.duration_s) : "", st.lines.length ? `${foundCount} of ${plural(st.lines.length, "song")} found` : ""].filter(Boolean).join(" · ")}</div>
        {:else}
          <div class="meta">{[plural(p.tracks.length, "track"), length(total), p.tempo?.target ? `${Math.round(p.tempo.target)} BPM` : ""].filter(Boolean).join(" · ")}</div>
        {/if}
      </div>
    </section>

    {#if likedSets}
      <LikedSets {p} onchange={() => model.load(true)} />
    {:else}
    <section class="actions">
      <button class="play-big" aria-label={mine && $s.playing ? "Pause" : "Play"} onclick={playAll}>
        <svg viewBox="0 0 24 24"><path d={mine && $s.playing ? PAUSE : PLAY}/></svg></button>
      {#if !mixed}
      <button class="icon-btn" class:on={mine && $s.playing && $s.shuffle} aria-label="Shuffle" aria-pressed={mine && $s.shuffle} onclick={shuffleAll}>
        <svg viewBox="0 0 24 24"><path d={SHUFFLE}/></svg></button>
      {/if}
      {#if !st && !mixed}
      <button class="find" class:ready={find?.state === "ready"} class:on={finding} disabled={find?.state === "preparing" || (find?.state === "none" && !find.seeds)}
              title={find?.state === "none" && !find.seeds ? "Add a song first" : ""} onclick={findMusic}>
        {find?.state === "preparing" ? "Preparing…" : find?.state === "error" ? "Try again" : "Find music"}</button>
      {/if}
      {#if !mixed}
      <select class="filter" aria-label="Play only tracks with at least" value={String(p.min_stars || 0)}
              onchange={(e) => setFilter(Number(e.currentTarget.value))}>
        <option value="0">All tracks</option><option value="1">★ 1+</option><option value="2">★ 2+</option>
        <option value="3">★ 3+</option><option value="4">★ 4+</option><option value="5">★ 5</option>
      </select>
      {/if}
      <button class="icon-btn" aria-label="More for this playlist" onclick={(e) => menuAt(e.currentTarget, playlistItems(p), false)}>
        <svg viewBox="0 0 24 24"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg></button>
    </section>

    {#if !st}
    <section class="tempo" aria-label="Tempo">
      <label><input type="checkbox" checked={p.tempo.on} onchange={(e) => model.saveTempo({on: e.currentTarget.checked})}> Set to</label>
      <!-- (not overwritten while I'm typing in it: a refresh arriving then put the old number back, #122) -->
      <label><input type="number" min="60" max="200" step="0.5" inputmode="decimal" aria-label="Target BPM"
             value={bpmTyping ?? p.tempo.target} onfocus={(e) => (bpmTyping = e.currentTarget.value)}
             oninput={(e) => (bpmTyping = e.currentTarget.value)}
             onblur={() => (bpmTyping = null)}
             onkeydown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
             onchange={(e) => { const raw = e.currentTarget.value.trim(), v = Number(raw);
               if (!raw) void model.saveTempo({bpm: null}); else if (v >= 60 && v <= 200) void model.saveTempo({bpm: v}); }}> BPM</label>
    </section>
    {/if}
    {/if}

    {#if find?.state === "preparing"}
      <section class="box">
        <div class="label">Finding music · {find.playable} of {find.early_start} tracks ready to start</div>
        <div class="bar live" role="progressbar" aria-valuenow={findPct} aria-valuemin={0} aria-valuemax={100}><i style:width={`${findPct}%`}></i></div>
        {#if find.message}<div class="meta">{find.message}</div>{/if}
      </section>
    {:else if find?.state === "error"}
      <section class="box"><div class="error">Find music stopped: {find.message}</div></section>
    {/if}

    {#if job && busy(job)}
      {@const pr = job.progress ?? {}}
      {@const pct = pr.total ? Math.round(100 * (pr.done ?? 0) / pr.total) : 0}
      <section class="box">
        <div class="label">{job.kind === "set"
          ? (job.state === "queued" ? (st?.lines.length ? "Waiting for other downloads to finish" : "Waiting to read the set")
            : pr.total ? `${pr.known ? "Downloading" : "Finding"} songs ${pr.done ?? 0} of ${pr.total}` : "Reading the set")
          : job.state === "queued" ? "Waiting to import" : `Importing ${pr.done ?? 0} of ${pr.total || "?"}`}</div>
        <div class="bar live" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}><i style:width={`${pct}%`}></i></div>
        <div class="meta">{stepLine(pr.message, now)}</div>
      </section>
    {/if}

    {#if $error}<div class="error">{$error}</div>{/if}

    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    {#if !likedSets}
    <div class="lists" onclick={rowClick}>
      {#if st}
        <section class="set-row" class:on={setOn}>
          <button class="play-big set-play" aria-label={setOn && $s.playing ? "Pause the set" : "Play the set"}
                  disabled={!st.track_id} onclick={() => playSet()}>
            <svg viewBox="0 0 24 24"><path d={setOn && $s.playing ? PAUSE : PLAY}/></svg></button>
          <div class="t">
            <b>{st.title ?? p.name}</b>
            <span>{[st.channel, st.duration_s ? clock(st.duration_s) : ""].filter(Boolean).join(" · ")}</span>
            <span class="sub">{#if !st.track_id}{busy(job) ? "Downloading the set…" : "The set's audio isn't here"}{:else if setOn}{clock($s.t)} of {clock(st.duration_s ?? $s.d)}{:else}{fromLine}{/if}</span>
          </div>
          <a class="out" href={st.url} target="_blank" rel="noopener">{({mixcloud: "Mixcloud", soundcloud: "SoundCloud", youtube: "YouTube"})[st.source] ?? "YouTube"} ↗</a>
        </section>
        {#if st.lines.length}
          <section>
            <h2>Tracklist <span class="meta">{setOn ? fromLine : `${foundCount} of ${plural(st.lines.length, "song")} found`}</span></h2>
            <ol class="setlist">
              {#each st.lines as l (l.position)}
                {@const t = l.track_id != null ? byId(l.track_id) : undefined}
                {@const time = {at: l.start_s != null && st.track_id ? l.start_s : null, label: l.start_s != null ? clock(l.start_s) : "", estimated: l.estimated}}
                {#if t}
                  <TrackRow {t} {time} heard={l.heard} dim={!!lit && !lit.has(l.position)}
                            playing={(mine && !setOn && $s.track?.id === t.id) || (!!lit && lit.has(l.position))}
                            filtered={!passes(t)} found={found === t.id}
                            onstar={(n) => model.setStars(t.id, n)} onmore={(el) => menuAt(el, trackItems(t))} />
                {:else}
                  <li class="line" class:dim={!!lit && !lit.has(l.position)} class:lit={!!lit && lit.has(l.position)}>
                    <span class="time" class:est={l.estimated} data-at={time.at ?? undefined}>{time.label}</span>
                    <span class="art">{l.status === "id" ? "ID" : "?"}</span>
                    <div class="t"><b>{isId(l.title) ? (l.status === "id" ? "ID" : l.raw) : l.title}</b><span>{isId(l.artist) ? "" : l.artist}</span>
                      <span class="sub">{lineNote(l)}{#if l.suggestion} · sounds like {l.suggestion.artist} – {l.suggestion.title}{/if}</span></div>
                  </li>
                {/if}
              {/each}
            </ol>
          </section>
        {:else if !busy(job)}
          <p class="meta">No tracklist found for this set. Copy one (e.g. from 1001Tracklists) and paste it from ⋯ → Paste tracklist.</p>
        {/if}
      {:else if mixed}
        <section>
          <h2>Songs {#if p.tracks.length}<span class="meta">{plural(p.tracks.length, "song")}</span>{/if}</h2>
          <ol class="tracks mixlist">
            {#each mixList as t, i (t.id)}
              <TrackRow {t} playing={(mine && $s.track?.id === t.id) || poolOn === t.id} found={found === t.id} dragging={drag?.id === t.id}
                        marked={sharedIds.has(t.id)}
                        onstar={(n) => model.setStars(t.id, n)} onmore={(el) => menuAt(el, trackItems(t))} />
              {#if i + 1 < mixList.length && !drag}
                {@const tr = transitionAfter(t)}
                <li class="trans" class:wait={!tr?.ok}>
                  <button data-trans={`${t.id}-${mixList[i + 1].id}`} aria-label={`Transition into ${mixList[i + 1].title}`}>
                    <svg viewBox="0 0 24 24"><path d="M7 4v10.2l-2.6-2.6L3 13l5 5 5-5-1.4-1.4L9 14.2V4zm10 16V9.8l2.6 2.6L21 11l-5-5-5 5 1.4 1.4L15 9.8V20z"/></svg>
                    {transitionLabel(t)}</button>
                  {#if tr?.ok}
                    <button class="hear" data-hear={t.id} aria-label={`Hear the transition into ${mixList[i + 1].title}`}>
                      <svg viewBox="0 0 24 24"><path d={PLAY}/></svg></button>
                  {/if}
                </li>
              {/if}
            {:else}
              <li class="empty meta">No songs yet. {p.liked_pool?.length ? "Add them from Liked songs below, or" : "Add them"} from any playlist: a song's ⋯ → Add to…, or a playlist's ⋯ → Add all songs to…</li>
            {/each}
          </ol>
        </section>
        {#if p.liked_pool?.length}
          <section class="from-liked">
            <h2>From Liked songs <span class="meta">{plural(p.liked_pool.length, "song")}</span></h2>
            <ol>
              {#each p.liked_pool as t (t.id)}
                <li class="pool-row" data-pool={t.id} class:playing={poolOn === t.id} class:found={found === t.id} class:unavailable={!t.audio}>
                  {#if t.art}<img class="art" src={t.art} alt="" loading="lazy">{:else}<span class="art">♪</span>{/if}
                  <div class="t"><b>{t.title}</b><span>{t.artist}</span>
                    <span class="sub">{t.stars ? "★".repeat(t.stars) + " • " : ""}{t.bpm_shown ? `${t.bpm_shown} BPM` : ""}{#if t.in_sets}{t.bpm_shown ? " • " : ""}<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions --><span
                      class="in-sets" title={`In ${t.in_sets.names.join(", ")}`}
                      onclick={(e) => { e.stopPropagation(); toast(`In ${t.in_sets!.names.join(", ")}`); }}>{#if t.in_sets.over}<i></i>{/if}in {plural(t.in_sets.count, "other set")}</span>{/if}</span></div>
                  <button class="add-one" aria-label={`Add ${t.title} to this set`} disabled={adding === t.id}
                          onclick={() => addFromLiked(t)}>+</button>
                </li>
              {/each}
            </ol>
          </section>
        {/if}
      {:else if sorted}
        <div class="sortbar"><span>Sorted by sound like <b>{sortOrder?.title}</b></span>
          <button class="link" onclick={clearSort}>Back to normal order</button></div>
        <section>
          <h2>Tracks <span class="meta">{plural(sorted.length, "track")}</span></h2>
          <ol>
            {#each sorted as t (t.id)}
              <TrackRow {t} playing={mine && $s.track?.id === t.id} filtered={!passes(t)} found={found === t.id}
                        onstar={(n) => keepView(t.id, () => model.setStars(t.id, n))} onmore={(el) => menuAt(el, trackItems(t))} />
            {/each}
          </ol>
        </section>
      {:else}
        {#if toRate.length}
          <section>
            <h2>To rate <span class="meta">{plural(toRate.length, "track")}</span></h2>
            <ol>
              {#each toRate as t (t.id)}
                <TrackRow {t} playing={mine && $s.track?.id === t.id} filtered={!passes(t)} found={found === t.id}
                          onstar={(n) => keepView(t.id, () => model.setStars(t.id, n))} onmore={(el) => menuAt(el, trackItems(t))} />
              {/each}
            </ol>
          </section>
        {/if}
        <section>
          <h2>Tracks {#if tracks.length}<span class="meta">{plural(tracks.length, "track")}</span>{/if}</h2>
          <ol class="tracks">
            {#each tracks as t (t.id)}
              <TrackRow {t} playing={mine && $s.track?.id === t.id} filtered={!passes(t)} found={found === t.id} dragging={drag?.id === t.id}
                        onstar={(n) => keepView(t.id, () => model.setStars(t.id, n))} onmore={(el) => menuAt(el, trackItems(t))} />
            {:else}
              <li class="empty">No tracks yet.</li>
            {/each}
          </ol>
        </section>
        {#if waiting.length}
          <section>
            <h2>{busy(job) ? "Downloading" : "No audio"} <span class="meta">{plural(waiting.length, "track")}</span></h2>
            <ol>
              {#each waiting as t (t.id)}
                <TrackRow {t} status={rowStatus(t)} found={found === t.id}
                          onstar={(n) => keepView(t.id, () => model.setStars(t.id, n))} onmore={(el) => menuAt(el, trackItems(t))} />
              {/each}
            </ol>
          </section>
        {/if}
      {/if}
    </div>
    {/if}

    {#if !st && !mixed && !likedSets}
    <form class="add-song" onsubmit={addSong}>
      <input type="url" bind:value={link} placeholder="Spotify song or playlist, YouTube, SoundCloud link" aria-label="Song or Spotify playlist link" required>
      <button class="btn" type="submit">Add</button>
    </form>
    {/if}

    {#if fails.length || job?.state === "failed"}
      <section class="job">
        {#if job?.state === "failed"}<div class="error">{st ? "Reading the set stopped" : "Import stopped"}: {job.error}</div>{/if}
        {#if fails.length && !st}
          <details class="failures"><summary>{plural(fails.length, "track")} couldn't be imported</summary>
            <ul>{#each fails as f, i (i)}<li>{f.artist} – {f.title}: {f.reason}</li>{/each}</ul></details>
        {/if}
        {#if retryable}<button class="btn" onclick={() => model.retry()}>Try again</button>{/if}
      </section>
    {/if}

    {#if p.deleted?.length}
      <!-- Opening it shows the list from its top (feedback #121: the page ended up at its bottom). -->
      <details class="failures deleted" bind:open={deletedOpen}
               ontoggle={(e) => { const el = e.currentTarget; if (el.open) requestAnimationFrame(() => {
                 window.scrollTo({top: el.getBoundingClientRect().top + scrollY - 12, behavior: "smooth"}); }); }}>
        <summary>Recently deleted ({p.deleted.length})</summary>
        <div class="del-all"><button class="btn danger" onclick={forgetAll}>Delete all</button></div>
        <ol>
          {#each p.deleted as t (t.id)}
            <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
            <li class:playing={player.isCurrentDeleted(id, t.id) && !!$s.track} class:unavailable={!t.audio}
                onclick={(e) => { if (!(e.target as HTMLElement).closest(".acts")) playDeleted(t); }}>
              {#if t.art}<img class="art" src={t.art} alt="" loading="lazy">{:else}<span class="art"></span>{/if}
              <div class="t"><b>{t.title}</b><span>{t.artist}</span>
                <span class="sub">{t.stars ? "★".repeat(t.stars) + " • " : ""}{ago(t.deleted_at)}</span></div>
              <div class="acts"><button onclick={() => keepView(null, () => model.restore(t.id))}>Restore</button>
                <button style="color:var(--bad)" onclick={() => forget(t)}>Delete</button></div>
            </li>
          {/each}
        </ol>
      </details>
    {/if}

    <Feedback />
  {:else if $error}
    <p class="error">{$error}</p>
  {/if}
</main>

<style>
  main { overflow-anchor: none; }                    /* the page keeps its own place when rows move (keepView) */
  .head { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 22px; align-items: end; padding-top: 8px; position: relative; }
  .head .backlink { position: absolute; top: 8px; left: -54px; border: 0; cursor: pointer; }
  @media (max-width: 1440px) and (min-width: 601px) { .head { padding-left: 50px; } .head .backlink { left: 0; } }
  .cover { width: 200px; height: 200px; border-radius: 6px; background: var(--raised); display: grid; place-items: center;
    overflow: hidden; font: 800 64px var(--display); color: var(--faint); box-shadow: 0 14px 40px rgba(0, 0, 0, 0.55); }
  .cover img { width: 100%; height: 100%; object-fit: cover; }
  h1 { font: 800 clamp(30px, 6vw, 56px)/1.05 var(--display); letter-spacing: -0.03em; margin: 0 0 8px; overflow-wrap: anywhere; cursor: text; }
  .desc { margin: 0 0 8px; color: var(--muted); font-size: 14px; line-height: 1.45; max-width: 60ch; white-space: pre-line; cursor: text; }
  .head .meta { font-size: 14px; color: var(--fg); opacity: .85; }
  .kicker { font: 600 12px var(--body); text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin-bottom: 4px; }
  .cover.liked { background: linear-gradient(135deg, #3b2a6b, #1f5d64); color: rgba(255, 255, 255, 0.85); }
  .from-liked .pool-row { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; gap: 12px; align-items: center;
    padding: 6px 8px; margin-inline: -8px; border-radius: 6px; cursor: pointer; }
  .from-liked .pool-row.playing .t b { color: var(--accent); }
  .from-liked .pool-row.found { background: var(--accent-soft); }
  @media (hover: hover) { .from-liked .pool-row:not(.unavailable):hover { background: rgba(255, 255, 255, 0.07); } }
  .from-liked .art { width: 44px; height: 44px; border-radius: 4px; background: var(--raised); object-fit: cover; display: grid;
    place-items: center; color: var(--faint); }
  .from-liked .t { display: grid; min-width: 0; }
  .from-liked .t b { font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .from-liked .t span { color: var(--muted); font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .from-liked .t .sub { color: var(--faint); font-size: 12px; }
  .from-liked .unavailable { opacity: .45; cursor: default; }
  .from-liked .t .sub .in-sets { display: inline; color: var(--muted); font-size: inherit; white-space: nowrap; }
  .in-sets i, .overlap i { display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: #d9a441;
    margin-right: 5px; vertical-align: 1px; }
  .overlap { display: block; border: 0; background: none; padding: 2px 0; margin-top: 4px; color: var(--muted);
    font: 13px var(--body); cursor: pointer; text-align: left; }
  .overlap:hover, .overlap.on { color: var(--fg); }
  .add-one { width: 34px; height: 34px; border-radius: 50%; border: 1px solid rgba(255, 255, 255, 0.35); background: none;
    color: var(--fg); font: 400 22px/1 var(--body); cursor: pointer; }
  .add-one:hover:not(:disabled) { border-color: var(--fg); }
  .add-one:disabled { opacity: .4; }
  .actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .actions .play-big { width: 44px; height: 44px; }
  .actions .play-big svg { width: 20px; height: 20px; }
  .filter { appearance: none; -webkit-appearance: none; border-radius: 999px; padding: 7px 14px; font: 600 13px var(--body);
    border: 0; cursor: pointer; background: var(--accent-soft); color: var(--accent); }
  .find { border: 0; border-radius: 999px; background: rgba(255, 255, 255, 0.07); padding: 7px 14px; font: 600 13px var(--body); color: var(--fg); }
  .find:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
  .find:disabled { opacity: .4; cursor: default; }
  .find.ready { background: var(--accent-soft); color: var(--accent); }
  .find.ready.on { background: var(--accent); color: #111; }       /* Find music playing in the bar */
  .tempo { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; font-size: 14px; color: var(--muted); }
  .tempo label { display: inline-flex; gap: 8px; align-items: center; cursor: pointer; }
  .tempo input[type=checkbox] { width: 16px; height: 16px; margin: 0; }
  .tempo input[type=number] { width: 72px; padding: 5px 8px; }
  .box, .job { display: grid; gap: 10px; justify-items: stretch; }
  .job { justify-items: start; }
  .lists { display: grid; gap: 24px; }
  .sortbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; padding: 10px 14px; border-radius: var(--radius);
    background: var(--accent-soft); font-size: 14px; }
  .sortbar b { color: var(--accent); }
  h2 { font: 700 20px/1.2 var(--display); margin: 0 0 8px; letter-spacing: -0.01em; }
  h2 .meta { font-weight: 400; margin-left: 8px; }
  ol { list-style: none; margin: 0; padding: 0; display: grid; }
  .empty { display: block; }
  .add-song { display: flex; gap: 8px; }
  .mixlist li.trans { display: flex; padding: 0 0 0 64px; margin: -2px 0; }
  .mixlist li.trans button { display: inline-flex; align-items: center; gap: 6px; border: 0; background: none; cursor: pointer;
    font: 600 12px var(--body); color: var(--muted); padding: 4px 10px; border-radius: 999px; }
  .mixlist li.trans button:hover { background: rgba(255, 255, 255, 0.07); color: var(--fg); }
  .mixlist li.trans svg { width: 14px; height: 14px; fill: currentColor; }
  .mixlist li.trans.wait button { color: var(--faint); }
  .mixlist li.trans { align-items: center; gap: 2px; }
  .mixlist li.trans button.hear { padding: 4px; width: 26px; height: 26px; justify-content: center; color: var(--accent); }
  .mixlist li.trans button.hear svg { width: 14px; height: 14px; }
  @media (max-width: 600px) { .mixlist li.trans { padding-left: 54px; } }
  .set-row { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 14px; align-items: center;
    padding: 12px 14px; border-radius: var(--radius); background: rgba(255, 255, 255, 0.05); }
  .set-row.on { background: var(--accent-soft); }
  .set-row .set-play { width: 48px; height: 48px; }
  .set-row .set-play:disabled { opacity: .4; }
  .set-row .t { display: grid; min-width: 0; }
  .set-row .t b { font: 700 16px/1.3 var(--display); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .set-row .t span { color: var(--muted); font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .set-row .t .sub { color: var(--faint); font-size: 12px; }
  .set-row .out { color: var(--muted); font-size: 13px; text-decoration: none; white-space: nowrap; }
  .set-row .out:hover { color: var(--fg); }
  .setlist li.line { display: grid; grid-template-columns: 52px 44px minmax(0, 1fr); gap: 12px; align-items: center;
    padding: 6px 8px; margin-inline: -8px; color: var(--faint); }
  .setlist li.line .art { width: 44px; height: 44px; border-radius: 4px; border: 1px dashed rgba(255, 255, 255, 0.18);
    display: grid; place-items: center; font: 600 12px var(--body); }
  .setlist li.line .t { display: grid; min-width: 0; }
  .setlist li.line .t b { color: var(--muted); font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .setlist li.line .t span { font-size: 13px; }
  .setlist li.line .t .sub { font-size: 12px; }
  .setlist li.line.dim { opacity: .38; }
  .setlist li.line.lit .t b { color: var(--fg); }
  .setlist .time { font: 600 12px var(--body); color: var(--muted); font-variant-numeric: tabular-nums; text-align: right; }
  .setlist .time[data-at] { cursor: pointer; }
  .setlist .time.est { font-style: italic; }
  @media (max-width: 600px) { .setlist li.line { grid-template-columns: 44px 40px minmax(0, 1fr); gap: 10px; } }
  .add-song input { flex: 1 1 auto; min-width: 0; border-radius: 999px; }
  .failures ul { margin: 8px 0 0; padding-left: 18px; }
  .deleted ol { margin-top: 8px; }
  .del-all { margin-top: 10px; }
  .del-all .btn { padding: 6px 14px; font-size: 13px; }
  .deleted li { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; gap: 12px; align-items: center;
    padding: 6px 8px; margin-inline: -8px; border-radius: 6px; cursor: pointer; color: var(--fg); font-size: 15px; }
  @media (hover: hover) { .deleted li:not(.unavailable):hover { background: rgba(255, 255, 255, 0.07); } }
  .deleted li.playing .t b { color: var(--accent); }
  .deleted li.unavailable { opacity: .45; cursor: default; }
  .deleted .art { width: 44px; height: 44px; border-radius: 4px; background: var(--raised); object-fit: cover; display: block; }
  .deleted .t .sub { color: var(--faint); font-size: 12px; }
  .deleted .acts { display: flex; gap: 6px; }
  .deleted .acts button { padding: 6px 12px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.28);
    background: none; font: 600 12px var(--body); color: var(--fg); }
  @media (max-width: 600px) {
    .head { grid-template-columns: 1fr; justify-items: center; gap: 18px; }
    .head .backlink { left: 0; }
    .head-text { justify-self: stretch; }
    .cover { width: min(62vw, 240px); height: min(62vw, 240px); }
    h1 { font-size: clamp(26px, 8vw, 34px); }
  }
</style>
