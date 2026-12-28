"""SoundCloud (SPEC.md §20.19, 2026-12-26, thread #130, feedback #168): songs YouTube Music hasn't got — bootlegs,
edits, unreleased tracks in DJ sets — and SoundCloud links for a song or a DJ set.

Through yt-dlp, signed out: ~160 kbps AAC in an M4A (96 on some small uploads). 256 needs their paid Go+; an artist's
own free download needs an account and is rare (7% of 1,781 uploads around my artists). Copy-protected (DRM) uploads
and 30-second previews are left alone.

A SoundCloud song's `video_id` is its key, "soundcloud:<user>/<song>" (a private link's token after another slash).
Everything that needs a real YouTube video (radio, the 256 kbps fetch, Find music's DJ set songs) checks `is_key`.

Matching a tracklist line (`find`), best first:
  0. the same artist and title (names.same_song);   1. nearly (names.near_song);
  2. loosely: one of the line's artists and every word of its title are somewhere in the upload's names, and it isn't
     somebody else's remix, a mashup or a sped-up copy ("Work your body down (Kyle Starkey)" is on SoundCloud as "Works
     Your Body Down (Kyle Starkey Rework)"). Kept only if it sounds like that part of the set (sets.run).
"""

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from . import names
from .config import CONFIG

CFG = CONFIG["soundcloud"]
PREFIX = "soundcloud:"
SAME, NEAR, LOOSE = 0, 1, 2


def enabled() -> bool:
    return bool(CFG.get("enabled", True))


# --- links and keys ---------------------------------------------------------------------------

_NOT_USERS = {"discover", "search", "you", "stream", "upload", "charts", "stations", "pages", "tags", "feed", "settings",
              "messages", "notifications", "people", "library", "jobs", "terms-of-use", "imprint", "mobile", "go", "pro"}
_NOT_SONGS = {"sets", "tracks", "albums", "likes", "reposts", "popular-tracks", "followers", "following", "comments",
              "spotlight", "recommended"}


def floor() -> int:
    """The lowest rate anything is taken at by itself (thread #164: 128 AAC; a link I paste is taken as it is)."""
    return int(CFG.get("min_kbps", 128))


def is_key(key: str | None) -> bool:
    return bool(key) and key.startswith(PREFIX)


def url_of(key: str) -> str:
    return "https://soundcloud.com/" + key.removeprefix(PREFIX)


def _host(u) -> str:
    return (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")


def parse(link: str) -> str | None:
    """The key of a SoundCloud song (or mix) link, or None. The app's share links (on.soundcloud.com/…) are followed to
    the real address; ValueError if that fails."""
    link = link.strip()
    u = urlparse(link if "://" in link else "https://" + link)
    if _host(u) == "on.soundcloud.com" and u.path.strip("/"):
        u = urlparse(_follow("https://on.soundcloud.com" + u.path))
    if _host(u) != "soundcloud.com":
        return None
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2 or parts[0].lower() in _NOT_USERS or parts[1].lower() in _NOT_SONGS:
        return None
    if not all(re.fullmatch(r"[\w-]+", p) for p in parts[:3]):
        return None
    key = PREFIX + parts[0].lower() + "/" + parts[1].lower()
    return key + "/" + parts[2] if len(parts) > 2 and parts[2].startswith("s-") else key


def _follow(url: str) -> str:
    """Where a share link leads: its redirects, only while they stay on SoundCloud."""
    import requests

    for _ in range(5):
        try:
            r = requests.get(url, allow_redirects=False, timeout=15, stream=True)
            r.close()
        except requests.RequestException as e:
            raise ValueError("Couldn't open that SoundCloud share link") from e
        to = r.headers.get("Location")
        if not to:
            break
        url = requests.compat.urljoin(url, to)
        if _host(urlparse(url)) == "soundcloud.com":
            return url
        if _host(urlparse(url)) != "on.soundcloud.com":
            break
    raise ValueError("That SoundCloud share link doesn't lead to a song")


# --- what SoundCloud says ------------------------------------------------------------------------

class _Quiet:
    """yt-dlp prints refusals (copy-protected, gone) to the log; here they are answers, not trouble."""
    debug = info = warning = error = staticmethod(lambda msg: None)


def _ydl(**opts):
    import yt_dlp

    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, "skip_download": True, "logger": _Quiet,
                             "noplaylist": True, **opts})


