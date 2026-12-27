"""DJ sets as a wide net for a set folder's Liked songs — SPEC.md §21 (thread #120, 2026-12-22).

Songs DJs have played are curated music, so a set folder's Find music (its Liked songs) is offered almost every song
in the DJ sets around the folder, not only those played near my songs:

- **Which songs**: every song found on YouTube Music in the DJ sets saved in the folder's Liked sets, and in every
  suggested set that fits the folder (set_suggest.shown), including those under the suggestions' list floor
  ([set_suggest] min_found only decides whether a set is listed; its found songs are good all the same). A saved set
  counts even if it plays none of my songs or artists. No limit per set, and a song played in many sets is never held
  back for it: it only ranks higher.
- **Order**: a set's score is my songs by stars, plus rest_weight for each artist I know it plays (once each, however
  many of their songs: thread #157, 2026-12-27 — counted per song, Kolter's own sets came out on top), plus [djsets]
  saved_bonus for a set I saved; a song's score is the sum over the sets that play it. Songs come
  from across the sets: each next song is the one with the best score ÷ (1 + songs already taken from its set), so the
  top set doesn't give all its songs first (only the order changes; every song is listed).
- **Share**: DJ set songs hold [djsets] share of the pool's places ([pool] target_size) while untried ones wait; the
  seeds' shares split the rest (pool.py), both filling side by side (thread #157: DJ set songs used to go first, so a
  new folder's first 30 picks all came from them). When none wait, the other sources take the places back.
- **Filter**: DJ set songs skip the veto's score cut-off, as lane songs do (veto.update_here); the tempo band, the
  backstop and a sound floor ([djsets] min_similarity: the nearest seed by MAEST) drop the rest, from the first song on.
  An artist I mostly rate − (artist value at or below [set_suggest] disliked_below) loses the exemption: their songs
  go through the ordinary gate.
- **At most [djsets] max_per_artist songs by one artist wait at a time** (thread #157), a remixer or editor named in the
  title included; the next one comes once one has played. Not a limit per set or on how many come in all.
- As before: nothing already in the folder's sets or Liked songs, and nothing rated (pull.Pull's filters). Ratings
  teach the veto as any play's do.

Each song is recorded as a 'djsets' suggestion of one seed (suggestions need one): the seed played nearest it in its
best set, else a seed whose artist the set plays, else the most-starred seed. The order is kept in the session
(`djsets_order`), refreshed at each top-up when the sets around the folder have changed.
"""

import hashlib
import heapq
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field

from . import db, names
from .config import CONFIG
from .sources import Item

CFG = CONFIG.get("djsets", {})
UNTRIED = ("candidate", "not_selected")
RULES = 2                    # part of the signature: a change of the order's rules lists the songs again (2: thread #157)
_REWORK = re.compile(r"\b(?:re)?mix\b|\bremixes\b|\bedit\b|\bdub\b|\brework\b|\bbootleg\b|\bversion\b|\bflip\b|\bvip\b")


@dataclass
class DjSet:
    key: str
    saved: bool
    score: float
    songs: list = field(default_factory=list)     # Items found on YouTube Music, in tracklist order


@dataclass
class Song:
    item: Item
    score: float
    seed: int | None
    rank: int = 0


