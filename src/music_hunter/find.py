"""Find music per playlist — SPEC.md §18.2–18.3 (v5).

Each playlist's session has its own database (db.session_path), where the v4 machinery runs unchanged. This module
connects the two:
- sync_seeds: the playlist's starred tracks are copied into the session as seeds (track, fingerprint, stars); stars
  changed in the playlist are carried over at the start of every pull; unstarred tracks stop being seeds.
- sync_add: a track Added in the session joins the playlist's "Added — waiting for stars" section (its audio in
  library/, its fingerprint copied to the library); if that rating is changed away from Add, it leaves again.
- state: none / preparing / ready, for the playlist page's button and progress bar.
"""

import json
import shutil
import sqlite3
import time

from . import db, soundcloud
from .config import CONFIG, path, relative, resolve

COPY = ("artist", "title", "file_path", "duration_s", "video_id", "spotify_id", "release_date", "bpm",
        "loudness_lufs", "true_peak_db", "gain_db", "art_path")


def _copy_embedding(src: sqlite3.Connection, src_id: int, dst: sqlite3.Connection, dst_id: int) -> None:
    e = src.execute("SELECT * FROM track_embeddings WHERE track_id = ?", (src_id,)).fetchone()
    if e is None:
        return
    cols = [k for k in e.keys() if k != "track_id"]
    dst.execute(f"INSERT OR REPLACE INTO track_embeddings (track_id, {', '.join(cols)}) VALUES (?{', ?' * len(cols)})",
                (dst_id, *[e[k] for k in cols]))
    for c in src.execute("SELECT * FROM chunk_embeddings WHERE track_id = ?", (src_id,)).fetchall():
        ccols = [k for k in c.keys() if k != "track_id"]
        dst.execute(f"INSERT OR REPLACE INTO chunk_embeddings (track_id, {', '.join(ccols)}) VALUES (?{', ?' * len(ccols)})",
                    (dst_id, *[c[k] for k in ccols]))


def sync_seeds(lib: sqlite3.Connection, sess: sqlite3.Connection, playlist_id: int) -> dict:
    """Make the session's seeds match the playlist's starred tracks — or, while none is starred, all its tracks (each
    as [find] add_seed_stars; no minimum, 2026-11-11). Returns {'seeds', 'added', 'unstarred'}."""
    starred = seed_rows(lib, playlist_id)
    by_lib = {r["library_id"]: r for r in sess.execute("SELECT id, library_id, stars FROM tracks WHERE library_id IS NOT NULL")}
    added = 0
    with sess:
        for t in starred:
            if t["id"] in by_lib:
                sess.execute("UPDATE tracks SET stars = ? WHERE id = ?", (t["playlist_stars"], by_lib[t["id"]]["id"]))
                continue
            vals = {k: t[k] for k in COPY}
            if soundcloud.is_key(vals["video_id"]):        # §20.19: the pull looks for it on YouTube Music by name
                vals["video_id"] = None
            sid = sess.execute(
                f"INSERT INTO tracks ({', '.join(vals)}, origin, rating, stars, library_id)"
                f" VALUES ({', '.join('?' * len(vals))}, 'original_reference', ?, ?, ?)",
                (*vals.values(), CONFIG["ratings"]["add"], t["playlist_stars"], t["id"])).lastrowid
            _copy_embedding(lib, t["id"], sess, sid)
            if vals["video_id"]:
                sess.execute("INSERT OR REPLACE INTO seed_matches (track_id, video_id, yt_artist, yt_title, yt_duration_s)"
                             " VALUES (?, ?, ?, ?, ?)", (sid, t["video_id"], t["artist"], t["title"], t["duration_s"]))
            added += 1
        keep = [t["id"] for t in starred] or [-1]
        unstarred = sess.execute(f"UPDATE tracks SET stars = NULL WHERE library_id IS NOT NULL AND stars IS NOT NULL"
                                 f" AND library_id NOT IN ({','.join('?' * len(keep))})", keep).rowcount
    drop_orphans(lib, sess, playlist_id)
    follow_removed_adds(lib, sess, playlist_id)
    mark_owned(lib, sess, playlist_id)
    return {"seeds": len(starred), "added": added, "unstarred": unstarred}


