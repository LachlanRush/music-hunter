"""Playlists and the shared track library — SPEC.md §18.1 (v5).

A playlist holds library tracks; a track can be in several playlists. Stars (1–5) on a playlist track make it a
seed of that playlist; no stars = not a seed. Tracks Added in Find music sit in an "Added — waiting for stars"
section (status 'added') until they're starred or removed.

Importing a Spotify playlist reads its public page (§15.1), finds each track on YouTube Music (same song, length
within tolerance), downloads it into library/ and analyses it (loudness, MAEST fingerprint, BPM, cover art).
Tracks already in the library (same Spotify ID or YouTube video) are reused, not downloaded again.
"""

import json
import re
import shutil
import sqlite3
import subprocess
import time

import requests

from . import db, names
from .config import CONFIG, path, relative, resolve

TOLERANCE = CONFIG["sources"]["duration_tolerance_seconds"]


# --- playlists ---------------------------------------------------------------------------

def create_playlist(conn: sqlite3.Connection, name: str, spotify_id: str | None = None,
                    description: str | None = None) -> int:
    name = (name or "").strip() or "Untitled playlist"
    with conn:
        return conn.execute("INSERT INTO playlists (name, spotify_id, description) VALUES (?, ?, ?)",
                            (name, spotify_id, description)).lastrowid


def create_mix(conn: sqlite3.Connection, name: str, folder_id: int | None = None) -> int:
    """One of my own sets (§20.15): songs in my order, mixed one into the next; in a set folder (§21) or none."""
    name = (name or "").strip()[:200] or "Untitled set"
    if folder_id is not None and not conn.execute("SELECT 1 FROM folders WHERE id = ? AND tab = 'sets'",
                                                  (folder_id,)).fetchone():
        raise ValueError("No such set folder")
    with conn:
        return conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES (?, 'mix', ?)",
                            (name, folder_id)).lastrowid


def add_to_mix(conn: sqlite3.Connection, playlist_id: int, track_id: int, at: int | None = None) -> bool:
    """A song into one of my sets: at its end, or at place `at` (0 = first). False if it's already in it."""
    p = conn.execute("SELECT kind, locked FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if not p or p["kind"] != "mix":
        raise ValueError("That isn't one of your sets")
    if p["locked"]:
        raise ValueError("That set is locked")
    if not conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone():
        raise ValueError("No such song")
    ids = [r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?"
                                      " ORDER BY position IS NULL, position, added_at, track_id", (playlist_id,))]
    if track_id in ids:
        return False
    ids.insert(len(ids) if at is None else max(0, min(at, len(ids))), track_id)
    with conn:
        conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
        conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, status) VALUES (?, ?, 'member')",
                     (playlist_id, track_id))
        for i, tid in enumerate(ids):
            conn.execute("UPDATE playlist_tracks SET position = ? WHERE playlist_id = ? AND track_id = ?",
                         (i, playlist_id, tid))
    db.log_event(conn, "mix_song_added", playlist_id=playlist_id, track_id=track_id, at=ids.index(track_id))
    return True


def order_mix(conn: sqlite3.Connection, playlist_id: int, ids: list[int]) -> None:
    """My set's songs in this order (dragged); songs not named keep their order after them."""
    if is_locked(conn, playlist_id):
        raise ValueError("That set is locked")
    have = [r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?"
                                       " ORDER BY position IS NULL, position, added_at, track_id", (playlist_id,))]
    order = [i for i in ids if i in have] + [i for i in have if i not in ids]
    with conn:
        for i, tid in enumerate(order):
            conn.execute("UPDATE playlist_tracks SET position = ? WHERE playlist_id = ? AND track_id = ?",
                         (i, playlist_id, tid))


def rename_playlist(conn: sqlite3.Connection, playlist_id: int, name: str) -> None:
    if conn.execute("SELECT kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()[0] in FIXED_KINDS:
        raise ValueError("Liked songs and Liked sets keep their names")
    with conn:
        conn.execute("UPDATE playlists SET name = ? WHERE id = ?", ((name or "").strip() or "Untitled playlist",
                                                                    playlist_id))


def set_description(conn: sqlite3.Connection, playlist_id: int, description: str | None) -> None:
    with conn:
        conn.execute("UPDATE playlists SET description = ? WHERE id = ?",
                     ((description or "").strip()[:500] or None, playlist_id))


# --- folders (2026-11-11): one level of grouping on the home page ---------------------------------------------------

def list_folders(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name, position, tab FROM folders"
                                          " ORDER BY position IS NULL, position, created_at, id")]


# §20.15: which Home tab a playlist belongs on (folders are per tab: a set's folder holds DJ sets and my own sets).
# §21: every folder on the Sets tab is a set folder, holding my sets, its Liked songs and Liked sets (and the DJ sets
# saved in its Liked sets).
def tab_of(kind: str | None) -> str:
    return "sets" if kind in ("set", "mix", "liked", "likedsets") else "playlists"


FIXED_KINDS = ("liked", "likedsets")   # made with their set folder: not renamed, moved or deleted on their own


def folder_part(conn: sqlite3.Connection, folder_id: int | None, kind: str) -> int | None:
    """A set folder's Liked songs ('liked') or Liked sets ('likedsets') playlist."""
    if folder_id is None:
        return None
    r = conn.execute("SELECT id FROM playlists WHERE folder_id = ? AND kind = ? ORDER BY id LIMIT 1",
                     (folder_id, kind)).fetchone()
    return r[0] if r else None


def ensure_set_folders(conn: sqlite3.Connection) -> int:
    """Every set folder has its Liked songs and Liked sets (folders made on the Sets tab before §21 get them now).
    Returns how many were made."""
    made = 0
    for (fid,) in conn.execute("SELECT id FROM folders WHERE tab = 'sets' ORDER BY id").fetchall():
        for kind, name in (("liked", "Liked songs"), ("likedsets", "Liked sets")):
            if folder_part(conn, fid, kind) is None:
                with conn:
                    conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES (?, ?, ?)", (name, kind, fid))
                made += 1
    return made


def remove_old_djsets(conn: sqlite3.Connection) -> int:
    """Once (thread #116, 2026-12-18, my decision): the DJ sets saved before set folders, in no folder, are deleted
    (their lines, their audio, and songs in no other playlist lose theirs). DJ sets are saved in a set folder's Liked
    sets from now on. Returns how many went."""
    if db.get_setting(conn, "old_djsets_removed"):
        return 0
    from . import sets

    gone = conn.execute("SELECT id, name FROM playlists WHERE kind = 'set' AND folder_id IS NULL").fetchall()
    for r in gone:
        sets.delete(conn, r["id"])
        db.log_event(conn, "playlist_deleted", playlist_id=r["id"], name=r["name"], reason="old DJ sets (#116)")
    db.set_setting(conn, "old_djsets_removed", True, log=False)
    return len(gone)


def set_locked(conn: sqlite3.Connection, playlist_id: int, locked: bool) -> None:
    """My set complete (§21): no adding, removing or reordering while locked; stars still change."""
    with conn:
        if not conn.execute("UPDATE playlists SET locked = ? WHERE id = ? AND kind = 'mix'",
                            (int(bool(locked)), playlist_id)).rowcount:
            raise ValueError("That isn't one of your sets")
    db.log_event(conn, "set_locked" if locked else "set_unlocked", playlist_id=playlist_id)


