// A playlist's options: the same from its ⋯ on its own screen and from Home (right-click, or hold and let go).
import { api, cached, keep, type Playlist } from "../core/api";
import { playlistModel, type PlaylistModel } from "../core/library";
import { go } from "../core/router";
import { ask, askLong, askText, pickPicture } from "./dialogs";
import { editing, menu, menuLive, toast, type MenuItem, type MenuSpec } from "./overlay";

/** Playlists being deleted: Home leaves them out even if a view from before the deletion arrives. */
export const deleting = new Set<number>();

export function playlistItems(p: Playlist, after: () => void = () => {}, removed?: () => void): MenuItem[] {
  const m = playlistModel(p.id);
  const sub = (items: MenuItem[]) => {
    const at = menu.get();
    if (at) menu.set({...at, items, key: undefined} as MenuSpec);
  };
  if (p.kind === "set" || p.kind === "mix") return setItems(p, m, after, removed);
  if (p.kind === "liked" || p.kind === "likedsets") return likedItems(p, m, after);
  const items: MenuItem[] = [
    {label: "Edit details", act: () => editing.set({pid: p.id, name: p.name, description: p.description ?? ""})},
    {label: p.image ? "Change picture" : "Add picture", act: async () => {
      const f = await pickPicture();
      if (f) { await m.picture(f); after(); }
    }},
    {label: p.folder_id ? "Move to another folder" : "Move to folder", keep: true, act: () => sub(folderItems(p, m, after))},
  ];
  if (p.can_refresh) items.push({label: "Refresh from Spotify", act: async () => { await m.refresh(); after(); }});
  const app = typeof window !== "undefined" ? window.MHApp : undefined;
  if (app) {                                           // the phone app: the playlist kept on the phone, for offline
    let st: {on?: boolean; tracks?: number; stored?: number} = {};
    try { st = JSON.parse(app.offlineState(p.id)); } catch { /* off */ }
    const label = !st.on ? "Download" : (st.stored ?? 0) < (st.tracks ?? 0) ? "Downloading" : "Downloaded";
    items.push({label, off: !st.on, act: async () => {
      if (st.on && !await ask("Remove the downloads from this phone?", {detail: "It will still play while you're connected.", ok: "Remove"})) return;
      app.offlineSet(p.id, !st.on);
    }});
  }
  // Sync (#151): "Sync" while off; once on, how many songs the laptop has ("12/57 synced"), live while the menu is
  // open, then "Synced". Nothing about it on the playlist page itself.
  const syncId = `sync:${p.id}`;
  let sync = p.sync;
  showSync(syncId, sync);
  items.push({label: syncLabel(sync), off: !sync?.on, id: syncId, keep: true, act: async () => {
    const on = !sync?.on;
    sync = {...(sync ?? {tracks: 0, ready: 0}), on};
    showSync(syncId, sync);
    await m.setSync(on);
    after();
    if (on) watchSync(p.id, syncId, (s) => (sync = s));
  }});
  if (sync?.on) watchSync(p.id, syncId, (s) => (sync = s));
  items.push({label: "Results", act: () => go(`/playlist/${p.id}/results`)});
  if (p.others?.length) items.push({label: "Merge into…", keep: true, act: () => sub(mergeItems(p, m))});
  items.push("hr", {label: "Delete playlist", danger: true, act: async () => {
    if (!await ask(`Delete "${p.name}"?`, {ok: "Delete", danger: true, detail: "This can't be undone: the playlist, its stars, "
        + "its Find music and its Recently deleted list go, and songs in no other playlist lose their audio."})) return;
    deleting.add(p.id);                              // gone from Home at once (#115: it seemed not to work)
    removed?.();
    try { keep("next:playlists", (cached<{id: number}[]>("next:playlists") ?? []).filter((q) => q.id !== p.id)); } catch { /* */ }
    go("/");
    await m.remove_playlist();
    deleting.delete(p.id);
    after();
  }});
  return items;
}

/** A set folder's Liked songs and Liked sets (§21): made with the folder and going with it, so no rename, move or
 * delete; Liked songs keeps a playlist's picture, Download, Sync and Results. */
