"""Suggested DJ sets — SPEC.md §20.13 (2026-12-15, thread #78).

The app looks for DJ sets on YouTube by itself and lists those whose tracklist fits my taste, in the Sets tab
("Suggested"), with Add (it becomes a normal set, §20.11) and Dismiss.

- **My songs** are, per set folder (§21, 2026-12-18), the songs in its sets and its Liked songs; a folder's searches
  start with its Liked sets' Find sets button. Suggestions are scored per folder and shown on its Liked sets page.
  (Until §21: the songs in every playlist folder, shown on the Sets tab.)
- **Searching**: a round a day (`round_hours`) of YouTube searches — each folder artist's "<artist> dj set" and
  "<artist> boiler room", most-starred first; each 4–5★ song's "<artist> <title> set" (YouTube searches descriptions,
  so it finds sets that list the song); the DJs of sets I've added. A query isn't run again for `requery_days`.
  Results of 30 min–4 h are kept; an artist search's results must name the artist (title or channel).
- **Tracklist rule**: each result's tracklist is read as a set's is (chapters, description, best comment:
  sets.choose); fewer than `min_lines` songs and it's dropped (and never read again).
- **Score, from the tracklist text** (nothing is downloaded until Add): my songs in it (weighted by stars) first, then
  songs by artists I know (in those playlists, or liked in Find music; artists I mostly rate Off count against), and
  Find music + / − on the same songs a little. Shown with at least one of my songs or `min_artist_lines` songs by
  artists I know.
- **Where the work runs**: the PC worker (through PIA when it's set up, so my home address isn't spent on it) claims
  each search or read from the app (`/api/worker/setfind/…`) at the download pace; in local mode the app does it.
"""

import json
import re
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import db, names
from .config import CONFIG, audio_url

CFG = CONFIG["set_suggest"]

ARTIST_KINDS = ("artist", "boiler", "dj")


# --- what I know ----------------------------------------------------------------------------

@dataclass
class Known:
    songs: dict = field(default_factory=dict)        # title key -> [(artists, weight, stars, playlist)]
    artists: dict = field(default_factory=dict)      # folded artist -> Counter(playlist -> songs)
    value: dict = field(default_factory=dict)        # folded artist -> artist value (−1 … +1), once rated enough
    rated: dict = field(default_factory=dict)        # title key -> [(artists, value)]: Find music + (1) and − (−1)


def started(lib, folder_id: int) -> bool:
    """Find sets started for this set folder (its Liked sets' button)."""
    return bool(db.get_setting(lib, f"findsets:{folder_id}"))


def start(lib, folder_id: int) -> int:
    """Start (or run again) a set folder's Find sets: its searches are planned at once. Returns how many queued."""
    db.set_setting(lib, f"findsets:{folder_id}", True)
    forget()
    return plan_round(lib, force=True)


def started_folders(lib) -> list[int]:
    return [r[0] for r in lib.execute("SELECT id FROM folders WHERE tab = 'sets' ORDER BY id") if started(lib, r[0])]


def _folder_playlists(lib, folder_id: int | None = None) -> list[sqlite3.Row]:
    """The playlists whose songs are mine: a set folder's sets and Liked songs (§21); without a folder, those of every
    set folder whose Find sets has started."""
    want = {f.lower() for f in CFG.get("folders") or []}
    folders = [folder_id] if folder_id is not None else started_folders(lib)
    if not folders:
        return []
    rows = lib.execute("SELECT p.id, p.name, p.kind, f.name AS folder FROM playlists p JOIN folders f ON f.id = p.folder_id"
                       f" WHERE p.kind IN ('liked', 'mix') AND f.id IN ({','.join('?' * len(folders))})",
                       folders).fetchall()
    return [r for r in rows if not want or r["folder"].lower() in want]


def _weight(stars) -> float:
    w = CFG["star_weight"]
    return float(w[min(max(int(stars or 0), 0), len(w) - 1)])


_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def known(lib, folder_id: int | None = None, max_age: float = 60.0) -> Known:
    """My songs, artists and Find music ratings, from a set folder's sets and Liked songs (all started set folders
    without one); kept for a minute: read per page view."""
    with _CACHE_LOCK:
        c = _CACHE.get(folder_id)
        if c and time.monotonic() - c["at"] < max_age:
            return c["known"]
    k = Known()
    per_artist: dict[str, list[float]] = {}
    mine: set = set()
    pls = _folder_playlists(lib, folder_id)
    for p in pls:
        for r in lib.execute("SELECT t.artist, t.title, pt.stars FROM playlist_tracks pt JOIN tracks t"
                             " ON t.id = pt.track_id WHERE pt.playlist_id = ?", (p["id"],)):
            s = names.song(r["artist"] or "", r["title"] or "")
            if not s.artists or not s.title:
                continue
            k.songs.setdefault(s.title, []).append((s.artists, _weight(r["stars"]), r["stars"], p["name"]))
            key = (s.title, s.artists)
            for a in s.artists:
                k.artists.setdefault(a, Counter())[p["name"]] += 1
                if key not in mine:
                    per_artist.setdefault(a, []).append(1.0)       # a song of mine counts as an Add (as artist.py)
            mine.add(key)
    value = {1: -1, 2: 0, 3: 1}                               # Off, Close (heard), Add
    for p in pls:
        f = db.session_path(p["id"])
        if not f.exists():
            continue
        c = sqlite3.connect(f, timeout=30)
        try:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'plays'").fetchone():
                continue
            latest = {}
            for artist, title, rating in c.execute("SELECT t.artist, t.title, p.rating FROM plays p JOIN tracks t"
                                                   " ON t.id = p.track_id WHERE p.rating IS NOT NULL ORDER BY p.id"):
                s = names.song(artist or "", title or "")
                if s.artists and s.title and rating in value:
                    latest[(s.title, s.artists)] = value[rating]
        finally:
            c.close()
        for (title, arts), v in latest.items():
            if any(a2 & arts for a2, *_ in k.songs.get(title, [])):
                continue                                          # in my playlists: counted as a song of mine
            if v:
                k.rated.setdefault(title, []).append((arts, v))
            for a in arts:
                per_artist.setdefault(a, []).append(float(v))
    n = CFG["artist_min_ratings"]
    k.value = {a: sum(v) / len(v) for a, v in per_artist.items() if len(v) >= n}
    with _CACHE_LOCK:
        _CACHE[folder_id] = {"at": time.monotonic(), "known": k}
    return k


