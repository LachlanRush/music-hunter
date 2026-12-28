"""DJ sets — SPEC.md §20.11 (2026-12-14).

A set is a playlist (kind 'set') with the set on top: one long audio file (a track of origin 'set', in no playlist)
and its tracklist, whose songs are found on YouTube Music and downloaded like playlist songs, then added to the set's
playlist in tracklist order.

No audio recognition (no paid services): the tracklist comes from what people have written. Best first:
  1. text I paste (e.g. copied from 1001Tracklists or MixesDB);
  2. YouTube chapters;
  3. the video's description;
  4. the best comment (most timed songs; the uploader's own counts extra; then likes).
SoundCloud (2026-12-26, §20.19): a song YouTube Music hasn't got is looked for there, and a mix there can be a set.
Mixcloud's public API no longer returns tracklists (its "sections" were empty for every show checked on 2026-12-14),
so a Mixcloud set takes its tracklist from its description or from pasted text.

Each found song is checked by sound: its fingerprint sections against the set's sections around its time. Untimed
songs are placed where they match best. Gaps (ID, not found) are compared with every analysed song in the library,
and the closest is suggested if it's close enough.
"""

import json
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import db, names
from .config import CONFIG, audio_url, path, relative, resolve

CFG = CONFIG["sets"]


# --- links ----------------------------------------------------------------------------------

def parse_link(link: str) -> tuple[str, str, str] | None:
    """(source, key, url) for a YouTube, Mixcloud or SoundCloud link, or None."""
    from urllib.parse import urlparse

    from . import soundcloud
    from .library import youtube_video_id

    link = link.strip()
    vid = youtube_video_id(link)
    if vid:
        return "youtube", vid, f"https://www.youtube.com/watch?v={vid}"
    u = urlparse(link if "://" in link else "https://" + link)
    if (u.hostname or "").lower().removeprefix("www.").removeprefix("m.") == "mixcloud.com":
        parts = [p for p in u.path.split("/") if p]
        if len(parts) >= 2 and parts[0] not in ("discover", "upload", "live", "search", "select"):
            user, show = parts[0], parts[1]
            return "mixcloud", f"mixcloud:{user}/{show}", f"https://www.mixcloud.com/{user}/{show}/"
    sc = soundcloud.parse(link)
    return ("soundcloud", sc, soundcloud.url_of(sc)) if sc else None


def download_url(key: str) -> str:
    """What yt-dlp fetches for a track key: a YouTube video ID, or a set's 'mixcloud:<user>/<show>',
    or a song's or set's 'soundcloud:<user>/<name>'."""
    if key.startswith("soundcloud:"):
        from .soundcloud import url_of
        return url_of(key)
    if key.startswith("mixcloud:"):
        return f"https://www.mixcloud.com/{key.removeprefix('mixcloud:')}/"
    return f"https://music.youtube.com/watch?v={key}"


def file_key(key: str) -> str:
    """A key made safe for a file name (Mixcloud and SoundCloud keys hold a slash)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)


# --- tracklist parsing ----------------------------------------------------------------------

@dataclass
class Line:
    start_s: float | None
    raw: str
    artist: str = ""
    title: str = ""
    is_id: bool = False
    together: bool = False      # "w/": played over the line before (same time)
    extra: dict = field(default_factory=dict)


_T = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})"
_TIME = re.compile(rf"^[\[(]?{_T}[\])]?")
_RANGE_END = re.compile(rf"^\s*[-–—~]\s*[\[(]?{_T}[\])]?")
_TRAIL_TIME = re.compile(rf"\s*[\[(]?{_T}[\])]?\s*$")
_ONLY_TIME = re.compile(rf"^[\[(]?{_T}[\])]?$")
_NUMBER = re.compile(r"^(?:#?\d{1,3}[.):]?|\d{1,3}\s*/\s*\d{1,3})\s+")
_ONLY_NUMBER = re.compile(r"^#?\d{1,3}[.)]?$")
_BULLET = re.compile(r"^[-–—•*·>►▶|]+\s*")
_SEP = re.compile(r"\s+[-–—]+\s+|\s+[-–—](?=\S)|(?<=\S)[–—]\s+")
_SEP_LOOSE = re.compile(r"(?<=\S)-\s+")
_IS = re.compile(r"^(?:is|=)\s+(?=\S)")         # (lower case: "Is This Love" is a title)
_WITH = re.compile(r"^(?:w/|with\s+|\+\s*)", re.I)
_LABEL = re.compile(r"\s*\[([^\]]*)\]\s*$")
_KEEP_BRACKETS = re.compile(r"^(?:feat|ft|with|prod|vip|remix|edit|mix|bootleg|flip|rework|dub|vocal)\b|"
                            r"\b(?:remix|edit|mix|bootleg|flip|rework|dub|vip)$", re.I)
_UNRELEASED = re.compile(r"\s*[(\[]\s*(?:unreleased|forthcoming|out soon|tba|tbc|clip|dub ?plate)[^)\]]*[)\]]", re.I)
_UNRELEASED_WORD = re.compile(r"\s*[(\[]?\s*(?:unreleased|forthcoming|dub ?plate)\s*[)\]]?\s*", re.I)
_UNKNOWN = {"id", "ids", "unknown", "tba", "tbc", ""}


def _seconds(m) -> float:
    h, mm, ss = m.group(1), m.group(2), m.group(3)
    return int(h or 0) * 3600 + int(mm) * 60 + int(ss)


def _is_unknown(part: str) -> bool:
    p = re.sub(r"[^a-z0-9 ]", " ", part.lower()).strip()
    return p in _UNKNOWN or re.fullmatch(r"(?:id ?)+", p or "id") is not None or part.strip().strip("?") == ""


def parse_line(text: str) -> Line | None:
    """One tracklist line: its time (if any) and artist / title. None if it isn't a song line."""
    raw = " ".join(text.split())
    s = _BULLET.sub("", raw)
    s = _NUMBER.sub("", s)
    start = None
    m = _TIME.match(s)
    if m:
        start = _seconds(m)
        s = s[m.end():]
        r = _RANGE_END.match(s)
        if r:
            s = s[r.end():]
        s = re.sub(r"^[\s:|.\-–—]+", "", s)
        s = _NUMBER.sub("", s)
        s = _IS.sub("", s)                         # "2:15 is Make Me Wanna - The Trip" (a reply naming a song)
    else:
        m = _TRAIL_TIME.search(s)
        if m and m.start() > 0:
            start = _seconds(m)
            s = s[:m.start()]
    if "http://" in s or "https://" in s or "www." in s:
        return None
    together = bool(_WITH.match(s))
    s = _WITH.sub("", s).strip()
    extra = {}
    if _UNRELEASED.search(s):
        extra["unreleased"] = True
        s = _UNRELEASED.sub("", s)
    while (lab := _LABEL.search(s)) and not _KEEP_BRACKETS.search(lab.group(1).strip()):
        if lab.group(1).strip():
            extra.setdefault("label", lab.group(1).strip())
        s = s[:lab.start()]
    s = s.strip()
    if m := re.search(r"\s*[-–—]+$", s):            # "southstar - (unreleased)": the artist, title unknown
        return Line(start, raw, s[:m.start()].strip(), "", True, together, extra) if m.start() else None
    parts = _SEP.split(s, maxsplit=1)
    if len(parts) != 2:                            # "unreleased- The Trip": a hyphen with a space after only
        parts = _SEP_LOOSE.split(s, maxsplit=1)
    if len(parts) != 2:
        if start is not None and _is_unknown(s):
            return Line(start, raw, "", "", True, together, extra)
        return None
    artist, title = (p.strip(" \"'“”") for p in parts)
    title = _UNRELEASED.sub("", title).strip()
    # "Unreleased - Bryson Hill" (either way round): the artist's unreleased song, title unknown (thread #102)
    for word, other in ((title, artist), (artist, title)):
        if _UNRELEASED_WORD.fullmatch(word) and other and not _is_unknown(other):
            extra["unreleased"] = True
            return Line(start, raw, other, "", True, together, extra)
    is_id = _is_unknown(artist) or _is_unknown(title)
    # A white label: "Unknown - Untitled A [STE001]" is a real record, found by its catalogue number (thread #91)
    if _anonymous(artist) and not _is_unknown(title) and names._CATALOGUE.match(extra.get("label", "")):
        extra["catalogue"] = extra["label"]
        is_id = False
    return Line(start, raw, artist, title, is_id, together, extra)