function likedItems(p: Playlist, m: PlaylistModel, after: () => void): MenuItem[] {
  const items: MenuItem[] = [{label: p.image ? "Change picture" : "Add picture", act: async () => {
    const f = await pickPicture();
    if (f) { await m.picture(f); after(); }
  }}];
  if (p.kind === "likedsets") return items;
  const app = typeof window !== "undefined" ? window.MHApp : undefined;
  if (app) {
    let st: {on?: boolean; tracks?: number; stored?: number} = {};
    try { st = JSON.parse(app.offlineState(p.id)); } catch { /* off */ }
    const label = !st.on ? "Download" : (st.stored ?? 0) < (st.tracks ?? 0) ? "Downloading" : "Downloaded";
    items.push({label, off: !st.on, act: async () => {
      if (st.on && !await ask("Remove the downloads from this phone?", {detail: "It will still play while you're connected.", ok: "Remove"})) return;
      app.offlineSet(p.id, !st.on);
    }});
  }
  const syncId = `sync:${p.id}`;
  let sync = p.sync;
  showSync(syncId, sync);
  items.push({label: syncLabel(sync), off: !sync?.on, id: syncId, keep: true, act: async () => {
    const on = !sync?.on;
    sync = {...(sync ?? {tracks: 0, ready: 0}), on};
    showSync(syncId, sync);
    await m.setSync(on);
    after();
    if (on) watchSync(p.id, syncId, (s) => (sync = s));
  }});
  if (sync?.on) watchSync(p.id, syncId, (s) => (sync = s));
  items.push({label: "Results", act: () => go(`/playlist/${p.id}/results`)});
  return items;
}

/** A DJ set's options (§20.11), and my own set's (§20.15): no Find music, Refresh or Merge; folders on the Sets tab. */
function setItems(p: Playlist, m: PlaylistModel, after: () => void, removed?: () => void): MenuItem[] {
  const sub = (items: MenuItem[]) => {
    const at = menu.get();
    if (at) menu.set({...at, items, key: undefined} as MenuSpec);
  };
  const dj = p.kind === "set";
  const items: MenuItem[] = !dj ? [] : [
    {label: "Paste tracklist", act: async () => {
      const text = await askLong("Paste tracklist", {ok: "Use this tracklist",
        detail: "Copy it from 1001Tracklists, MixesDB, a comment… One song per line, e.g. “12:34 Artist - Title”. "
          + "It replaces the tracklist; songs already found are kept.",
        placeholder: "0:00 Artist - Title\n4:12 Artist - Title\n…"});
      if (text && await m.pasteTracklist(text)) after();
    }},
    {label: "Find songs again", act: async () => { await m.retry(); after(); }},
  ];
  if (!dj) items.push({label: p.locked ? "Unlock set" : "Lock set (complete)", act: async () => {   // §21
    try { await api(`/api/playlists/${p.id}/lock`, {locked: !p.locked}, "PUT"); } catch (e) { toast((e as Error).message); }
    await m.load(true);
    after();
  }});
  items.push(
    {label: "Edit details", act: () => editing.set({pid: p.id, name: p.name, description: p.description ?? ""})},
    {label: p.image ? "Change picture" : "Add picture", act: async () => {
      const f = await pickPicture();
      if (f) { await m.picture(f); after(); }
    }},
    {label: p.folder_id ? "Move to another folder" : "Move to folder", keep: true, act: () => sub(folderItems(p, m, after))},
  );
  const app = typeof window !== "undefined" ? window.MHApp : undefined;
  if (app) {
    let st: {on?: boolean; tracks?: number; stored?: number} = {};
    try { st = JSON.parse(app.offlineState(p.id)); } catch { /* off */ }
    const label = !st.on ? "Download songs" : (st.stored ?? 0) < (st.tracks ?? 0) ? "Downloading" : "Downloaded";
    items.push({label, off: !st.on, act: async () => {
      if (st.on && !await ask("Remove the downloads from this phone?", {detail: "It will still play while you're connected.", ok: "Remove"})) return;
      app.offlineSet(p.id, !st.on);
    }});
  }
  const syncId = `sync:${p.id}`;
  let sync = p.sync;
  showSync(syncId, sync);
  items.push({label: syncLabel(sync), off: !sync?.on, id: syncId, keep: true, act: async () => {
    const on = !sync?.on;
    sync = {...(sync ?? {tracks: 0, ready: 0}), on};
    showSync(syncId, sync);
    await m.setSync(on);
    after();
    if (on) watchSync(p.id, syncId, (s) => (sync = s));
  }});
  items.push("hr", {label: "Delete set", danger: true, act: async () => {
    if (!await ask(`Delete "${p.name}"?`, {ok: "Delete", danger: true, detail: dj ? "This can't be undone: the set's audio, "
        + "its tracklist and stars go, and its songs in no other playlist lose their audio."
        : "This can't be undone: its order goes (transitions you saved stay for those songs), and songs in no playlist lose their audio."})) return;
    deleting.add(p.id);
    removed?.();
    try { keep("next:playlists", (cached<{id: number}[]>("next:playlists") ?? []).filter((q) => q.id !== p.id)); } catch { /* */ }
    go("/");
    await m.remove_playlist();
    deleting.delete(p.id);
    after();
  }});
  return items;
}