def search(query: str) -> list[dict]:
    """SoundCloud's own search, best first: {key, title, uploader, artists, duration_s, plays}."""
    with _ydl(extract_flat=True) as y:
        found = y.extract_info(f"scsearch{CFG.get('results', 10)}:{query}", download=False)
    out = []
    for e in found.get("entries") or []:
        try:
            key = parse(e.get("webpage_url") or e.get("url") or "")
        except ValueError:
            key = None
        if key:
            out.append({"key": key, "title": e.get("title") or "", "uploader": e.get("uploader") or "",
                        "artists": list(e.get("artists") or []), "duration_s": e.get("duration"),
                        "plays": e.get("view_count") or 0})
    return out


def details(key: str) -> dict:
    """One upload: the fields of `search`, plus kbps: the best stream offered (None: only a preview). Raises (yt-dlp's
    DownloadError) when it's gone or copy-protected."""
    with _ydl() as y:
        info = y.extract_info(url_of(key), download=False)
    remember(key, info)
    full = [f for f in info.get("formats") or [] if "preview" not in (f.get("format_id") or "")]
    return {"key": key, "title": info.get("title") or "", "uploader": info.get("uploader") or "",
            "artists": list(info.get("artists") or []), "duration_s": info.get("duration"),
            "plays": info.get("view_count") or 0,
            "kbps": max((int(f.get("abr") or 128) for f in full), default=None)}


_COVERS: dict[str, tuple[str | None, str | None]] = {}      # key -> (picture, date), from a download just made


def remember(key: str, info: dict) -> None:
    pics = {t.get("id"): t.get("url") for t in info.get("thumbnails") or []}
    d = info.get("release_date") or info.get("upload_date") or ""
    while len(_COVERS) > 200:
        _COVERS.pop(next(iter(_COVERS)))
    _COVERS[key] = (pics.get("t500x500") or info.get("thumbnail"),
                    f"{d[:4]}-{d[4:6]}-{d[6:8]}" if re.fullmatch(r"\d{8}", d) else None)


def cover(key: str) -> tuple[str | None, str | None]:
    """(picture address, release date) of an upload."""
    if key not in _COVERS:
        with _ydl() as y:
            remember(key, y.extract_info(url_of(key), download=False))
    return _COVERS[key]


# --- names ------------------------------------------------------------------------------------------

_PROMO = r"free\s*(?:dl|d/l|d\.l\.?|download)s?|unreleased|out now|forthcoming|premiere|buy\s*=\s*free\s*\w*"
_PROMO_BRACKET = re.compile(rf"\s*[(\[{{][^()\[\]{{}}]*\b(?:{_PROMO})\b[^()\[\]{{}}]*[)\]}}]", re.I)
_PROMO_BARE = re.compile(rf"[\s*:|~!•-]*\b(?:{_PROMO})\b(?:\s*[*:|~!•]+|\s+-)?\s*", re.I)
_SPLIT = re.compile(r"\s+[-–—]+\s+")
_VERSION = {"remix", "edit", "mix", "bootleg", "rework", "flip", "dub", "dubb", "vip", "refix", "version", "remake", "rmx"}
_PLAIN = _VERSION | {"original", "extended", "radio", "club", "official", "audio", "full", "feat", "ft", "featuring", "the",
                     "a", "and", "x", "free", "dl", "download", "master", "remaster", "remastered", "out", "now", "hq"}
_COPIES = re.compile(r"\b(?:slowed|reverb|sped|speed(?:ed)? up|nightcore|mash\s?up|karaoke|instrumental|acapella|"
                     r"tutorial|type beat|snippet|teaser|preview|8d|cover)\b", re.I)


