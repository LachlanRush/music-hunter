"""How unique my sets are within their set folder (thread #112, feedback #162).

A "set" here is one of my own sets (kind 'mix') in a set folder (§21). Two flags, limits in config [uniqueness]:
- a song used in more than `max_sets` of the folder's sets is marked on its row (on a set's page and in Liked songs);
  a song that could be added (a set's "From Liked songs" list, Liked songs' To rate) is marked when it's already in
  `max_sets` of them, since adding it would cross the line;
- a set's "From Liked songs" list says for every song how many of the folder's other sets have it (nothing for none),
  and is ordered by that, fewest first, then as in Liked songs (thread #222);
- a set sharing `overlap_pct` or more of its songs with another set in the folder is flagged on its page, once it has
  more than `overlap_min_songs` songs.
Same song = the same library track, or the same song by name in any version (names.Song.same_song). The set's page
also shows how unique it is: the share of its songs in no other set of the folder.
"""

import sqlite3

from . import names
from .config import CONFIG


def _limits() -> dict:
    u = CONFIG.get("uniqueness", {})
    return {"max_sets": int(u.get("max_sets", 2)), "overlap_pct": float(u.get("overlap_pct", 0.20)),
            "overlap_min_songs": int(u.get("overlap_min_songs", 20))}


class _Songs:
    """One key per song: tracks with the same title and a shared artist are one song."""

    def __init__(self):
        self.by_track: dict[int, int] = {}
        self.by_title: dict[str, list[tuple[names.Song, int]]] = {}

    def key(self, track_id: int, artist: str, title: str) -> int:
        if track_id in self.by_track:
            return self.by_track[track_id]
        s = names.song(artist or "", title or "")
        k = next((key for other, key in self.by_title.get(s.title, []) if other.same_song(s)), None) if s.title else None
        if k is None:
            k = track_id
            self.by_title.setdefault(s.title, []).append((s, k))
        self.by_track[track_id] = k
        return k


def apply(conn: sqlite3.Connection, p, view: dict) -> None:
    """Adds `in_sets` to flagged rows of a playlist view (its tracks and, on a set, its liked_pool), and `uniqueness`
    to a set's view. Only for my sets and Liked songs in a set folder; anything else is left as it is."""
    if p["kind"] not in ("mix", "liked") or p["folder_id"] is None:
        return
    f = conn.execute("SELECT tab FROM folders WHERE id = ?", (p["folder_id"],)).fetchone()
    if not f or f["tab"] != "sets":
        return
    lim = _limits()
    sets = {r["id"]: r["name"] for r in conn.execute(
        "SELECT id, name FROM playlists WHERE folder_id = ? AND kind = 'mix' ORDER BY id", (p["folder_id"],))}
    songs = _Songs()
    holders: dict[int, set[int]] = {}
    in_set: dict[int, set[int]] = {sid: set() for sid in sets}
    for r in conn.execute("SELECT pt.playlist_id, t.id, t.artist, t.title FROM playlist_tracks pt"
                          " JOIN tracks t ON t.id = pt.track_id JOIN playlists q ON q.id = pt.playlist_id"
                          " WHERE q.folder_id = ? AND q.kind = 'mix' ORDER BY t.id", (p["folder_id"],)):
        k = songs.key(r["id"], r["artist"], r["title"])
        holders.setdefault(k, set()).add(r["playlist_id"])
        in_set[r["playlist_id"]].add(k)

    def mark(t: dict, candidate: bool) -> None:
        held = holders.get(songs.key(t["id"], t["artist"], t["title"]), set())
        n = len(held)
        if (n >= lim["max_sets"]) if candidate else (n > lim["max_sets"]):
            t["in_sets"] = {"count": n, "names": [sets[s] for s in sorted(held) if s != p["id"]]}

    for t in view.get("tracks", []):
        mark(t, candidate=p["kind"] == "liked" and t.get("status") == "added")
    if view.get("liked_pool"):
        for t in view["liked_pool"]:
            held = holders.get(songs.key(t["id"], t["artist"], t["title"]), set()) - {p["id"]}
            if held:
                t["in_sets"] = {"count": len(held), "names": [sets[s] for s in sorted(held)],
                                "over": len(held) >= lim["max_sets"]}
        view["liked_pool"].sort(key=lambda t: t["in_sets"]["count"] if "in_sets" in t else 0)   # stable

    if p["kind"] != "mix":
        return
    mine = in_set.get(p["id"], set())
    others = {s: ks for s, ks in in_set.items() if s != p["id"] and ks}
    if not mine or not others:
        return
    n = len(mine)
    unique = sum(1 for k in mine if len(holders[k]) == 1)
    overlaps = []
    if n > lim["overlap_min_songs"]:
        for s, ks in others.items():
            shared = mine & ks
            if shared and len(shared) / n >= lim["overlap_pct"]:
                ids = [t["id"] for t in view.get("tracks", []) if songs.key(t["id"], t["artist"], t["title"]) in shared]
                overlaps.append({"id": s, "name": sets[s], "shared": len(shared), "pct": round(100 * len(shared) / n),
                                 "tracks": ids})
        overlaps.sort(key=lambda o: -o["shared"])
    view["uniqueness"] = {"songs": n, "unique_pct": round(100 * unique / n), "overlaps": overlaps}