function folderItems(p: Playlist, m: PlaylistModel, after: () => void): MenuItem[] {
  const move = (id: number | null) => async () => { await m.setFolder(id); after(); };
  const tab = p.kind === "set" || p.kind === "mix" ? "sets" : "playlists";
  const sets = tab === "sets";
  return [
    {heading: "Move to folder"},
    ...(p.folders ?? []).map((f): MenuItem => ({label: `${f.id === p.folder_id ? "✓ " : ""}${f.name}`, act: move(f.id)})),
    {label: sets ? "New set folder…" : "New folder…", act: async () => {
      const name = await askText(sets ? "New set folder" : "New folder", {placeholder: "Folder name", ok: "Create"});
      if (!name) return;
      const r = await api<{folder_id: number}>("/api/folders", {name, tab});
      await move(r.folder_id)();
    }},
    ...(p.folder_id ? ["hr", {label: tab === "sets" ? "Move to Sets" : "Move to Playlists", act: move(null)}] as MenuItem[] : []),
  ];
}

function mergeItems(p: Playlist, m: PlaylistModel): MenuItem[] {
  return [
    {heading: "Merge into"},
    ...(p.others ?? []).map((o): MenuItem => ({label: o.name, act: async () => {
      if (!await ask(`Merge "${p.name}" into "${o.name}"?`, {ok: "Merge", danger: true,
          detail: `Its songs join "${o.name}" (a song in both keeps the higher stars), then "${p.name}" and its Find music are deleted.`})) return;
      if (await m.merge(o.id)) go(`/playlist/${o.id}`, true);
    }})),
  ];
}

/** The Sync option's label (#151): "Sync" while off; "12/57 synced" while the laptop is still catching up (the Pi's
 * own folder while the laptop's count is unknown), "Synced" once it has every song. */
export function syncLabel(s: Playlist["sync"] | null | undefined): string {
  if (!s?.on) return "Sync";
  const done = s.laptop ? s.laptop.done : s.ready;
  return done < s.tracks ? `${done}/${s.tracks} synced` : "Synced";
}

function showSync(id: string, s: Playlist["sync"] | null | undefined): void {
  menuLive.update((l) => ({...l, [id]: {label: syncLabel(s), off: !s?.on}}));
}

/** While the menu holding this Sync option is open: the Pi's count, every few seconds, until it reads Synced. */
let watching: ReturnType<typeof setTimeout> | undefined;
function watchSync(pid: number, id: string, seen: (s: Playlist["sync"]) => void): void {
  clearTimeout(watching);
  const open = () => !!menu.get()?.items.some((i) => typeof i === "object" && "id" in i && i.id === id);
  const tick = async () => {
    if (!open()) return;
    let s: Playlist["sync"] | undefined;
    try { s = await api<Playlist["sync"]>(`/api/playlists/${pid}/sync`); } catch { /* keep what's shown */ }
    if (!open()) return;
    if (s) { seen(s); showSync(id, s); }
    if (!s || (s.on && syncLabel(s) !== "Synced")) watching = setTimeout(tick, 3000);
  };
  watching = setTimeout(tick, 0);
}

/** Add to set… (§20.15): a song's menu item that opens the list of my own sets (and New set…). */
export function addToSetItem(t: {id: number; title: string}): MenuItem {
  return {label: "Add to set…", keep: true, act: async () => {
    const at = menu.get();
    type Summary = {id: number; name: string; kind?: string; locked?: number | boolean};
    const open = (q: Summary) => q.kind === "mix" && !q.locked;           // (a locked set takes no more songs, §21)
    let mixes = (cached<Summary[]>("next:playlists") ?? []).filter(open);
    try { mixes = (await api<Summary[]>("/api/playlists")).filter(open); }
    catch { /* what's kept */ }
    const add = (pid: number, name: string) => async () => {
      try {
        const r = await api<{added: boolean}>(`/api/playlists/${pid}/mix-songs`, {track_id: t.id});
        toast(r.added ? `Added to ${name}` : `Already in ${name}`);
        void playlistModel(pid).load(true);
      } catch (e) { toast(`Couldn't add it: ${(e as Error).message}`); }
    };
    const items: MenuItem[] = [
      {heading: "Add to set"},
      ...mixes.map((q): MenuItem => ({label: q.name, act: add(q.id, q.name)})),
      {label: "New set…", act: async () => {
        const name = await askText("New set", {placeholder: "Set name", ok: "Create", value: ""});
        if (!name) return;
        try {
          const r = await api<{playlist_id: number}>("/api/mixes", {name});
          await add(r.playlist_id, name)();
          window.dispatchEvent(new Event("mh:playlists"));
        } catch (e) { toast(`Couldn't create it: ${(e as Error).message}`); }
      }},
    ];
    if (at) menu.set({...at, items, key: undefined} as MenuSpec);
  }};
}