def clean(title: str) -> str:
    """A title without "FREE DL", "(unreleased)" and the label in brackets at its end."""
    from .sets import _KEEP_BRACKETS, _LABEL

    out = _PROMO_BARE.sub(" ", _PROMO_BRACKET.sub("", title)).strip(" -–—*|~")
    m = _LABEL.search(out)
    if m and not _KEEP_BRACKETS.search(m.group(1).strip()) and out[:m.start()].strip():
        out = out[:m.start()]
    return re.sub(r"\s+", " ", out).strip() or title.strip()


def _squeeze(text: str) -> str:
    return names.fold(text).replace(" ", "")


def _turned(title: str, artist: str) -> tuple[str, str]:
    """A "Title - Artist [Extended Mix]" upload: what's in brackets belongs to the title."""
    extra = " ".join(m.group(0).strip() for m in names._BRACKETS.finditer(artist))
    return names._BRACKETS.sub("", artist).strip() or artist.strip(), f"{title.strip()} {extra}".strip()


def naming(e: dict, line: tuple[str, str] | None = None) -> tuple[str, str]:
    """(artist, title) of an upload: from an "Artist - Title" title (turned round when the artist is plainly the second
    part), else the artist SoundCloud names or the uploader. `line`: the (artist, title) it was found for, which settles
    what the upload leaves open ("Love euphoria - Kyle Starkey [EXTENDED MIX]", "through the heart - Kyle Starkey
    Remix" for FKA's)."""
    title, by = clean(e["title"]), (e["artists"][0] if e["artists"] else e["uploader"]) or "Unknown artist"
    parts = _SPLIT.split(title, maxsplit=1)
    if len(parts) < 2 or not parts[0].strip() or not parts[1].strip():
        return by, title
    known = {_squeeze(a) for x in (*e["artists"], e["uploader"]) for a in names.split_artists(x)}
    left, right = ({_squeeze(a) for a in names.split_artists(p)} for p in parts)
    if right & known and not left & known:
        return _turned(*parts)
    if line and not left & known:
        theirs = {_squeeze(a) for a in names.split_artists(line[0])}
        if right & theirs and not left & theirs:
            return _turned(*parts)
        words = set(_words(names.strip_versions(line[1])[0])) - _PLAIN
        first = set(_words(parts[0])) - _PLAIN
        if (names.fold(parts[1]).split() or [""])[-1] in _VERSION and not theirs & (left | right) \
                and first and first <= words:
            return line[0], f"{parts[0].strip()} ({parts[1].strip(' ()[]')})"
    return parts[0].strip(), parts[1].strip()


def _words(text: str) -> list[str]:
    """Words for loose matching: plural s ignored (as names.near_song does)."""
    return [names._loose(w) for w in names.fold(text).split()]


def _rank(e: dict, artist: str, title: str) -> int | None:
    """How well an upload fits a tracklist line (SAME, NEAR, LOOSE), or None."""
    a, t = naming(e)
    by = ", ".join([*e["artists"], e["uploader"]])
    uploads = [names.song(a, t), names.song([*e["artists"], e["uploader"]], t),
               names.song([*e["artists"], e["uploader"]], clean(e["title"]))]
    if _COPIES.search(e["title"]) and not _COPIES.search(f"{artist} {title}"):
        return None
    lines = [s for s in (names.song(artist, title), names.song(title, artist)) if s.title and s.artists]
    for rank, test in ((SAME, "same_song"), (NEAR, "near_song")):
        if any(getattr(u, test)(s) for u in uploads for s in lines):
            return rank
    # Loosely: an artist of the line, every word of its title, and no other version named
    everything = f" {names.fold(' '.join((e['title'], by)))} "
    theirs = {_squeeze(x) for y in (a, by) for x in names.split_artists(y)}
    have = set(_words(everything))
    for ar, ti in ((artist, title), (title, artist)):
        who = names.split_artists(ar)
        # (a line read the other way round: all its words, or "Anthem (Liam Dunning Remix)" would lose its remixer)
        need = {w for w in _words(names.strip_versions(ti)[0] if ar == artist else f"{ar} {ti}") if w not in _PLAIN}
        if not need or not need <= have or not any(f" {x} " in everything or _squeeze(x) in theirs for x in who):
            continue
        line = set(_words(f"{ar} {ti}"))
        said = names.fold(t).split()
        both = [set(names.fold(p).split()) for p in (a, t) if need & set(_words(p)) - set(_words(ar))]
        mine = {_squeeze(e["uploader"])} & {_squeeze(x) for x in who}
        extra = {w for w in _words(names._BRACKETS.sub(lambda m: "" if names._CATALOGUE.match(m.group(1).strip())
                                                       else m.group(0), t)) if w not in _PLAIN and not w.isdigit()}
        if set(said) & _VERSION and extra - line - (set(_words(e["uploader"])) if mine else set()):
            return None                                # somebody else's remix or edit
        if any({"x", "vs"} & p for p in both) and not {"x", "vs"} & set(names.fold(ti).split()):
            return None                                # two songs at once
        return LOOSE
    return None