def forget() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


# --- scoring a tracklist --------------------------------------------------------------------

def _song_hit(k: Known, s: names.Song):
    best = None
    for arts, w, stars, pl in k.songs.get(s.title, []):
        if arts & s.artists and (best is None or w > best[0]):
            best = (w, stars, pl)
    return best


def score(k: Known, lines: list[dict]) -> dict:
    """How well a tracklist fits: my songs in it (points by stars), songs by artists I know, Find music + / −."""
    songs, artist_lines, disliked, finds = 0.0, 0, 0, 0.0
    matched, seen, known_artists, line_artists = [], set(), set(), set()
    fits = Counter()
    for ln in lines:
        if ln.get("shazam"):                       # named by Shazam (§20.17)
            ln = {**ln, "artist": ln["shazam"].get("a") or "", "title": ln["shazam"].get("t") or "", "is_id": False}
        if ln.get("is_id") or not ln.get("artist") or not ln.get("title"):
            continue
        # both ways round, as sets.find_song (some lists are "Title - Artist")
        cands = [names.song(ln["artist"], ln["title"]), names.song(ln["title"], ln["artist"])]
        cands = [s for s in cands if s.artists and s.title]
        if not cands:
            continue
        hit = next(((s, h) for s in cands if (h := _song_hit(k, s))), None)
        if hit:
            s, (w, stars, pl) = hit
            if (s.title, s.artists) in seen:
                continue
            seen.add((s.title, s.artists))
            songs += w
            fits[pl] += 2
            known_artists |= {a for a in s.artists if a in k.artists}
            matched.append({"artist": ln["artist"], "title": ln["title"], "kind": "song", "stars": stars,
                            "playlist": pl, "start_s": ln.get("start_s")})
            continue
        s = cands[0]
        rated = next((v for t in cands for arts, v in k.rated.get(t.title, []) if arts & t.artists), 0)
        if rated:
            finds += CFG["find_music_weight"] * rated
            matched.append({"artist": ln["artist"], "title": ln["title"], "kind": "add" if rated > 0 else "off",
                            "start_s": ln.get("start_s")})
        arts = set().union(*(t.artists for t in cands)) if len(cands) > 1 else s.artists
        mine = [a for a in arts if a in k.artists]
        values = [k.value[a] for a in arts if a in k.value]
        if values and min(values) <= CFG["disliked_below"] and not any(v > 0 for v in values):
            disliked += 1
        elif mine or any(v > 0 for v in values):
            artist_lines += 1
            these = set(mine) | {a for a in arts if k.value.get(a, 0) > 0}
            known_artists |= these
            line_artists |= these
            for a in mine:
                fits[k.artists[a].most_common(1)[0][0]] += 1
            if not rated:
                matched.append({"artist": ln["artist"], "title": ln["title"], "kind": "artist",
                                "start_s": ln.get("start_s")})
    return {"songs": round(songs, 2), "artist_lines": artist_lines, "disliked": disliked, "finds": round(finds, 2),
            "rest": round(artist_lines - disliked + finds, 2), "artists": len(known_artists),
            "line_artists": len(line_artists),        # (each once, however many songs: djsets.set_value)
            "fits": fits.most_common(1)[0][0] if fits else None, "matched": matched}


def shown(parts: dict) -> bool:
    return parts["songs"] > 0 or parts["artist_lines"] >= CFG["min_artist_lines"]


# --- on YouTube Music? (thread #91) ---------------------------------------------------------
# A set whose tracklist is full of IDs, unreleased songs or songs YouTube Music doesn't have isn't worth suggesting
# (DART & Kyle Starkey at Paradise City: 13 of 20 found). Each line is looked for as a set's song would be
# (sets.find_song: searches only, nothing downloaded) before the set is shown; it needs `min_found` of its lines.
# Above that floor the share found is a weight, not a cut (thread #101, 2026-12-22): at 80% as a cut, 44 of the first
# 48 sets checked were hidden, a set with 4 of my songs at 78% among them; now a set full of my songs with gaps can
# still rank high, and between two similar sets the fuller one wins.

def value(parts: dict, found=None, total=None) -> float:
    """A suggestion's place in the list: my songs, plus `rest_weight` for each line by an artist I know (net of
    disliked artists and Find music + / −), times the share of its tracklist on YouTube Music (1 if not known)."""
    share = found / total if total and found is not None else 1.0
    return (parts["songs"] + CFG.get("rest_weight", 0.3) * parts["rest"]) * share


def _read(ln: dict):
    """A stored tracklist line read with today's parser (it may know more than when it was stored, e.g. white
    labels by catalogue number): artist, title, is it an ID, is it marked unreleased."""
    from . import sets

    parsed = sets.parse_line(ln.get("raw") or "")
    if parsed is None:
        return ln.get("artist"), ln.get("title"), bool(ln.get("is_id")), False
    return parsed.artist, parsed.title, parsed.is_id, bool(parsed.extra.get("unreleased"))


