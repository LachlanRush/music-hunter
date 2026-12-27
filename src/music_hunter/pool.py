"""Fill the pool from a generation's candidates — SPEC.md §4.1 steps 5–7, §16.4.

v3: every seed has its own share of the pool — proportional to its seed average, with a floor — so
a new or obscure seed that few sources know is as present as a well-known one. Within a seed's share,
candidates suggested by two or more source families go in first (most families first; with [pool]
multi_source_always_added they join even beyond the share), then the rest of the share is split
between that seed's lists by source average. Candidates are taken from each (seed, source) list in
the source's own order, matched on YouTube Music (pull.Matcher), downloaded one at a time with a
pause between downloads, loudness-measured and analysed with MAEST. A failed match or download is
replaced by the next candidate from the same list; a list that runs dry passes its leftover slots to
the same seed's other lists, and only a seed with no candidates left passes them to other seeds.
Lists are visited round-robin, so the first tracks ready span all seeds and sources.
"""

import json
import math
import re
import sqlite3
import subprocess
import time
from collections import Counter, deque
from pathlib import Path

from . import audio, db
from .config import CONFIG, path, relative, resolve
from .ratings import SOURCES, seed_averages, source_averages
from .scoring import current_weights

CFG = CONFIG["pool"]


# --- quotas ----------------------------------------------------------------------------

def seed_shares(averages: dict[int, float]) -> dict[int, float]:
    """Shares proportional to average, each at least min_seed_share of an equal share."""
    floor = CFG["min_seed_share"] / len(averages)
    fixed: dict[int, float] = {}
    while True:
        free = {s: a for s, a in averages.items() if s not in fixed}
        left = 1.0 - sum(fixed.values())
        total = sum(free.values())
        shares = {s: left * a / total for s, a in free.items()}
        low = {s for s, v in shares.items() if v < floor}
        if not low:
            return {**fixed, **shares}
        fixed.update({s: floor for s in low})


def round_quotas(weights: dict, total: int) -> dict:
    """Largest-remainder rounding of total * weight (weights sum to 1)."""
    raw = {k: total * w for k, w in weights.items()}
    out = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: raw[k] - out[k], reverse=True)[:total - sum(out.values())]:
        out[k] += 1
    return out


def quotas(slots: int, seed_avgs: dict[int, float], source_avgs: dict[str, float],
           available: dict[tuple[int, str], int]) -> dict[tuple[int, str], int]:
    """Slots per (seed, source). A source with no candidates for a seed gets no share of it."""
    weights = {}
    for seed, share in seed_shares(seed_avgs).items():
        srcs = [s for s in SOURCES if available.get((seed, s))] or list(SOURCES)
        total = sum(source_avgs[s] for s in srcs)
        for s in srcs:
            weights[(seed, s)] = share * source_avgs[s] / total
    return round_quotas(weights, slots)


def buckets(conn: sqlite3.Connection, generation: int) -> dict[tuple[int, str], list[int]]:
    """Unprocessed candidates suggested by each (seed, source), in the source's order.

    v5: from every pull, not only `generation`. A pull for one new Add or star holds only that seed's lists, and
    filling from it alone gave that one seed every slot the others were short of (2026-11-06: Benwal – Dive's
    pull, current when the median gate cut the pool, filled 96 places against a share of 8)."""
    out: dict[tuple[int, str], list[int]] = {}
    for r in conn.execute(
            "SELECT s.seed_track_id, s.source, s.candidate_id FROM suggestions s"
            " JOIN candidates c ON c.id = s.candidate_id WHERE c.status = 'candidate'"
            " AND s.source NOT IN ('artist_top', 'djsets')"
            " ORDER BY s.seed_track_id, s.source, s.rank, s.generation DESC"):
        lst = out.setdefault((r[0], r[1]), [])
        if r[2] not in lst:
            lst.append(r[2])
    return out


# --- download, loudness, analysis --------------------------------------------------------

