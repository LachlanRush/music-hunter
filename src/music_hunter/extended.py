"""The longest version of every song (SPEC.md §20.20, thread #164: the playlists are for DJing, so a longer mix is worth
more than a better rate). Each song in the set folders, then in the other playlists, is looked for once on YouTube Music
(official tracks and videos, ~256 kbps, and uploads, ~128) and SoundCloud (its real rate), and the best version swapped in:

- **A longer version wins**, down to [soundcloud] min_kbps (128 AAC), even over a 256 kbps shorter one. Longer: more
  than `min_longer_pct` % and more than `min_longer_s` s (`free_longer_s` when it costs no quality).
- **At about the same length the better rate wins**: a song at 128 takes SoundCloud's 160 or an official 256.
- Never a shorter one (more than `min_longer_pct` % or `max_shorter_s` s), nor one it had before.

The PC downloads and analyses it, and it's kept only if it sounds like the same recording (MAEST fingerprints at least
`min_similarity` apart): never a remix, an edit or a cover. Stars, playlists and places stay as they were; its beat grid
is worked out again, and my 8-bar marks and saved transitions are carried over to the same moments (carry.py), in locked sets
too. The 256 kbps fetch and the laptop copy follow for the new file.

It runs in the background, one song at a time, giving way while any playlist's Find music is busy. Songs still without
~256 kbps are looked for again every `recheck_days`. The songs there on 2026-12-28 were searched by a script in the
build (tastetest/replays/versions_sweep.py): versions_found.json holds what it found, so the Pi only tries those.

History: 2026-11-11 (feedback #41) official extended mixes only; 2026-11-12 an upload stuck at ~130 kbps swapped for the
official version, up to 25% shorter (10 songs lost 12–24%: no longer done). 2026-12-27 (thread #158): a version I ask for by
hand goes in [extended.wanted] (`swap_wanted`).
"""

import json
import shutil
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from . import db, names, soundcloud
from .config import CONFIG, path, relative, resolve

CFG = CONFIG["extended"]
OFFICIAL = {"ATV", "OMV"}
FULL = 256                                             # an official version's rate with my YouTube sign-in
UPLOAD = 128                                           # a YouTube upload's (or an official one's without it)
FOUND = Path(__file__).with_name("versions_found.json")
TRIES = 3                                              # downloads tried per song, and passes after a failed one


@dataclass
class Version:
    key: str                                           # YouTube video, or a SoundCloud key
    duration_s: float
    kbps: int
    kind: str                                          # 'official' | 'upload' | 'soundcloud'
    own: bool = False                                  # on the artist's own channel or account

    @property
    def source(self) -> str:
        return {"official": "youtube", "upload": "youtube upload"}.get(self.kind, self.kind)


# --- the rule -----------------------------------------------------------------------------------------------------------

def longer(new_s: float, old_s: float, by_s: float) -> bool:
    """Longer enough to be another version: more than min_longer_pct % and more than by_s seconds."""
    return new_s > old_s * (1 + CFG["min_longer_pct"] / 100) and new_s > old_s + by_s


def shorter(new_s: float, old_s: float) -> bool:
    """Too much shorter to stand in for the one I have."""
    return new_s < old_s * (1 - CFG["min_longer_pct"] / 100) or new_s < old_s - CFG["max_shorter_s"]


def choose(duration_s: float, kbps: int, found: list[Version], skip=(), extended: bool = False) -> list[Version]:
    """The versions better than the one I have (`kbps`: its rate, 0 when that isn't settled yet), best first: the
    longest, and among those about as long the best rate, then an official one, then the artist's own. `extended`: mine
    is an extended mix by name, so only a better rate counts."""
    def better(v: Version) -> bool:
        if v.key in skip or v.kbps < soundcloud.floor():
            return False
        if v.kind != "official" and v.duration_s > duration_s * CFG["upload_max_longer"]:
            return False                               # (loops, megamixes)
        if not extended:
            if longer(v.duration_s, duration_s, CFG["min_longer_s"]):
                return True
            if v.kbps >= (kbps or FULL) and longer(v.duration_s, duration_s, CFG["free_longer_s"]):
                return True
        return bool(kbps) and v.kbps > kbps and not shorter(v.duration_s, duration_s) \
            and not (extended and longer(v.duration_s, duration_s, CFG["min_longer_s"]))
    left = sorted(filter(better, found), key=lambda v: -v.duration_s)
    out = []
    while left:
        near = [v for v in left if not longer(left[0].duration_s, v.duration_s, CFG["min_longer_s"])]
        out += sorted(near, key=lambda v: (-v.kbps, v.kind != "official", not v.own, -v.duration_s))
        left = [v for v in left if v not in near]
    return out