def check_one(lib, yt) -> bool:
    """Look for the songs of the best-fitting suggestion not checked yet. False when there's none."""
    from . import priority, sets

    # Fit judged against every set folder, Find sets started or not (thread #120): a set that fits one feeds its Liked
    # songs' Find music.
    ks = [known(lib, f) for (f,) in lib.execute("SELECT id FROM folders WHERE tab = 'sets' ORDER BY id")] or [known(lib)]
    best = None
    for r in lib.execute("SELECT video_id, lines, checked FROM set_candidates WHERE state = 'read'"
                         " AND checked_at IS NULL"):
        ls = json.loads(r["lines"] or "[]")
        for k in ks:
            parts = score(k, ls)
            if shown(parts):
                key = (value(parts), parts["artists"])
                if best is None or key > best[0]:
                    best = (key, r["video_id"], ls, json.loads(r["checked"] or "null"))
    if best is None:
        return False
    _, video_id, ls, before = best
    before = before if isinstance(before, list) and len(before) == len(ls) else [None] * len(ls)
    total = len(ls)
    # Every named song is searched, however many IDs and unreleased lines the set has (thread #120, 2026-12-22): the
    # floor only decides whether the set itself is listed; its found songs feed Liked songs' Find music (djsets.py).
    checked = []
    for ln, hit in zip(ls, before):               # songs found at an earlier check aren't searched again
        artist, title, is_id, _ = _read(ln)
        if hit is None and not is_id and artist and title:
            parsed = sets.parse_line(ln.get("raw") or "")
            priority.yield_to_player()
            try:
                item, _ = sets.find_song(yt, artist, title, parsed.extra.get("catalogue") if parsed else None)
            except Exception as e:  # noqa: BLE001 — a failed search: stop; the next maintenance pass tries again
                db.log_event(lib, "set_check_failed", video_id=video_id, error=str(e)[:200])
                return False
            if item is not None:
                hit = {"v": item.video_id, "a": item.artist, "t": item.title}
        checked.append(hit)
    found = sum(1 for h in checked if h)
    _orient(ls, checked)                          # "Title - Artist" lists turned the right way round (thread #104)
    with lib:
        lib.execute("UPDATE set_candidates SET checked = ?, found = ?, lines = ?, checked_at = datetime('now')"
                    " WHERE video_id = ?", (json.dumps(checked), found, json.dumps(ls), video_id))
    db.log_event(lib, "set_checked", video_id=video_id, found=found, total=total, searched=True)
    return True


def _orient(ls: list[dict], checked: list) -> int:
    """A stored tracklist's lines turned the right way round from the songs found for them (sets.orient), in place.
    Returns how many changed."""
    from . import sets

    hits = checked if isinstance(checked, list) and len(checked) == len(ls) else [None] * len(ls)
    ways, _ = sets.orient([(ln.get("raw") or "", (h["a"], h["t"]) if h else None) for ln, h in zip(ls, hits)])
    changed = 0
    for ln, w in zip(ls, ways):
        if w and w != (ln.get("artist") or "", ln.get("title") or ""):
            ln["artist"], ln["title"] = w
            changed += 1
    return changed


def orient_all(lib) -> int:
    """Every suggestion checked so far, its lines turned the right way round (once, from sets.orient_all)."""
    n = 0
    for r in lib.execute("SELECT video_id, lines, checked FROM set_candidates WHERE lines IS NOT NULL"
                         " AND checked IS NOT NULL").fetchall():
        ls = json.loads(r["lines"] or "[]")
        if _orient(ls, json.loads(r["checked"] or "null")):
            with lib:
                lib.execute("UPDATE set_candidates SET lines = ? WHERE video_id = ?", (json.dumps(ls), r["video_id"]))
            n += 1
    return n


def fits_youtube(found, total) -> bool:
    return bool(total) and found is not None and found / total >= CFG["min_found"]


_CHECKS = {"thread": None}


def run_checks() -> None:
    """Check suggestions waiting for it, here on the Pi (searches, as pulls do), in a background thread."""
    t = _CHECKS["thread"]
    if t is not None and t.is_alive() or not CFG["enabled"]:
        return

    def loop():
        from .sources import YouTubeMusic

        lib = db.connect_library()
        yt = None
        try:
            while True:
                yt = yt or YouTubeMusic()
                if not check_one(lib, yt):
                    break
        except Exception as e:  # noqa: BLE001 — the next maintenance pass tries again
            db.log_event(lib, "set_check_failed", error=str(e)[:200])
        run_previews()                                    # sets newly shown are downloaded for a preview
    _CHECKS["thread"] = threading.Thread(target=loop, daemon=True, name="set-check")
    _CHECKS["thread"].start()


# --- planning the searches ------------------------------------------------------------------

def _artist_names(artist: str) -> list[str]:
    """The credited artists, as written (for a search), e.g. 'Sam Alfred & Luuk Van Dijk' -> both."""
    out = []
    for part in names._ARTIST_SPLIT.split(names._BRACKETS.sub("", artist or "")):
        part = part.strip()
        if part and names.fold(part) and part not in out:
            out.append(part)
    return out


def dj_names(title: str) -> list[str]:
    """The DJs named at the start of a set's title ("X CLUB. | Boiler Room: Sydney", "Benwal b2b Sam Alfred at …")."""
    out = []
    t = title or ""
    head = re.split(r"\s*(?:\||@|//|\s[-–—]\s|\bat\b|\blive\b|:|\(|\[)\s*", t, maxsplit=1, flags=re.I)[0]
    for part in re.split(r"\s+(?:b2b|b3b|&|x|and|vs\.?)\s+", head, flags=re.I):
        part = part.strip(" .-–—")
        if 2 <= len(part) <= 40 and not re.search(r"\b(set|mix|boiler room|festival|radio|podcast)\b", part, re.I):
            out.append(part)
    return out


def queries(lib) -> list[dict]:
    """Every search the round could run, best first: {text, kind, about, priority}."""
    stars_by_artist: Counter = Counter()
    shown_name: dict[str, str] = {}
    songs = []
    folders = started_folders(lib)
    for p in _folder_playlists(lib):
        for r in lib.execute("SELECT t.artist, t.title, pt.stars FROM playlist_tracks pt JOIN tracks t"
                             " ON t.id = pt.track_id WHERE pt.playlist_id = ?", (p["id"],)):
            arts = _artist_names(r["artist"])
            for a in arts:
                stars_by_artist[names.fold(a)] += r["stars"] or 1
                shown_name.setdefault(names.fold(a), a)
            if (r["stars"] or 0) >= 4 and arts:
                title = names.strip_versions(r["title"] or "")[0]
                if title:
                    songs.append((r["stars"], arts[0], title))
    out, seen = [], set()

    def add(text, kind, about, priority):
        key = text.lower()
        if key not in seen:
            seen.add(key)
            out.append({"text": text, "kind": kind, "about": about, "priority": priority})

    for folded, n in stars_by_artist.most_common():
        a = shown_name[folded]
        add(f"{a} dj set", "artist", a, n * 1.0)
        add(f"{a} boiler room", "boiler", a, n * 0.6)
    for stars, a, title in sorted(songs, reverse=True):
        add(f"{a} {title} set", "song", a, stars * 0.8)
    for (title,) in lib.execute(                              # the DJs of sets saved in those folders' Liked sets
            "SELECT s.title FROM sets s JOIN playlists p ON p.id = s.playlist_id WHERE s.title IS NOT NULL"
            f" AND p.folder_id IN ({','.join('?' * len(folders)) or 'NULL'})", folders):
        for dj in dj_names(title):
            add(f"{dj} dj set", "dj", dj, 8.0)
    out.sort(key=lambda q: -q["priority"])
    return out