def download(video_id: str, folder: Path | None = None, extra: dict | None = None) -> Path:
    """Full audio with yt-dlp into cache/ (or `folder`), original container (no re-encode)."""
    import yt_dlp

    from . import soundcloud
    from .sets import download_url

    sc = soundcloud.is_key(video_id)
    cache = folder or path("cache")
    cache.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": soundcloud.CFG["format"] if sc else CFG["download_format"],
        "outtmpl": str(cache / "%(id)s.%(ext)s"),
        "js_runtimes": {"node": {}},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    opts.update(extra or {})
    if opts.get("proxy"):
        _socks_local_dns()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(download_url(video_id), download=True)   # (a set's Mixcloud key too, §20.11)
    if sc:
        soundcloud.remember(video_id, info)            # its picture and date (artwork.fetch)
    return Path(info["requested_downloads"][0]["filepath"])


def _socks_local_dns() -> None:
    """yt-dlp always asks a SOCKS5 proxy to look names up (it treats socks5:// as socks5h://), and PIA's proxy can't
    (every request: "Host unreachable", 2026-11-11). Names are looked up here instead and the proxy is given the
    address. Only matters for downloads through a proxy (the PIA lane)."""
    from yt_dlp.networking import _requests

    if getattr(_requests.make_socks_proxy_opts, "local_dns", False):
        return
    orig = _requests.make_socks_proxy_opts

    def local(url):
        o = orig(url)
        o["rdns"] = False
        return o
    local.local_dns = True
    _requests.make_socks_proxy_opts = local


def loudness(file: Path) -> tuple[float, float, float]:
    """(integrated LUFS, true peak dBTP, playback gain dB) via ffmpeg's EBU R128 filter."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(file),
                          "-af", "ebur128=peak=true", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stderr
    summary = out[out.rfind("Summary:"):]
    lufs = float(re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", summary).group(1))
    peak = float(re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary).group(1))
    cfg = CONFIG["loudness"]
    gain = min(cfg["target_lufs"] - lufs, cfg["max_true_peak_db"] - peak)
    return lufs, peak, gain


class Filler:
    def __init__(self, conn: sqlite3.Connection, generation: int):
        from .analysis import backend
        from .pull import Matcher, optional
        from .sources import Deezer, LastFM, YouTubeMusic

        self.conn, self.generation = conn, generation
        self.backend = backend()             # here, or the PC worker (SPEC.md §18.4)
        self.yt = YouTubeMusic()
        self.matcher = Matcher(conn, self.yt, optional(LastFM), Deezer())
        self.unusable: list[str] = []
        self.ready = 0
        self.failed: list[str] = []

    def process(self, cid: int, seed: int | None = None) -> bool:
        """Match, download, measure and analyse one candidate for `seed`'s share. True if it joined the pool."""
        from .priority import yield_to_player
        yield_to_player()
        if self.conn.execute("SELECT status FROM candidates WHERE id = ?", (cid,)).fetchone()[0] != "candidate":
            return False                      # already handled, e.g. merged into or as a duplicate
        try:
            why = self.matcher.resolve(cid)
        except Exception as e:  # a source API failing: treat like a failed download, try the next
            why = self.matcher._set(cid, "match_failed", f"error: {str(e)[:200]}")
        if why:
            c = self.conn.execute("SELECT artist, title FROM candidates WHERE id = ?", (cid,)).fetchone()
            self.unusable.append(f"{c['artist']} – {c['title']}: {why}")
            db.log_event(self.conn, "candidate_unusable", generation=self.generation, candidate_id=cid, reason=why)
            print(f"  skipped {c['artist']} – {c['title']}: {why}")
            # Same song as a candidate not yet tried (now with this one's provenance): it takes the slot.
            return bool(self.matcher.merged_into) and self.process(self.matcher.merged_into, seed)
        c = self.conn.execute("SELECT * FROM candidates WHERE id = ?", (cid,)).fetchone()
        if c["duration_s"] and c["duration_s"] < CFG["min_duration_s"]:      # a preview or clip, not the track
            return self._fail(c, f"too short ({c['duration_s']:.0f} s): a preview or clip")
        from .analysis import AnalysisFailed, DownloadFailed
        from .bpm import seeds_median

        if not hasattr(self, "bpm_prior"):
            self.bpm_prior = seeds_median(self.conn)      # 3:2 tie-break: prefer tempos near the seeds'
        say = getattr(self, "progress", None)
        if before_download:
            before_download(self.conn)                    # (the app lets playlists that can't play yet go first)
        try:
            res = self.backend.analyse(c["video_id"], self.bpm_prior,
                                       status=say and (lambda text: say(f"{c['artist']} – {c['title']}: {text}")))
        except AnalysisFailed as e:
            return self._fail(c, f"analysis: {e}", **e.timings)
        except DownloadFailed as e:
            return self._fail(c, f"download: {e}", **e.timings)
        if res.duration_s < CFG["min_duration_s"]:
            db.release_audio(self.conn, relative(res.file))
            return self._fail(c, f"too short ({res.duration_s:.0f} s): a preview or clip")
        for what, reason in res.notes.items():
            db.log_event(self.conn, what, generation=self.generation, video_id=c["video_id"], reason=reason)

        with self.conn:
            tid = self.conn.execute(
                "INSERT INTO tracks (artist, title, file_path, duration_s, origin, candidate_id, generation,"
                " video_id, loudness_lufs, true_peak_db, gain_db, art_path, release_date, bpm)"
                " VALUES (?, ?, ?, ?, 'pool', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (c["artist"], c["title"], relative(res.file), res.duration_s, cid,
                 self.generation, c["video_id"], res.lufs, res.peak, res.gain, res.art and relative(res.art),
                 c["release_date"] or res.published, res.bpm)).lastrowid
            db.store_embedding(self.conn, tid, res.model, res.embedding)
            self.conn.execute("UPDATE candidates SET status = 'pool', track_id = ?, pool_seed = ? WHERE id = ?",
                              (tid, seed, cid))
        self.ready += 1
        if getattr(self, "progress", None):
            self.progress(f"{unrated_pool_size(self.conn)} of {CFG['target_size']} tracks in the pool")
        db.log_event(self.conn, "track_ready", generation=self.generation, track_id=tid, video_id=c["video_id"],
                     **{k: round(v, 2) for k, v in res.timings.items()}, bytes=res.file.stat().st_size,
                     duration_s=round(res.duration_s, 1), chunks=len(res.embedding.chunks), bpm=res.bpm)
        print(f"  [{self.ready:2d}] {c['artist']} – {c['title']}  ({res.duration_s / 60:.1f} min, "
              f"{len(res.embedding.chunks)} chunks, {res.lufs:.1f} LUFS, gain {res.gain:+.1f} dB)")
        return True

    def _fail(self, c, reason: str, **timings) -> bool:
        reason = re.sub(r"\x1b\[[0-9;]*m", "", reason).splitlines()[0][:300]   # drop yt-dlp's colour codes
        db.log_event(self.conn, "track_failed", generation=self.generation, video_id=c["video_id"], reason=reason,
                     **{k: round(v, 2) for k, v in timings.items()})
        with self.conn:
            self.conn.execute("UPDATE candidates SET status = 'download_failed', fail_reason = ? WHERE id = ?",
                              (reason, c["id"]))
        self.failed.append(f"{c['artist']} – {c['title']}: {reason}")
        print(f"  FAILED {c['artist']} – {c['title']}: {reason}")
        return False