def _anonymous(artist: str) -> bool:
    """An artist line that names nobody: "Unknown", "Unknown Artist", "ID"."""
    return _is_unknown(artist) or names.fold(artist) in {"unknown artist", "unknown artists", "various", "various artists"}


def parse(text: str, need_time: bool = False) -> list[Line]:
    """A tracklist from free text. A time alone on its line (as 1001Tracklists' copied text has) belongs to the next
    song line. With need_time (descriptions and comments), only timed lines count."""
    out, pending = [], None
    for row in (text or "").splitlines():
        row = row.strip()
        if not row or _ONLY_NUMBER.match(row):
            continue
        if m := _ONLY_TIME.match(row):
            pending = _seconds(m)
            continue
        line = parse_line(row)
        if line is None:
            continue
        if line.start_s is None and pending is not None:
            line.start_s = pending
        pending = None
        if line.together and line.start_s is None and out:
            line.start_s = out[-1].start_s
        if need_time and line.start_s is None:
            continue
        out.append(line)
    if need_time and not _rising(out):
        return []
    return out


def _rising(lines: list[Line]) -> bool:
    """Times that mostly go up (a list of songs), not a list of moments people liked."""
    times = [ln.start_s for ln in lines if ln.start_s is not None]
    if len(times) < 3:
        return True
    ups = sum(b >= a for a, b in zip(times, times[1:]))
    return ups >= 0.8 * (len(times) - 1)


def from_chapters(chapters: list[dict]) -> list[Line]:
    out = []
    for c in chapters or []:
        line = parse_line(c.get("title") or "")
        if line is None:
            continue
        line.start_s = float(c.get("start_time") or 0)
        out.append(line)
    return out


# Which version of the line parser read a tracklist (kept with it): sets read by an older one are read again once, for
# lines it couldn't read. 2: 2026-12-19, "13:45 - unreleased- The Trip" (found missing 2026-12-24, thread #132: without
# it, the song before looked twice as long, and Shazam listened in the wrong places).
READER = 2


def choose(info: dict) -> tuple[str | None, list[Line], dict]:
    """The best tracklist in a set's metadata (yt-dlp info with comments): (source, lines, details)."""
    found = []
    chapters = from_chapters(info.get("chapters"))
    if sum(not ln.is_id for ln in chapters) or len(chapters) >= CFG["min_lines"]:
        found.append(("chapters", chapters, {}))
    desc = parse(info.get("description") or "", need_time=True)
    if desc:
        found.append(("description", desc, {}))
    best = None
    for c in info.get("comments") or []:
        lines = parse(c.get("text") or "", need_time=True)
        if not lines:
            continue
        score = len(lines) * (CFG["uploader_bonus"] if c.get("author_is_uploader") else 1)
        key = (score, c.get("like_count") or 0)
        if best is None or key > best[0]:
            best = (key, lines, {"author": c.get("author"), "likes": c.get("like_count") or 0,
                                 "uploader": bool(c.get("author_is_uploader"))})
    if best:
        found.append(("comment", best[1], best[2]))
    pick = next(((src, lines, details) for src, lines, details in found     # in order of preference: the first
                 if len(lines) >= CFG["min_lines"]), None)                   # with enough songs, else the longest
    if pick is None and found:
        pick = max(found, key=lambda f: len(f[1]))
    if pick is None:
        return None, [], {}
    src, lines, details = pick
    filled = fill_gaps(lines, info)
    return src, lines, {**details, "gaps_checked": True, "reader": READER, **({"filled": filled} if filled else {})}


def _named_elsewhere(info: dict) -> list[tuple[Line, int]]:
    """Every timed song line anywhere in the set's metadata (chapters, description, each comment), with its likes:
    what other people say was played when."""
    out = [(ln, 0) for ln in from_chapters(info.get("chapters"))]
    out += [(ln, 0) for ln in parse(info.get("description") or "")]
    for c in info.get("comments") or []:
        out += [(ln, c.get("like_count") or 0) for ln in parse(c.get("text") or "")]
    return [(ln, likes) for ln, likes in out if ln.start_s is not None and not ln.is_id and ln.artist and ln.title]


def fill_gaps(lines: list[Line], info: dict) -> int:
    """Lines the chosen tracklist leaves unnamed (ID, or "Unreleased - Sam Alfred") take the song another comment (or
    the description, or chapters) names at about the same time: "37:27 Sam Alfred - No More" (thread #107). A line
    with an artist only takes a song by that artist. The song most comments name wins, then likes. Returns how many
    lines were filled (in place; their raw becomes the naming line, so re-reading it gives the same song)."""
    gaps = [i for i, ln in enumerate(lines) if ln.is_id and ln.start_s is not None]
    if not gaps:
        return 0
    named = _named_elsewhere(info)
    key = lambda ln: frozenset({names.fold(strip(ln.artist)), names.fold(strip(ln.title))})
    strip = lambda part: names.strip_versions(part)[0]
    have = {key(ln) for ln in lines if not ln.is_id}
    starts = sorted({ln.start_s for ln in lines if ln.start_s is not None})
    nearest = lambda t: min(starts, key=lambda x: abs(x - t))
    filled = 0
    for i in gaps:
        gap = lines[i]
        votes: dict[tuple, list] = {}
        for ln, likes in named:
            if abs(ln.start_s - gap.start_s) > CFG["fill_within_s"] or nearest(ln.start_s) != gap.start_s:
                continue                           # (closer to another line's time: that line's song)
            a, t = names.split_artists(ln.artist), names.split_artists(ln.title)
            if gap.artist and not _is_unknown(gap.artist) and not (names.split_artists(gap.artist) & (a | t)):
                continue                           # not by the artist the line names
            if key(ln) in have:
                continue                           # a song the tracklist already has elsewhere
            v = votes.setdefault(key(ln), [0, 0, ln])
            v[0] += 1
            v[1] += likes
        if not votes:
            continue
        _, _, best = max(votes.values(), key=lambda v: (v[0], v[1]))
        extra = {k: v for k, v in best.extra.items()}
        lines[i] = Line(gap.start_s, best.raw, best.artist, best.title, False, gap.together,
                        {**extra, "filled_from": gap.raw})
        filled += 1
    return filled