def plan_round(lib, force: bool = False) -> int:
    """Queue the day's searches (up to `searches_per_round` waiting, none run in the last `requery_days`). Returns how
    many were queued."""
    if not CFG["enabled"]:
        return 0
    last = float(db.get_setting(lib, "set_suggest_round_at", 0) or 0)
    if not force and time.time() - last < CFG["round_hours"] * 3600:
        return 0
    n = 0                                     # searches still waiting count towards the round (the PC may be off)
    pending = lib.execute("SELECT count(*) FROM set_searches WHERE state IN ('queued', 'claimed')").fetchone()[0]
    for q in queries(lib):
        if pending + n >= CFG["searches_per_round"]:
            break
        row = lib.execute("SELECT state, ran_at FROM set_searches WHERE query = ?", (q["text"],)).fetchone()
        if row and (row["state"] in ("queued", "claimed") or (row["ran_at"] and lib.execute(
                "SELECT ? > datetime('now', ?)", (row["ran_at"], f"-{CFG['requery_days']} days")).fetchone()[0])):
            continue
        with lib:
            lib.execute("INSERT INTO set_searches (query, kind, about, priority, state, queued_at)"
                        " VALUES (?, ?, ?, ?, 'queued', datetime('now')) ON CONFLICT(query) DO UPDATE SET"
                        " state = 'queued', priority = excluded.priority, queued_at = excluded.queued_at",
                        (q["text"], q["kind"], q["about"], q["priority"]))
        n += 1
    db.set_setting(lib, "set_suggest_round_at", time.time(), log=False)
    db.log_event(lib, "set_search_round", queued=n)
    return n


def waiting(lib) -> bool:
    return lib.execute("SELECT 1 FROM set_searches WHERE state = 'queued' UNION ALL"
                       " SELECT 1 FROM set_candidates WHERE state = 'unread' UNION ALL"
                       " SELECT 1 FROM set_candidates WHERE state = 'read' AND reread = 1 LIMIT 1").fetchone() is not None


# --- the work: claimed by the PC worker (or run here in local mode) ---------------------------

def claim(lib) -> dict | None:
    """The next read (a found set's metadata and comments) or search, for the worker."""
    stale = f"-{CFG['claim_timeout_minutes']} minutes"
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'unread' WHERE state = 'claimed' AND claimed_at < datetime('now', ?)",
                    (stale,))
        lib.execute("UPDATE set_searches SET state = 'queued' WHERE state = 'claimed' AND claimed_at < datetime('now', ?)",
                    (stale,))
        lib.execute("UPDATE set_candidates SET reread = 1 WHERE reread = 2 AND claimed_at < datetime('now', ?)", (stale,))
        c = lib.execute("SELECT video_id FROM set_candidates WHERE state = 'unread' ORDER BY found_at, video_id"
                        " LIMIT 1").fetchone()
        if c:
            lib.execute("UPDATE set_candidates SET state = 'claimed', claimed_at = datetime('now') WHERE video_id = ?",
                        (c[0],))
            return {"kind": "read", "video_id": c[0], "url": f"https://www.youtube.com/watch?v={c[0]}"}
        c = lib.execute("SELECT video_id FROM set_candidates WHERE state = 'read' AND reread = 1 ORDER BY video_id"
                        " LIMIT 1").fetchone()
        if c:                                          # read before by an older parser (thread #132)
            lib.execute("UPDATE set_candidates SET reread = 2, claimed_at = datetime('now') WHERE video_id = ?", (c[0],))
            return {"kind": "read", "again": True, "video_id": c[0], "url": f"https://www.youtube.com/watch?v={c[0]}"}
        s = lib.execute("SELECT query FROM set_searches WHERE state = 'queued' ORDER BY priority DESC, query"
                        " LIMIT 1").fetchone()
        if s:
            lib.execute("UPDATE set_searches SET state = 'claimed', claimed_at = datetime('now') WHERE query = ?", (s[0],))
            return {"kind": "search", "query": s[0], "results": CFG["results_per_search"]}
    return None


def search(query: str, n: int, proxy: str | None = None) -> list[dict]:
    """YouTube search results (flat: no page per video): id, title, channel, duration."""
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    if proxy:
        from .pool import _socks_local_dns
        _socks_local_dns()
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"ytsearch{int(n)}:{query}", download=False)
    return [{"id": e.get("id"), "title": e.get("title"), "channel": e.get("channel") or e.get("uploader"),
             "duration": e.get("duration")} for e in (res or {}).get("entries") or [] if e and e.get("id")]


def read(url: str, proxy: str | None = None) -> dict:
    """A found set's tracklist, chosen as a set's is: what the worker sends back."""
    from . import sets

    info = sets.read_info("youtube", url, comments=True, proxy=proxy)
    src, lines, details = sets.choose(info)
    return {"title": info["title"], "channel": info["channel"], "duration": info["duration"], "source": src,
            "details": details, "comments": len(info["comments"]),
            "lines": [{"start_s": ln.start_s, "raw": ln.raw, "artist": ln.artist, "title": ln.title,
                       "is_id": ln.is_id, "together": ln.together} for ln in lines]}


def _whole_word(needle: str, hay: str) -> bool:
    n = names.fold(needle)
    return bool(n) and re.search(rf"(?:^| ){re.escape(n)}(?: |$)", names.fold(hay)) is not None