def unrated_pool_size(conn: sqlite3.Connection) -> int:
    """v4: playable pool tracks (unplayed, not vetoed) — what the pool is topped up to [pool] target_size."""
    from .veto import playable_count

    return playable_count(conn)


def unplayed_pool_size(conn: sqlite3.Connection) -> int:
    """Pool tracks not yet shown (rated or skipped tracks have left the pool)."""
    return conn.execute("SELECT count(*) FROM tracks WHERE origin = 'pool' AND rating IS NULL"
                        " AND id NOT IN (SELECT track_id FROM plays)").fetchone()[0]


def multi_source_order(conn: sqlite3.Connection, cids) -> list[int]:
    """Candidates suggested by 2+ source families: most families first, then most (seed, source)
    suggestions, then best position in any list."""
    from .pull import families

    fams = families(conn, cids)
    multi = [c for c, f in fams.items() if len(f) >= 2]
    if not multi:
        return []
    marks = ",".join("?" * len(multi))
    detail = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"SELECT candidate_id, count(DISTINCT seed_track_id || source), min(rank) FROM suggestions"
        f" WHERE candidate_id IN ({marks}) GROUP BY candidate_id", multi)}
    return sorted(multi, key=lambda c: (-len(fams[c]), -detail[c][0], detail[c][1], c))