def _kind(lib: sqlite3.Connection, playlist_id: int) -> tuple[str | None, int | None]:
    r = lib.execute("SELECT kind, folder_id FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    return (r[0], r[1]) if r else (None, None)


def seed_rows(lib: sqlite3.Connection, playlist_id: int) -> list:
    """The seeds' library rows, each with `playlist_stars`.

    A playlist: its starred tracks — or, while none is starred, all its tracks (each as [find] add_seed_stars).
    A set folder's Liked songs (§21): its songs (To rate only once starred) and every song in the folder's sets,
    locked or not; a song's stars are its own (in Liked songs, or in the set), unstarred as add_seed_stars, the
    highest where it's in several."""
    default = CONFIG["find"]["add_seed_stars"]
    kind, folder = _kind(lib, playlist_id)
    if kind == "liked":
        rows = lib.execute(
            "SELECT t.*, pt.stars AS own FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
            " WHERE (pt.playlist_id = ? AND (pt.status != 'added' OR pt.stars IS NOT NULL))"
            " OR pt.playlist_id IN (SELECT id FROM playlists WHERE folder_id = ? AND kind = 'mix')",
            (playlist_id, folder if folder is not None else -1)).fetchall()
        best: dict[int, dict] = {}
        for r in rows:
            d = dict(r)
            d["playlist_stars"] = d.pop("own") or default
            if r["id"] not in best or d["playlist_stars"] > best[r["id"]]["playlist_stars"]:
                best[r["id"]] = d
        return list(best.values())
    starred = lib.execute("SELECT t.*, pt.stars AS playlist_stars FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
                          " WHERE pt.playlist_id = ? AND pt.stars IS NOT NULL", (playlist_id,)).fetchall()
    if not starred:
        starred = lib.execute("SELECT t.*, ? AS playlist_stars FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
                              " WHERE pt.playlist_id = ?", (default, playlist_id)).fetchall()
    return starred


def seed_members(lib: sqlite3.Connection, playlist_id: int) -> set[int]:
    """Library tracks whose finds stay in the pool: the playlist's songs (and, for Liked songs, its folder's sets')."""
    kind, folder = _kind(lib, playlist_id)
    q = "SELECT track_id FROM playlist_tracks WHERE playlist_id = ?"
    args: tuple = (playlist_id,)
    if kind == "liked" and folder is not None:
        q += " OR playlist_id IN (SELECT id FROM playlists WHERE folder_id = ? AND kind = 'mix')"
        args += (folder,)
    return {r[0] for r in lib.execute(q, args)}


def seed_count(lib: sqlite3.Connection, playlist_id: int) -> tuple[int, int]:
    """(seeds, starred seeds), for the Find music button."""
    rows = seed_rows(lib, playlist_id)
    kind, _ = _kind(lib, playlist_id)
    if kind == "liked":
        return len(rows), 0
    starred = lib.execute("SELECT count(stars) FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
    return len(rows), starred


def playlist_songs(lib: sqlite3.Connection, playlist_id: int) -> tuple[set, list]:
    """Video IDs and songs already in a playlist, its Recently deleted list, or removed from it for good — Find
    music shouldn't offer these again."""
    from . import names

    rows = lib.execute("SELECT t.video_id, t.artist, t.title FROM tracks t WHERE t.id IN"
                       " (SELECT track_id FROM playlist_tracks WHERE playlist_id = ?"
                       "  UNION SELECT track_id FROM deleted_tracks WHERE playlist_id = ?"
                       "  UNION SELECT track_id FROM removed_tracks WHERE playlist_id = ?)"
                       " OR t.spotify_id IN (SELECT spotify_id FROM removed_spotify WHERE playlist_id = ?)",
                       (playlist_id,) * 4).fetchall()
    vids, songs = {r[0] for r in rows if r[0]}, [names.song(r[1], r[2]) for r in rows]
    fv, fs = folder_offs(lib, playlist_id)
    return vids | fv, songs + fs


def folder_offs(lib: sqlite3.Connection, playlist_id: int) -> tuple[set, list]:
    """Songs another playlist in the same folder already has (2026-11-11, feedback #50): they aren't offered here
    either. (Its Offs counted too until 2026-11-24, #49 undone by #128.) Only folders I've made; the built-in Playlists section isn't one."""
    from . import names

    row = lib.execute("SELECT folder_id FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if not row or row[0] is None:
        return set(), []
    vids, songs = set(), []

    def add(r):
        if r[0]:
            vids.add(r[0])
        songs.append(names.song(r[1], r[2]))

    for r in lib.execute("SELECT t.video_id, t.artist, t.title FROM playlist_tracks pt JOIN playlists p"
                         " ON p.id = pt.playlist_id JOIN tracks t ON t.id = pt.track_id"
                         " WHERE p.folder_id = ? AND p.id != ? AND p.kind != 'set'",   # (a saved DJ set's songs
                         (row[0], playlist_id)):                                         # are a source, §21)
        add(r)
    # (Offs in the folder's other playlists no longer count here: 2026-11-24, my note #128 — I want to teach this
    # playlist an Off of its own, e.g. a song better suited to another playlist in the folder.)
    return vids, songs


def mark_owned(lib: sqlite3.Connection, sess: sqlite3.Connection, playlist_id: int) -> dict:
    """Unplayed pool tracks that are (or were) already in the playlist — added by link, imported, from another
    playlist — aren't offered ('owned'); if that stops being true they return and the veto decides again."""
    from . import names

    vids, songs = playlist_songs(lib, playlist_id)
    rows = sess.execute("SELECT id, video_id, artist, title, veto_state FROM tracks WHERE origin = 'pool'"
                        " AND library_id IS NULL AND id NOT IN (SELECT track_id FROM plays)").fetchall()
    by_title: dict[str, list] = {}                  # (each pool song is parsed once and matched by title: this ran
    for x in songs:                                 # names.song for every pair, ~5–7 s per playlist on the Pi)
        by_title.setdefault(x.title, []).append(x.artists)
    owned, back = [], []
    for r in rows:
        me = names.song(r["artist"], r["title"])
        mine = (r["video_id"] in vids) or any(me.artists & a for a in by_title.get(me.title, ()))
        if r["veto_state"] == "dropped":            # (dropped wins: marking it owned made drop_orphans drop it again
            continue                                # at every catch-up, and this mark it owned again)
        if mine and r["veto_state"] != "owned":
            owned.append(r["id"])
        elif not mine and r["veto_state"] == "owned":
            back.append(r["id"])
    with sess:
        sess.executemany("UPDATE tracks SET veto_state = 'owned' WHERE id = ?", [(t,) for t in owned])
        sess.executemany("UPDATE tracks SET veto_state = 'playable' WHERE id = ?", [(t,) for t in back])
    if owned or back:
        db.log_event(sess, "owned_tracks", owned=len(owned), returned=len(back))
    return {"owned": len(owned), "returned": len(back)}


def follow_removed_adds(lib: sqlite3.Connection, sess: sqlite3.Connection, playlist_id: int) -> dict:
    """An Add I later remove from the playlist counts as Close from then on (a mild like, not a seed); restoring it
    makes it an Add again. Moving it to another playlist isn't removing it (#76): only an Add that's in this
    playlist's Recently deleted, removed from it for good, or in no playlist at all counts. Returns {'demoted',
    'restored'}."""
    from .ratings import ADD

    CLOSE = CONFIG["ratings"]["unrated_counts_as"] or 2          # Close

    here = {r[0] for r in lib.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))}
    anywhere = {r[0] for r in lib.execute("SELECT DISTINCT track_id FROM playlist_tracks")}
    binned = {r[0] for r in lib.execute("SELECT track_id FROM deleted_tracks WHERE playlist_id = ?"
                                        " UNION SELECT track_id FROM removed_tracks WHERE playlist_id = ?",
                                        (playlist_id, playlist_id))}
    gone = lambda lid: lid not in here and (lid in binned or lid not in anywhere)   # noqa: E731
    rows = sess.execute("SELECT p.id, p.rating, p.demoted, t.library_id FROM plays p JOIN tracks t ON t.id = p.track_id"
                        " WHERE t.library_id IS NOT NULL AND p.is_control = 0"
                        f" AND (p.rating = {ADD} OR p.demoted = 1)").fetchall()
    demoted = restored = 0
    with sess:
        for r in rows:
            if r["rating"] == ADD and not r["demoted"] and gone(r["library_id"]):
                sess.execute("UPDATE plays SET rating = ?, demoted = 1 WHERE id = ?", (CLOSE, r["id"]))
                demoted += 1
            elif r["demoted"] and not gone(r["library_id"]):
                sess.execute("UPDATE plays SET rating = ?, demoted = 0 WHERE id = ?", (ADD, r["id"]))
                restored += 1
    if demoted or restored:
        db.log_event(sess, "removed_adds", demoted=demoted, restored=restored)
    return {"demoted": demoted, "restored": restored}


def drop_orphans(lib: sqlite3.Connection, sess: sqlite3.Connection, playlist_id: int) -> dict:
    """Unplayed pool tracks whose every suggesting seed has left the playlist leave the pool ('dropped': audio
    deleted, fingerprint and history kept). Unstarring doesn't count — the track is still in the playlist. A dropped
    track comes back if a seed still in the playlist suggests it (a later pull, or the seed added back).
    Returns {'dropped', 'returned'}."""
    in_playlist = seed_members(lib, playlist_id)
    refs = {r["id"] for r in sess.execute("SELECT id, library_id FROM tracks WHERE library_id IS NOT NULL")
            if r["library_id"] in in_playlist}
    rows = sess.execute(
        "SELECT t.id, t.veto_state, t.file_path, group_concat(DISTINCT s.seed_track_id) AS seeds"
        " FROM tracks t JOIN suggestions s ON s.candidate_id = t.candidate_id"
        " WHERE t.origin = 'pool' AND t.id NOT IN (SELECT track_id FROM plays) GROUP BY t.id").fetchall()
    dropped, returned, gone = [], [], []
    with sess:
        for r in rows:
            keep = bool({int(x) for x in r["seeds"].split(",")} & refs)
            if not keep and r["veto_state"] != "dropped":
                dropped.append(r["id"])
                sess.execute("UPDATE tracks SET veto_state = 'dropped' WHERE id = ?", (r["id"],))
                if r["file_path"] and r["file_path"].startswith(CONFIG["paths"]["cache"] + "/"):
                    sess.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (r["id"],))
                    gone.append(r["file_path"])
            elif keep and r["veto_state"] == "dropped":
                returned.append(r["id"])                 # the veto decides again; a restore brings its audio back
                sess.execute("UPDATE tracks SET veto_state = 'playable' WHERE id = ?", (r["id"],))
    for fp in gone:
        db.release_audio(sess, fp)
    if dropped or returned:
        db.log_event(sess, "seed_tracks_dropped", dropped=len(dropped), returned=len(returned))
    return {"dropped": len(dropped), "returned": len(returned)}