def folder_of(lib: sqlite3.Connection, playlist_id: int | None) -> int | None:
    """The set folder whose Liked songs this playlist is, or None."""
    if playlist_id is None:
        return None
    row = lib.execute("SELECT kind, folder_id FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    return row["folder_id"] if row and row["kind"] == "liked" and row["folder_id"] is not None else None


def enabled(conn: sqlite3.Connection | None = None) -> bool:
    """For the session being worked on: a set folder's Liked songs (and [djsets] enabled)."""
    if not CFG.get("enabled", True):
        return False
    return folder_of(db.connect_library(), db.SESSION.get()) is not None


def set_value(parts: dict) -> float:
    """A set's score for the order: my songs in it, plus rest_weight for each artist I know (once each), less disliked
    artists' songs, plus Find music + / −. (The suggestions' list keeps set_suggest.value, per song.)"""
    from .set_suggest import CFG as SUGGEST
    return parts["songs"] + SUGGEST.get("rest_weight", 0.3) * (parts["line_artists"] - parts["disliked"] + parts["finds"])


def folder_sets(lib: sqlite3.Connection, playlist_id: int) -> list[DjSet]:
    """The DJ sets around a Liked songs playlist's folder, each with its score and found songs."""
    from . import set_suggest

    folder = folder_of(lib, playlist_id)
    if folder is None:
        return []
    k = set_suggest.known(lib, folder)
    out: list[DjSet] = []
    saved_keys = set()
    for p in lib.execute("SELECT p.id, s.key FROM playlists p LEFT JOIN sets s ON s.playlist_id = p.id"
                         " WHERE p.folder_id = ? AND p.kind = 'set' ORDER BY p.id", (folder,)).fetchall():
        rows = lib.execute("SELECT l.artist, l.title, l.status, l.start_s, t.artist AS ta, t.title AS tt,"
                           " t.duration_s, t.video_id FROM set_lines l LEFT JOIN tracks t ON t.id = l.track_id"
                           " WHERE l.playlist_id = ? ORDER BY l.position", (p["id"],)).fetchall()
        lines = [{"artist": r["artist"], "title": r["title"], "is_id": r["status"] == "id", "start_s": r["start_s"]}
                 for r in rows]
        songs = [Item(r["ta"] or r["artist"] or "", r["tt"] or r["title"] or "", r["duration_s"], r["video_id"])
                 for r in rows if r["status"] == "found" and r["video_id"] and ":" not in r["video_id"]]   # (YouTube Music only)
        saved_keys.add(p["key"])
        score = max(set_value(set_suggest.score(k, lines)), 0.0) + CFG.get("saved_bonus", 2.0)
        if songs:
            out.append(DjSet(p["key"] or f"playlist:{p['id']}", True, score, songs))
    for r in lib.execute("SELECT video_id, lines, checked FROM set_candidates WHERE state IN ('read', 'added')"
                         " AND checked IS NOT NULL AND (playlist_id IS NULL OR playlist_id NOT IN"
                         " (SELECT id FROM playlists)) ORDER BY video_id"):
        if r["video_id"] in saved_keys:
            continue
        parts = set_suggest.score(k, json.loads(r["lines"] or "[]"))
        if not set_suggest.shown(parts):
            continue                                  # doesn't fit this folder
        songs = [Item(h.get("a") or "", h.get("t") or "", None, h["v"])
                 for h in json.loads(r["checked"] or "[]") if h and h.get("v")]
        if songs:                                     # (the list floor doesn't apply here)
            out.append(DjSet(r["video_id"], False, max(set_value(parts), CFG.get("min_set_score", 0.05)),
                             songs))
    return out


def _anchor(songs: list[names.Song], j: int, seeds: list[tuple[int, names.Song]]) -> int | None:
    """The seed played nearest song j in its set (any version), else the nearest by a seed's artist."""
    for test in (lambda s, m: s.same_song(m), lambda s, m: bool(s.artists & m.artists)):
        best = None
        for i, s in enumerate(songs):
            for sid, m in seeds:
                if test(s, m) and (best is None or abs(i - j) < best[0]):
                    best = (abs(i - j), sid)
        if best:
            return best[1]
    return None


def ordered(sets_: list[DjSet], seeds: list | None = None) -> list[Song]:
    """Every song of the sets, once each (any version: the first video found), best first and spread across the
    sets (see the module notes). `seeds`: pull.Seed objects, for each song's seed."""
    seed_songs = [(s.track_id, names.song(s.artist, s.title)) for s in (seeds or [])]
    top_seed = max(seeds, key=lambda s: (s.stars or 0, -s.track_id)).track_id if seeds else None
    groups: dict[str, list[tuple[names.Song, int]]] = {}       # title -> [(song, index)]
    entries: list[dict] = []                                   # per distinct song: item, score, sets, seed
    per_set: list[list[int]] = []
    for n, st in enumerate(sets_):
        parsed = [names.song(i.artist, i.title) for i in st.songs]
        mine = []
        for j, (item, s) in enumerate(zip(st.songs, parsed)):
            idx = next((x for t, x in groups.get(s.title, []) if t.same_song(s)), None)
            if idx is None:
                idx = len(entries)
                groups.setdefault(s.title, []).append((s, idx))
                entries.append({"item": item, "score": 0.0, "sets": set(), "seed": None, "pos": (n, j)})
            e = entries[idx]
            if n in e["sets"]:
                continue                               # (the same song twice in one set)
            e["sets"].add(n)
            e["score"] += st.score
            if e["seed"] is None:
                e["seed"] = _anchor(parsed, j, seed_songs)
            mine.append(idx)
        per_set.append(mine)
    for e in entries:
        if e["seed"] is None:
            e["seed"] = top_seed
    # Within a set, its songs by score (then tracklist order); across sets, score ÷ (1 + taken from that set).
    queues = [sorted(m, key=lambda x: (-entries[x]["score"], m.index(x))) for m in per_set]
    heads = [0] * len(queues)
    taken_from = [0] * len(queues)
    taken: set[int] = set()
    heap = [(-entries[q[0]]["score"], n) for n, q in enumerate(queues) if q]
    heapq.heapify(heap)
    out: list[Song] = []
    while heap:
        neg, n = heapq.heappop(heap)
        q = queues[n]
        while heads[n] < len(q) and q[heads[n]] in taken:
            heads[n] += 1
        if heads[n] >= len(q):
            continue
        idx = q[heads[n]]
        quotient = entries[idx]["score"] / (1 + taken_from[n])
        if -neg > quotient + 1e-12:                    # stale: its head was taken by another set; queue again
            heapq.heappush(heap, (-quotient, n))
            continue
        taken.add(idx)
        taken_from[n] += 1
        heads[n] += 1
        e = entries[idx]
        out.append(Song(e["item"], round(e["score"], 3), e["seed"], len(out) + 1))
        while heads[n] < len(q) and q[heads[n]] in taken:
            heads[n] += 1
        if heads[n] < len(q):
            heapq.heappush(heap, (-entries[q[heads[n]]]["score"] / (1 + taken_from[n]), n))
    return out


def _signature(lib: sqlite3.Connection, playlist_id: int) -> str:
    """Changes when the sets around the folder change (saved, found songs, suggestions checked, my songs and stars)."""
    folder = folder_of(lib, playlist_id)
    parts = [
        lib.execute("SELECT count(*), coalesce(max(checked_at), ''), coalesce(sum(state = 'dismissed'), 0)"
                    " FROM set_candidates WHERE checked IS NOT NULL").fetchone(),
        lib.execute("SELECT count(*), coalesce(sum(l.status = 'found'), 0), coalesce(max(l.track_id), 0)"
                    " FROM set_lines l JOIN playlists p ON p.id = l.playlist_id WHERE p.folder_id = ?",
                    (folder,)).fetchone(),
        lib.execute("SELECT count(*), coalesce(sum(pt.stars), 0), coalesce(max(pt.track_id), 0) FROM playlist_tracks pt"
                    " JOIN playlists p ON p.id = pt.playlist_id WHERE p.folder_id = ?", (folder,)).fetchone(),
    ]
    return hashlib.sha1(json.dumps([RULES] + [list(p) for p in parts]).encode()).hexdigest()[:16]


def stale(conn: sqlite3.Connection) -> bool:
    """The sets around the folder changed since the order was last worked out (cheap: for job_needed)."""
    pid = db.SESSION.get()
    if not enabled(conn) or not conn.execute("SELECT 1 FROM generations LIMIT 1").fetchone():
        return False
    if time.time() - (db.get_setting(conn, "djsets_refreshed_at") or 0) < CFG.get("refresh_minutes", 10) * 60:
        return False                                   # (sets are checked one at a time: not a top-up for each)
    return db.get_setting(conn, "djsets_signature") != _signature(db.connect_library(), pid)


def refresh(conn: sqlite3.Connection, force: bool = False) -> dict:
    """List the sets' songs not listed before as candidates ('djsets' suggestions, through pull.Pull's filters), and
    keep the order (`djsets_order`: candidate IDs). Only when the sets changed, unless `force`."""
    from .pull import Pull, seeds

    if not enabled(conn):
        return {}
    pid = db.SESSION.get()
    lib = db.connect_library()
    sig = _signature(lib, pid)
    if not force and db.get_setting(conn, "djsets_signature") == sig:
        return {}
    seed_list = seeds(conn)
    gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
    db.set_setting(conn, "djsets_signature", sig, log=False)   # (first: a failure isn't retried until the sets change)
    db.set_setting(conn, "djsets_refreshed_at", time.time(), log=False)
    if not seed_list or gen is None:
        return {}                                      # (suggestions need a seed and a pull)
    sets_ = folder_sets(lib, pid)
    songs = ordered(sets_, seed_list)
    listed = {r[0] for r in conn.execute("SELECT DISTINCT video_id FROM suggestions WHERE source = 'djsets'"
                                         " AND video_id IS NOT NULL")}
    new = [s for s in songs if s.item.video_id not in listed]
    if new:
        p = Pull(conn, None, None, generation=gen)
        for r in conn.execute("SELECT id, song_title, song_artists, is_extended, video_id, isrc FROM candidates"
                              f" WHERE status IN {UNTRIED}").fetchall():
            p.current[r["id"]] = p._candidate(r)       # (a song another source listed: merged, so it's a DJ set song)
            if r["video_id"]:
                p.by_video.setdefault(r["video_id"], r["id"])
            if r["isrc"]:
                p.by_isrc.setdefault(r["isrc"], r["id"])
        by_id = {s.track_id: s for s in seed_list}
        for s in new:
            p.process(by_id.get(s.seed) or seed_list[0], "djsets", s.rank, s.item)
    cid = {}
    for vid, c in conn.execute("SELECT video_id, candidate_id FROM suggestions WHERE source = 'djsets'"
                               " AND candidate_id IS NOT NULL ORDER BY id"):
        cid[vid] = c                                   # (the latest: a candidate merged later points on)
    order, seen = [], set()
    for s in songs:
        c = cid.get(s.item.video_id)
        if c is not None and c not in seen:
            seen.add(c)
            order.append(c)
    db.set_setting(conn, "djsets_order", order, log=False)
    out = {"sets": len(sets_), "saved": sum(s.saved for s in sets_), "songs": len(songs), "new": len(new),
           "candidates": len(order)}
    db.log_event(conn, "djsets_listed", **out)
    return out


def track_ids(conn: sqlite3.Connection) -> set[int]:
    """Analysed songs a DJ set suggested (they skip the score cut-off and fill the DJ sets' places)."""
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT c.track_id FROM suggestions s JOIN candidates c ON c.id = s.candidate_id"
        " WHERE s.source = 'djsets' AND c.track_id IS NOT NULL")}