def multi_source_unplayed(conn: sqlite3.Connection) -> int:
    """Unplayed pool tracks suggested by 2+ source families (v3 refill trigger)."""
    from .pull import families

    cids = [r[0] for r in conn.execute("SELECT candidate_id FROM tracks WHERE origin = 'pool' AND rating IS NULL"
                                       " AND id NOT IN (SELECT track_id FROM plays)")]
    return sum(1 for f in families(conn, cids).values() if len(f) >= 2)


def seed_places(conn: sqlite3.Connection) -> int:
    """The pool's places for the seeds' shares: target_size, less those kept for DJ set songs (djsets.py, a set
    folder's Liked songs only)."""
    from . import djsets
    return max(CFG["target_size"] - djsets.reserved(conn), 0)


def seed_targets(conn: sqlite3.Connection, seed_ids: list[int]) -> dict[int, int]:
    """Each seed's share of the seeds' places (seed_places), with the min_seed_share floor. v5 (SPEC.md §18.3): by
    stars × seed score (the seed's average relative to the prior); v4: equal; earlier: by seed average."""
    from .pull import is_v5_session, seeds

    if not seed_ids:
        return {}
    total = seed_places(conn)
    if is_v5_session(conn):
        stars = {s.track_id: s.stars for s in seeds(conn)}
        avgs = seed_averages(conn, seed_ids)
        prior = CONFIG["averages"]["prior"]
        weights = {s: stars.get(s, CONFIG["find"]["add_seed_stars"]) * (avgs[s] / prior) for s in seed_ids}
        return round_quotas(seed_shares(weights), total)
    if not CFG.get("share_by_seed_average", True):
        return round_quotas({s: 1 / len(seed_ids) for s in seed_ids}, total)
    return round_quotas(seed_shares(seed_averages(conn, seed_ids)), total)


def _not_dj(conn: sqlite3.Connection) -> str:
    """SQL: the candidate `c` isn't a DJ set song (they fill their own places), where DJ sets apply."""
    from . import djsets
    return (" AND c.id NOT IN (SELECT candidate_id FROM suggestions WHERE source = 'djsets'"
            " AND candidate_id IS NOT NULL)") if djsets.enabled(conn) else ""


def seed_pool_counts(conn: sqlite3.Connection) -> dict[int, int]:
    """Playable pool tracks per seed share (unplayed, not vetoed; tracks from before shares existed count for their
    first seed). DJ set songs hold their own places and aren't counted."""
    out: dict[int, int] = {}
    for (seed,) in conn.execute(
            "SELECT coalesce(c.pool_seed, (SELECT min(seed_track_id) FROM suggestions s WHERE s.candidate_id = c.id))"
            " FROM tracks t JOIN candidates c ON c.id = t.candidate_id WHERE t.origin = 'pool' AND t.rating IS NULL"
            " AND coalesce(t.veto_state, 'playable') = 'playable' AND t.id NOT IN (SELECT track_id FROM plays)"
            + _not_dj(conn)):
        out[seed] = out.get(seed, 0) + 1
    return out