def receive_search(lib, query: str, entries: list[dict]) -> int:
    """A search's results: sets of the right length (naming the artist, for an artist search) wait to be read."""
    q = lib.execute("SELECT * FROM set_searches WHERE query = ?", (query,)).fetchone()
    if q is None:
        return 0
    taken = {r[0] for r in lib.execute("SELECT key FROM sets")}
    new = 0
    with lib:
        for e in entries:
            d = e.get("duration") or 0
            if not (CFG["min_minutes"] * 60 <= d <= CFG["max_minutes"] * 60):
                continue
            if q["kind"] in ARTIST_KINDS and not _whole_word(q["about"] or "", f"{e.get('title')} {e.get('channel')}"):
                continue
            state = "added" if e["id"] in taken else "unread"
            new += lib.execute("INSERT OR IGNORE INTO set_candidates (video_id, title, channel, duration_s, query, state)"
                               " VALUES (?, ?, ?, ?, ?, ?)", (e["id"], e.get("title"), e.get("channel"), d, query,
                                                             state)).rowcount
        lib.execute("UPDATE set_searches SET state = 'done', ran_at = datetime('now'), results = ? WHERE query = ?",
                    (new, query))
    db.log_event(lib, "set_search", query=query, results=len(entries), new=new)
    return new


def receive_read(lib, video_id: str, body: dict) -> str:
    """A found set's tracklist: kept if it has enough songs (and scored), else dropped for good."""
    if body.get("retry"):                                   # YouTube refusing for now: read it later
        with lib:
            lib.execute("UPDATE set_candidates SET state = 'unread' WHERE video_id = ?", (video_id,))
        return "unread"
    if body.get("error"):
        state, lines = "failed", []
    else:
        lines = body.get("lines") or []
        songs = sum(1 for ln in lines if not ln.get("is_id") and ln.get("artist") and ln.get("title"))
        state = "read" if songs >= CFG["min_lines"] else "no_tracklist"
    with lib:
        lib.execute("UPDATE set_candidates SET state = ?, read_at = datetime('now'), title = coalesce(?, title),"
                    " channel = coalesce(?, channel), duration_s = coalesce(?, duration_s), tracklist = ?, details = ?,"
                    " lines = ?, error = ? WHERE video_id = ?",
                    (state, body.get("title"), body.get("channel"), body.get("duration"), body.get("source"),
                     json.dumps(body.get("details") or {}), json.dumps(lines) if state == "read" else None,
                     (body.get("error") or "")[:300] or None, video_id))
    if state == "read":
        parts = score(known(lib), lines)
        db.log_event(lib, "set_suggested", video_id=video_id, shown=shown(parts),
                     **{k: parts[k] for k in ("songs", "artist_lines", "disliked", "finds", "artists", "fits")})
    else:
        db.log_event(lib, "set_unsuitable", video_id=video_id, state=state, error=(body.get("error") or "")[:200] or None)
    return state


def reread_old(lib) -> int:
    """Once (thread #132, 2026-12-26): suggestions that fit a set folder, read before the parser could read lines like
    "13:45 - unreleased- The Trip" (2026-12-19), are read again for the lines they're missing. Returns how many."""
    if db.get_setting(lib, "set_tracklists_reread"):
        return 0
    ks = [known(lib, f) for (f,) in lib.execute("SELECT id FROM folders WHERE tab = 'sets' ORDER BY id")]
    ids = [r["video_id"] for r in lib.execute("SELECT video_id, lines FROM set_candidates WHERE state = 'read'"
                                              " AND read_at < '2026-12-20'").fetchall()
           if any(shown(score(k, json.loads(r["lines"] or "[]"))) for k in ks)]
    with lib:
        lib.executemany("UPDATE set_candidates SET reread = 1 WHERE video_id = ?", [(v,) for v in ids])
    db.set_setting(lib, "set_tracklists_reread", True, log=False)
    db.log_event(lib, "set_tracklists_reread", sets=len(ids))
    return len(ids)


def receive_reread(lib, video_id: str, body: dict) -> int:
    """A suggestion's tracklist read again: only the lines it was missing are added (as sets.missing_lines), so what
    was found and named stays. New songs are then looked for, new gaps heard. Returns how many lines were added."""
    from . import sets

    r = lib.execute("SELECT * FROM set_candidates WHERE video_id = ? AND state = 'read'", (video_id,)).fetchone()
    if body.get("error") or r is None:                      # (YouTube refusing for now: later; else left as it is)
        with lib:
            lib.execute("UPDATE set_candidates SET reread = ? WHERE video_id = ?",
                        (1 if body.get("retry") else None, video_id))
        return 0
    ls, hits = json.loads(r["lines"] or "[]"), json.loads(r["checked"] or "null")
    details, now = json.loads(r["details"] or "{}"), body.get("details") or {}
    same = body.get("source") == r["tracklist"] and now.get("author") == details.get("author")
    added = []
    for ln in (body.get("lines") or []) if same else []:
        times = [x.get("start_s") for x in ls]
        if ln.get("start_s") is None or any(x is not None and abs(x - ln["start_s"]) <= 1 for x in times):
            continue
        i = sets.place(times, ln["start_s"])
        ls.insert(i, ln)
        if isinstance(hits, list) and len(hits) == len(ls) - 1:
            hits.insert(i, None)
        added.append(ln)
    named = any(not ln.get("is_id") and ln.get("artist") and ln.get("title") for ln in added)
    with lib:
        lib.execute("UPDATE set_candidates SET reread = NULL, lines = ?, checked = ?, details = ?,"
                    " checked_at = CASE WHEN ? THEN NULL ELSE checked_at END WHERE video_id = ?",
                    (json.dumps(ls), json.dumps(hits) if hits is not None else None,
                     json.dumps({**details, **({"reader": now["reader"]} if now.get("reader") else {})}), named, video_id))
        if added:                                           # its audio downloaded again if that's what its new gaps need
            lib.execute("UPDATE shazam_sets SET tried_at = NULL WHERE key = ?", (video_id,))
    db.log_event(lib, "set_reread", video_id=video_id, added=[ln.get("raw") for ln in added])
    return len(added)


def do(item: dict, proxy: str | None = None) -> dict:
    """Carry out a claimed item: the body to send back."""
    if item["kind"] == "search":
        return {"query": item["query"], "entries": search(item["query"], item["results"], proxy)}
    try:
        return read(item["url"], proxy)
    except Exception as e:  # noqa: BLE001 — yt-dlp raises many kinds
        from .analysis import refusal
        return {"error": str(e)[:300], "retry": refusal(str(e)) == "blocked"}


def receive(lib, item: dict, body: dict) -> None:
    if item["kind"] == "search":
        receive_search(lib, item["query"], body.get("entries") or [])
    elif item.get("again"):
        receive_reread(lib, item["video_id"], body)
    else:
        receive_read(lib, item["video_id"], body)