def is_locked(conn: sqlite3.Connection, playlist_id: int) -> bool:
    r = conn.execute("SELECT locked FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    return bool(r and r[0])


SET_KINDS = ("set", "mix")       # songs in tracklist / my order (not by stars)


def merge_tracks(conn: sqlite3.Connection, keep: int, drop: int) -> None:
    """Two library entries for one recording (e.g. a song swapped for its extended mix that was already in the
    library under another name): `drop`'s places move to `keep` (a playlist holding both keeps the higher stars and
    the earlier place), Find music sessions point at `keep`, and `drop` stays as a record (no playlists, no audio
    unless something else uses it, `merged_into` set)."""
    from . import carry, find

    carry.drop(conn, drop)

    with conn:
        for r in conn.execute("SELECT * FROM playlist_tracks WHERE track_id = ?", (drop,)).fetchall():
            have = conn.execute("SELECT * FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                                (r["playlist_id"], keep)).fetchone()
            if have is None:
                conn.execute("UPDATE playlist_tracks SET track_id = ? WHERE playlist_id = ? AND track_id = ?",
                             (keep, r["playlist_id"], drop))
            else:
                stars = max(have["stars"] or 0, r["stars"] or 0) or None
                status = "member" if "member" in (have["status"], r["status"]) else have["status"]
                conn.execute("UPDATE playlist_tracks SET stars = ?, status = ?, added_at = min(added_at, ?)"
                             " WHERE playlist_id = ? AND track_id = ?",
                             (stars, status, r["added_at"], r["playlist_id"], keep))
                conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?", (r["playlist_id"], drop))
        for table in ("deleted_tracks", "removed_tracks"):
            for (pid,) in conn.execute(f"SELECT playlist_id FROM {table} WHERE track_id = ?", (drop,)).fetchall():
                if conn.execute(f"SELECT 1 FROM {table} WHERE playlist_id = ? AND track_id = ?", (pid, keep)).fetchone():
                    conn.execute(f"DELETE FROM {table} WHERE playlist_id = ? AND track_id = ?", (pid, drop))
                else:
                    conn.execute(f"UPDATE {table} SET track_id = ? WHERE playlist_id = ? AND track_id = ?", (keep, pid, drop))
        conn.execute("UPDATE set_lines SET track_id = ? WHERE track_id = ?", (keep, drop))   # a DJ set's lines (§20.11)
        old = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (drop,)).fetchone()["file_path"]
        conn.execute("UPDATE tracks SET eq = coalesce(eq, (SELECT eq FROM tracks WHERE id = ?)) WHERE id = ?",
                     (drop, keep))                       # (a song's EQ goes with it)
        conn.execute("UPDATE tracks SET merged_into = ?, file_path = NULL WHERE id = ?", (keep, drop))
    if old:
        db.release_audio(conn, old)
    for (pid,) in conn.execute("SELECT id FROM playlists").fetchall():
        if find.started(pid):
            s = db.connect(pid)
            with s:
                s.execute("UPDATE tracks SET library_id = ? WHERE library_id = ?", (keep, drop))
    db.log_event(conn, "tracks_merged", keep=keep, drop=drop)


def merge_duplicates(conn: sqlite3.Connection) -> int:
    """Library entries sharing one YouTube video are the same recording: merge each group into one (the entry with
    the most informative name kept: an extended title, a Spotify link, then the oldest)."""
    from . import names

    n = 0
    for (vid,) in conn.execute("SELECT video_id FROM tracks WHERE origin = 'library' AND video_id IS NOT NULL"
                               " AND merged_into IS NULL GROUP BY video_id HAVING count(*) > 1").fetchall():
        rows = conn.execute("SELECT id, artist, title, spotify_id FROM tracks WHERE video_id = ? AND origin = 'library'"
                            " AND merged_into IS NULL ORDER BY id", (vid,)).fetchall()
        best = max(rows, key=lambda r: (names.song(r["artist"], r["title"]).is_extended, r["spotify_id"] is not None,
                                        -r["id"]))
        for r in rows:
            if r["id"] != best["id"]:
                merge_tracks(conn, best["id"], r["id"])
                n += 1
    return n


def folder_totals(conn: sqlite3.Connection) -> dict[int, dict]:
    """Each folder's songs (one count per song, however many of its playlists have it) and their total length."""
    return {r["folder_id"]: {"tracks": r["tracks"], "duration_s": r["duration_s"] or 0} for r in conn.execute(
        "SELECT folder_id, count(*) AS tracks, sum(duration_s) AS duration_s FROM (SELECT DISTINCT p.folder_id,"
        " t.id, t.duration_s FROM playlists p JOIN playlist_tracks pt ON pt.playlist_id = p.id JOIN tracks t"
        " ON t.id = pt.track_id WHERE p.folder_id IS NOT NULL AND p.kind != 'set') GROUP BY folder_id")}


def create_folder(conn: sqlite3.Connection, name: str, tab: str = "playlists") -> int:
    """A folder on Home: a playlist folder, or (tab 'sets') a set folder (§21), made with an empty set, Liked songs
    and Liked sets. (`tab` is what kind of folder it is; Home has no tabs since #116.)"""
    if tab not in ("playlists", "sets"):
        raise ValueError("Unknown tab")
    with conn:
        fid = conn.execute("INSERT INTO folders (name, tab) VALUES (?, ?)",
                           ((name or "").strip()[:100] or "New folder", tab)).lastrowid
        if tab == "sets":
            conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES ('Liked songs', 'liked', ?)", (fid,))
            conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES ('Liked sets', 'likedsets', ?)", (fid,))
            conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES ('Untitled set', 'mix', ?)", (fid,))
    if tab == "sets":
        db.log_event(conn, "set_folder_created", folder_id=fid)
    return fid


def rename_folder(conn: sqlite3.Connection, folder_id: int, name: str) -> None:
    with conn:
        if not conn.execute("UPDATE folders SET name = ? WHERE id = ?",
                            ((name or "").strip()[:100] or "New folder", folder_id)).rowcount:
            raise ValueError("No such folder")


def delete_folder(conn: sqlite3.Connection, folder_id: int) -> list[int]:
    """The folder goes; its playlists stay, out of any folder. A set folder's Liked songs and Liked sets go with it
    (returned: the caller deletes them, with Liked songs' Find music); its sets and saved DJ sets stay, in no folder."""
    with conn:
        gone = [r[0] for r in conn.execute("SELECT id FROM playlists WHERE folder_id = ? AND kind IN ('liked',"
                                           " 'likedsets')", (folder_id,))]
        conn.execute("UPDATE playlists SET folder_id = NULL WHERE folder_id = ? AND kind NOT IN ('liked', 'likedsets')",
                     (folder_id,))
        conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
    return gone


def move_to_folder(conn: sqlite3.Connection, playlist_id: int, folder_id: int | None) -> None:
    kind = conn.execute("SELECT kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if kind and kind[0] in FIXED_KINDS:
        raise ValueError("Liked songs and Liked sets stay in their folder")
    if folder_id is not None:
        f = conn.execute("SELECT tab FROM folders WHERE id = ?", (folder_id,)).fetchone()
        if not f:
            raise ValueError("No such folder")
        kind = conn.execute("SELECT kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        if kind and f["tab"] != tab_of(kind[0]):          # (a set's folders are on the Sets tab, a playlist's not)
            raise ValueError("Playlists go in playlist folders, sets in set folders")
    with conn:
        conn.execute("UPDATE playlists SET folder_id = ? WHERE id = ?", (folder_id, playlist_id))


def delete_playlist(conn: sqlite3.Connection, playlist_id: int) -> None:
    """Delete a playlist; audio of tracks left in no playlist is deleted (fingerprints are kept)."""
    tracks = [r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ? UNION"
                                         " SELECT track_id FROM deleted_tracks WHERE playlist_id = ?",
                                         (playlist_id, playlist_id))]
    with conn:
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM removed_spotify WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM removed_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        conn.execute("DELETE FROM settings WHERE key = ?", (f"sync:{playlist_id}",))   # (its number can be used again)
    for tid in tracks:
        _drop_if_orphaned(conn, tid)


def list_playlists(conn: sqlite3.Connection) -> list[dict]:
    return [{**dict(r), "image": cover_url(r["id"], r["image_path"])} for r in conn.execute(
        "SELECT p.id, p.name, p.description, p.image_path, p.folder_id, p.position, p.kind, p.locked,"
        " count(pt.track_id) AS tracks, count(pt.stars) AS seeds,"
        " sum(pt.status = 'added') AS waiting"
        " FROM playlists p LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id GROUP BY p.id"
        " ORDER BY p.position IS NULL, p.position, p.created_at, p.id")]   # as dragged (#69: not by recent plays)


def order_home(conn: sqlite3.Connection, items: list[dict]) -> None:
    """The home page's order, as dragged: its sections and their playlists in one sequence ({'kind': 'folder' | 'loose'
    (the built-in Playlists section) | 'playlist', 'id'}; a section's playlists follow it)."""
    with conn:
        for i, it in enumerate(items):
            if it["kind"] in ("loose", "loose_sets"):    # the built-in Playlists (or Sets) section: in no folder
                key = "home_loose_position" if it["kind"] == "loose" else "sets_loose_position"
                conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))"
                             " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(i)))
                continue
            table = "folders" if it["kind"] == "folder" else "playlists"
            conn.execute(f"UPDATE {table} SET position = ? WHERE id = ?", (i, int(it["id"])))