def missing_lines(have: list[float], source: str | None, details: dict, info: dict) -> list[Line]:
    """Lines of a stored tracklist that the parser of its time couldn't read: those today's reading of the same source
    (for a comment, the same author's) has at a time the stored one doesn't. `have`: the stored lines' times."""
    src, fresh, now = choose(info)
    if src != source or now.get("author") != details.get("author"):
        return []                                  # (another tracklist would win now: this one is left as it is)
    return [ln for ln in fresh if ln.start_s is not None and all(abs(ln.start_s - x) > 1 for x in have)]


def place(times: list[float | None], at: float) -> int:
    """Where a line at `at` belongs among lines with these times (None: untimed): before the first later one."""
    return next((i for i, x in enumerate(times) if x is not None and x > at), len(times))


# --- metadata -------------------------------------------------------------------------------

def read_info(source: str, url: str, comments: bool = True, proxy: str | None = None) -> dict:
    """The set's metadata through yt-dlp: title, channel, duration, thumbnail, chapters, description, comments.
    (`proxy`: the PC worker reads suggested sets through PIA, §20.13.)"""
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "js_runtimes": {"node": {}}}
    if proxy:
        from .pool import _socks_local_dns
        _socks_local_dns()
        opts["proxy"] = proxy
    if source == "youtube" and comments:
        opts["getcomments"] = True
        opts["extractor_args"] = {"youtube": {"max_comments": [str(CFG["max_comments"])], "comment_sort": ["top"]}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return {"title": info.get("title"), "channel": info.get("channel") or info.get("uploader"),
            "duration": info.get("duration"), "thumbnail": info.get("thumbnail"),
            "description": info.get("description"), "chapters": info.get("chapters") or [],
            "comments": [{"text": c.get("text"), "like_count": c.get("like_count"), "author": c.get("author"),
                          "author_is_uploader": c.get("author_is_uploader"), "parent": c.get("parent")}
                         for c in info.get("comments") or []]}


# --- finding songs --------------------------------------------------------------------------

NOT_ON_YTM = "not on YouTube Music"
NOT_ON_EITHER = f"{NOT_ON_YTM} or SoundCloud"         # (starts the same: a gap for Shazam either way)


def find_song(yt, artist: str, title: str, catalogue: str | None = None):
    """The song on YouTube Music by name, without a length check (songs in a mix are cut short): an extended version
    when there is one. Tries "Artist - Title" and, failing that, the other way round (some lists are "Title - Artist").
    A white label ("Unknown - Untitled A [STE001]") is looked for among uploads by its title and catalogue number.
    Returns (Item, None) or (None, reason)."""
    if catalogue and _anonymous(artist or ""):
        return _find_white_label(yt, title, catalogue)
    searches: dict[tuple[str, str], list] = {}

    def search(kind: str, query: str) -> list:
        if (kind, query) not in searches:
            found = yt.search_songs(query) if kind == "songs" else yt.search_videos(query)
            searches[kind, query] = [r for r in found if r.video_id]
        return searches[kind, query]

    tries = []
    for a, t in ((artist, title), (title, artist)):
        target = names.song(a, t)
        if target.title and target.artists:
            tries.append((target, f"{a} {names.strip_versions(t)[0]}"))
    # Exact names first, both ways round; then near names (a hand-written list's slips, thread #102)
    for match in ("same_song", "near_song"):
        for target, query in tries:
            for kind in ("songs", "videos"):
                same = [r for r in search(kind, query) if getattr(names.song(r.artist, r.title), match)(target)]
                if same:
                    ext = [r for r in same if names.song(r.artist, r.title).is_extended]
                    return (ext or same)[0], None
    return None, f"{NOT_ON_YTM} under this artist and title"


# --- which way round (thread #104) ------------------------------------------------------------
# Some tracklists write "Title - Artist" (Sam Alfred – Paradise City's comment). find_song tries both ways, so the songs
# are found, but the lines kept the names the wrong way round wherever a line itself is shown: the player bar and lock
# screen while the set plays ("Bryson Hill" by "Unreleased"), songs not found, the suggestions' lists. Each found song
# says which way its line was written; lines not found follow the tracklist's majority.

def _way(artist: str, title: str, found_artist: str, found_title: str) -> int:
    """+1 if the song found matches the line as written (artist - title), -1 the other way round, 0 neither or both."""
    got = names.song(found_artist or "", found_title or "")

    def fits(a: str, t: str) -> bool:
        s = names.song(a, t)
        return bool(s.title and s.artists) and (got.same_song(s) or got.near_song(s))
    straight, turned = fits(artist, title), fits(title, artist)
    return int(straight and not turned) - int(turned and not straight)


def _turnable(raw: str) -> Line | None:
    """The line as its text reads, if it names an artist and a title that could be either way round (not IDs, an
    artist's unreleased song with no title, or white labels)."""
    p = parse_line(raw or "")
    if p is None or p.is_id or not p.artist or not p.title or p.extra.get("catalogue"):
        return None
    return p


def orient(rows: list[tuple[str, tuple[str, str] | None]]) -> tuple[list[tuple[str, str] | None], bool]:
    """rows: each line's text and the song found for it ((artist, title), or None). Returns each line's (artist,
    title) the right way round (None: leave the line as it is), and whether the tracklist writes titles first."""
    parsed = [_turnable(raw) for raw, _ in rows]
    votes = [_way(p.artist, p.title, *found) if p and found else 0 for p, (_, found) in zip(parsed, rows)]
    title_first = sum(v < 0 for v in votes) > sum(v > 0 for v in votes)
    out = []
    for p, v in zip(parsed, votes):
        if p is None:
            out.append(None)
        else:
            out.append((p.title, p.artist) if v < 0 or (v == 0 and title_first) else (p.artist, p.title))
    return out, title_first


def _title_first(conn: sqlite3.Connection, playlist_id: int) -> bool:
    """Whether a saved set's tracklist writes titles first, from the songs found so far."""
    return orient([(r["raw"], (r["artist"], r["title"])) for r in conn.execute(
        "SELECT l.raw, t.artist, t.title FROM set_lines l JOIN tracks t ON t.id = l.track_id"
        " WHERE l.playlist_id = ? AND l.status = 'found' AND l.shazam IS NULL", (playlist_id,))])[1]


def orient_set(conn: sqlite3.Connection, playlist_id: int) -> int:
    """Turn a saved set's lines the right way round (orient), from the songs found so far. Returns how many changed."""
    rows = conn.execute("SELECT l.position, l.raw, l.artist, l.title, l.shazam, t.artist AS fa, t.title AS ft"
                        " FROM set_lines l"
                        " LEFT JOIN tracks t ON t.id = l.track_id AND l.status = 'found'"
                        " WHERE l.playlist_id = ? ORDER BY l.position", (playlist_id,)).fetchall()
    ways, title_first = orient([(r["raw"], (r["fa"], r["ft"]) if r["fa"] is not None else None) for r in rows])
    changed = 0
    with conn:
        for r, w in zip(rows, ways):
            if r["shazam"]:                        # named by Shazam (§20.17), not by the tracklist's text
                continue
            if w and w != (r["artist"] or "", r["title"] or ""):
                conn.execute("UPDATE set_lines SET artist = ?, title = ? WHERE playlist_id = ? AND position = ?",
                             (w[0], w[1], playlist_id, r["position"]))
                changed += 1
    if changed:
        db.log_event(conn, "set_lines_turned", playlist_id=playlist_id, lines=changed, title_first=title_first)
    return changed


def orient_all(conn: sqlite3.Connection) -> int:
    """Once (thread #104, 2026-12-22): every saved set's lines and every checked suggestion's turned the right way
    round. Returns how many sets changed."""
    from . import set_suggest

    if db.get_setting(conn, "set_lines_oriented"):
        return 0
    n = sum(1 for (pid,) in conn.execute("SELECT playlist_id FROM sets").fetchall() if orient_set(conn, pid))
    n += set_suggest.orient_all(conn)
    db.set_setting(conn, "set_lines_oriented", True, log=False)
    db.log_event(conn, "set_lines_oriented", sets=n)
    return n


def _find_white_label(yt, title: str, catalogue: str):
    """An upload whose video title holds both the title and the catalogue number, as whole words (thread #91:
    "Unknown ─ Untitled A [STE001]" on soundBots' channel)."""
    finder = getattr(yt, "search_video_titles", None)
    if finder is None:
        return None, "not on YouTube Music under this title and catalogue number"
    words = lambda text: f" {names.fold(text)} "
    cat, t = words(catalogue), words(title)
    for raw, it in finder(f"{title} {catalogue}"):
        if it.video_id and cat in words(raw) and t in words(raw):
            from .sources import Item
            return Item("Unknown", f"{title} [{catalogue}]", it.duration_s, it.video_id, kind=it.kind), None
    return None, "not on YouTube Music under this title and catalogue number"


# --- sound check ----------------------------------------------------------------------------

def _chunks(conn: sqlite3.Connection, track_id: int) -> tuple[np.ndarray, np.ndarray]:
    """(sections × dims, start times) of a track's fingerprint sections."""
    rows = conn.execute("SELECT start_s, embedding FROM chunk_embeddings WHERE track_id = ? ORDER BY chunk_index",
                        (track_id,)).fetchall()
    if not rows:
        return np.zeros((0, 1), np.float32), np.zeros(0)
    return np.stack([db.from_blob(r[1]) for r in rows]), np.array([r[0] for r in rows], float)


def _windows(lines: list[dict], duration: float) -> list[tuple[float, float] | None]:
    """Each line's stretch of the set: from its start to the next different start (or default_song_s)."""
    starts = [ln["start_s"] for ln in lines]
    out = []
    for i, s in enumerate(starts):
        if s is None:
            out.append(None)
            continue
        nxt = next((x for x in starts[i + 1:] if x is not None and x > s), None)
        out.append((s, min(nxt if nxt is not None else s + CFG["default_song_s"], duration or 1e9)))
    return out


def sound_check(conn: sqlite3.Connection, playlist_id: int) -> None:
    """Compare each found song with the set around its time; place untimed found songs where they match best between
    their neighbours; suggest analysed songs for the gaps."""
    s = conn.execute("SELECT track_id, duration_s FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone()
    if not s or not s["track_id"]:
        return
    set_emb, set_t = _chunks(conn, s["track_id"])
    if not len(set_t):
        return
    duration = s["duration_s"] or float(set_t[-1] + 30)
    lines = [dict(r) for r in conn.execute("SELECT * FROM set_lines WHERE playlist_id = ? ORDER BY position",
                                           (playlist_id,))]
    # untimed lines placed first (so the windows below use their places)
    for i, ln in enumerate(lines):
        if ln["status"] != "found" or ln["start_s"] is not None and not ln["estimated"]:
            continue
        lo = max([x["start_s"] for x in lines[:i] if x["start_s"] is not None and not x["estimated"]], default=0.0)
        hi = min([x["start_s"] for x in lines[i + 1:] if x["start_s"] is not None and not x["estimated"]],
                 default=duration)
        song, _ = _chunks(conn, ln["track_id"])
        mask = (set_t >= lo - 15) & (set_t < hi)
        if not len(song) or not mask.any():
            continue
        sims = (song @ set_emb[mask].T).max(axis=0)
        k = int(np.argmax(sims >= sims.max() - 0.02))   # the first section about as close as the best: its start
        if sims[k] >= CFG["sound_check"]:
            ln["start_s"], ln["estimated"] = float(max(lo, set_t[mask][k])), 1
        else:
            ln["start_s"], ln["estimated"] = None, 0
    windows = _windows(lines, duration)
    library = None
    for ln, w in zip(lines, windows):
        ln["similarity"], ln["suggestion"] = None, None
        if w is None:
            continue
        mask = (set_t >= w[0] - 15) & (set_t < w[1])    # (not the song before's sections running into it)
        if not mask.any():
            continue
        if ln["status"] == "found" and ln["track_id"]:
            song, _ = _chunks(conn, ln["track_id"])
            if len(song):
                ln["similarity"] = round(float((song @ set_emb[mask].T).max()), 3)
        elif ln["status"] in ("id", "not_found"):
            library = library if library is not None else _library_vectors(conn, playlist_id)
            ids, names_, vecs = library
            if len(ids):
                sims = (set_emb[mask] @ vecs.T).max(axis=0)
                k = int(np.argmax(sims))
                if sims[k] >= CFG["suggest_min"]:
                    ln["suggestion"] = json.dumps({"track_id": ids[k], "artist": names_[k][0], "title": names_[k][1],
                                                   "similarity": round(float(sims[k]), 3)})
    with conn:
        for ln in lines:
            conn.execute("UPDATE set_lines SET start_s = ?, estimated = ?, similarity = ?, suggestion = ?"
                         " WHERE playlist_id = ? AND position = ?",
                         (ln["start_s"], ln["estimated"], ln["similarity"], ln["suggestion"], playlist_id,
                          ln["position"]))


def _closeness(conn: sqlite3.Connection, playlist_id: int, position: int):
    """How close a song's sections come to the set's stretch at a line, as sound_check measures it: a function of the
    song's sections, or None when the line has no time of its own or the set isn't analysed."""
    s = conn.execute("SELECT track_id, duration_s FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone()
    set_emb, set_t = _chunks(conn, s["track_id"]) if s and s["track_id"] else (None, [])
    lines = [dict(r) for r in conn.execute("SELECT position, start_s, estimated FROM set_lines WHERE playlist_id = ?"
                                           " ORDER BY position", (playlist_id,))]
    i = next((i for i, ln in enumerate(lines) if ln["position"] == position), None)
    if i is None or lines[i]["start_s"] is None or lines[i]["estimated"] or not len(set_t):
        return None
    lo, hi = _windows(lines, s["duration_s"] or float(set_t[-1] + 30))[i]
    part = set_emb[(set_t >= lo - 15) & (set_t < hi)]
    if not len(part):
        return None
    return lambda song: float((np.asarray(song, dtype=np.float32) @ part.T).max()) if len(song) else 0.0


def _library_vectors(conn: sqlite3.Connection, playlist_id: int):
    """Every analysed library song's fingerprint sections (ids, (artist, title), sections), except the set's own songs
    (a gap next to a found song otherwise "sounds like" that song)."""
    rows = conn.execute("SELECT c.track_id, t.artist, t.title, c.embedding FROM chunk_embeddings c"
                        " JOIN tracks t ON t.id = c.track_id WHERE t.origin = 'library' AND t.id NOT IN"
                        " (SELECT track_id FROM set_lines WHERE playlist_id = ? AND track_id IS NOT NULL)",
                        (playlist_id,)).fetchall()
    if not rows:
        return [], [], np.zeros((0, 1), np.float32)
    return ([r[0] for r in rows], [(r[1], r[2]) for r in rows], np.stack([db.from_blob(r[3]) for r in rows]))


# --- the set's job --------------------------------------------------------------------------

def create(conn: sqlite3.Connection, link: str) -> int:
    """A new set from a link: its playlist (kind 'set') and its row. The job then reads and downloads it."""
    parsed = parse_link(link)
    if parsed is None:
        raise ValueError("Not a YouTube, Mixcloud or SoundCloud link")
    source, key, url = parsed
    with conn:
        pid = conn.execute("INSERT INTO playlists (name, kind) VALUES (?, 'set')", ("Loading set…",)).lastrowid
        conn.execute("INSERT INTO sets (playlist_id, source, key, url) VALUES (?, ?, ?, ?)", (pid, source, key, url))
    db.log_event(conn, "set_added", playlist_id=pid, source=source, key=key)
    return pid


def save_lines(conn: sqlite3.Connection, playlist_id: int, lines: list[Line], source: str, details: dict) -> None:
    """Replace a set's tracklist. Songs already found for the same artist and title keep their match."""
    old = {(names.fold(r["artist"] or ""), names.fold(r["title"] or "")): dict(r) for r in conn.execute(
        "SELECT * FROM set_lines WHERE playlist_id = ? AND status = 'found'", (playlist_id,))}
    with conn:
        conn.execute("DELETE FROM set_lines WHERE playlist_id = ?", (playlist_id,))
        for i, ln in enumerate(lines):
            prev = old.get((names.fold(ln.artist), names.fold(ln.title)))
            status = "id" if ln.is_id else ("found" if prev else "pending")
            conn.execute("INSERT INTO set_lines (playlist_id, position, start_s, raw, artist, title, status, track_id)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (playlist_id, i, ln.start_s, ln.raw, ln.artist or None, ln.title or None, status,
                          prev and prev["track_id"]))
        conn.execute("UPDATE sets SET tracklist = ?, info = ? WHERE playlist_id = ?",
                     (source, json.dumps({**details, "lines": len(lines)}), playlist_id))
    _sync_members(conn, playlist_id)


def _sync_members(conn: sqlite3.Connection, playlist_id: int) -> None:
    """The set's playlist holds its found songs, in tracklist order (playlist_tracks.position); songs no longer in its
    tracklist leave it (not into Recently deleted)."""
    from .library import _drop_if_orphaned

    found = [r[0] for r in conn.execute("SELECT track_id FROM set_lines WHERE playlist_id = ? AND status = 'found'"
                                        " AND track_id IS NOT NULL ORDER BY position", (playlist_id,))]
    removed = {r[0] for r in conn.execute("SELECT track_id FROM deleted_tracks WHERE playlist_id = ? UNION"
                                          " SELECT track_id FROM removed_tracks WHERE playlist_id = ?",
                                          (playlist_id, playlist_id))}
    order = [t for t in dict.fromkeys(found) if t not in removed]       # (songs I removed stay out)
    members = {r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))}
    gone = members - set(order)
    with conn:
        for i, tid in enumerate(order):
            conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, status, position) VALUES (?, ?, 'member', ?)"
                         " ON CONFLICT(playlist_id, track_id) DO UPDATE SET position = excluded.position",
                         (playlist_id, tid, i))
        for tid in gone:
            conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?", (playlist_id, tid))
    for tid in gone:
        _drop_if_orphaned(conn, tid)