def park_surplus(conn: sqlite3.Connection) -> int:
    """A seed share holding far more playable tracks than its target (surplus_factor × target) keeps its best-scoring
    ones and parks the rest ('surplus': audio released, fingerprint and history kept, not offered), so random picks
    follow the seed shares again. Owners that are no longer seeds (Adds already pulled for) count at the Add-seed
    weight. Returns the number parked."""
    from .pull import seeds

    rows = conn.execute(
        "SELECT t.id, t.file_path, t.veto, coalesce(c.pool_seed, (SELECT min(seed_track_id) FROM suggestions s"
        " WHERE s.candidate_id = c.id)) owner FROM tracks t JOIN candidates c ON c.id = t.candidate_id"
        " WHERE t.origin = 'pool' AND t.rating IS NULL AND coalesce(t.veto_state, 'playable') = 'playable'"
        " AND t.id NOT IN (SELECT track_id FROM plays) AND t.id NOT IN (SELECT track_id FROM lane_songs)"
        + _not_dj(conn)).fetchall()
    by_owner: dict[int, list] = {}                # (lane songs and DJ set songs are never parked: §20.7, §21)
    for r in rows:
        by_owner.setdefault(r["owner"], []).append(r)
    ids = sorted({s.track_id for s in seeds(conn)} | {o for o in by_owner if o is not None})
    target = seed_targets(conn, ids)
    z = lambda r: json.loads(r["veto"])["z"] if r["veto"] else 0.0   # noqa: E731
    park = []
    for owner, rs in by_owner.items():
        rs.sort(key=z, reverse=True)
        cap = math.ceil(target.get(owner, 0) * CFG["surplus_factor"])
        if owner is None or len(rs) <= cap:
            continue
        park += rs[cap:]
        by_owner[owner] = rs[:cap]
    park += make_room(conn, by_owner, target, {s.track_id for s in seeds(conn)}, dj_room(conn))
    if not park:
        return 0
    gone = []
    with conn:
        for r in park:
            conn.execute("UPDATE tracks SET veto_state = 'surplus', file_path = NULL WHERE id = ?", (r["id"],))
            if r["file_path"] and r["file_path"].startswith(CONFIG["paths"]["cache"] + "/"):
                gone.append(r["file_path"])
    for fp in gone:
        db.release_audio(conn, fp)                # unless another playlist's Find music shares the file
    db.log_event(conn, "surplus_parked", tracks=len(park))
    print(f"  Parked {len(park)} tracks over their seed's share")
    return len(park)


def dj_room(conn: sqlite3.Connection) -> int:
    """DJ set places to make room for (thread #120): their share less what they hold, as far as untried DJ set songs
    go; none while most of those tried fail the sound floor (as make_room's rule for seeds)."""
    from . import djsets

    if not djsets.enabled(conn):
        return 0
    gap = min(djsets.places(conn) - djsets.held(conn), len(djsets.untried(conn)))
    if gap <= 0:
        return 0
    tried, passed = conn.execute(
        "SELECT count(*), sum(coalesce(t.veto_state, 'playable') != 'vetoed') FROM tracks t WHERE t.origin = 'pool'"
        " AND t.candidate_id IN (SELECT candidate_id FROM suggestions WHERE source = 'djsets')").fetchone()
    if tried >= 10 and (passed or 0) / tried < 0.15:
        return 0
    return gap


def make_room(conn: sqlite3.Connection, by_owner: dict, target: dict, current: set, dj_short: int = 0) -> list:
    """Room for seeds short of their share (2026-11-18, feedback #67): with the pool full, a newly starred track (or an
    Add) only got the places other seeds' tracks gave up as they were played — No More's two new seeds had 6 of their
    21 places after their pull. Seeds over their share (unstarred ones first) give up their lowest-scoring tracks,
    down to their share, for as many places as the short seeds have candidates to fill. At most
    [pool] make_room_max at a time (each place is a download)."""
    room_max = CFG.get("make_room_max", 40)
    if not room_max:
        return []
    playable = sum(len(rs) for rs in by_owner.values())
    short = 0
    for s in current:
        gap = target.get(s, 0) - len(by_owner.get(s, []))
        if gap <= 0:
            continue
        left = conn.execute(
            "SELECT count(DISTINCT c.id) FROM candidates c JOIN suggestions g ON g.candidate_id = c.id"
            " WHERE c.status IN ('candidate', 'not_selected') AND g.seed_track_id = ?", (s,)).fetchone()[0]
        tried, passed = conn.execute(                    # a seed whose finds mostly fail the veto (e.g. off-tempo)
            "SELECT count(*), sum(coalesce(t.veto_state, 'playable') != 'vetoed') FROM candidates c"   # would only
            " JOIN tracks t ON t.id = c.track_id WHERE c.pool_seed = ?", (s,)).fetchone()   # churn downloads
        if tried >= 10 and (passed or 0) / tried < 0.15:
            continue
        short += min(gap, left)
    # (dj_short: DJ set songs short of their places, thread #120 — they make room the same way; DJ set songs aren't in
    # by_owner, so the pool holds playable + their held places)
    from . import djsets
    held_dj = djsets.held(conn) if dj_short else 0
    short += dj_short
    need = min(room_max, playable + held_dj + short - CFG["target_size"], short)
    out = []
    while need > 0:
        over = [(o, len(rs) - target.get(o, 0)) for o, rs in by_owner.items()
                if o is not None and len(rs) > target.get(o, 0)]
        if not over:
            break
        owner = max(over, key=lambda x: (x[0] not in current, x[1]))[0]   # not a seed any more first, then most over
        out.append(by_owner[owner].pop())                                   # its lowest-scoring track
        need -= 1
    return out