# --- the search ---------------------------------------------------------------------------------------------------------

def versions(yt, artist: str, title: str, duration_s: float) -> list[Version]:
    """Every version of the song about as long as mine or longer, by name (its title needn't say "extended"). Raises
    when a search fails, so the song is asked for again."""
    me = names.song(artist, title)
    if not me.title or not me.artists:
        return []
    clean = names.strip_versions(title)[0]
    first = artist.split(",")[0].strip()
    out: dict[str, Version] = {}
    for query in (f"{first} {clean} extended mix", f"{first} {clean}"):
        for r in yt.search_songs(query) + yt.search_videos(query):
            if (not r.video_id or not r.duration_s or shorter(r.duration_s, duration_s)
                    or not names.song(r.artist, r.title).same_song(me)):
                continue
            kind = "official" if r.kind in OFFICIAL else "upload"
            out.setdefault(r.video_id, Version(r.video_id, r.duration_s, FULL if kind == "official" else UPLOAD, kind))
    if soundcloud.enabled():
        for h in soundcloud.versions(artist, title, lambda d: not shorter(d, duration_s)
                                     and d <= duration_s * CFG["upload_max_longer"]):
            out[h.key] = Version(h.key, h.duration_s, h.kbps, "soundcloud", h.own)
    return list(out.values())


# --- which songs --------------------------------------------------------------------------------------------------------

IN_SETS = ("(SELECT pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
           " JOIN folders f ON f.id = p.folder_id WHERE f.tab = 'sets')")


def _rate(lib, t) -> int:
    """The rate of the file I have; 0 while it isn't settled: its 256 kbps file hasn't been asked for (a DJ set's song I
    haven't starred plays at ~130 on purpose), or can't be while the YouTube sign-in is out."""
    if t["kbps"]:
        return int(t["kbps"])
    if (t["quality"] or 0) >= 2:
        return FULL
    if (t["quality"] or 0) == 1 and t["quality_tried_at"]:
        state = (db.get_setting(lib, "youtube_signin") or {}).get("state", "ok")
        return UPLOAD if state == "ok" else 0
    return 0


def due(lib) -> list[int]:
    """The songs to look for, those in the set folders first: never looked for; or their rate is settled now and wasn't
    then (or I've starred or added a DJ set's song since); or still under 256 kbps after `recheck_days`. One whose
    256 kbps file is on its way, or whose grid is still being carried over, waits."""
    out = []
    for t in lib.execute(
            "SELECT t.*, t.id IN " + IN_SETS + " AS in_sets, t.id IN " + db.KEEPERS + " AS keep,"
            " t.versions_checked_at < datetime('now', ?) AS old"
            " FROM tracks t JOIN track_embeddings e ON e.track_id = t.id"
            " WHERE (t.id IN " + IN_SETS + " OR t.id IN " + db.KEEPERS + ") AND t.origin = 'library'"
            " AND t.file_path IS NOT NULL AND t.video_id IS NOT NULL AND t.merged_into IS NULL AND t.carry IS NULL"
            " AND t.duration_s IS NOT NULL GROUP BY t.id ORDER BY in_sets DESC, t.id",
            (f"-{CFG['recheck_days']} days",)):
        sc = soundcloud.is_key(t["video_id"])
        if t["keep"] and not sc and (t["quality"] or 0) < 2 and t["quality_tried_at"] is None and CONFIG["quality"]["enabled"]:
            continue
        rate = _rate(lib, t)
        if t["versions_checked_at"] is None or (t["keep"] and rate < FULL and (t["old"] or (rate and not t["versions_rate"]))):
            out.append(t["id"])
    return out


def _shipped(t) -> list[Version] | None:
    """What the build's script found for this song (None: not searched, or the song has another version since)."""
    global _SHIPPED
    if _SHIPPED is None:
        try:
            _SHIPPED = json.loads(FOUND.read_text())
        except (OSError, ValueError):
            _SHIPPED = {}
    f = _SHIPPED.get(str(t["id"]))
    if not f or t["versions_checked_at"] is not None or abs(f["d"] - t["duration_s"]) > 1.5:
        return None
    return [Version(**v) for v in f["found"]]


_SHIPPED: dict | None = None


# --- one song -----------------------------------------------------------------------------------------------------------