# Not on YouTube Music, and SoundCloud not asked yet (its reason doesn't name it)
_SC_DUE = ("(status = 'not_found' AND artist IS NOT NULL AND title IS NOT NULL"
           f" AND reason LIKE '{NOT_ON_YTM}%' AND reason NOT LIKE '%SoundCloud%')")


def known_video(ln) -> dict | None:
    """The YouTube Music video already found for a line (when the set was suggested, by Shazam, or by an earlier search
    of the set's job): {v, a, t}."""
    hint = json.loads(ln["hint"]) if ln["hint"] else None
    return hint if hint and hint.get("v") else None


def run(conn: sqlite3.Connection, playlist_id: int, progress=None, pasted: str | None = None,
        again: bool = False) -> dict:
    """The set's job: read its metadata and tracklist (or the pasted one), download and analyse the set, then find,
    download and analyse each song in its tracklist, and check them by sound. Safe to re-run. A song is looked for on
    YouTube Music once: one that isn't there stays not found, unless `again` (Try again; thread #126). Those are then
    looked for on SoundCloud, once too (§20.19)."""
    from . import soundcloud
    from .analysis import AnalysisFailed, DownloadFailed, backend
    from .library import set_cover
    from .sources import YouTubeMusic

    report = lambda done, total, msg, **more: progress and progress(done, total, msg, **more)
    s = dict(conn.execute("SELECT * FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone())
    out = {"found": 0, "reused": 0, "failures": []}
    report(0, 0, "Reading the set")
    if pasted is not None:
        lines = parse(pasted)
        if not lines:
            raise ValueError("No songs found in the pasted text (lines like “12:34 Artist - Title”)")
        save_lines(conn, playlist_id, lines, "pasted", {})
    if not s["title"] or (pasted is None and not s["tracklist"]):
        info = read_info(s["source"], s["url"], comments=pasted is None and not s["tracklist"])
        with conn:
            conn.execute("UPDATE sets SET title = ?, channel = ?, duration_s = ? WHERE playlist_id = ?",
                         (info["title"], info["channel"], info["duration"], playlist_id))
            conn.execute("UPDATE playlists SET name = ?, description = ? WHERE id = ?",
                         (info["title"] or "Set", info["channel"], playlist_id))
        if info.get("thumbnail") and not conn.execute("SELECT image_path FROM playlists WHERE id = ?",
                                                      (playlist_id,)).fetchone()[0]:
            try:                                   # (a YouTube thumbnail may be WebP: made a square JPEG like a picture)
                import requests
                r = requests.get(info["thumbnail"], timeout=30)
                r.raise_for_status()
                set_cover(conn, playlist_id, r.content)
            except Exception as e:
                db.log_event(conn, "set_cover_failed", playlist_id=playlist_id, error=str(e)[:200])
        if pasted is None and not s["tracklist"]:
            src, lines, details = choose(info)
            save_lines(conn, playlist_id, lines, src or "none", details)
            db.log_event(conn, "set_tracklist", playlist_id=playlist_id, source=src, lines=len(lines),
                         comments=len(info["comments"]), chapters=len(info["chapters"]))
        s = dict(conn.execute("SELECT * FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone())

    if pasted is None and _needs_gap_fill(conn, playlist_id, s):
        report(0, 0, "Reading the comments")
        refill_gaps(conn, playlist_id, s)
    # Lines read as IDs before the parser knew white labels by catalogue number (thread #91) are looked for now
    for r in conn.execute("SELECT position, raw FROM set_lines WHERE playlist_id = ? AND status = 'id'"
                          " AND shazam IS NULL", (playlist_id,)).fetchall():
        ln = parse_line(r["raw"])
        if ln is not None and not ln.is_id:
            with conn:
                conn.execute("UPDATE set_lines SET status = 'pending', artist = ?, title = ? WHERE playlist_id = ?"
                             " AND position = ?", (ln.artist, ln.title, playlist_id, r["position"]))
    # Lines now read as unreleased become IDs. A song not found isn't looked for again (thread #126), unless asked to
    # (again: failed downloads too) or its search never got an answer.
    for r in conn.execute("SELECT position, raw, reason, shazam FROM set_lines WHERE playlist_id = ?"
                          " AND status = 'not_found'", (playlist_id,)).fetchall():
        ln = parse_line(r["raw"])
        if ln is not None and ln.is_id and not r["shazam"]:   # (a line Shazam named keeps its name, §20.17)
            _line(conn, playlist_id, r["position"], "id", None)
            with conn:                             # (not "Bryson Hill" by "Unreleased")
                conn.execute("UPDATE set_lines SET artist = ?, title = ? WHERE playlist_id = ? AND position = ?",
                             (ln.artist or None, ln.title or None, playlist_id, r["position"]))
        elif again or (r["reason"] or "").startswith("search failed"):
            _line(conn, playlist_id, r["position"], "pending", None)
    # Songs not on YouTube Music that SoundCloud hasn't been asked for yet (e.g. a suggestion's, or named by Shazam)
    pending = [dict(r) for r in conn.execute(
        "SELECT * FROM set_lines WHERE playlist_id = ? AND (status = 'pending' OR (? AND " + _SC_DUE + "))"
        " ORDER BY position", (playlist_id, soundcloud.enabled()))]
    total = len(pending)

    def songs(done: int, msg: str, position: int | None = None) -> None:
        """Progress over the songs: the line being worked on, and whether every song left is already found (so it's
        only downloading; the page says so)."""
        report(done, total, msg, position=position, known=all(known_video(ln) for ln in pending[done:]))
    # The set's own audio first (so it can play while the songs are found)
    if not s["track_id"] or not conn.execute("SELECT file_path FROM tracks WHERE id = ?", (s["track_id"],)).fetchone()[0]:
        songs(0, f"{s['title'] or 'The set'}: downloading")
        try:
            res = backend().analyse(s["key"], status=lambda text: songs(0, f"{s['title'] or 'The set'}: {text}"))
        except DownloadFailed as e:
            what = "analysis" if isinstance(e, AnalysisFailed) else "download"
            raise RuntimeError(f"The set's {what} failed ({str(e)[:160]})") from e
        folder = path("library") / "sets"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"set-{playlist_id}-{file_key(s['key'])}{res.file.suffix}"
        shutil.move(res.file, dest)
        if s["track_id"]:                         # audio fetched again
            with conn:
                conn.execute("UPDATE tracks SET file_path = ?, gain_db = ?, loudness_lufs = ?, true_peak_db = ?"
                             " WHERE id = ?", (relative(dest), res.gain, res.lufs, res.peak, s["track_id"]))
        else:
            from .library import store
            res.bpm = None
            tid = store(conn, res, dest, s["channel"] or "Set", s["title"] or "Set", "set", video_id=s["key"])
            with conn:
                conn.execute("UPDATE sets SET track_id = ?, duration_s = coalesce(duration_s, ?) WHERE playlist_id = ?",
                             (tid, res.duration_s, playlist_id))
        db.log_event(conn, "set_downloaded", playlist_id=playlist_id, minutes=round(res.duration_s / 60, 1))
    yt = None

    def fetch(best, name: str, ln: dict, close=None) -> tuple[int | None, str | None, float | None]:
        """The song in the library, downloaded and analysed unless it's there: (track, None, …) or (None, why not, …).
        `close` (a SoundCloud upload whose names only roughly match): kept only if it's heard in the set."""
        row = conn.execute("SELECT id, file_path FROM tracks WHERE video_id = ? AND origin = 'library'"
                           " ORDER BY file_path IS NULL, id LIMIT 1", (best.video_id,)).fetchone()
        if row and row["file_path"]:
            sim = close(_chunks(conn, row["id"])[0]) if close else None
            if close and sim < CFG["sound_check"]:
                return None, "doesn't sound like the set", sim
            out["reused"] += 1
            return row["id"], None, sim
        try:
            res = backend().analyse(best.video_id, status=lambda text: songs(i, f"{name}: {text}", ln["position"]))
        except DownloadFailed as e:
            what = "analysis" if isinstance(e, AnalysisFailed) else "download"
            return None, f"{what} failed ({str(e)[:120]})", None
        sim = close(res.embedding.chunks) if close else None
        if close and sim < CFG["sound_check"]:
            for f in (res.file, res.art):
                if f is not None:
                    Path(f).unlink(missing_ok=True)
            return None, "doesn't sound like the set", sim
        from .library import source_marks, store
        from .ratings import _safe, _unique
        library = path("library")
        library.mkdir(parents=True, exist_ok=True)
        dest = _unique(library / f"{_safe(best.artist)} - {_safe(best.title)}{res.file.suffix}", res.file)
        shutil.move(res.file, dest)
        if row:                                    # known, its audio had gone: fetched again
            tid, marks = row["id"], source_marks(best.video_id, dest, res.duration_s)
            with conn:
                conn.execute("UPDATE tracks SET file_path = ? WHERE id = ?", (relative(dest), tid))
                for col, v in marks.items():
                    conn.execute(f"UPDATE tracks SET {col} = ? WHERE id = ?", (v, tid))
        else:
            tid = store(conn, res, dest, best.artist, best.title, "library", video_id=best.video_id)
        out["found"] += 1
        return tid, None, sim

    def keep_hint(ln: dict, best) -> None:
        """Found: kept with the line, so it isn't searched again."""
        ln["hint"] = json.dumps({"v": best.video_id, "a": best.artist, "t": best.title})
        with conn:
            conn.execute("UPDATE set_lines SET hint = ? WHERE playlist_id = ? AND position = ?",
                         (ln["hint"], playlist_id, ln["position"]))

    def from_soundcloud(ln: dict, name: str):
        """(song, track, None) for a line YouTube Music hasn't got, or (None, None, reason)."""
        from .sources import Item
        artist, title = ln["artist"], ln["title"]
        p = _turnable(ln["raw"]) if not ln["shazam"] else None
        if p:                                      # (the right way round, as this tracklist's songs so far say)
            artist, title = (p.title, p.artist) if _title_first(conn, playlist_id) else (p.artist, p.title)
        try:
            low: list[int] = []
            hits = soundcloud.find(artist, title, low)
        except Exception as e:  # noqa: BLE001 — the search failed: the reason stays, so the next run asks again
            db.log_event(conn, "soundcloud_search_failed", playlist_id=playlist_id, song=name, error=str(e)[:200])
            return None, None, None
        failed, tried = None, []
        for h in hits:
            close = _closeness(conn, playlist_id, ln["position"]) if h.rank == soundcloud.LOOSE else None
            if h.rank == soundcloud.LOOSE and close is None:
                continue                           # (nothing to check it against)
            best = Item(h.artist, h.title, h.duration_s, h.key)
            tid, why, sim = fetch(best, name, ln, close)
            tried.append([h.key, ["same", "near", "loose"][h.rank], round(sim, 3) if sim is not None else None, why])
            if tid is not None:
                db.log_event(conn, "soundcloud_found", playlist_id=playlist_id, song=name, tried=tried)
                return best, tid, None
            failed = failed or (why if "failed" in why else None)
        db.log_event(conn, "soundcloud_not_found", playlist_id=playlist_id, song=name, tried=tried)
        return None, None, failed or (f"{NOT_ON_EITHER} (only at {max(low)}k on SoundCloud)" if low else
                                      f"{NOT_ON_EITHER} under this artist and title")

    for i, ln in enumerate(pending):
        name = f"{ln['artist']} – {ln['title']}"
        songs(i, name, ln["position"])
        parsed = parse_line(ln["raw"])
        hint, tid = known_video(ln), None
        if ln["status"] == "not_found":            # (YouTube Music has been asked already)
            best, reason = None, ln["reason"]
        elif hint:                                 # already found, e.g. when the set was suggested (§20.13)
            from .sources import Item
            best, reason = Item(hint.get("a") or ln["artist"] or "", hint.get("t") or ln["title"] or "", None,
                                hint["v"]), None
        else:
            yt = yt or YouTubeMusic()
            try:
                best, reason = find_song(yt, ln["artist"], ln["title"],
                                         parsed.extra.get("catalogue") if parsed else None)
            except Exception as e:
                best, reason = None, f"search failed ({str(e)[:120]})"
        if best is None and (reason or "").startswith(NOT_ON_YTM) and soundcloud.enabled():
            best, tid, why = from_soundcloud(ln, name)
            reason = why or reason
        if best is None:
            _line(conn, playlist_id, ln["position"], "not_found", reason)
            continue
        if ln["status"] == "not_found" or not hint:
            keep_hint(ln, best)
        if tid is None:
            tid, reason, _ = fetch(best, name, ln)
            if tid is None:
                _line(conn, playlist_id, ln["position"], "not_found", reason)
                continue
        _line(conn, playlist_id, ln["position"], "found", None, tid)
        _sync_members(conn, playlist_id)
        db.log_event(conn, "set_song_found", playlist_id=playlist_id, track_id=tid, video_id=best.video_id)
    _sync_members(conn, playlist_id)
    orient_set(conn, playlist_id)                  # "Title - Artist" lists: names the right way round (thread #104)
    out["failures"] = [dict(r) for r in conn.execute(
        "SELECT artist, title, reason FROM set_lines WHERE playlist_id = ? AND status = 'not_found' ORDER BY position",
        (playlist_id,))]
    songs(total, "Checking by sound")
    sound_check(conn, playlist_id)
    songs(total, "Done")
    from . import shazam
    shazam.run_plan()                              # its gaps, for Shazam (§20.17)
    # A line Shazam named while this ran (its match doesn't queue a job then): looked for in a run of its own
    worked = {ln["position"] for ln in pending}
    if any(r[0] not in worked for r in conn.execute("SELECT position FROM set_lines WHERE playlist_id = ?"
                                                    " AND status = 'pending'", (playlist_id,)).fetchall()):
        from . import jobs
        jobs.enqueue(conn, "set", playlist_id)
    return out


def _needs_gap_fill(conn: sqlite3.Connection, playlist_id: int, s: dict) -> bool:
    """A set whose tracklist was read by an older parser (READER), or before gaps were filled from other comments
    (thread #107)."""
    if s["tracklist"] in (None, "none", "pasted"):
        return False
    return json.loads(s["info"] or "{}").get("reader", 1) < READER


def refill_gaps(conn: sqlite3.Connection, playlist_id: int, s: dict) -> int:
    """Read the set's metadata again: name its gaps from other comments (fill_gaps) and add the lines an older parser
    couldn't read (missing_lines); both are then looked for."""
    try:
        meta = read_info(s["source"], s["url"], comments=True)
    except Exception as e:  # noqa: BLE001 — not readable now: tried again on the next run
        db.log_event(conn, "set_gaps_failed", playlist_id=playlist_id, error=str(e)[:200])
        return 0
    rows = [dict(r) for r in conn.execute("SELECT * FROM set_lines WHERE playlist_id = ? ORDER BY position",
                                          (playlist_id,))]
    lines = []
    for r in rows:
        ln = parse_line(r["raw"]) if r["status"] == "not_found" and not r["shazam"] else None
        if ln is not None and ln.is_id:            # (looked for as a song by an older parser: "Unreleased" - "Bryson Hill")
            r.update(status="id", artist=ln.artist, title=ln.title)
        lines.append(Line(r["start_s"] if not r["estimated"] else None, r["raw"], r["artist"] or "", r["title"] or "",
                          r["status"] == "id"))
    filled = fill_gaps(lines, meta)
    with conn:
        for r, ln in zip(rows, lines):
            if r["status"] == "id" and not ln.is_id:
                conn.execute("UPDATE set_lines SET raw = ?, artist = ?, title = ?, status = 'pending', reason = NULL,"
                             " track_id = NULL, suggestion = NULL WHERE playlist_id = ? AND position = ?",
                             (ln.raw, ln.artist, ln.title, playlist_id, r["position"]))
        old = json.loads(s["info"] or "{}")
        times = [r["start_s"] if not r["estimated"] else None for r in rows]
        added = missing_lines([x for x in times if x is not None], s["tracklist"], old, meta)
        for ln in added:
            i = place(times, ln.start_s)
            times.insert(i, ln.start_s)            # the lines after it move down one (through negatives: positions are unique)
            conn.execute("UPDATE set_lines SET position = -position - 1 WHERE playlist_id = ? AND position >= ?",
                         (playlist_id, i))
            conn.execute("UPDATE set_lines SET position = -position WHERE playlist_id = ? AND position < 0", (playlist_id,))
            conn.execute("INSERT INTO set_lines (playlist_id, position, start_s, raw, artist, title, status)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?)", (playlist_id, i, ln.start_s, ln.raw, ln.artist or None,
                                                           ln.title or None, "id" if ln.is_id else "pending"))
        info = {**old, "gaps_checked": True, "reader": READER, "lines": len(times), **({"filled": filled} if filled else {})}
        conn.execute("UPDATE sets SET info = ? WHERE playlist_id = ?", (json.dumps(info), playlist_id))
    db.log_event(conn, "set_gaps_filled", playlist_id=playlist_id, filled=filled,
                 added=[ln.raw for ln in added])
    return filled


def requeue_new_finds(conn: sqlite3.Connection) -> list[int]:
    """At start-up: a set with lines read as IDs that the parser can now look for (white labels by catalogue number,
    thread #91) gets its job run again, so those songs are found without a tap on Try again."""
    from . import jobs
    queued = []
    for pid in [r[0] for r in conn.execute("SELECT DISTINCT playlist_id FROM set_lines WHERE status = 'id'")]:
        raws = [r[0] for r in conn.execute("SELECT raw FROM set_lines WHERE playlist_id = ? AND status = 'id'", (pid,))]
        if not any((ln := parse_line(raw)) is not None and not ln.is_id for raw in raws):
            continue
        if conn.execute("SELECT 1 FROM jobs WHERE playlist_id = ? AND state IN ('queued', 'running')",
                        (pid,)).fetchone():
            continue
        jobs.enqueue(conn, "set", pid)
        queued.append(pid)
    if queued:
        db.log_event(conn, "set_white_labels_requeued", playlists=queued)
    # Sets read by an older parser (thread #132), or before gaps were named from other comments (#107): their job reads
    # the tracklist again (once)
    gapped = []
    for r in conn.execute("SELECT * FROM sets").fetchall():
        pid = r["playlist_id"]
        if pid in queued or not _needs_gap_fill(conn, pid, dict(r)) or conn.execute(
                "SELECT 1 FROM jobs WHERE playlist_id = ? AND state IN ('queued', 'running')", (pid,)).fetchone():
            continue
        jobs.enqueue(conn, "set", pid)
        gapped.append(pid)
    if gapped:
        db.log_event(conn, "set_gaps_requeued", playlists=gapped)
        queued += gapped
    # Once: sets with songs not found by name, looked for again with near names (thread #102)
    if not db.get_setting(conn, "set_near_names_requeued"):
        again = []
        for pid in [r[0] for r in conn.execute(
                "SELECT DISTINCT l.playlist_id FROM set_lines l JOIN sets s ON s.playlist_id = l.playlist_id"
                " WHERE l.status = 'not_found' AND l.reason LIKE ?", (NOT_ON_YTM + "%",))]:
            if pid in queued or conn.execute("SELECT 1 FROM jobs WHERE playlist_id = ? AND state IN"
                                             " ('queued', 'running')", (pid,)).fetchone():
                continue
            jobs.enqueue(conn, "set", pid, again=True)
            again.append(pid)
        db.set_setting(conn, "set_near_names_requeued", True, log=False)
        db.log_event(conn, "set_near_names_requeued", playlists=again)
        queued += again
    # Once: songs not on YouTube Music in the sets saved so far, looked for on SoundCloud (§20.19)
    from . import soundcloud
    if soundcloud.enabled() and not db.get_setting(conn, "set_soundcloud_requeued"):
        due = []
        for (pid,) in conn.execute("SELECT DISTINCT playlist_id FROM set_lines WHERE playlist_id IN"
                                   " (SELECT playlist_id FROM sets) AND " + _SC_DUE).fetchall():
            if pid in queued or conn.execute("SELECT 1 FROM jobs WHERE playlist_id = ? AND state IN"
                                             " ('queued', 'running')", (pid,)).fetchone():
                continue
            jobs.enqueue(conn, "set", pid)
            due.append(pid)
        db.set_setting(conn, "set_soundcloud_requeued", True, log=False)
        db.log_event(conn, "set_soundcloud_requeued", playlists=due)
        queued += due
    return queued


def _line(conn, playlist_id: int, position: int, status: str, reason: str | None, track_id: int | None = None) -> None:
    with conn:
        conn.execute("UPDATE set_lines SET status = ?, reason = ?, track_id = ? WHERE playlist_id = ? AND position = ?",
                     (status, reason, track_id, playlist_id, position))


def delete(conn: sqlite3.Connection, playlist_id: int) -> None:
    """Delete a set: its playlist (songs in no other playlist lose their audio), its lines and its audio."""
    from .library import delete_playlist

    from . import set_suggest

    s = conn.execute("SELECT track_id, key FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone()
    if s:
        set_suggest.set_deleted(conn, s["key"])          # (from the suggestions: not suggested again, thread #100)
        from . import shazam
        shazam.forget(conn, s["key"])
    with conn:
        conn.execute("DELETE FROM set_lines WHERE playlist_id = ?", (playlist_id,))
        conn.execute("DELETE FROM sets WHERE playlist_id = ?", (playlist_id,))
    if s and s["track_id"]:
        t = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (s["track_id"],)).fetchone()
        with conn:
            conn.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (s["track_id"],))
        if t and t["file_path"]:
            resolve(t["file_path"]).unlink(missing_ok=True)
    delete_playlist(conn, playlist_id)


def view(conn: sqlite3.Connection, playlist_id: int) -> dict | None:
    """The set for its page: the set itself and its tracklist lines."""
    s = conn.execute("SELECT s.*, t.file_path, t.gain_db, t.art_path FROM sets s LEFT JOIN tracks t ON t.id = s.track_id"
                     " WHERE s.playlist_id = ?", (playlist_id,)).fetchone()
    if s is None:
        return None
    lines = []
    for r in conn.execute("SELECT * FROM set_lines WHERE playlist_id = ? ORDER BY position", (playlist_id,)):
        lines.append({"position": r["position"], "start_s": r["start_s"], "estimated": bool(r["estimated"]),
                      "raw": r["raw"], "artist": r["artist"], "title": r["title"], "status": r["status"],
                      "reason": r["reason"], "known": bool(known_video(r)), "track_id": r["track_id"],
                      "similarity": r["similarity"],
                      "heard": r["similarity"] is not None and r["similarity"] >= CFG["sound_check"],
                      "unreleased": bool((parse_line(r["raw"]) or Line(None, "")).extra.get("unreleased")),
                      "suggestion": json.loads(r["suggestion"]) if r["suggestion"] else None,
                      "shazam": json.loads(r["shazam"]) if r["shazam"] else None})
    return {"source": s["source"], "key": s["key"], "url": s["url"], "title": s["title"], "channel": s["channel"],
            "duration_s": s["duration_s"], "track_id": s["track_id"] if s["file_path"] else None,
            "audio": audio_url(s["track_id"], s["file_path"]) if s["file_path"] else None,
            "gain_db": s["gain_db"], "tracklist": s["tracklist"], "info": json.loads(s["info"] or "{}"),
            "overlap_s": CFG["overlap_s"], "lines": lines}