GONE = ("Video unavailable", "This video is not available", "Private video", "has been removed",
        "account associated with this video has been terminated")


def restore_audio(conn: sqlite3.Connection, track_id: int) -> bool:
    """Download a track's audio again (a vetoed track that became playable, or an injected control). Its
    fingerprint and loudness are already stored, so nothing is re-analysed. True if the audio is there."""
    from .analysis import refusal, youtube_paused

    t = conn.execute("SELECT video_id, file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t["file_path"] and resolve(t["file_path"]).exists():
        return True
    if youtube_paused():                       # YouTube is refusing this home connection: don't add to it
        return False
    t0 = time.monotonic()
    try:
        file = download(t["video_id"])
    except Exception as e:
        reason = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        db.log_event(conn, "audio_restore_failed", track_id=track_id, reason=reason[:200])
        if any(k in reason for k in GONE):     # taken down: never offered again (it was retried hourly for days)
            with conn:
                conn.execute("UPDATE tracks SET veto_state = 'unavailable' WHERE id = ?", (track_id,))
            return False
        if refusal(reason) == "blocked":       # the Pi shares the PC's address: pause both
            youtube_paused(pause_minutes=CONFIG["worker"]["blocked_pause_minutes"][1])
        return False
    with conn:
        conn.execute("UPDATE tracks SET file_path = ?, redownloads = coalesce(redownloads, 0) + 1 WHERE id = ?",
                     (relative(file), track_id))
    db.log_event(conn, "audio_restored", track_id=track_id, seconds=round(time.monotonic() - t0, 2))
    return True


def missing_audio(conn: sqlite3.Connection) -> list[int]:
    """Playable tracks whose audio was dropped while they were vetoed, and lane songs waiting without theirs (§20.7;
    those first: a lane only picks songs whose audio is here)."""
    from . import lanes
    from .veto import PLAYABLE

    from . import groups
    lane = lanes.missing_audio(conn) if lanes.enabled(conn) else []
    lane += [t for t in groups.missing_audio(conn) if t not in set(lane)]          # (group picks' songs, §20.9)
    return lane + [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {PLAYABLE} AND t.file_path IS NULL")
                   if r[0] not in set(lane)]


def unpulled_seeds(conn: sqlite3.Connection) -> list[int]:
    """Seeds no pull has queried yet (new Adds). A seed counts as pulled once a pull has queried it, even if its
    sources returned nothing (older databases: once it has suggestions)."""
    from .pull import seeds

    queried = set(db.get_setting(conn, "pulled_seeds", [])) | \
        {r[0] for r in conn.execute("SELECT DISTINCT seed_track_id FROM suggestions")}
    return [s.track_id for s in seeds(conn) if s.track_id not in queried]


# Called before each track is downloaded (set by the app, web.py): lets playlists not yet ready to play go first.
before_download = None

def fill(conn: sqlite3.Connection, generation: int, progress=None) -> dict:
    """Top up every seed's share of the playable pool from this generation's candidates. Safe to re-run (resumes).

    v4 (SPEC.md §17.2): in rounds of [veto] rescore_every new tracks, re-running the veto after each round, until
    the playable pool reaches target_size or the candidates run out. Candidates not needed stay available for later
    top-ups. `progress(text)`, if given, is told the pool size after each track (shown in the player)."""
    from . import veto

    started = time.monotonic()
    with conn:                                        # v3 set leftovers aside once its pool was full; v4 tops up from them
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
        conn.execute("UPDATE candidates SET status = 'candidate', fail_reason = NULL WHERE status = 'match_failed'"
                     " AND fail_reason LIKE 'error: 403%audioscrobbler%'")   # lost while Last.fm refused (thread #157)
    from . import djsets
    if djsets.enabled(conn):
        try:
            djsets.refresh(conn)                      # the sets around the folder may have changed (thread #120)
        except Exception as e:  # noqa: BLE001 — logged; the seeds' shares fill as usual
            db.log_event(conn, "djsets_failed", error=f"{type(e).__name__}: {e}"[:300])
    veto.update(conn)
    park_surplus(conn)
    filler, passes = None, []
    while True:
        before = filler.ready if filler else 0
        p = _fill_pass(conn, generation, progress, filler, CONFIG["veto"]["rescore_every"])
        filler = p["filler"]
        passes.append(p)
        counts = veto.update(conn)
        if unrated_pool_size(conn) >= CFG["target_size"] or (filler.ready if filler else 0) == before:
            break
        print(f"  veto: {counts['playable']} playable, {counts['vetoed']} vetoed of {counts['analysed']} analysed")
    target, quota = passes[0]["target"], passes[0]["quota"]
    multi = passes[0]["multi"]
    multi_added: dict[int, int] = {}
    for p in passes:
        for k, v in p["multi_added"].items():
            multi_added[k] = multi_added.get(k, 0) + v

    label = {r["id"]: f"{r['artist']} – {r['title']}" for r in conn.execute("SELECT id, artist, title FROM tracks")}
    stats = json.loads(conn.execute("SELECT stats FROM generations WHERE id = ?", (generation,)).fetchone()[0] or "{}")
    unusable = Counter()
    for r in conn.execute("SELECT status, fail_reason FROM candidates WHERE generation = ?"
                          " AND status IN ('match_failed', 'merged', 'known')", (generation,)):
        unusable[f"{r[0]}: {r[1].split(' (into')[0]}"] += 1
    stats.update({
        "multi_source_candidates": len(multi),
        "multi_source_added": stats.get("multi_source_added", 0) + sum(multi_added.values()),
        "seed_pools": {label[s]: {"target": target[s], "unplayed": seed_pool_counts(conn).get(s, 0),
                                  "multi_source_added": multi_added.get(s, 0)} for s in target},
        "unusable_at_selection": dict(unusable.most_common()),
        "seed_averages": {label[s]: a for s, a in seed_averages(conn, list(target)).items()},
        "source_averages": source_averages(conn),
        "quotas": {f"{label[s]} / {src or 'no candidates left'}": n for (s, src), n in quota.items()},
        "download_failures": stats.get("download_failures", []) + (filler.failed if filler else []),
        "pool_size": unrated_pool_size(conn),
        "veto": veto.update(conn),
        "weights": current_weights(conn)[1],
        "fill_seconds": round(stats.get("fill_seconds", 0) + time.monotonic() - started, 1),
    })
    with conn:
        conn.execute("UPDATE generations SET stats = ? WHERE id = ?", (json.dumps(stats), generation))
    db.log_event(conn, "fill_done", generation=generation, ready=filler.ready if filler else 0,
                 failed=len(filler.failed) if filler else 0, seconds=round(time.monotonic() - started, 1),
                 pool_size=stats["pool_size"], vetoed=stats["veto"]["vetoed"])
    return stats


def _fill_pass(conn: sqlite3.Connection, generation: int, progress=None, filler=None, ready_limit=None) -> dict:
    """One round of filling: up to ready_limit new tracks across the seed shares still short."""
    from .pull import seeds

    start_ready = filler.ready if filler else 0
    limit_hit = lambda: bool(ready_limit) and filler is not None and filler.ready - start_ready >= ready_limit
    queues = {b: deque(cids) for b, cids in buckets(conn, generation).items()}
    seed_ids = [s.track_id for s in seeds(conn)]
    target = seed_targets(conn, seed_ids) if seed_ids else {}
    have = seed_pool_counts(conn)
    tried: set[int] = set()
    filler = None
    def get_filler():
        f = filler or Filler(conn, generation)
        f.progress = progress
        return f

    # 0. DJ set songs (a set folder's Liked songs, thread #120): their own places, in the sets' order; they skip the
    # veto's cut-off, so only misfits leave again (veto.update_here). While the seeds' shares are short too, they take
    # only their share of the pass (thread #157: they took whole passes, so the seeds' lists got nothing until all the
    # DJ sets' places were full, and playing emptied those again).
    from . import djsets
    dj_added = 0
    if djsets.enabled(conn):
        need = djsets.places(conn) - djsets.held(conn)
        if ready_limit and any(have.get(b[0], 0) < target.get(b[0], 0) for b in queues if queues[b]):
            need = min(need, max(1, round(ready_limit * djsets.CFG.get("share", 0.5))))
        while need > 0 and not limit_hit():
            cid = next((c for c in djsets.untried(conn) if c not in tried), None)   # (again each time: who's waiting
            if cid is None:                                                         # decides who can come next)
                break
            tried.add(cid)
            filler = get_filler()
            if filler.process(cid, djsets.seed_of(conn, cid)):
                need -= 1
                dj_added += 1
        if dj_added:
            db.log_event(conn, "fill_djsets", generation=generation, added=dj_added)
        target = seed_targets(conn, seed_ids) if seed_ids else {}      # (seed places now the DJ sets have theirs)

    # 1. Multi-source candidates, each counted for the suggesting seed whose share is least full.
    suggesters: dict[int, set[int]] = {}
    for (seed, _), q in queues.items():
        for cid in q:
            suggesters.setdefault(cid, set()).add(seed)
    multi = multi_source_order(conn, list(suggesters)) if CFG["multi_source_first"] else []
    multi_added: dict[int, int] = {}
    if multi:
        print(f"\nMulti-source candidates first: {len(multi)}")
        db.log_event(conn, "fill_multi_start", generation=generation, candidates=len(multi))
    for cid in multi:
        options = [s for s in suggesters[cid] if s in target]
        if not CFG["multi_source_always_added"]:
            options = [s for s in options if have.get(s, 0) < target[s]]
        if not options:
            continue
        seed = min(options, key=lambda s: (have.get(s, 0) / max(target[s], 1), s))
        filler = get_filler()
        tried.add(cid)
        if filler.process(cid, seed):
            have[seed] = have.get(seed, 0) + 1
            multi_added[seed] = multi_added.get(seed, 0) + 1
        if limit_hit():
            break

    # 2. The rest of each seed's share, split between its lists by source average.
    src_avgs = source_averages(conn)
    quota: dict[tuple[int, str], int] = {}
    for seed in target:
        need = max(target[seed] - have.get(seed, 0), 0)
        lists = [b for b in queues if b[0] == seed and any(c not in tried for c in queues[b])]
        if need and lists:
            total = sum(src_avgs[src] for _, src in lists)
            quota.update(round_quotas({b: src_avgs[b[1]] / total for b in lists}, need))
        elif need:
            quota[(seed, None)] = need                    # no candidates left: passed to other seeds below
    slots = sum(quota.values())
    print(f"\nFilling pool: {slots} slots across {len(target)} seed shares")
    db.log_event(conn, "fill_start", generation=generation, slots=slots, multi_source_added=sum(multi_added.values()))
    remaining = {b: n for b, n in quota.items() if b[1] is not None}
    orphan = sum(n for b, n in quota.items() if b[1] is None)
    order = sorted(remaining)  # each round takes one from every list
    while slots and (sum(remaining.values()) or orphan) and not limit_hit():
        spare: dict[int | None, int] = {None: orphan} if orphan else {}
        orphan = 0
        for b in order:
            if remaining[b] == 0:
                continue
            q = queues[b]
            while q and q[0] in tried:
                q.popleft()
            if not q:
                spare[b[0]] = spare.get(b[0], 0) + remaining[b]
                remaining[b] = 0
                continue
            cid = q.popleft()
            tried.add(cid)
            filler = get_filler()
            if filler.process(cid, b[0]):
                remaining[b] -= 1
            if limit_hit():
                break
        # Leftover slots go to the same seed's lists that still have candidates (biggest quota first);
        # only a seed with nothing left passes them to other seeds' lists.
        open_lists = [b for b in queues if any(c not in tried for c in queues[b])]
        lost = 0
        for seed, n in spare.items():
            own = sorted((b for b in open_lists if b[0] == seed), key=lambda b: quota.get(b, 0), reverse=True)
            pool_ = own or sorted(open_lists, key=lambda b: quota.get(b, 0), reverse=True)
            if not pool_:
                lost += n
                continue
            for i in range(n):
                b = pool_[i % len(pool_)]
                remaining[b] = remaining.get(b, 0) + 1
                if b not in order:
                    order.append(b)
        if lost:
            print(f"  Out of candidates: {lost} slots unfilled")
        if not open_lists:
            break

    return {"target": target, "quota": quota, "multi": multi, "multi_added": multi_added, "filler": filler}