def track_order(conn: sqlite3.Connection) -> list[int]:
    """Analysed DJ set songs in the sets' order (those listed before the order was kept, last)."""
    order = db.get_setting(conn, "djsets_order") or []
    tid = dict(conn.execute("SELECT c.id, c.track_id FROM candidates c WHERE c.track_id IS NOT NULL AND c.id IN"
                            " (SELECT candidate_id FROM suggestions WHERE source = 'djsets')").fetchall())
    out = [tid[c] for c in order if c in tid]
    seen = set(out)
    return out + sorted(t for t in tid.values() if t not in seen)


def artist_keys(conn: sqlite3.Connection, rows) -> dict[int, set[str]]:
    """Each DJ set song's artists, for max_per_artist: {id: names} for (id, artist, title) rows. A remixer or editor
    named in the title counts too ("Upside Down (Kolter Edit)"), when they're an artist of some DJ set song."""
    rows = list(rows)
    known = set()
    for (arts,) in conn.execute("SELECT song_artists FROM candidates WHERE id IN (SELECT candidate_id FROM suggestions"
                                " WHERE source = 'djsets')"):
        known |= set(json.loads(arts or "[]"))
    out = {}
    for i, artist, title in rows:
        keys = set(names.split_artists(artist or ""))
        for part in re.findall(r"[\(\[]([^\(\)\[\]]*)[\)\]]", title or "") + re.split(r"\s+-\s+", title or "")[1:]:
            words = names.fold(part)
            if _REWORK.search(words):
                keys |= {a for a in known if len(a) > 2 and f" {a} " in f" {words} "}
        out[i] = keys
    return out