_LOCAL = {"thread": None}


def run_local() -> None:
    """Local mode (no PC worker): do the waiting work here, paced, in a background thread."""
    t = _LOCAL["thread"]
    if t is not None and t.is_alive():
        return

    def loop():
        lib = db.connect_library()
        while (item := claim(lib)) is not None:
            try:
                receive(lib, item, do(item))
            except Exception as e:  # noqa: BLE001
                db.log_event(lib, "set_search_failed", item=item, error=str(e)[:200])
                if item["kind"] == "search":
                    with lib:
                        lib.execute("UPDATE set_searches SET state = 'done', ran_at = datetime('now') WHERE query = ?",
                                    (item["query"],))
            time.sleep(CONFIG["pool"]["download_delay_seconds"])
        run_checks()
    _LOCAL["thread"] = threading.Thread(target=loop, daemon=True, name="set-suggest")
    _LOCAL["thread"].start()


# --- the list in the app --------------------------------------------------------------------

def suggestions(lib, folder_id: int, limit: int | None = None) -> dict:
    """A set folder's Suggested list (its Liked sets page): read sets that fit, best first (my songs, then artists I
    know)."""
    if not started(lib, folder_id):
        return {"items": [], "show": CFG["shown"], "searching": False, "read": 0, "started": False}
    k = known(lib, folder_id)
    taken = {r[0] for r in lib.execute("SELECT key FROM sets")}
    items = []
    for r in lib.execute("SELECT * FROM set_candidates WHERE state = 'read'"):
        if r["video_id"] in taken:
            continue
        ls = json.loads(r["lines"] or "[]")
        parts = score(k, ls)
        if not shown(parts):
            continue
        if not fits_youtube(r["found"], len(ls)):         # not checked yet, or too much missing (thread #91)
            continue
        items.append({"video_id": r["video_id"], "title": r["title"], "channel": r["channel"],
                      "duration_s": r["duration_s"], "url": f"https://www.youtube.com/watch?v={r['video_id']}",
                      "image": f"https://i.ytimg.com/vi/{r['video_id']}/mqdefault.jpg", "tracklist": r["tracklist"],
                      "lines": len(ls), "found": r["found"], "value": round(value(parts, r["found"], len(ls)), 3),
                      "preview": _preview_state(lib, r),
                      # (the bar names the song playing in a preview, as in a saved set)
                      "tl": [{"s": ln.get("start_s"), "a": (ln.get("shazam") or {}).get("a") or ln.get("artist"),
                              "t": (ln.get("shazam") or {}).get("t") or ln.get("title")} for ln in ls
                             if (ln.get("shazam") or not ln.get("is_id")) and ln.get("start_s") is not None], **parts})
    items.sort(key=lambda x: (-x["value"], -x["artists"], x["video_id"]))
    counts = dict(lib.execute("SELECT state, count(*) FROM set_candidates GROUP BY state").fetchall())
    queued = lib.execute("SELECT count(*) FROM set_searches WHERE state IN ('queued', 'claimed')").fetchone()[0]
    show = CFG["shown"]
    # A few spares beyond those shown, so a dismissed one is replaced at once (thread #87).
    return {"items": items[: limit or show + CFG.get("spare", 5)], "show": show, "searching": bool(queued or counts.get("unread") or counts.get("claimed")
                                            or (_CHECKS["thread"] is not None and _CHECKS["thread"].is_alive())),
            "read": counts.get("read", 0) + counts.get("added", 0) + counts.get("dismissed", 0), "started": True}


def add(lib, video_id: str, folder_id: int | None = None) -> int:
    """Add a suggested set: a normal set (§20.11) with the tracklist already read, saved in the folder's Liked sets
    (§21); returns its playlist."""
    from . import sets

    r = lib.execute("SELECT * FROM set_candidates WHERE video_id = ?", (video_id,)).fetchone()
    if r is None:
        raise KeyError(video_id)
    existing = lib.execute("SELECT playlist_id FROM sets WHERE key = ?", (video_id,)).fetchone()
    if existing:
        pid = existing[0]
    else:
        pid = sets.create(lib, f"https://www.youtube.com/watch?v={video_id}")
        if r["lines"]:
            lines = [sets.Line(start_s=ln.get("start_s"), raw=ln.get("raw") or "", artist=ln.get("artist") or "",
                               title=ln.get("title") or "", is_id=bool(ln.get("is_id")),
                               together=bool(ln.get("together"))) for ln in json.loads(r["lines"])]
            sets.save_lines(lib, pid, lines, r["tracklist"] or "comment", json.loads(r["details"] or "{}"))
            # Already looked for on YouTube Music: neither the songs found nor those that weren't there are searched
            # again (thread #126). A set not (fully) checked yet has its missing songs searched by its job.
            hints = json.loads(r["checked"] or "[]")
            searched = bool(r["checked_at"]) and len(hints) == len(lines)
            with lib:
                for i, h in enumerate(hints):
                    if h:
                        lib.execute("UPDATE set_lines SET hint = ? WHERE playlist_id = ? AND position = ?",
                                    (json.dumps(h), pid, i))
                    elif searched and lines[i].artist and lines[i].title:
                        lib.execute("UPDATE set_lines SET status = 'not_found', reason = ? WHERE playlist_id = ?"
                                    " AND position = ? AND status = 'pending'", (sets.NOT_ON_YTM, pid, i))
            from . import shazam
            shazam.carry(lib, video_id)                # gaps Shazam named while it was a suggestion (§20.17)
        _adopt_preview(lib, r, pid)
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'added', playlist_id = ? WHERE video_id = ?", (pid, video_id))
        if folder_id is not None:
            lib.execute("UPDATE playlists SET folder_id = ? WHERE id = ?", (folder_id, pid))
    parts = score(known(lib, folder_id), json.loads(r["lines"] or "[]"))
    db.log_event(lib, "set_suggestion_added", video_id=video_id, playlist_id=pid, songs=parts["songs"],
                 artist_lines=parts["artist_lines"])
    return pid


def dismiss(lib, video_id: str) -> None:
    with lib:
        n = lib.execute("UPDATE set_candidates SET state = 'dismissed' WHERE video_id = ?", (video_id,)).rowcount
    if n:
        db.log_event(lib, "set_dismissed", video_id=video_id)
        drop_preview(lib, video_id)
        run_previews()                                  # the one taking its place