def playlist_tracks(conn: sqlite3.Connection, playlist_id: int) -> list[dict]:
    """Added (waiting for stars) first, newest first; then by stars, 5 at the top and unstarred last; within the same
    stars, tracks I haven't placed by dragging first (the most recently starred first), then in the order I dragged
    them into (static/playlist.html sorts the same way). A DJ set's songs: in tracklist order (§20.11)."""
    kind = conn.execute("SELECT kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    order = ("pt.position IS NULL, pt.position, t.id" if kind and kind[0] in SET_KINDS else
             "pt.status = 'added' DESC, CASE WHEN pt.status = 'added' THEN pt.added_at END DESC,"
             " pt.stars IS NULL, pt.stars DESC, pt.position IS NOT NULL, pt.position,"
             " coalesce(pt.starred_at, pt.added_at) DESC, pt.added_at DESC, t.id DESC")
    return [dict(r) for r in conn.execute(
        "SELECT t.id, t.artist, t.title, t.duration_s, t.gain_db, t.bpm, t.release_date,"
        " t.art_path IS NOT NULL AS has_art, t.file_path IS NOT NULL AS has_audio, t.file_path, pt.stars, pt.status, pt.added_at,"
        " pt.starred_at, pt.position,"
        " pt.bpm_override, t.quality, t.kbps, t.eq"
        " FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = ?"
        " ORDER BY " + order, (playlist_id,))]


def set_stars(conn: sqlite3.Connection, playlist_id: int, track_id: int, stars: int | None) -> list[int]:
    """1–5 stars (a seed), or None (not a seed). Starring an Added track moves it into the main list. Returns the
    other playlists whose stars followed (share_stars)."""
    if stars is not None and stars not in range(1, 6):
        raise ValueError("Stars must be 1–5, or none")
    with conn:
        n = conn.execute("UPDATE playlist_tracks SET stars = ?, status = CASE WHEN ? IS NULL THEN status ELSE 'member' END,"
                         " starred_at = strftime('%Y-%m-%d %H:%M:%f', 'now'), position = NULL"
                         " WHERE playlist_id = ? AND track_id = ?", (stars, stars, playlist_id, track_id)).rowcount
    if not n:
        raise ValueError("That track isn't in this playlist")
    db.log_event(conn, "stars_changed", playlist_id=playlist_id, track_id=track_id, stars=stars)   # for replays
    return share_stars(conn, playlist_id, track_id, stars)


def share_stars(conn: sqlite3.Connection, playlist_id: int, track_id: int, stars: int | None) -> list[int]:
    """Thread #113: in a set folder, a saved DJ set's stars and Liked songs' stars are one rating (a DJ set isn't mine
    to judge "fits the set", so its stars are taste). Starring a song in a DJ set puts it in the folder's Liked songs
    with those stars (out of its Recently deleted if it was there), or sets them if it's there already; a change in
    Liked songs is copied to the folder's DJ sets that hold the song. Clearing stars clears them on the other side
    but never removes the song. My own sets don't share (their stars say how it fits that set). Returns the other
    playlists changed."""
    p = conn.execute("SELECT p.kind, p.folder_id FROM playlists p JOIN folders f ON f.id = p.folder_id"
                     " WHERE p.id = ? AND f.tab = 'sets'", (playlist_id,)).fetchone()
    if not p or p["kind"] not in ("set", "liked"):
        return []
    changed: list[int] = []
    if p["kind"] == "set":
        liked = folder_part(conn, p["folder_id"], "liked")
        if liked is None:
            return []
        have = conn.execute("SELECT stars FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                            (liked, track_id)).fetchone()
        if have is None and stars is None:
            return []
        with conn:
            if have is None:
                conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (liked, track_id))
                conn.execute("DELETE FROM removed_tracks WHERE playlist_id = ? AND track_id = ?", (liked, track_id))
                conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, stars, status, starred_at)"
                             " VALUES (?, ?, ?, 'member', strftime('%Y-%m-%d %H:%M:%f', 'now'))",
                             (liked, track_id, stars))
            elif have["stars"] != stars:
                conn.execute("UPDATE playlist_tracks SET stars = ?, status = CASE WHEN ? IS NULL THEN status ELSE"
                             " 'member' END, starred_at = strftime('%Y-%m-%d %H:%M:%f', 'now'), position = NULL"
                             " WHERE playlist_id = ? AND track_id = ?", (stars, stars, liked, track_id))
            else:
                return []
        db.log_event(conn, "stars_changed", playlist_id=liked, track_id=track_id, stars=stars,
                     via=playlist_id, added=have is None)
        changed.append(liked)
    else:
        rows = conn.execute("SELECT pt.playlist_id FROM playlist_tracks pt JOIN playlists q ON q.id = pt.playlist_id"
                            " WHERE q.folder_id = ? AND q.kind = 'set' AND pt.track_id = ? AND pt.stars IS NOT ?",
                            (p["folder_id"], track_id, stars)).fetchall()
        with conn:
            for (sid,) in rows:
                conn.execute("UPDATE playlist_tracks SET stars = ?, starred_at = strftime('%Y-%m-%d %H:%M:%f', 'now')"
                             " WHERE playlist_id = ? AND track_id = ?", (stars, sid, track_id))
        for (sid,) in rows:
            db.log_event(conn, "stars_changed", playlist_id=sid, track_id=track_id, stars=stars, via=playlist_id)
            changed.append(sid)
    return changed