def pick(rows, counts: dict[str, int], limit: int | None = None) -> tuple[list[int], list[int]]:
    """(taken, held back) from [(id, artist keys)] in order: a song is held back while any of its artists already has
    max_per_artist. `counts` (songs per artist so far) is updated."""
    cap = CFG.get("max_per_artist") or 10 ** 9
    taken, back = [], []
    for i, keys in rows:
        if any(counts.get(a, 0) >= cap for a in keys):
            back.append(i)
        elif limit is None or len(taken) < limit:
            taken.append(i)
            for a in keys:
                counts[a] = counts.get(a, 0) + 1
    return taken, back


def untried(conn: sqlite3.Connection) -> list[int]:
    """DJ set songs that can be downloaded now, in order: not tried yet, and none of their artists already has
    max_per_artist waiting."""
    from .veto import PLAYABLE

    order = db.get_setting(conn, "djsets_order") or []
    if not order:
        return []
    rows = {r[0]: r for r in conn.execute(f"SELECT id, artist, title, status FROM candidates"
                                          f" WHERE id IN ({','.join('?' * len(order))})", order)}
    left = [c for c in order if c in rows and rows[c][3] in UNTRIED]
    cap = CFG.get("max_per_artist")
    if not left or not cap:
        return left
    held_rows = conn.execute(f"SELECT t.id, t.artist, t.title FROM tracks t WHERE {PLAYABLE} AND t.candidate_id IN"
                             " (SELECT candidate_id FROM suggestions WHERE source = 'djsets')").fetchall()
    counts: dict[str, int] = {}
    for keys in artist_keys(conn, held_rows).values():
        for a in keys:
            counts[a] = counts.get(a, 0) + 1
    full = {a for a, n in counts.items() if n >= cap}
    if not full:
        return left
    keys = artist_keys(conn, [rows[c][:3] for c in left])
    return [c for c in left if not keys[c] & full]