@dataclass
class Hit:
    key: str
    artist: str
    title: str
    duration_s: float | None
    rank: int                       # SAME, NEAR or LOOSE
    kbps: int | None = None
    own: bool = False               # on the account of one of its artists


def _own(e: dict, artist: str, title: str) -> bool:
    return _squeeze(e["uploader"]) in {_squeeze(x) for y in (artist, title) for x in names.split_artists(y)}


def versions(artist: str, title: str, fits) -> list[Hit]:
    """Uploads of a song I have, by the same names (or a letter out, never loosely), of a length that `fits` and at
    floor() or better: for a longer or better version of it (extended.py, thread #164). Raises when SoundCloud can't be asked."""
    base = re.sub(r"[^\w]+", " ", f"{artist.split(',')[0]} {names.strip_versions(title)[0]}").strip()
    found = {e["key"]: e for q in (f"{base} extended", base) for e in search(q)}
    hits = []
    for e in found.values():
        if not e["duration_s"] or not fits(e["duration_s"]) or _rank(e, artist, title) not in (SAME, NEAR):
            continue
        try:
            kbps = details(e["key"])["kbps"]
        except Exception as x:  # noqa: BLE001
            if re.search(r"DRM|\b40[34]\b|not available", str(x), re.I):     # copy-protected or gone
                continue
            raise                                      # (refused, or no connection: the song is asked for again)
        if kbps and kbps >= floor():
            hits.append(Hit(e["key"], *naming(e, (artist, title)), e["duration_s"], SAME, kbps, _own(e, artist, title)))
    return hits


def find(artist: str, title: str, low: list | None = None) -> list[Hit]:
    """A tracklist line's song on SoundCloud: the uploads that fit and can be downloaded, best first (at most
    `max_tries`). Those under floor() are left out, their rates put in `low`. Raises when the search itself fails."""
    if not enabled() or not (artist or "").strip() or not (title or "").strip():
        return []
    query = re.sub(r"[^\w]+", " ", f"{artist} {title}").strip()
    lo, hi = CONFIG["pool"]["min_duration_s"], CONFIG["sets"]["long_minutes"] * 60
    fits = []
    for i, e in enumerate(search(query)):
        if not e["duration_s"] or not lo <= e["duration_s"] <= hi:      # a preview, a clip or a whole mix
            continue
        r = _rank(e, artist, title)
        if r is not None:
            fits.append(((r, not _own(e, artist, title), i), e, r))
    hits = []
    for _, e, r in sorted(fits, key=lambda x: x[0]):
        try:
            kbps = details(e["key"])["kbps"]
        except Exception:  # noqa: BLE001 — gone or copy-protected: the next one
            continue
        if kbps and kbps < floor():
            if low is not None and r != LOOSE:
                low.append(kbps)
        elif kbps:
            hits.append(Hit(e["key"], *naming(e, (artist, title)), e["duration_s"], r, kbps))
        if len(hits) >= CFG.get("max_tries", 3):
            break
    return sorted(hits, key=lambda h: h.rank)