def share_djset_stars(conn: sqlite3.Connection) -> int:
    """Once (thread #113): songs already starred in a set folder's saved DJ sets go into its Liked songs with those
    stars. A song already in Liked songs keeps its own stars (filled in only if it has none); one I deleted from
    Liked songs stays out. Returns how many songs were added or given stars."""
    if db.get_setting(conn, "djset_stars_shared"):
        return 0
    n = 0
    for r in conn.execute(
            "SELECT pt.playlist_id, pt.track_id, pt.stars, q.folder_id FROM playlist_tracks pt"
            " JOIN playlists q ON q.id = pt.playlist_id JOIN folders f ON f.id = q.folder_id"
            " WHERE q.kind = 'set' AND f.tab = 'sets' AND pt.stars IS NOT NULL"
            " ORDER BY pt.stars DESC").fetchall():
        liked = folder_part(conn, r["folder_id"], "liked")
        if liked is None or conn.execute(
                "SELECT 1 FROM deleted_tracks WHERE playlist_id = ? AND track_id = ? UNION ALL"
                " SELECT 1 FROM removed_tracks WHERE playlist_id = ? AND track_id = ?",
                (liked, r["track_id"], liked, r["track_id"])).fetchone():
            continue
        with conn:
            done = conn.execute("INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_id, stars, status, starred_at)"
                                " VALUES (?, ?, ?, 'member', strftime('%Y-%m-%d %H:%M:%f', 'now'))",
                                (liked, r["track_id"], r["stars"])).rowcount
            if not done:
                done = conn.execute("UPDATE playlist_tracks SET stars = ?, status = 'member',"
                                    " starred_at = strftime('%Y-%m-%d %H:%M:%f', 'now'), position = NULL"
                                    " WHERE playlist_id = ? AND track_id = ? AND stars IS NULL",
                                    (r["stars"], liked, r["track_id"])).rowcount
        n += done
    db.set_setting(conn, "djset_stars_shared", True, log=False)
    db.log_event(conn, "djset_stars_shared", songs=n)
    return n


def merge_into(conn: sqlite3.Connection, source: int, target: int) -> int:
    """Merge a playlist into another (feedback #44): its songs join the target with their stars and To rate status;
    a song in both keeps the higher stars. Returns how many songs were new to the target. (The caller deletes the
    source.)"""
    if source == target:
        raise ValueError("Pick another playlist")
    if not conn.execute("SELECT 1 FROM playlists WHERE id = ?", (target,)).fetchone():
        raise ValueError("No such playlist")
    new = 0
    with conn:
        for r in conn.execute("SELECT track_id, stars, status, added_at, starred_at, bpm_override FROM playlist_tracks"
                              " WHERE playlist_id = ?", (source,)).fetchall():
            have = conn.execute("SELECT stars FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                                (target, r["track_id"])).fetchone()
            if have:
                if (r["stars"] or 0) > (have["stars"] or 0):
                    conn.execute("UPDATE playlist_tracks SET stars = ?, status = 'member', starred_at = ?"
                                 " WHERE playlist_id = ? AND track_id = ?", (r["stars"], r["starred_at"], target, r["track_id"]))
                continue
            conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (target, r["track_id"]))
            conn.execute("DELETE FROM removed_tracks WHERE playlist_id = ? AND track_id = ?", (target, r["track_id"]))
            conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, stars, status, added_at, starred_at,"
                         " bpm_override) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (target, r["track_id"], r["stars"], r["status"], r["added_at"], r["starred_at"], r["bpm_override"]))
            new += 1
    db.log_event(conn, "playlists_merged", source=source, target=target, new=new)
    return new


def order_tracks(conn: sqlite3.Connection, playlist_id: int, ids: list[int]) -> None:
    """My own order for tracks with the same stars (dragged): these tracks in this order."""
    stars = {r[0] for r in conn.execute(f"SELECT coalesce(stars, 0) FROM playlist_tracks WHERE playlist_id = ?"
                                        f" AND track_id IN ({','.join('?' * len(ids))})", (playlist_id, *ids))}
    if len(stars) > 1:
        raise ValueError("Only tracks with the same stars can be put in order")
    with conn:
        for i, tid in enumerate(ids):
            conn.execute("UPDATE playlist_tracks SET position = ? WHERE playlist_id = ? AND track_id = ?",
                         (i, playlist_id, tid))


def track_playlists(conn: sqlite3.Connection, track_id: int) -> list[dict]:
    """Where a song can go, and whether it's there (the Add to… sheet, thread #143): playlists, set folders' Liked
    songs and my own sets (`locked`: complete, not offered). Not DJ sets: they hold their tracklist only."""
    return [{**dict(r), "image": cover_url(r["id"], r["image_path"]), "has": bool(r["has"])} for r in conn.execute(
        "SELECT p.id, p.name, p.image_path, p.folder_id, p.kind, p.locked, EXISTS (SELECT 1 FROM playlist_tracks pt"
        " WHERE pt.playlist_id = p.id AND pt.track_id = ?) AS has FROM playlists p"
        " WHERE p.kind IN ('playlist', 'liked', 'mix')"
        " ORDER BY p.position IS NULL, p.position, p.created_at, p.id",
        (track_id,))]


def add_all_songs(conn: sqlite3.Connection, source: int, target: int) -> dict:
    """Every song of a playlist (or Liked songs) into another playlist, Liked songs or one of my sets (thread #143);
    the source stays as it is, and songs the target already has are left alone. Into a playlist or Liked songs: with
    their stars, To rate staying To rate. Into a set: at its end, in the playlist's order, without stars (there they
    say how a song fits that set). Returns how many were added and already there, and the playlists whose stars
    followed (share_stars)."""
    kinds = {r["id"]: r for r in conn.execute("SELECT id, kind, locked FROM playlists WHERE id IN (?, ?)",
                                              (source, target))}
    if source == target:
        raise ValueError("Pick another playlist")
    if source not in kinds or kinds[source]["kind"] not in ("playlist", "liked"):
        raise ValueError("Only a playlist's songs can be added")
    if target not in kinds or kinds[target]["kind"] not in ("playlist", "liked", "mix"):
        raise ValueError("Songs can't be added there")
    if kinds[target]["locked"]:
        raise ValueError("That set is locked")
    mix = kinds[target]["kind"] == "mix"
    have = {r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?", (target,))}
    songs = playlist_tracks(conn, source)
    new = [t for t in songs if t["id"] not in have]
    with conn:
        if mix:                                       # (numbered afresh, as add_to_mix does: a song without a place
            order = [t["id"] for t in playlist_tracks(conn, target)]          # would otherwise come after these)
            for i, tid in enumerate(order):
                conn.execute("UPDATE playlist_tracks SET position = ? WHERE playlist_id = ? AND track_id = ?",
                             (i, target, tid))
        for i, t in enumerate(new):
            conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (target, t["id"]))
            conn.execute("DELETE FROM removed_tracks WHERE playlist_id = ? AND track_id = ?", (target, t["id"]))
            if mix:
                conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, status, position)"
                             " VALUES (?, ?, 'member', ?)", (target, t["id"], len(order) + i))
            else:
                conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, stars, status, added_at, starred_at)"
                             " VALUES (?, ?, ?, ?, coalesce(?, strftime('%Y-%m-%d %H:%M:%f', 'now')), ?)",
                             (target, t["id"], t["stars"], t["status"], t["added_at"], t["starred_at"]))
    db.log_event(conn, "playlist_songs_added", source=source, target=target, added=len(new), had=len(songs) - len(new))
    shared: set[int] = set()
    if not mix:
        for t in new:
            if t["stars"]:
                shared.update(share_stars(conn, target, t["id"], t["stars"]))
    return {"added": len(new), "had": len(songs) - len(new), "shared": sorted(shared)}