def places(conn: sqlite3.Connection) -> int:
    """The DJ sets' share of the pool's places."""
    return round(CFG.get("share", 0.5) * CONFIG["pool"]["target_size"])


def held(conn: sqlite3.Connection) -> int:
    """Playable DJ set songs (unplayed, passed the floor)."""
    from .veto import PLAYABLE
    return conn.execute(
        f"SELECT count(*) FROM tracks t WHERE {PLAYABLE} AND t.candidate_id IN (SELECT candidate_id FROM suggestions"
        " WHERE source = 'djsets' AND candidate_id IS NOT NULL)").fetchone()[0]


def reserved(conn: sqlite3.Connection) -> int:
    """Places kept for DJ set songs: their share while untried ones wait, else what they hold (up to it)."""
    if not enabled(conn):
        return 0
    return places(conn) if untried(conn) else min(places(conn), held(conn))


def short(conn: sqlite3.Connection) -> bool:
    """DJ set songs hold fewer places than their share, and some wait to be downloaded (job_needed: a top-up)."""
    return enabled(conn) and held(conn) < places(conn) and bool(untried(conn))


def seed_of(conn: sqlite3.Connection, cid: int) -> int | None:
    r = conn.execute("SELECT seed_track_id FROM suggestions WHERE candidate_id = ? AND source = 'djsets'"
                     " ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    return r[0] if r else None