def set_deleted(lib, key: str) -> None:
    """A saved DJ set deleted: if it came from the suggestions, it doesn't come back as one (deleting it says no)."""
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'dismissed', playlist_id = NULL WHERE video_id = ?"
                    " AND state = 'added'", (key,))


def recheck_missed(lib) -> int:
    """Once (thread #102, 2026-12-19): suggestions checked before near names were accepted ("Backward Step" for
    "Backwards Step") look again for the songs they missed (only those; songs found are kept). Returns how many."""
    if db.get_setting(lib, "set_near_names_rechecked"):
        return 0
    with lib:
        n = lib.execute("UPDATE set_candidates SET checked_at = NULL WHERE state = 'read' AND checked LIKE '%null%'"
                        ).rowcount
    db.set_setting(lib, "set_near_names_rechecked", True, log=False)
    db.log_event(lib, "set_near_names_rechecked", sets=n)
    return n


def recheck_unreleased(lib) -> int:
    """Once (thread #107, 2026-12-19): suggestions checked when songs marked unreleased counted as missing unsearched
    look for those now (many have come out since); songs found before are kept. Returns how many."""
    if db.get_setting(lib, "set_unreleased_rechecked"):
        return 0
    with lib:
        n = lib.execute("UPDATE set_candidates SET checked_at = NULL WHERE state = 'read' AND checked_at IS NOT NULL"
                        " AND (lines LIKE '%nreleased%' OR lines LIKE '%orthcoming%' OR lines LIKE '%ub plate%'"
                        " OR lines LIKE '%ubplate%')").rowcount
    db.set_setting(lib, "set_unreleased_rechecked", True, log=False)
    db.log_event(lib, "set_unreleased_rechecked", sets=n)
    return n


def search_text_skipped(lib) -> int:
    """Once (thread #120, 2026-12-22): suggestions judged on their text alone (too many IDs or lines without a title
    to reach the floor, so never searched; thread #101 re-checked those at 50–79% on 2026-12-22) are searched now:
    their found songs feed Liked songs' Find music whether or not the set itself is listed. Returns how many."""
    if db.get_setting(lib, "set_text_skipped_searched"):
        return 0
    with lib:
        n = lib.execute("UPDATE set_candidates SET checked_at = NULL WHERE state = 'read' AND checked IS NULL"
                        " AND checked_at IS NOT NULL").rowcount
    db.set_setting(lib, "set_text_skipped_searched", True, log=False)
    db.log_event(lib, "set_text_skipped_searched", sets=n)
    return n


def reenter_removed(lib) -> int:
    """Once (thread #100, 2026-12-19): the DJ sets saved from the suggestions and deleted since (thread #116 removed
    those in no folder) go back into the suggestions, shown again where they fit a set folder. Returns how many."""
    if db.get_setting(lib, "removed_djsets_reentered"):
        return 0
    with lib:
        n = lib.execute("UPDATE set_candidates SET state = 'read', playlist_id = NULL WHERE state = 'added'"
                        " AND lines IS NOT NULL AND video_id NOT IN (SELECT key FROM sets)").rowcount
    db.set_setting(lib, "removed_djsets_reentered", True, log=False)
    if n:
        db.log_event(lib, "djsets_reentered", sets=n)
    return n


# --- previews (thread #100) -------------------------------------------------------------------
# YouTube doesn't play on my phone, so a suggested set is downloaded before I listen: the sets shown on a started
# folder's Liked sets, and `preview_extra` more, one at a time, at the quality a set's audio is always fetched at
# (~130 kbps, on the PC with the set's fingerprint, so Add needs nothing more for it). Tapping one plays it in the app.
# Add keeps the file as the set's audio (its M4A, ~256 kbps where offered, then follows: db.SET_AUDIO); a set that
# leaves the list (dismissed, added elsewhere, pushed down) loses its file.

_PREVIEWS: dict = {"thread": None, "current": None, "again": False}