def check(lib, track_id: int, yt) -> dict:
    """Look for a better version of one song and swap it in: {"result": 'none' | 'longer' | 'better' | 'refused' |
    'failed', "source", "asked": whether anything was searched or downloaded}. `yt`: a function giving the YouTube Music client."""
    from .analysis import AnalysisFailed, DownloadFailed, backend

    t = lib.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    keep = lib.execute("SELECT ? IN " + db.KEEPERS, (track_id,)).fetchone()[0]
    rate = _rate(lib, t)
    found = _shipped(t)
    asked = found is None                              # (else nothing was searched: no pause needed)
    if asked:
        found = versions(yt(), t["artist"], t["title"], t["duration_s"])
    if not keep:                                       # (its 256 kbps file wouldn't be fetched)
        found = [replace(v, kbps=min(v.kbps, UPLOAD)) if v.kind == "official" else v for v in found]
    seen = json.loads(t["versions_seen"] or "[]")
    cands = choose(t["duration_s"], rate, found, {*seen, t["video_id"]}, names.song(t["artist"], t["title"]).is_extended)
    out, failed = {"result": "none"}, False
    settled = rate if keep else 0
    for v in cands[:TRIES]:
        try:
            res = backend().analyse(v.key)
        except (DownloadFailed, AnalysisFailed) as e:
            db.log_event(lib, "extended_failed", track_id=track_id, video_id=v.key, error=str(e)[:200])
            failed = True
            continue
        sim = _similarity(lib, track_id, res)
        grew = longer(res.duration_s, t["duration_s"], CFG["free_longer_s"])
        if sim >= CFG["min_similarity"] and not shorter(res.duration_s, t["duration_s"]):
            out = {"result": "longer" if grew else "better", "source": v.source}
            _swap(lib, t, v.key, res, "extended" if grew else "upgrade", sim, seen)
            failed = False
            settled = v.kbps if keep and v.kind != "official" else 0      # (an official one: once its 256 file is in, or isn't)
            break
        _discard(res)                                  # another recording under the same name: mine stays
        seen.append(v.key)
        db.log_event(lib, "extended_refused", track_id=track_id, video_id=v.key, similarity=round(sim, 3),
                     length_s=round(res.duration_s))
        out = {"result": "refused"}
    tries = db.get_setting(lib, f"versions_failed:{track_id}") or 0
    again = failed and tries + 1 < TRIES               # (the next hourly pass asks again)
    if failed or tries:
        db.set_setting(lib, f"versions_failed:{track_id}", tries + 1 if again else None, log=False)
    with lib:
        lib.execute("UPDATE tracks SET versions_checked_at = CASE WHEN ? THEN NULL ELSE datetime('now') END,"
                    " versions_rate = ? WHERE id = ?",
                    (again, settled, track_id))
        if out["result"] not in ("longer", "better"):
            lib.execute("UPDATE tracks SET versions_seen = ? WHERE id = ?", (json.dumps(seen), track_id))
    return {**({"result": "failed"} if failed and out["result"] == "none" else out), "asked": asked or bool(cands)}


def _discard(res) -> None:
    for f in (res.file, res.art):
        if f:
            Path(f).unlink(missing_ok=True)


def _swap(lib, t, video_id: str, res, kind: str, sim: float, refused=()) -> None:
    """Put another version of a song (`res`, just analysed) in place of the one it has, everywhere. `refused`: those
    tried before it that sounded like something else."""
    from . import carry, sync, tempo
    from .library import merge_tracks, source_marks
    from .ratings import _safe, _unique

    track_id = t["id"]
    other = lib.execute("SELECT id FROM tracks WHERE video_id = ? AND origin = 'library' AND id != ?",
                        (video_id, track_id)).fetchone()
    folder = path("library")
    folder.mkdir(parents=True, exist_ok=True)
    grew = res.duration_s > (t["duration_s"] or 0) + CFG["free_longer_s"]
    suffix = " (Extended)" if grew else ""
    dest = _unique(folder / f"{_safe(t['artist'])} - {_safe(t['title'])}{suffix}{res.file.suffix}", res.file)
    shutil.move(res.file, dest)
    if res.art:
        res.art.unlink(missing_ok=True)               # the cover stays the one I have
    marks = {"quality": None, "quality_tried_at": None, "kbps": None, **source_marks(video_id, dest, res.duration_s)}
    held = carry.hold(lib, track_id)                  # its grid and transitions, for the PC to line up with the new one
    seen = [*dict.fromkeys([*json.loads(t["versions_seen"] or "[]"), *refused, t["video_id"]])]
    with lib:
        lib.execute("UPDATE tracks SET file_path = ?, duration_s = ?, loudness_lufs = ?, true_peak_db = ?, gain_db = ?,"
                    " video_id = ?, quality = ?, quality_tried_at = ?, kbps = ?, carry = ?, versions_seen = ?,"
                    " grid = NULL, grid_fix = NULL, grid_checked_at = NULL WHERE id = ?",   # (worked out again)
                    (relative(dest), res.duration_s, res.lufs, res.peak, res.gain, video_id, marks["quality"],
                     marks["quality_tried_at"], marks["kbps"], held, json.dumps(seen), track_id))
        db.store_embedding(lib, track_id, res.model, res.embedding)
    if held is None:
        db.release_audio(lib, t["file_path"])         # the version replaced, unless something else uses it
    db.log_event(lib, f"{kind}_replaced", track_id=track_id, old_video=t["video_id"], video_id=video_id,
                 old_s=round(t["duration_s"] or 0), new_s=round(res.duration_s), similarity=round(sim, 3))
    if other is not None:                             # that video was already in the library: one song, not two
        merge_tracks(lib, keep=track_id, drop=other[0])
    tempo.refresh_track(lib, track_id)                # its Set to BPM copies, from the new version
    sync.request()                                    # and the laptop's