def _save_to_library(lib: sqlite3.Connection, sess: sqlite3.Connection, t: sqlite3.Row, file_path: str | None) -> int:
    """A new library entry for a Find music track: its details, cover and fingerprint, its audio at `file_path`."""
    from .library import keep_art

    vals = {**{k: t[k] for k in COPY}, "file_path": file_path}
    vals["art_path"] = keep_art(vals["art_path"])
    with lib:
        lid = lib.execute(f"INSERT INTO tracks ({', '.join(vals)}, origin) VALUES"
                          f" ({', '.join('?' * len(vals))}, 'library')", list(vals.values())).lastrowid
        _copy_embedding(sess, t["id"], lib, lid)
    return lid


def library_track(lib: sqlite3.Connection, sess: sqlite3.Connection, track_id: int) -> int | None:
    """The library's entry for a Find music track, if it has one: what it was saved as, the same video, or the same
    song (any version) in one of my playlists."""
    from . import names

    t = sess.execute("SELECT library_id, video_id, artist, title FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is None:
        raise ValueError("No such song")
    row = lib.execute("SELECT id FROM tracks WHERE merged_into IS NULL AND (id = ? OR video_id = ?)"
                      " ORDER BY id = ? DESC, id LIMIT 1", (t["library_id"], t["video_id"], t["library_id"])).fetchone()
    if row:
        return row[0]
    me = names.song(t["artist"], t["title"])
    for r in lib.execute("SELECT id, artist, title FROM tracks WHERE merged_into IS NULL AND file_path IS NOT NULL"
                         " AND id IN (SELECT track_id FROM playlist_tracks) ORDER BY id"):
        if names.song(r["artist"], r["title"]).same_song(me):
            return r["id"]
    return None


def keep_in_library(lib: sqlite3.Connection, sess: sqlite3.Connection, track_id: int) -> int:
    """A Find music track saved to the library, so it can go in another playlist (thread #155): its library ID. The
    audio is copied: Find music's own copy stays where its − / + (or neither) puts it, and no rating is given here."""
    from .ratings import _safe, _unique

    lid = library_track(lib, sess, track_id)
    have = lid is not None and lib.execute("SELECT file_path FROM tracks WHERE id = ?", (lid,)).fetchone()[0]
    if not have:
        for attempt in range(3):                       # (a − or next pressed just now may be moving the file)
            t = sess.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
            undo = sess.execute("SELECT undo_path FROM plays WHERE track_id = ? AND undo_path IS NOT NULL"
                                " ORDER BY id DESC LIMIT 1", (track_id,)).fetchone()
            src = resolve(t["file_path"] or (undo[0] if undo else "") or "missing")
            dest = _unique(path("library") / f"{_safe(t['artist'])} - {_safe(t['title'])}{src.suffix}", src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dest)
                break
            except FileNotFoundError:
                time.sleep(0.2)
        else:
            raise ValueError("Its audio is no longer on the Pi")
        if lid is None:
            lid = _save_to_library(lib, sess, t, relative(dest))
        else:
            with lib:
                lib.execute("UPDATE tracks SET file_path = ? WHERE id = ?", (relative(dest), lid))
    with sess:
        sess.execute("UPDATE tracks SET library_id = ? WHERE id = ?", (lid, track_id))
    return lid


def sync_add(lib: sqlite3.Connection, sess: sqlite3.Connection, playlist_id: int, play_id: int) -> None:
    """After a rating (or a change): an Add joins the playlist's Added section; a changed-away Add leaves it."""
    p = sess.execute("SELECT p.rating, t.* FROM plays p JOIN tracks t ON t.id = p.track_id WHERE p.id = ?",
                     (play_id,)).fetchone()
    if p is None:
        return
    if p["rating"] == CONFIG["ratings"]["add"]:
        lid = p["library_id"]
        if lid is None or not lib.execute("SELECT 1 FROM tracks WHERE id = ?", (lid,)).fetchone():
            existing = lib.execute("SELECT id FROM tracks WHERE video_id = ? ORDER BY id LIMIT 1",
                                   (p["video_id"],)).fetchone() if p["video_id"] else None
            if existing:
                lid = existing[0]
                if p["file_path"]:
                    with lib:
                        lib.execute("UPDATE tracks SET file_path = coalesce(file_path, ?) WHERE id = ?", (p["file_path"], lid))
            else:
                lid = _save_to_library(lib, sess, p, p["file_path"])
            with sess:
                sess.execute("UPDATE tracks SET library_id = ? WHERE id = ?", (lid, p["id"]))
        from .library import add_to_playlist
        add_to_playlist(lib, playlist_id, lid, "added")          # (also takes it out of Recently deleted)
        with lib:
            if p["file_path"]:                       # only if the library has none: a song already there keeps its
                lib.execute("UPDATE tracks SET file_path = coalesce(file_path, ?) WHERE id = ?",   # M4A (2026-12-07:
                            (p["file_path"], lid))   # 9 songs had theirs swapped for the pool's .webm, still marked 256k)
    elif p["library_id"]:
        # Changed away from Add: leave the playlist if it's still only waiting there (never starred by me).
        with lib:
            n = lib.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ? AND status = 'added'"
                            " AND stars IS NULL", (playlist_id, p["library_id"])).rowcount
            # The file itself stays: the session's rating change owns it (it may still be playing).
            if n and not lib.execute("SELECT 1 FROM playlist_tracks WHERE track_id = ? UNION SELECT 1 FROM"
                                     " deleted_tracks WHERE track_id = ?", (p["library_id"],) * 2).fetchone():
                lib.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (p["library_id"],))


def started(playlist_id: int) -> bool:
    return db.session_path(playlist_id).exists()


def state(playlist_id: int, worker=None) -> dict:
    """{'state': 'none' | 'preparing' | 'ready' | 'error', 'message', 'playable', 'early_start'} for a playlist."""
    early = CONFIG["ui"]["early_start_tracks"]
    if not started(playlist_id):
        return {"state": "none", "message": "", "playable": 0, "early_start": early}
    from .ratings import playable_ids

    sess = db.connect(playlist_id)
    playable = len(playable_ids(sess))
    running = worker is not None and worker.state == "running"
    if worker is not None and worker.state == "error":
        st = "error"
    elif playable >= early or (playable and (not running or sess.execute("SELECT 1 FROM plays LIMIT 1").fetchone())):
        st = "ready"                                  # (once it has played: no "Finding music" box again, #129)
    else:
        st = "preparing"
    return {"state": st, "message": worker.message if worker else "", "playable": playable, "early_start": early,
            "pool_target": CONFIG["pool"]["target_size"]}