def _preview_file(lib, track_id) -> str | None:
    if not track_id:
        return None
    from .config import resolve
    r = lib.execute("SELECT file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    return r["file_path"] if r and r["file_path"] and resolve(r["file_path"]).exists() else None


def _preview_state(lib, r) -> dict:
    """ready (with its track) · downloading · waiting · failed (tried again later) · off."""
    if not CFG.get("preview", True):
        return {"state": "off"}
    tid = r["preview_track_id"]
    rel = _preview_file(lib, tid)
    if rel:
        g = lib.execute("SELECT gain_db, duration_s FROM tracks WHERE id = ?", (tid,)).fetchone()
        return {"state": "ready", "track_id": tid, "audio": audio_url(tid, rel), "gain_db": g["gain_db"], "duration_s": g["duration_s"]}
    if _PREVIEWS["current"] == r["video_id"]:
        return {"state": "downloading"}
    if r["preview_error"]:
        return {"state": "failed", "error": r["preview_error"]}
    return {"state": "waiting"}


def wanted_previews(lib) -> list[str]:
    """The suggestions to have downloaded: those shown on each started set folder's Liked sets, and a couple more."""
    n = CFG["shown"] + CFG.get("preview_extra", 2)
    out: list[str] = []
    for f in started_folders(lib):
        for it in suggestions(lib, f, limit=n)["items"][:n]:
            if it["video_id"] not in out:
                out.append(it["video_id"])
    return out


def drop_preview(lib, video_id: str) -> None:
    """A suggestion's downloaded audio goes (its track and fingerprint too: nothing else uses them)."""
    from .config import resolve
    r = lib.execute("SELECT preview_track_id FROM set_candidates WHERE video_id = ?", (video_id,)).fetchone()
    tid = r and r["preview_track_id"]
    if not tid:
        return
    t = lib.execute("SELECT file_path FROM tracks WHERE id = ?", (tid,)).fetchone()
    with lib:
        lib.execute("UPDATE set_candidates SET preview_track_id = NULL WHERE video_id = ?", (video_id,))
        if not lib.execute("SELECT 1 FROM sets WHERE track_id = ?", (tid,)).fetchone():
            lib.execute("DELETE FROM chunk_embeddings WHERE track_id = ?", (tid,))
            lib.execute("DELETE FROM track_embeddings WHERE track_id = ?", (tid,))
            lib.execute("DELETE FROM tracks WHERE id = ?", (tid,))
    if t and t["file_path"] and not lib.execute("SELECT 1 FROM sets WHERE track_id = ?", (tid,)).fetchone():
        resolve(t["file_path"]).unlink(missing_ok=True)
    db.log_event(lib, "set_preview_dropped", video_id=video_id)


def _prune(lib, wanted: list[str]) -> None:
    for (vid,) in lib.execute("SELECT video_id FROM set_candidates WHERE preview_track_id IS NOT NULL").fetchall():
        if vid not in wanted and vid != _PREVIEWS["current"]:
            drop_preview(lib, vid)


def preview_one(lib) -> bool:
    """Download the next suggestion wanted and not downloaded yet. False when there's none."""
    import shutil

    from . import priority, sets
    from .analysis import DownloadFailed, backend
    from .config import path, relative

    wanted = wanted_previews(lib)
    _prune(lib, wanted)
    retry = f"-{CFG.get('preview_retry_hours', 24)} hours"
    for vid in wanted:
        r = lib.execute("SELECT * FROM set_candidates WHERE video_id = ?", (vid,)).fetchone()
        if r is None or _preview_file(lib, r["preview_track_id"]):
            continue
        if r["preview_error"] and r["preview_tried_at"] and lib.execute(
                "SELECT ? > datetime('now', ?)", (r["preview_tried_at"], retry)).fetchone()[0]:
            continue
        priority.yield_to_player()
        _PREVIEWS["current"] = vid
        with lib:
            lib.execute("UPDATE set_candidates SET preview_tried_at = datetime('now') WHERE video_id = ?", (vid,))
        t0 = time.monotonic()
        try:
            res = backend().analyse(vid)
        except DownloadFailed as e:
            with lib:
                lib.execute("UPDATE set_candidates SET preview_error = ? WHERE video_id = ?", (str(e)[:200], vid))
            db.log_event(lib, "set_preview_failed", video_id=vid, error=str(e)[:200])
            return True
        finally:
            _PREVIEWS["current"] = None
        folder = path("library") / "sets"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"preview-{sets.file_key(vid)}{res.file.suffix}"
        shutil.move(res.file, dest)
        if res.art:
            Path(res.art).unlink(missing_ok=True)       # (the list shows YouTube's thumbnail)
            res.art = None
        res.bpm = None
        r = lib.execute("SELECT * FROM set_candidates WHERE video_id = ?", (vid,)).fetchone()
        if r["preview_track_id"] and lib.execute("SELECT 1 FROM tracks WHERE id = ?", (r["preview_track_id"],)).fetchone():
            tid = r["preview_track_id"]                    # (a row left without its file)
            with lib:
                lib.execute("UPDATE tracks SET file_path = ?, gain_db = ?, loudness_lufs = ?, true_peak_db = ?,"
                            " duration_s = ? WHERE id = ?",
                            (relative(dest), res.gain, res.lufs, res.peak, res.duration_s, tid))
        else:
            from .library import store
            tid = store(lib, res, dest, r["channel"] or "Set", r["title"] or "Set", "set", video_id=vid)
        with lib:
            lib.execute("UPDATE set_candidates SET preview_track_id = ?, preview_error = NULL WHERE video_id = ?",
                        (tid, vid))
        db.log_event(lib, "set_preview_ready", video_id=vid, track_id=tid, minutes=round(res.duration_s / 60, 1),
                     seconds=round(time.monotonic() - t0))
        if r["state"] != "read":                          # dismissed or added meanwhile
            if r["state"] == "added" and r["playlist_id"]:
                _adopt_preview(lib, r, r["playlist_id"])
            else:
                drop_preview(lib, vid)
        return True
    return False


def run_previews() -> None:
    """Download the suggestions wanted, in a background thread (one at a time; the PC does the work)."""
    if not CFG["enabled"] or not CFG.get("preview", True):
        return
    t = _PREVIEWS["thread"]
    if t is not None and t.is_alive():
        _PREVIEWS["again"] = True                          # the list changed: looked at again when this one's done
        return

    def loop():
        lib = db.connect_library()
        try:
            while True:
                _PREVIEWS["again"] = False
                if not preview_one(lib) and not _PREVIEWS["again"]:
                    break
        except Exception as e:  # noqa: BLE001 — the next maintenance pass tries again
            db.log_event(lib, "set_preview_failed", error=str(e)[:200])
        finally:
            lib.close()
        from . import shazam
        shazam.run_plan()                                  # gaps clipped from the previews downloaded (§20.17)
    _PREVIEWS["thread"] = threading.Thread(target=loop, daemon=True, name="set-preview")
    _PREVIEWS["thread"].start()


def _adopt_preview(lib, r, pid: int) -> None:
    """Add: the downloaded preview becomes the set's own audio (the set's job then skips downloading it)."""
    import shutil

    from . import sets
    from .config import path, relative, resolve

    tid = r["preview_track_id"]
    rel = _preview_file(lib, tid)
    if not rel:
        return
    s = lib.execute("SELECT track_id FROM sets WHERE playlist_id = ?", (pid,)).fetchone()
    if s is None or (s["track_id"] and _preview_file(lib, s["track_id"])):
        return
    src = resolve(rel)
    dest = path("library") / "sets" / f"set-{pid}-{sets.file_key(r['video_id'])}{src.suffix}"
    shutil.move(src, dest)
    d = lib.execute("SELECT duration_s FROM tracks WHERE id = ?", (tid,)).fetchone()["duration_s"]
    with lib:
        lib.execute("UPDATE tracks SET file_path = ? WHERE id = ?", (relative(dest), tid))
        lib.execute("UPDATE sets SET track_id = ?, duration_s = coalesce(duration_s, ?) WHERE playlist_id = ?",
                    (tid, d, pid))
        lib.execute("UPDATE set_candidates SET preview_track_id = NULL WHERE video_id = ?", (r["video_id"],))
        lib.execute("UPDATE playlists SET name = ? WHERE id = ? AND name = 'Loading set…'", (r["title"] or "Set", pid))
    db.log_event(lib, "set_preview_kept", video_id=r["video_id"], playlist_id=pid, track_id=tid)