def add_to_playlist(conn: sqlite3.Connection, playlist_id: int, track_id: int, status: str = "member") -> bool:
    """Add a library track to a playlist (no stars). False if it was already there."""
    if not conn.execute("SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)).fetchone():
        raise ValueError("No such playlist")
    with conn:
        conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
        conn.execute("DELETE FROM removed_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
        return conn.execute("INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_id, status) VALUES (?, ?, ?)",
                            (playlist_id, track_id, status)).rowcount > 0


def remove_from_playlist(conn: sqlite3.Connection, playlist_id: int, track_id: int, moved: bool = False) -> None:
    """Move a track to the playlist's Recently deleted list (stars and audio kept, restorable). `moved`: it went to
    another playlist (Add to playlist…, unticked here): it just leaves this one, not into Recently deleted (#76)."""
    if is_locked(conn, playlist_id):
        raise ValueError("That set is locked")
    with conn:
        if moved:
            n = conn.execute("SELECT count(*) FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                             (playlist_id, track_id)).fetchone()[0]
        else:
            n = conn.execute("INSERT OR REPLACE INTO deleted_tracks (playlist_id, track_id, stars, status, added_at,"
                             " starred_at, bpm_override) SELECT playlist_id, track_id, stars, status, added_at, starred_at,"
                             " bpm_override FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                             (playlist_id, track_id)).rowcount
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
    if not n:
        raise ValueError("That track isn't in this playlist")


def restore_track(conn: sqlite3.Connection, playlist_id: int, track_id: int) -> None:
    """Put a recently deleted track back, with its stars."""
    with conn:
        n = conn.execute("INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_id, stars, status, added_at,"
                         " starred_at, bpm_override) SELECT playlist_id, track_id, stars, status,"
                         " coalesce(added_at, strftime('%Y-%m-%d %H:%M:%f', 'now')), starred_at, bpm_override"
                         " FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id)).rowcount
        conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
    if not n:
        raise ValueError("That track isn't in Recently deleted")
    if conn.execute("SELECT kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()[0] == "set":
        from .sets import _sync_members
        _sync_members(conn, playlist_id)               # back in its place in the tracklist (§20.11)


def delete_forever(conn: sqlite3.Connection, playlist_id: int, track_id: int) -> None:
    """Remove a recently deleted track for good: its audio goes once it's in no playlist (fingerprint kept), and a
    refresh from Spotify won't bring it back to this playlist."""
    sid = conn.execute("SELECT spotify_id FROM tracks WHERE id = ?", (track_id,)).fetchone()
    with conn:
        conn.execute("DELETE FROM deleted_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))
        conn.execute("INSERT OR IGNORE INTO removed_tracks (playlist_id, track_id) VALUES (?, ?)", (playlist_id, track_id))
        if sid and sid[0]:
            conn.execute("INSERT OR IGNORE INTO removed_spotify (playlist_id, spotify_id) VALUES (?, ?)",
                         (playlist_id, sid[0]))
    _drop_if_orphaned(conn, track_id)


def cover_from_track(conn: sqlite3.Connection, playlist_id: int, track_id: int) -> None:
    """A track's cover art as the playlist's picture."""
    t = conn.execute("SELECT art_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not t or not t["art_path"] or not resolve(t["art_path"]).exists():
        raise ValueError("That track has no cover art")
    set_cover(conn, playlist_id, resolve(t["art_path"]).read_bytes())


def sound_order(conn: sqlite3.Connection, playlist_id: int, track_id: int) -> list[int]:
    """The playlist's tracks by how close they sound to one of them (MAEST fingerprint, cosine similarity): that track
    first, then the closest; tracks without a fingerprint last."""
    import numpy as np

    me = conn.execute("SELECT embedding FROM track_embeddings WHERE track_id = ?", (track_id,)).fetchone()
    rows = conn.execute("SELECT pt.track_id, e.embedding FROM playlist_tracks pt LEFT JOIN track_embeddings e"
                        " ON e.track_id = pt.track_id WHERE pt.playlist_id = ? AND pt.track_id != ?",
                        (playlist_id, track_id)).fetchall()
    have = [r for r in rows if r["embedding"] and me]
    rest = [r["track_id"] for r in rows if not (r["embedding"] and me)]
    order = []
    if have:
        sims = np.stack([db.from_blob(r["embedding"]) for r in have]) @ db.from_blob(me["embedding"])
        order = [have[i]["track_id"] for i in np.argsort(-sims)]
    return [track_id, *order, *rest]


def similar_playlist(conn: sqlite3.Connection, track_id: int) -> int:
    """"Find similar" (feedback #39): a new playlist named after the track with this track at 5 stars, and the closest-sounding
    tracks from my playlists in its To rate section. Closeness is the MAEST fingerprint's cosine similarity alone
    (stars play no part, 2026-11-11)."""
    import numpy as np

    t = conn.execute("SELECT t.artist, t.title, t.art_path, t.bpm, e.embedding FROM tracks t"
                     " LEFT JOIN track_embeddings e ON e.track_id = t.id WHERE t.id = ?", (track_id,)).fetchone()
    if not t:
        raise ValueError("No such track")
    rows = conn.execute(
        "SELECT t.id, t.artist, t.title, t.bpm, e.embedding FROM playlist_tracks pt"
        " JOIN tracks t ON t.id = pt.track_id JOIN track_embeddings e ON e.track_id = t.id"
        " WHERE t.id != ? GROUP BY t.id", (track_id,)).fetchall() if t["embedding"] else []
    me = names.song(t["artist"], t["title"])
    rows = [r for r in rows if not names.song(r["artist"], r["title"]).same_song(me)]   # not another version of it
    # Only songs near its tempo (a half, double or 2:3 reading counts as the tempo it really is).
    if t["bpm"]:
        from .tempo import nearest
        tol = CONFIG["library"]["similar_bpm_tolerance"]
        rows = [r for r in rows if r["bpm"] and abs(nearest(r["bpm"], t["bpm"]) / t["bpm"] - 1) <= tol]
    picks = []
    if rows:
        sims = np.stack([db.from_blob(r["embedding"]) for r in rows]) @ db.from_blob(t["embedding"])
        picks, chosen = [], []
        for i in np.argsort(-sims):                  # one version of each song (2026-11-12: an extended and a plain
            song = names.song(rows[i]["artist"], rows[i]["title"])     # copy of At Night both came in)
            if any(song.same_song(c) for c in chosen):
                continue
            picks.append(rows[i]["id"]); chosen.append(song)
            if len(picks) >= CONFIG["library"]["similar_count"]:
                break

    pid = create_playlist(conn, t["title"])
    add_to_playlist(conn, pid, track_id)
    set_stars(conn, pid, track_id, 5)
    for rank, i in enumerate(picks):             # To rate shows the newest first: the closest at the top
        add_to_playlist(conn, pid, i, "added")
        with conn:
            conn.execute("UPDATE playlist_tracks SET added_at = strftime('%Y-%m-%d %H:%M:%f', 'now', ?)"
                         " WHERE playlist_id = ? AND track_id = ?", (f"-{rank} seconds", pid, i))
    if t["art_path"] and resolve(t["art_path"]).exists():
        try:
            set_cover(conn, pid, resolve(t["art_path"]).read_bytes())
        except (subprocess.SubprocessError, OSError):
            pass                                 # the playlist works without a picture
    db.log_event(conn, "similar_playlist", playlist_id=pid, track_id=track_id, picks=picks)
    return pid


def deleted_tracks(conn: sqlite3.Connection, playlist_id: int) -> list[dict]:
    purge_deleted(conn)
    return [dict(r) for r in conn.execute(
        "SELECT t.id, t.artist, t.title, t.duration_s, t.gain_db, t.art_path IS NOT NULL AS has_art,"
        " t.file_path IS NOT NULL AS has_audio, t.file_path, d.stars, d.deleted_at, t.eq"
        " FROM deleted_tracks d JOIN tracks t ON t.id = d.track_id WHERE d.playlist_id = ? ORDER BY d.deleted_at DESC",
        (playlist_id,))]


def purge_deleted(conn: sqlite3.Connection) -> int:
    """Delete for good everything in Recently deleted for longer than [library] deleted_days (0: never)."""
    if not CONFIG["library"]["deleted_days"]:
        return 0
    old = conn.execute("SELECT playlist_id, track_id FROM deleted_tracks WHERE deleted_at < datetime('now', ?)",
                       (f"-{CONFIG['library']['deleted_days']} days",)).fetchall()
    for pid, tid in old:
        delete_forever(conn, pid, tid)
    return len(old)


def _drop_if_orphaned(conn: sqlite3.Connection, track_id: int) -> None:
    """A library track in no playlist (nor any Recently deleted list) loses its audio (fingerprint and ratings stay)."""
    if conn.execute("SELECT 1 FROM playlist_tracks WHERE track_id = ? UNION SELECT 1 FROM deleted_tracks"
                    " WHERE track_id = ?", (track_id, track_id)).fetchone():
        return
    t = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t and t["file_path"] and t["file_path"].startswith(CONFIG["paths"]["library"] + "/"):
        with conn:
            conn.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (track_id,))
        db.release_audio(conn, t["file_path"])        # unless a Find music session still plays it (e.g. back)


# --- importing from Spotify ----------------------------------------------------------------

# Spotify's page gives a playlist without a description this stand-in ("Playlist · Lachlan Rush · 12 items"): not kept.
_SPOTIFY_FILLER = re.compile(r"^Playlist · .* · \d+ (items?|songs?)( · .*)?$")


def real_description(text: str | None) -> str | None:
    return None if not text or _SPOTIFY_FILLER.match(text.strip()) else text.strip()


def clean_descriptions(conn: sqlite3.Connection) -> None:
    """Drop Spotify's stand-in descriptions saved by earlier imports."""
    for pid, d in conn.execute("SELECT id, description FROM playlists WHERE description IS NOT NULL").fetchall():
        if real_description(d) is None:
            with conn:
                conn.execute("UPDATE playlists SET description = NULL WHERE id = ?", (pid,))


def fix_quality_marks(conn: sqlite3.Connection) -> int:
    """A song marked as having its M4A whose file isn't one (a Find music Add swapped it for the pool's copy, fixed
    2026-12-07) is fetched again: it never reached the laptop, and the 256k shown was wrong."""
    with conn:
        n = conn.execute("UPDATE tracks SET quality = NULL, quality_tried_at = NULL WHERE coalesce(quality, 0) >= 1"
                         " AND file_path IS NOT NULL AND lower(file_path) NOT LIKE '%.m4a'").rowcount
    if n:
        db.log_event(conn, "quality_marks_fixed", tracks=n)
    return n


def spotify_playlist_info(link: str) -> dict:
    """{'kind', 'id', 'name', 'description', 'image'} for a Spotify playlist or track link."""
    from . import spotify

    kind, sid = spotify.parse(link)
    if kind == "track":
        return {"kind": kind, "id": sid, "name": None, "description": None, "image": None}
    page = spotify._page(f"https://open.spotify.com/playlist/{sid}")
    return {"kind": kind, "id": sid, "name": spotify._meta(page, "og:title"),
            "description": real_description(spotify._meta(page, "og:description")), "image": spotify._meta(page, "og:image")}


def save_cover(conn: sqlite3.Connection, playlist_id: int, image_url: str | None) -> None:
    if not image_url:
        return
    try:
        resp = requests.get(image_url, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        db.log_event(conn, "cover_failed", playlist_id=playlist_id, reason=str(e)[:200])
        return
    folder = path("library") / "covers"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{playlist_id}.jpg"
    dest.write_bytes(resp.content)
    with conn:
        conn.execute("UPDATE playlists SET image_path = ? WHERE id = ?", (relative(dest), playlist_id))


def cover_type(data: bytes) -> str | None:
    """The picture formats accepted for a playlist, by their first bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def set_cover(conn: sqlite3.Connection, playlist_id: int, data: bytes) -> None:
    """A picture I chose for the playlist: square and small, cut from the middle, as the page would show it."""
    size = CONFIG["library"]["cover_size"]
    folder = path("library") / "covers"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{playlist_id}.jpg"
    tmp = folder / f"{playlist_id}.part.jpg"
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "image2pipe", "-i", "pipe:0",
             "-vf", f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size}",
             "-frames:v", "1", "-q:v", "3", "-update", "1", str(tmp)],
            input=data, check=True, capture_output=True, timeout=60)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    with conn:
        conn.execute("UPDATE playlists SET image_path = ? WHERE id = ?", (relative(dest), playlist_id))


def cover_url(playlist_id: int, image_path: str | None) -> str | None:
    """Changes when the picture does, so nothing keeps showing the old one."""
    if not image_path or not resolve(image_path).exists():
        return None
    return f"/cover/{playlist_id}?v={resolve(image_path).stat().st_mtime_ns}"


def match_on_youtube(yt, artists: list[str], title: str, duration_s: float):
    """The same song on YouTube Music, length within tolerance: (best match, None) or (None, reason)."""
    target = names.song(artists, title)
    results = yt.search_songs(f"{artists[0]} {title}")
    same = [r for r in results if r.duration_s and names.song(r.artist, r.title).same_song(target)]
    close = [r for r in same if abs(r.duration_s - duration_s) <= TOLERANCE]
    if not close:
        # Some releases are only on YouTube as uploads, e.g. a label's channel with "BETH - Keep It Movin'" as the
        # video's title (2026-11-11: the import missed it, the link worked): look among videos too.
        videos = [r for r in yt.search_videos(f"{artists[0]} {title}")
                  if r.duration_s and names.song(r.artist, r.title).same_song(target)]
        same += videos
        close = [r for r in videos if abs(r.duration_s - duration_s) <= TOLERANCE]
    if not close:
        return None, ("not on YouTube Music under this artist and title" if not same else
                      f"length differs (Spotify {duration_s:.0f}s; YouTube Music "
                      + ", ".join(f"{r.duration_s:.0f}s" for r in same) + ")")
    return min(close, key=lambda r: abs(r.duration_s - duration_s)), None


def keep_art(art_path: str | None) -> str | None:
    """A library copy of a cover (library/art/), so it survives the cache being cleared. Returns the new path."""
    if not art_path or not resolve(art_path).exists():
        return art_path
    if art_path.startswith(CONFIG["paths"]["library"] + "/"):
        return art_path
    dest = path("library") / "art" / resolve(art_path).name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(resolve(art_path), dest)
    return relative(dest)


def source_marks(key: str | None, file, duration_s: float | None) -> dict:
    """What a file's source says about its quality (§20.19): a song from SoundCloud already is the best M4A there is, so
    it counts as having the free one, and its real rate is kept for the page."""
    from . import soundcloud

    if not soundcloud.is_key(key):
        return {}
    size = resolve(relative(file)).stat().st_size
    kbps = round(size * 8 / duration_s / 1000) if duration_s else 0
    return {"quality": 1 if str(file).lower().endswith(".m4a") else None, "quality_tried_at": time.strftime(
        "%Y-%m-%d %H:%M:%S", time.gmtime()), "kbps": min((96, 128, 160, 256), key=lambda k: abs(k - kbps)) if kbps else None}


def store(conn: sqlite3.Connection, res, file, artist: str, title: str, origin: str, **extra) -> int:
    """Add an analysed track (analysis.Result, its audio now at `file`) to the library."""
    for what, reason in res.notes.items():
        db.log_event(conn, what, video_id=extra.get("video_id"), reason=reason)
    art = keep_art(res.art and relative(res.art))
    if art and res.art and resolve(art) != res.art:
        res.art.unlink(missing_ok=True)
    cols = {"artist": artist, "title": title, "file_path": relative(file), "duration_s": res.duration_s,
            "origin": origin, "loudness_lufs": res.lufs, "true_peak_db": res.peak, "gain_db": res.gain, "bpm": res.bpm,
            "art_path": art, **source_marks(extra.get("video_id"), file, res.duration_s), **extra}
    cols["release_date"] = cols.get("release_date") or res.published
    with conn:
        tid = conn.execute(f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           list(cols.values())).lastrowid
        db.store_embedding(conn, tid, res.model, res.embedding)
    return tid


def refetch_audio(conn: sqlite3.Connection, track_id: int, status=None) -> None:
    """Download a library track's audio again (it was deleted when the track left every playlist, e.g. with a deleted
    playlist), keeping the track, its stars and fingerprint. Raises analysis.DownloadFailed."""
    from .analysis import backend
    from .ratings import _safe, _unique

    t = conn.execute("SELECT artist, title, video_id, art_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    res = backend().analyse(t["video_id"], status=status)
    folder = path("library")
    folder.mkdir(parents=True, exist_ok=True)
    dest = _unique(folder / f"{_safe(t['artist'])} - {_safe(t['title'])}{res.file.suffix}", res.file)
    shutil.move(res.file, dest)
    art = t["art_path"] if t["art_path"] and resolve(t["art_path"]).exists() else keep_art(res.art and relative(res.art))
    with conn:
        conn.execute("UPDATE tracks SET file_path = ?, loudness_lufs = ?, true_peak_db = ?, gain_db = ?, art_path = ?,"
                     " quality = NULL WHERE id = ?", (relative(dest), res.lufs, res.peak, res.gain, art, track_id))
        for col, v in source_marks(t["video_id"], dest, res.duration_s).items():
            conn.execute(f"UPDATE tracks SET {col} = ? WHERE id = ?", (v, track_id))
    db.log_event(conn, "audio_refetched", track_id=track_id, video_id=t["video_id"])


def import_spotify(conn: sqlite3.Connection, link: str, playlist_id: int, progress=None, skip_removed: bool = True,
                   status: str = "member") -> dict:
    """Import a Spotify playlist's (or track's) tracks into a playlist. Safe to re-run: tracks already in the
    library are reused. `progress(done, total, message)` is told how far it's got. Returns
    {'added', 'reused', 'failures': [{'artist', 'title', 'reason'}]}."""
    from . import spotify
    from .analysis import AnalysisFailed, DownloadFailed, backend
    from .ratings import _safe, _unique
    from .sources import YouTubeMusic

    report = lambda done, total, msg: progress and progress(done, total, msg)
    ids = spotify.expand([link])
    yt, folder = None, path("library")
    folder.mkdir(parents=True, exist_ok=True)
    out = {"added": 0, "reused": 0, "skipped": 0, "failures": []}
    removed = {r[0] for r in conn.execute(
        "SELECT spotify_id FROM removed_spotify WHERE playlist_id = ? UNION SELECT t.spotify_id FROM deleted_tracks d"
        " JOIN tracks t ON t.id = d.track_id WHERE d.playlist_id = ? AND t.spotify_id IS NOT NULL",
        (playlist_id, playlist_id))} if skip_removed else set()
    refetch = []
    for i, sid in enumerate(ids):
        report(i - len(refetch), len(ids), "Reading Spotify")
        if sid in removed:                               # removed from this playlist: a refresh leaves it out
            out["skipped"] += 1
            continue
        row = conn.execute("SELECT id, file_path, video_id FROM tracks WHERE spotify_id = ? ORDER BY id LIMIT 1",
                           (sid,)).fetchone()
        if row:
            out["reused"] += add_to_playlist(conn, playlist_id, row[0], status)
            if not row["file_path"] and row["video_id"]:
                refetch.append(row[0])       # its audio went (e.g. with a deleted playlist): fetched again below
            continue
        try:
            t = spotify.track(sid)
        except Exception as e:
            out["failures"].append({"artist": "?", "title": f"spotify:{sid}", "reason": f"couldn't read Spotify ({e})"})
            continue
        artist = ", ".join(t.artists)
        report(i, len(ids), f"{artist} – {t.title}")
        yt = yt or YouTubeMusic()
        best, reason = match_on_youtube(yt, t.artists, t.title, t.duration_s)
        if best is None:
            out["failures"].append({"artist": artist, "title": t.title, "reason": reason})
            db.log_event(conn, "import_failed", playlist_id=playlist_id, spotify_id=sid, reason=reason)
            continue
        row = conn.execute("SELECT id FROM tracks WHERE video_id = ? AND file_path IS NOT NULL ORDER BY id LIMIT 1",
                           (best.video_id,)).fetchone()
        if row:                                          # already downloaded (e.g. a pool track): reuse it
            out["reused"] += add_to_playlist(conn, playlist_id, row[0], status)
            continue
        try:
            res = backend().analyse(best.video_id, status=lambda text: report(i, len(ids), f"{artist} – {t.title}: {text}"))
        except DownloadFailed as e:          # (or AnalysisFailed)
            what = "analysis" if isinstance(e, AnalysisFailed) else "download"
            out["failures"].append({"artist": artist, "title": t.title, "reason": f"{what} failed ({str(e)[:120]})"})
            continue
        dest = _unique(folder / f"{_safe(artist)} - {_safe(t.title)}{res.file.suffix}", res.file)
        shutil.move(res.file, dest)
        tid = store(conn, res, dest, artist, t.title, "library", video_id=best.video_id, spotify_id=sid,
                    release_date=t.release_date)
        add_to_playlist(conn, playlist_id, tid, status)
        out["added"] += 1
        db.log_event(conn, "track_imported", playlist_id=playlist_id, track_id=tid, spotify_id=sid,
                     video_id=best.video_id)
    # Tracks already in the library whose audio had gone: shown in the playlist straight away (greyed), then fetched.
    for k, tid in enumerate(refetch):
        t = conn.execute("SELECT artist, title FROM tracks WHERE id = ?", (tid,)).fetchone()
        name = f"{t['artist']} – {t['title']}"
        done = len(ids) - len(refetch) + k
        report(done, len(ids), name)
        try:
            refetch_audio(conn, tid, status=lambda text, d=done, n=name: report(d, len(ids), f"{n}: {text}"))
        except DownloadFailed as e:
            out["failures"].append({"artist": t["artist"], "title": t["title"], "reason": f"download failed ({str(e)[:120]})"})
    report(len(ids), len(ids), "Done")
    return out


def imports_to_rate(conn: sqlite3.Connection) -> set[int]:
    """Once (thread #154): songs a Spotify playlist pasted into a playlist or Liked songs put in the main list go into
    To rate, unless starred since. Returns the playlists changed."""
    from . import spotify

    if db.get_setting(conn, "imports_to_rate"):
        return set()
    changed = set()
    for j in conn.execute("SELECT * FROM jobs WHERE kind = 'add' AND playlist_id IS NOT NULL").fetchall():
        try:
            if spotify.parse(json.loads(j["payload"]).get("link") or "")[0] != "playlist":
                continue
        except ValueError:                               # a YouTube or SoundCloud link
            continue
        until = j["updated_at"] if j["state"] in ("done", "failed") else "9999"
        where = (" WHERE playlist_id = ? AND stars IS NULL AND status = 'member'"
                 " AND substr(added_at, 1, 19) BETWEEN ? AND ?")
        args = (j["playlist_id"], j["created_at"], until)
        ids = [r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks" + where, args)]
        if ids:
            with conn:
                conn.execute("UPDATE playlist_tracks SET status = 'added', position = NULL" + where, args)
            changed.add(j["playlist_id"])
            db.log_event(conn, "imports_to_rate", playlist_id=j["playlist_id"], track_ids=ids)
    db.set_setting(conn, "imports_to_rate", True, log=False)
    return changed


def youtube_video_id(link: str) -> str | None:
    """The video ID in a YouTube / YouTube Music link (watch?v=…, youtu.be/…), or None."""
    import re
    from urllib.parse import parse_qs, urlparse

    u = urlparse(link.strip())
    host = (u.hostname or "").lower()
    if host.endswith("youtu.be"):
        vid = u.path.lstrip("/").split("/")[0]
    elif "youtube.com" in host:
        vid = parse_qs(u.query).get("v", [""])[0]
    else:
        return None
    return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid or "") else None


def add_song(conn: sqlite3.Connection, link: str, playlist_id: int, progress=None) -> dict:
    """Add one song to a playlist from a Spotify track link, or a YouTube / YouTube Music or SoundCloud link (added by
    hand, so it comes back even if it was removed from this playlist before). It lands in "To rate", like every added track.
    A Spotify playlist link adds all its songs (thread #145), into To rate too (#154); songs removed from this playlist
    stay out."""
    from . import spotify
    from .analysis import AnalysisFailed, DownloadFailed, backend
    from .ratings import _safe, _unique
    from .sources import YouTubeMusic

    from . import soundcloud
    vid = youtube_video_id(link)
    sc = soundcloud.parse(link) if vid is None else None
    vid = vid or sc
    if vid is None:
        if spotify.parse(link)[0] == "playlist":
            return import_spotify(conn, link, playlist_id, progress, status="added")
        return import_spotify(conn, link, playlist_id, progress, skip_removed=False, status="added")
    report = lambda done, total, msg: progress and progress(done, total, msg)
    out = {"added": 0, "reused": 0, "skipped": 0, "failures": []}
    row = conn.execute("SELECT id FROM tracks WHERE video_id = ? AND file_path IS NOT NULL ORDER BY id LIMIT 1",
                       (vid,)).fetchone()
    if row:
        out["reused"] += add_to_playlist(conn, playlist_id, row[0], "added")
        report(1, 1, "Done")
        return out
    if sc:
        try:
            d = soundcloud.details(sc)
        except Exception as e:  # noqa: BLE001 — gone, private or copy-protected
            why = "it's copy-protected" if "DRM" in str(e) else f"SoundCloud: {str(e)[:120]}"
            d = {"title": sc.split("/")[1], "artists": [], "uploader": sc.removeprefix(soundcloud.PREFIX).split("/")[0]}
        else:
            long = (d["duration_s"] or 0) > CONFIG["sets"]["long_minutes"] * 60
            why = "it's a mix: add it as a DJ set instead" if long else \
                "SoundCloud only gives a 30-second preview" if not d["kbps"] else None
        artist, title = soundcloud.naming(d)
        if why:
            out["failures"].append({"artist": artist, "title": title, "reason": why})
            return out
    else:
        details = YouTubeMusic().api.get_song(vid).get("videoDetails", {})
        title = details.get("title") or vid
        artist = (details.get("author") or "").removesuffix(" - Topic") or "Unknown artist"
    report(0, 1, f"{artist} – {title}")
    try:
        res = backend().analyse(vid, status=lambda text: report(0, 1, f"{artist} – {title}: {text}"))
    except DownloadFailed as e:
        what = "analysis" if isinstance(e, AnalysisFailed) else "download"
        out["failures"].append({"artist": artist, "title": title, "reason": f"{what} failed ({str(e)[:120]})"})
        return out
    folder = path("library")
    folder.mkdir(parents=True, exist_ok=True)
    dest = _unique(folder / f"{_safe(artist)} - {_safe(title)}{res.file.suffix}", res.file)
    shutil.move(res.file, dest)
    tid = store(conn, res, dest, artist, title, "library", video_id=vid)
    add_to_playlist(conn, playlist_id, tid, "added")
    out["added"] += 1
    db.log_event(conn, "track_imported", playlist_id=playlist_id, track_id=tid, video_id=vid)
    report(1, 1, "Done")
    return out