def swap_wanted(lib) -> int:
    """Versions I asked for by hand ([extended.wanted], thread #158: a song's video -> the version to have instead). The
    names and length were checked when it was put there, so only a file that is plainly another song is refused. Once
    swapped the song has the new video, so nothing is left to do."""
    from .analysis import DownloadFailed, backend

    done, most = 0, 5
    for old, new in (CFG.get("wanted") or {}).items():
        t = lib.execute("SELECT * FROM tracks WHERE video_id = ? AND origin = 'library' AND merged_into IS NULL"
                        " AND file_path IS NOT NULL AND carry IS NULL ORDER BY id LIMIT 1", (old,)).fetchone()
        tried = db.get_setting(lib, f"extended_wanted:{new}") or 0
        if t is None or tried >= most:
            continue
        try:
            res = backend().analyse(new)
        except DownloadFailed as e:                   # (the next hourly pass tries again)
            db.set_setting(lib, f"extended_wanted:{new}", tried + 1, log=False)
            db.log_event(lib, "extended_failed", track_id=t["id"], video_id=new, error=str(e)[:200])
            continue
        sim = _similarity(lib, t["id"], res)
        if sim < CFG["wanted_min_similarity"]:
            _discard(res)
            db.set_setting(lib, f"extended_wanted:{new}", most, log=False)
            db.log_event(lib, "extended_refused", track_id=t["id"], video_id=new, similarity=round(sim, 3))
            continue
        _swap(lib, t, new, res, "wanted", sim)
        with lib:                                     # (looked for from the length it has now)
            lib.execute("UPDATE tracks SET versions_checked_at = NULL, versions_rate = NULL WHERE id = ?", (t["id"],))
        done += 1
    return done


def _similarity(lib, track_id: int, res) -> float:
    row = lib.execute("SELECT embedding FROM track_embeddings WHERE track_id = ?", (track_id,)).fetchone()
    if row is None:
        return 1.0                                    # nothing to compare with
    old, new = db.from_blob(row[0]), np.asarray(res.embedding.track, dtype=np.float32)
    return float(old @ new / (np.linalg.norm(old) * np.linalg.norm(new) or 1))


# --- in the background --------------------------------------------------------------------------------------------------

_lock = threading.Lock()


def run(busy=lambda: False) -> None:
    """Look for every song that's due, one at a time, waiting while `busy()` (Find music working)."""
    if not CFG["enabled"] or not _lock.acquire(blocking=False):
        return
    try:
        from .analysis import youtube_paused
        from .sources import YouTubeMusic

        lib = db.connect_library()
        from .library import merge_duplicates
        merge_duplicates(lib)
        try:
            swap_wanted(lib)                          # asked for by hand: first, without waiting for Find music
        except Exception as e:  # noqa: BLE001
            db.log_event(lib, "extended_failed", error=str(e)[:200])
        client: list = []

        def yt():
            if not client:
                client.append(YouTubeMusic())
            return client[0]
        counts, sources = {}, {}
        for tid in due(lib):
            while busy() or youtube_paused():
                time.sleep(30)
            try:
                r = check(lib, tid, yt)
            except Exception as e:  # noqa: BLE001 — one song's trouble doesn't stop the rest (asked again next pass)
                db.log_event(lib, "extended_failed", track_id=tid, error=str(e)[:200])
                r = {"result": "failed"}
            counts[r["result"]] = counts.get(r["result"], 0) + 1
            if r.get("source"):
                sources[r["source"]] = sources.get(r["source"], 0) + 1
            if r.get("asked", True):
                time.sleep(CFG["pause_seconds"])
        if counts:
            db.log_event(lib, "versions_checked", songs=sum(counts.values()), **counts, sources=sources)
    finally:
        _lock.release()


def request(busy=lambda: False) -> None:
    threading.Thread(target=run, args=(busy,), daemon=True, name="extended").start()
