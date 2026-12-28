"""Localhost player — SPEC.md §15.3 (blind), §15.9 (player), §4.1 step 8 (early start).

The player never receives a score, rank, breakdown, sources or control flag, before or
after rating (v2). Artist, title and artwork arrive only once a track is rated. Audio is
served by track ID, so a file that moves when it is rated (to collection/ or data/undo/)
keeps playing.
"""

import contextlib
import io
import json
import subprocess
import threading
import time
from contextlib import asynccontextmanager
import traceback
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from fastapi.staticfiles import StaticFiles

from . import analysis, db, find, jobs, library, mix, priority, ratings, reweight, set_suggest, sets, shazam, sync, uniqueness, veto
from .config import CONFIG, audio_url, file_version, path, resolve
from .results import results as results_data
from .scoring import pool_tracks

STATIC = Path(__file__).parent / "static"
UI = CONFIG["ui"]
def _health() -> None:
    """Why did the app die? (2026-11-25: it restarted every few seconds to minutes for an hour with nothing in its
    log.) Python's own crash reports and anything printed to stderr go into the log file, and memory is logged
    every 10 minutes, or every 30 s while the Pi is short of it, so an out-of-memory kill shows coming."""
    import faulthandler
    import os
    import sys

    if "pytest" in sys.modules:
        return
    try:
        log = open(path("data") / "music-hunter.log", "a", buffering=1)
        os.dup2(log.fileno(), 2)
        faulthandler.enable(file=log)
    except OSError:
        pass

    def mem() -> dict:
        out = {}
        try:
            info = dict(line.split(":", 1) for line in open("/proc/meminfo"))
            out["available_mb"] = int(info["MemAvailable"].split()[0]) // 1024
            out["total_mb"] = int(info["MemTotal"].split()[0]) // 1024
            own = os.getpid()
            rss = {}
            for d in os.listdir("/proc"):
                if not d.isdigit():
                    continue
                try:
                    st = open(f"/proc/{d}/stat").read().rsplit(")", 1)[1].split()
                    if int(d) == own or int(st[1]) == own:
                        name = open(f"/proc/{d}/comm").read().strip()
                        rss[f"{name}:{d}"] = int(st[21]) * os.sysconf("SC_PAGE_SIZE") // 2**20
                except (OSError, IndexError, ValueError):
                    continue
            out["rss_mb"] = rss
            out["threads"] = threading.active_count()
        except (OSError, KeyError, ValueError):
            pass
        return out

    def loop():
        last = 0.0
        while True:
            m = mem()
            low = m.get("available_mb", 10**6) < CONFIG["ui"].get("low_memory_mb", 500)
            if low or time.monotonic() - last > 600:
                db.log_event(db.connect_library(), "health", low=low, **m)
                last = time.monotonic()
            time.sleep(30)
    threading.Thread(target=loop, daemon=True, name="health").start()


@asynccontextmanager
async def lifespan(app):
    _health()
    conn = db.connect()
    from . import background
    orphans = background.reap_orphans()             # left behind by a killed run (2026-11-25: they filled the Pi)
    if orphans:
        db.log_event(conn, "orphans_killed", count=len(orphans))
    db.log_event(conn, "server_start", host=UI["host"], port=UI["port"],
                 hide_names_until_rated=UI["hide_names_until_rated"])
    analysis.drop_unfinished(conn)                  # v5: nobody waits for tracks queued for the PC before a restart
    library.fix_quality_marks(conn)                 # an M4A mark on a file that isn't one: fetch it again
    library.clean_descriptions(conn)                # Spotify's "Playlist · <owner> · N items" isn't a description
    library.ensure_set_folders(conn)                # §21: every set folder has its Liked songs and Liked sets
    library.remove_old_djsets(conn)                 # #116: the DJ sets saved before set folders (once)
    library.share_djset_stars(conn)                 # #113: songs starred in saved DJ sets into Liked songs (once)
    to_rate = library.imports_to_rate(conn)         # #154: songs from pasted Spotify playlists into To rate (once)
    set_suggest.reenter_removed(conn)               # #100: those from the suggestions go back into them (once)
    set_suggest.recheck_unreleased(conn)            # #107: songs marked unreleased looked for too (once)
    set_suggest.recheck_missed(conn)                # #102: near names ("Backward Step"): missed songs looked for again (once)
    set_suggest.search_text_skipped(conn)           # #120: sets judged on their text alone: their songs searched (once)
    try:
        set_suggest.reread_old(conn)                # #132: tracklists an older parser read, for lines it missed (once)
        if any(shazam.redecide(conn).values()):     # #132: Shazam's earlier answers judged by the new rules (once)
            shazam.run_plan()
    except Exception as e:  # noqa: BLE001 — never block start-up
        db.log_event(conn, "shazam_redecide_failed", error=str(e)[:200])
    worker.start_if_needed()

    def resume_sessions():
        # v5: resume each started session's background work, re-scored under the current rules (a playlist not
        # listened to since an update would otherwise keep its old state). In the background, one playlist at a
        # time, after the app is already answering (2026-11-25: start-up waited for every playlist's re-score, so
        # each restart left the phone unable to play, rate or send feedback for a while).
        lib = db.connect_library()
        for p in library.list_playlists(lib):
            if not find.started(p["id"]):
                continue
            token = db.SESSION.set(p["id"])
            try:
                priority.yield_to_player()
                ratings.undo_leave_skips(db.connect(p["id"]))
                if p["id"] in to_rate:              # (in Liked songs, To rate songs aren't seeds until starred)
                    find.sync_seeds(lib, db.connect(p["id"]), p["id"])
                veto.update(db.connect(p["id"]))
            except Exception as e:  # noqa: BLE001 — never block start-up
                db.log_event(lib, "startup_rescore_failed", playlist_id=p["id"], error=str(e)[:200])
            finally:
                db.SESSION.reset(token)
            session_worker(p["id"]).start_if_needed()
    threading.Thread(target=resume_sessions, daemon=True, name="resume-sessions").start()
    jobs.requeue_interrupted(conn)                  # v5: a job cut off by a restart runs again (jobs are re-runnable)
    try:
        from . import sets as sets_mod
        sets_mod.requeue_new_finds(conn)            # ID lines now readable as white labels (thread #91)
        sets_mod.orient_all(conn)                   # #104: "Title - Artist" lists turned the right way round (once)
    except Exception as e:  # noqa: BLE001 — never block start-up
        db.log_event(conn, "set_requeue_failed", error=str(e)[:200])
    threading.Thread(target=_maintenance, daemon=True, name="maintenance").start()
    from . import rekordbox
    try:                                            # (2026-12-20) each Rekordbox grid its own file's lead-in, and
        rekordbox.fill_shifts(conn)                 # every song with a grid the grid's tempo, before the copies pass
        mix.true_bpms(conn)
    except Exception as e:  # noqa: BLE001 — never block start-up
        db.log_event(conn, "true_bpm_failed", error=str(e)[:200])
    if CONFIG.get("grid", {}).get("enabled", True) or CONFIG.get("mix", {}).get("rekordbox_grids", True):
        rekordbox.start()                               # Rekordbox exports dropped in the Songs share (its grids: for
                                                        # mixing my sets, and to compare ours with, §20.15)
    _extended_soon()
    job_runner.kick()
    from . import tempo
    threading.Thread(target=tempo.sync_all, daemon=True).start()   # Same BPM copies for every playlist
    sync.request()                                  # the laptop folders follow a new version at once, not an hour later
    yield
    background.stop()
    db.log_event(conn, "server_stop")


app = FastAPI(title="music-hunter", lifespan=lifespan)
app.add_middleware(priority.Middleware)              # background work gives way to the player (priority.py)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# --- background pool worker: first pull, unfinished fills and refills (SPEC.md §4.2) -------------

class Worker:
    """Background pulls, top-ups and audio restores for one Find music session (v5: one per playlist; None = the
    single database of earlier versions)."""

    def __init__(self, playlist_id: int | None = None):
        self.pid = playlist_id
        self.state, self.message = "idle", ""
        self.thread: threading.Thread | None = None

    def start_if_needed(self) -> None:
        if self.state == "running":
            return
        token = db.SESSION.set(self.pid)            # (job_needed asks which playlist it is: lanes are per playlist)
        try:
            conn = db.connect(self.pid)
            job = self.job_needed(conn)
            conn.close()
        finally:
            db.SESSION.reset(token)
        if job:
            self.state = "running"  # before the thread starts, so the gate never sees a false "idle"
            self.message = "Starting…"
            self.thread = threading.Thread(target=self._in_session, args=(job,), daemon=True)
            self.thread.start()

    def _in_session(self, job: str) -> None:
        db.SESSION.set(self.pid)                    # threads don't inherit the request's session
        self._run(job)

    @staticmethod
    def job_needed(conn) -> str | None:
        """The background job due now, if any (SPEC.md §17.2, §17.8):
        'pull' — the first pull, or a refill: 5 seeds not yet pulled for, or at least one after refill_min_plays plays,
                 or the playable pool short with no candidates left;
        'fill' — top the playable pool up to target_size from every pull's remaining candidates;
        'restore' — download audio again for vetoed tracks that became playable.
        """
        from .pool import missing_audio, unpulled_seeds, unrated_pool_size

        pool_cfg = CONFIG["pool"]
        if not conn.execute("SELECT count(*) FROM tracks WHERE origin = 'original_reference'").fetchone()[0]:
            return None                       # nothing to pull from until seeds are added
        gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
        if gen is None:
            return "pull"
        playable = unrated_pool_size(conn)
        left = conn.execute("SELECT count(*) FROM candidates WHERE status IN ('candidate', 'not_selected')"
                            ).fetchone()[0]          # any pull's leftovers (pool.buckets)
        played_since = conn.execute("SELECT count(*) FROM plays WHERE generation = ?", (gen,)).fetchone()[0]
        waiting = unpulled_seeds(conn)
        from .pull import is_v5_session
        if waiting and is_v5_session(conn):
            return "pull_new"                 # v5 (§18.3): new Adds are pulled for once, now (stars changed in the
                                              # playlist are carried over at the next pull)
        if played_since and (len(waiting) >= pool_cfg["refill_new_seeds"]
                             or (waiting and played_since >= pool_cfg["refill_min_plays"])):
            return "pull"                     # placeholder Add-seed rule (§17.8, to be discussed); before top-ups,
                                              # which are due after almost every rating and would starve it
        from . import lanes
        from .analysis import youtube_paused
        if lanes.enabled(conn) and lanes.missing_audio(conn) and not youtube_paused():
            return "restore"                  # lane songs' audio before top-ups: a lane only picks songs it has (§20.7)
        if lanes.enabled(conn) and lanes.fetchable(conn):
            return "lanes"                    # more songs downloaded for lanes short of them (§20.7)
        from . import groups
        if groups.missing_audio(conn) and not youtube_paused():
            return "restore"                  # group picks' songs' audio: a group pick only picks songs it has (§20.9)
        if left and groups.short(conn):
            return "groups"                   # too few songs meet the group standard: download more (§20.9)
        if left and playable < pool_cfg["target_size"]:
            return "fill"
        from . import djsets
        if djsets.enabled(conn) and not youtube_paused() and (djsets.stale(conn) or djsets.short(conn)):
            return "fill"                     # DJ set songs: newly found in the sets, or short of their places (#120)
        if missing_audio(conn) and not youtube_paused():
            return "restore"
        if played_since and playable < pool_cfg["refill_below"]:
            return "pull"
        return None

    def _run(self, job: str) -> None:
        # With the PC doing the downloads (remote), its one worker already takes one track at a time from every
        # playlist in turn, so several playlists fill side by side (2026-11-11: four new playlists waited hours, one
        # whole pool at a time). The app's own downloads (restores) still go one playlist at a time.
        if CONFIG["worker"]["mode"] == "remote" and job != "restore":
            return self._run_locked(job)
        if not HEAVY.acquire(blocking=False):         # one session's downloads at a time (paced, no bursts)
            self.message = "Waiting for another playlist's downloads to finish…"
            HEAVY.acquire()
        try:
            self._run_locked(job)
        finally:
            HEAVY.release()

    def _run_locked(self, job: str) -> None:
        conn = db.connect(self.pid)
        started = time.monotonic()
        db.log_event(conn, "job_start", job=job)
        try:
            with contextlib.redirect_stdout(LogWriter()):   # pull/fill progress lines go to the log file
                self._job(conn, job)
            db.log_event(conn, "job_done", job=job, seconds=round(time.monotonic() - started, 1))
        except Exception as e:
            traceback.print_exc()
            self.state, self.message = "error", f"{type(e).__name__}: {e}"
            db.log_event(conn, "job_error", job=job, error=self.message, traceback=traceback.format_exc(),
                         seconds=round(time.monotonic() - started, 1))

    def _job(self, conn, job: str) -> None:
        from .pool import fill, missing_audio, restore_audio
        from .pull import Pull, match_seeds, optional
        from .sources import Deezer, LastFM, Tidal, YouTubeMusic

        if job == "restore":
            todo = missing_audio(conn)
            for i, tid in enumerate(todo, 1):
                self.message = f"Bringing back {i} of {len(todo)} tracks (lane songs, and tracks that passed the veto again)…"
                priority.yield_to_player()
                restore_audio(conn, tid)
                time.sleep(CONFIG["pool"]["download_delay_seconds"])
            self.state, self.message = "idle", ""
            return
        if job == "lanes":
            self._lanes(conn)
            self.state, self.message = "idle", ""
            return
        if job == "groups":
            self._groups(conn)
            self.state, self.message = "idle", ""
            return
        if job in ("pull", "pull_new"):
            if self.pid is not None:              # v5: carry over stars changed in the playlist since the last pull
                find.sync_seeds(db.connect_library(), conn, self.pid)
            first = conn.execute("SELECT count(*) FROM generations").fetchone()[0] == 0
            head = ("Finding candidates" if first else "Finding candidates for new seeds" if job == "pull_new"
                    else "Refilling the pool: finding candidates")
            self.message = f"{head} (Last.fm, YouTube Music, Deezer and TIDAL)…"
            yt = YouTubeMusic()
            seed_list = match_seeds(conn, yt)
            if job == "pull_new":
                from .pool import unpulled_seeds
                waiting = set(unpulled_seeds(conn))
                seed_list = [s for s in seed_list if s.track_id in waiting]
            gen = Pull(conn, yt, LastFM(), Deezer(), optional(Tidal)).run(
                seed_list, progress=lambda text: setattr(self, "message", f"{head}: {text}…"))
        else:
            gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
        self.message = "Downloading and analysing tracks…"
        fill(conn, gen, progress=lambda text: setattr(self, "message", f"Downloading and analysing: {text}"))
        self.state, self.message = "idle", ""


    def _lanes(self, conn) -> None:
        """Download more for lanes short of songs (§20.7): a round per lane at a time, then the veto (which places
        the new songs that pass the lanes' filter), until nothing more is wanted or [lanes] fetch_per_job is reached."""
        from . import lanes
        from .pool import Filler

        gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
        if gen is None:
            return
        filler, done = Filler(conn, gen), 0
        while done < CONFIG["lanes"].get("fetch_per_job", 30):
            todo = lanes.wanted(conn, search=lambda lane, seed: lanes.search_artist(conn, lane, seed))
            if not todo:
                # (nothing left to try for the short lanes: their budget or their lists are used up)
                lanes.settle_short(conn)            # a short batch with songs is scored as it is
                break
            for cid, seed, lane_id in todo:
                priority.yield_to_player()
                lanes.fetched(conn, lane_id, cid)
                self.message = "Finding songs for the lanes…"
                filler.process(cid, seed)
                done += 1
            veto.update(conn)                       # (places the new songs that pass)


    def _groups(self, conn) -> None:
        """Too few songs meet the group standard (§20.9): download [groups] fetch_per_job more candidates, one from each
        seed's lists in turn (best list positions first), then score them."""
        from collections import deque

        from . import background, groups
        from .pool import Filler, buckets

        gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
        if gen is None:
            return
        queues = [deque(c) for _, c in sorted(buckets(conn, gen).items())]
        seeds_of = [b[0] for b in sorted(buckets(conn, gen))]
        filler, tried, joined = Filler(conn, gen), 0, 0
        self.message = "Finding more songs…"
        while tried < groups.CFG.get("fetch_per_job", 20) and any(queues):
            for q, seed in zip(queues, seeds_of):
                if q and tried < groups.CFG.get("fetch_per_job", 20):
                    priority.yield_to_player()
                    tried += 1
                    joined += bool(filler.process(q.popleft(), seed))
        db.log_event(conn, "groups_fetched", tried=tried, joined=joined)
        veto.update(conn)
        background.groups_update(conn)


HEAVY = threading.Lock()


def _first_fills_first(conn) -> None:
    """Before a track is downloaded: a playlist whose Find music can already play waits while another one's first
    fill is still short of early_start_tracks, so a new playlist is ready in minutes, not after the others' top-ups."""
    pid = db.SESSION.get()
    if pid is None or CONFIG["worker"]["mode"] != "remote":
        return
    early = CONFIG["ui"]["early_start_tracks"]
    from .pool import unrated_pool_size
    if unrated_pool_size(conn) < early:
        return                                        # this one isn't ready yet itself: go ahead
    for _ in range(600):                              # at most ~20 min, then carry on anyway
        needy = False
        for other, w in list(workers.items()):
            if other in (None, pid) or w.state != "running":
                continue
            try:
                if unrated_pool_size(db.connect(other)) < early:
                    needy = True
                    break
            except Exception:  # noqa: BLE001
                pass
        if not needy:
            return
        session_worker(pid).message = "Letting a new playlist's Find music get ready first…"
        time.sleep(2)


import music_hunter.pool as _pool_module  # noqa: E402
_pool_module.before_download = _first_fills_first
worker = Worker(None)                       # the single session of earlier versions (and tests)
workers: dict[int | None, Worker] = {None: worker}


def session_worker(playlist_id=None) -> Worker:
    """The worker for a playlist's session (default: the current request's session)."""
    pid = db.SESSION.get() if playlist_id is None else playlist_id
    if pid not in workers:
        workers[pid] = Worker(pid)
    return workers[pid]


class LogWriter(io.TextIOBase):
    """File-like object that sends printed lines to the log file."""

    def write(self, text: str) -> int:
        for line in text.splitlines():
            if line.strip():
                db.log.info("worker: %s", line.rstrip())
        return len(text)


worker = Worker()




# --- API -----------------------------------------------------------------------------------

class RateBody(BaseModel):
    play_id: int
    rating: int
    played_seconds: float | None = None
    played_bpm: float | None = None        # tempo it was played at (target-BPM playback)
    playback_rate: float | None = None


class SettingsBody(BaseModel):
    target_bpm: float | None = None        # None: use the default (median of liked tracks)
    match_tempo: bool = False              # play tracks stretched to the target BPM


class SkipBody(BaseModel):
    play_id: int
    played_seconds: float | None = None


class ChangeBody(BaseModel):
    rating: int
    heard: bool = False          # back to "heard, no rating" (counts as a skip)
    play_id: int | None = None   # one of the last few (back), else the most recent


class TagsBody(BaseModel):
    play_id: int
    tags: list[str] = []


class ClientEvent(BaseModel):
    kind: str
    play_id: int | None = None
    data: dict = {}


CLIENT_EVENTS = {"playing", "stall", "audio_error", "ended", "page_error", "back", "forward", "restart", "autoplay_stuck",
                 "skipped"}


def _added(conn, play_id: int) -> None:
    """A + joins the playlist's To rate section (or leaves it, changed away) straight away; its tempo copies follow
    in the background."""
    pid = db.SESSION.get()
    if pid is not None:
        find.sync_add(db.connect_library(), conn, pid, play_id)


_AFTER: dict = {}
_AFTER_GUARD = threading.Lock()
AFTER_IN_BACKGROUND = True                    # (tests run it inline)


def _after_rating(seeds: bool = False) -> None:
    """Everything a rating changes that the next song doesn't wait for (2026-11-11: the request took ~1–2 s on the
    Pi, so − / + felt slow): tempo copies, the veto's scores, re-weighting, the other playlists' artist values, seeds
    after a change, background work. One pass at a time per session; ratings in quick succession share the next."""
    pid = db.SESSION.get()
    if not AFTER_IN_BACKGROUND:
        with _AFTER_GUARD:
            _AFTER[pid] = {"thread": None, "again": False, "seeds": seeds}
        return _after_loop(pid)
    with _AFTER_GUARD:
        a = _AFTER.setdefault(pid, {"thread": None, "again": False, "seeds": False})
        a["seeds"] = a["seeds"] or seeds
        if a["thread"] is not None and a["thread"].is_alive():
            a["again"] = True
            return
        a["thread"] = threading.Thread(target=_after_loop, args=(pid,), daemon=True, name=f"after-rating-{pid}")
        a["thread"].start()


def _after_loop(pid) -> None:
    while True:
        with _AFTER_GUARD:
            a = _AFTER[pid]
            seeds, a["seeds"], a["again"] = a["seeds"], False, False
        token = db.SESSION.set(pid)
        try:
            conn = db.connect()
            if pid is not None:
                lib = db.connect_library()
                if seeds:
                    find.sync_seeds(lib, conn, pid)
                _sync_tempo(lib, pid)                  # an added track gets the playlist's Same BPM copy too
                from . import tempo
                tempo.sync_session(conn, pid)          # Find music: drop copies of tracks played a while ago
            reweight.after_rating(conn)
            veto.update(conn)                          # likes changed: re-score, move tracks across the line
            from . import background
            try:
                background.groups_update(conn)         # the group picks' scores (§20.9)
            except Exception as e:  # noqa: BLE001 — never holds up the rest; picks fall back to random
                db.log_event(db.connect_library(), "groups_failed", playlist_id=pid, error=str(e)[:200])
            session_worker().start_if_needed()
            _rescore_all(skip=pid)                     # the artist's value changed in the other playlists too
        except Exception as e:  # noqa: BLE001 — the next rating or maintenance pass tries again
            db.log_event(db.connect_library(), "after_rating_failed", playlist_id=pid, error=str(e)[:200])
        finally:
            db.SESSION.reset(token)
        with _AFTER_GUARD:
            if not _AFTER[pid]["again"]:
                return


def _sync_tempo(lib, playlist_id: int) -> None:
    """Keep a playlist's Same BPM copies in step with its tracks (never fails a request)."""
    from . import tempo

    try:
        tempo.sync_playlist(lib, playlist_id)
    except Exception as e:  # noqa: BLE001 — playback extras must not break rating or editing
        db.log_event(lib, "tempo_sync_failed", playlist_id=playlist_id, error=str(e)[:200])


def _base() -> str:
    """URL prefix of the current session's listening endpoints ('' for the single database of earlier versions)."""
    pid = db.SESSION.get()
    return "" if pid is None else f"/find/{pid}"


def _find_rate(conn, bpm) -> dict:
    """Same BPM in Find music: the rate this track plays at, a short note, and its tempo as shown (the reading
    nearest the playlist's typical tempo; shown even while the track is hidden — it doesn't say which track it is)."""
    from . import tempo

    if db.SESSION.get() is None:
        return {"rate": 1.0, "tempo_note": "", "copy_rate": 1.0, "bpm_shown": round(bpm) if bpm else None}
    s = tempo.session_settings(conn)
    rate, note = tempo.rate_for(bpm, s)
    return {"rate": rate, "tempo_note": note, "copy_rate": tempo.rate_for(bpm, s, ignore_off=True)[0],
            "bpm_shown": tempo.shown_bpm(bpm, s["target"])}


def track_info(conn, play) -> dict:
    """Everything the player is ever told about a play (SPEC.md §15.3).

    Never a score, rank, breakdown, source or control flag. Artist, title and artwork only
    once the play is rated (when [ui] hide_names_until_rated is on).
    """
    t = conn.execute("SELECT * FROM tracks WHERE id = ?", (play["track_id"],)).fetchone()
    hidden = UI["hide_names_until_rated"] and play["rating"] is None
    return {"play_id": play["id"], "track_id": t["id"],
            "artist": None if hidden else t["artist"], "title": None if hidden else t["title"],
            "art": None if hidden or not t["art_path"] else f"{_base()}/art/{t['id']}",
            "rating": play["rating"], "duration_s": t["duration_s"], "gain_db": t["gain_db"] or 0.0,
            "bpm": t["bpm"], **_find_rate(conn, t["bpm"]),
            "tags": json.loads(play["tags"] or "[]") if play["rating"] is not None else [],
            "tag_options": ratings.tag_options(play["rating"]),
            "audio": audio_url(t["id"], _audio_path(t["id"]), _base())}


def _page(name: str, request: Request | None = None) -> HTMLResponse:
    """A page, with its /static/ files' addresses carrying their version: a browser kept an old style.css (no cache
    rules were sent, so it guessed) under a new page, and every button looked broken on the computer (2026-11-11)."""
    import re

    def versioned(m):
        f = STATIC / m.group(2)
        return f'{m.group(1)}="/static/{m.group(2)}?v={f.stat().st_mtime_ns if f.exists() else 0}"'
    html = re.sub(r'(src|href)="/static/([^"?]+)"', versioned, (STATIC / name).read_text())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def _old_app(request: Request | None) -> bool:
    """The phone app before 0.5.0 still needs the old pages (it imitates an audio element for them); everything else
    gets the one-page app (SPEC.md §20). Until that app is updated on the phone."""
    import re

    m = re.search(r"MusicHunterApp/(\d+)\.(\d+)", (request.headers.get("user-agent", "") if request else ""))
    return bool(m) and (int(m.group(1)), int(m.group(2))) < (0, 5)


def _one_page_app() -> HTMLResponse:
    """The one-page app (SPEC.md §20), built from web/ into static/app/: every screen's address is the same page,
    which shows the right screen itself."""
    f = STATIC / "app" / "index.html"
    if not f.exists():
        raise HTTPException(404, "The app isn't built (cd web && npm run build)")
    return HTMLResponse(f.read_text(), headers={"Cache-Control": "no-cache"})


@app.get("/next", response_class=HTMLResponse)
@app.get("/next/{path:path}", response_class=HTMLResponse)
def next_app(path: str = ""):
    """Where the one-page app was tried out beside the old pages: now at the top."""
    return RedirectResponse("/" + path)


@app.get("/shell", response_class=HTMLResponse)
def shell():
    """The old browser shell is gone (the one-page app keeps the music going itself); old tabs land on the app."""
    return RedirectResponse("/")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return _page("home.html", request) if _old_app(request) else _one_page_app()


@app.get("/playlist/{playlist_id}", response_class=HTMLResponse)
def playlist_page(playlist_id: int, request: Request):
    return _page("playlist.html", request) if _old_app(request) else _one_page_app()


# --- v5: playlists and the library (SPEC.md §18.1) -------------------------------------------

job_runner = jobs.Runner()


class NewPlaylist(BaseModel):
    name: str | None = None
    spotify_url: str | None = None


class TempoBody(BaseModel):
    on: bool | None = None            # left out: as it was
    bpm: float | None = None          # left out: as it was; null: the playlist's own tempo


def _eq_view() -> dict:
    from . import eq

    return eq.view()


def _tempo_view(s: dict) -> dict:
    return {"on": s["on"], "bpm": s["bpm"], "target": s["target"], "auto": s.get("auto"),
            "max_stretch": CONFIG["tempo"].get("play_max_stretch", CONFIG["bpm"]["max_stretch"])}


class StarsBody(BaseModel):
    stars: int | None = None


class AddTrackBody(BaseModel):
    track_id: int


class RenameBody(BaseModel):
    name: str | None = None
    description: str | None = None


class FolderBody(BaseModel):
    name: str
    tab: str | None = None            # §20.15: 'playlists' (default) | 'sets'


class MoveBody(BaseModel):
    folder_id: int | None = None


class OrderBody(BaseModel):
    ids: list[int]


class HomeOrderBody(BaseModel):
    items: list[dict]


@app.put("/api/home-order")
def order_home(body: HomeOrderBody) -> dict:
    """The home page's order of folders and playlists, after a drag."""
    library.order_home(db.connect(), body.items)
    return {"ok": True}


@app.put("/api/playlists/{playlist_id}/track-order")
def order_tracks(playlist_id: int, body: OrderBody) -> dict:
    """My own order of tracks with the same stars, after a drag."""
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] == "mix":     # my own set: any order (§20.15)
        try:
            library.order_mix(conn, playlist_id, body.ids)
        except ValueError as e:
            raise HTTPException(400, str(e))
        sync.request()
        return {"ok": True}
    try:
        library.order_tracks(conn, playlist_id, body.ids)
    except ValueError as e:
        raise HTTPException(400, str(e))
    sync.request()
    return {"ok": True}


@app.get("/api/playlists/{playlist_id}/job")
def playlist_job(playlist_id: int) -> dict:
    """The playlist's latest job (import, add): a small answer the page checks for work started elsewhere."""
    conn = db.connect()
    return {"job": _job_view(jobs.latest_for(conn, playlist_id))}


@app.get("/api/tracks/{track_id}/playlists")
def track_playlists(track_id: int) -> list[dict]:
    """The Add to… sheet: every playlist, Liked songs and set of mine, ticked if the track is in it."""
    return library.track_playlists(db.connect(), track_id)


class PlayFilterBody(BaseModel):
    min_stars: int = 0


def _playlist_or_404(conn, playlist_id: int):
    p = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if p is None:
        raise HTTPException(404, "No such playlist")
    return p


def _job_view(job: dict | None) -> dict | None:
    return None if job is None else {"id": job["id"], "kind": job["kind"], "state": job["state"],
                                     "progress": job["progress"], "error": job["error"],
                                     "payload_link": job["payload"].get("link")}


class FeedbackBody(BaseModel):
    text: str
    page: str | None = None
    context: dict = {}


class PlayerEvent(BaseModel):
    kind: str
    data: dict = {}


@app.post("/api/player-event")
def player_event(body: PlayerEvent) -> dict:
    """The one-page app's own player events (a playlist's songs; Find music reports through its session): how long a
    song took to start, and songs that wouldn't play (an error, or no sound after a few seconds) and were loaded
    again."""
    data = {k: v for k, v in body.data.items() if k != "kind"}
    if body.kind in PLAYBACK_EVENTS:
        db.log_event(db.connect_library(), f"playback_{body.kind}", **_short(data))
        return {"ok": True}
    if body.kind not in {"start", "audio_error", "autoplay_stuck", "skipped", "mix"}:
        raise HTTPException(400, f"Unknown event kind {body.kind!r}")
    db.log_event(db.connect_library(), f"player_{body.kind}", **data)
    return {"ok": True}


# The playback log (thread #109): one line per song change, play, pause, seek and end, and in a DJ set each change of
# the song shown (its tracklist line), so what was playing when can be told from the log. Sent by the one-page app's
# player (in Chrome and in the phone app); positions are in the song's own seconds, `at` the device's clock (UTC).
PLAYBACK_EVENTS = {"song", "play", "pause", "seek", "end", "stop", "set_line"}


def _short(data: dict) -> dict:
    """A playback line kept to one short line: plain values only, text cut at 200 characters, at most 24 fields."""
    out = {}
    for k, v in list(data.items())[:24]:
        if isinstance(v, str):
            v = v[:200]
        elif v is not None and not isinstance(v, (int, float, bool)):
            continue
        out[str(k)[:40]] = v
    return out


@app.post("/api/feedback")
def send_feedback(body: FeedbackBody) -> dict:
    """A note from the feedback box (every page), kept in the library database for later review."""
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Nothing to send")
    lib = db.connect_library()
    with lib:
        fid = lib.execute("INSERT INTO feedback (page, context, text) VALUES (?, ?, ?)",
                          (body.page, json.dumps(body.context), text[:5000])).lastrowid
    db.log_event(lib, "feedback", feedback_id=fid, page=body.page, text=text[:500])
    return {"ok": True, "id": fid}


@app.get("/playlist/{playlist_id}/results", response_class=HTMLResponse)
def overview_page(playlist_id: int, request: Request):
    """A playlist's Find music results: Off and Add by score (SPEC.md §18.30)."""
    return _page("overview.html", request) if _old_app(request) else _one_page_app()


@app.get("/api/playlists/{playlist_id}/results")
def overview_data(playlist_id: int) -> dict:
    from .overview import overview
    return overview(playlist_id)


@app.get("/api/playlists")
def get_playlists() -> list[dict]:
    conn = db.connect()
    return [{**p, "job": _job_view(jobs.latest_for(conn, p["id"]))} for p in library.list_playlists(conn)]


# --- folders (2026-11-11): one level of grouping on the home page ---------------------------------------------------

@app.get("/api/folders")
def get_folders() -> list[dict]:
    """The home page's sections, in order: my folders (playlist folders, and set folders: `tab` 'sets', §21) and the
    built-in Playlists (id 0: everything in no folder). One list since #116 (no tabs, no built-in Sets)."""
    conn = db.connect()
    totals = library.folder_totals(conn)
    return [*({**f, **totals.get(f["id"], {"tracks": 0, "duration_s": 0})} for f in library.list_folders(conn)),
            {"id": 0, "name": "Playlists", "builtin": True, "tab": "playlists",
             "position": db.get_setting(conn, "home_loose_position")}]


@app.post("/api/folders")
def new_folder(body: FolderBody) -> dict:
    try:
        return {"folder_id": library.create_folder(db.connect(), body.name, body.tab or "playlists")}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/folders/{folder_id}")
def rename_folder(folder_id: int, body: FolderBody) -> dict:
    try:
        library.rename_folder(db.connect(), folder_id, body.name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    sync.request()                                # the laptop folders follow
    return {"ok": True}


@app.delete("/api/folders/{folder_id}")
def delete_folder(folder_id: int) -> dict:
    conn = db.connect()
    for pid in library.delete_folder(conn, folder_id):   # a set folder's Liked songs (and its Find music), Liked sets
        _delete_playlist_now(conn, pid)
    sync.request()                                # the laptop folders follow
    return {"ok": True}


@app.put("/api/playlists/{playlist_id}/folder")
def move_playlist(playlist_id: int, body: MoveBody) -> dict:
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    was = conn.execute("SELECT folder_id FROM playlists WHERE id = ?", (playlist_id,)).fetchone()[0]
    try:
        library.move_to_folder(conn, playlist_id, body.folder_id if body.folder_id and body.folder_id > 0 else None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _after_membership_change(conn, playlist_id)    # its folder's Offs (#49) now count, or stop counting (and the laptop
                                                   # copy moves into the folder: _after_membership_change requests sync)
    if was is not None and was != body.folder_id:   # the folder it left offers its songs again (#50)
        for (pid,) in conn.execute("SELECT id FROM playlists WHERE folder_id = ?", (was,)).fetchall():
            _follow(pid)
    return {"ok": True}


@app.put("/api/playlists/{playlist_id}/play-filter")
def set_play_filter(playlist_id: int, body: PlayFilterBody) -> dict:
    """Play and Shuffle only take tracks with at least this many stars (0: every track)."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    if not 0 <= body.min_stars <= 5:
        raise HTTPException(400, "0–5 stars")
    db.set_setting(conn, f"min_stars:{playlist_id}", body.min_stars)
    return {"min_stars": body.min_stars}


@app.post("/api/playlists/{playlist_id}/cover/track/{track_id}")
def cover_from_track(playlist_id: int, track_id: int) -> dict:
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    try:
        library.cover_from_track(conn, playlist_id, track_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except subprocess.SubprocessError:
        raise HTTPException(400, "Couldn't read that track's cover")
    sync.request()
    return {"ok": True}


@app.get("/api/playlists/{playlist_id}/sound-order/{track_id}")
def sound_order(playlist_id: int, track_id: int) -> dict:
    """The playlist's tracks by how close they sound to this one (feedback 2026-11-11 #6)."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    if not conn.execute("SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                        (playlist_id, track_id)).fetchone():
        raise HTTPException(404, "That track isn't in this playlist")
    return {"order": library.sound_order(conn, playlist_id, track_id)}


@app.post("/api/playlists")
def new_playlist(body: NewPlaylist) -> dict:
    """An empty playlist, or one imported from a Spotify link (tracks download in the background)."""
    conn = db.connect()
    if body.spotify_url:
        try:
            info = library.spotify_playlist_info(body.spotify_url)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"Couldn't read the Spotify page: {e}")
        pid = library.create_playlist(conn, body.name or info["name"] or "Imported", info["id"], info["description"])
        library.save_cover(conn, pid, info["image"])
        job_id = jobs.enqueue(conn, "import", pid, link=body.spotify_url)
        job_runner.kick()
        return {"playlist_id": pid, "job_id": job_id}
    return {"playlist_id": library.create_playlist(conn, body.name or ""), "job_id": None}


class SetBody(BaseModel):
    link: str
    folder_id: int | None = None      # §21: saved in this set folder's Liked sets


# --- my own sets (§20.15, thread #105): songs in my order, mixed one into the next --------------------------------------

class MixBody(BaseModel):
    name: str | None = None
    folder_id: int | None = None      # §21: in a set folder


class LockBody(BaseModel):
    locked: bool


class MixSongBody(BaseModel):
    track_id: int
    at: int | None = None


class TransitionBody(BaseModel):
    a: int
    b: int
    a_out_bar: int
    b_in_bar: int
    bars: int


class GridFixBody(BaseModel):
    beats: int = 0
    ms: float = 0
    tap: float | None = None          # where I tapped the first beat of a phrase (s, the song's own audio)
    bpm: float | None = None          # the tempo my taps gave (two or more 8-bar lines), else the grid's own


@app.post("/api/mixes")
def new_mix(body: MixBody) -> dict:
    """A new set of my own (a set folder's New set, or Add to… → New set…)."""
    try:
        return {"playlist_id": library.create_mix(db.connect(), body.name or "",
                                                  body.folder_id if body.folder_id and body.folder_id > 0 else None)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/playlists/{playlist_id}/lock")
def lock_mix(playlist_id: int, body: LockBody) -> dict:
    """Lock my set once it's complete (§21): no adding, removing or reordering; stars still change."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    try:
        library.set_locked(conn, playlist_id, body.locked)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"locked": body.locked}


@app.post("/api/playlists/{playlist_id}/mix-songs")
def add_mix_song(playlist_id: int, body: MixSongBody) -> dict:
    """A song into one of my sets: at its end, or at a place."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    try:
        added = library.add_to_mix(conn, playlist_id, body.track_id, body.at)
    except ValueError as e:
        raise HTTPException(400, str(e))
    analysis.wake_for_grids(conn)                    # its beat grid, if it hasn't one yet
    if added:
        _after_membership_change(conn, playlist_id)  # its folder's Liked songs' Find music: a new seed (§21)
    return {"added": added}


@app.get("/api/mix/transition")
def get_transition(a: int, b: int) -> dict:
    """The transition editor's data: both songs' grids and the transition from a to b (saved or automatic)."""
    try:
        return mix.editor(db.connect(), a, b)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.put("/api/mix/transition")
def put_transition(body: TransitionBody) -> dict:
    try:
        return mix.save(db.connect(), body.a, body.b, body.a_out_bar, body.b_in_bar, body.bars)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/mix/transition")
def delete_transition(a: int, b: int) -> dict:
    """Back to the automatic transition."""
    conn = db.connect()
    mix.forget(conn, a, b)
    return mix.transition(conn, a, b)


@app.put("/api/tracks/{track_id}/grid-fix")
def put_grid_fix(track_id: int, body: GridFixBody) -> dict:
    """My fix to a song's beat grid (a tapped phrase start, or bar 1 moved by whole beats and a nudge in ms), used
    wherever it's mixed."""
    try:
        return mix.set_fix(db.connect(), track_id, body.beats, body.ms, body.tap, body.bpm)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/tracks/{track_id}/grid")
def get_track_grid(track_id: int) -> dict:
    """A song's beat grid with my fix (its ⋯ → Beat grid…)."""
    try:
        return mix.song_grid(db.connect(), track_id)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/tracks/{track_id}/peaks")
def track_peaks(track_id: int) -> Response:
    """A song's waveform for the transition editor (cached; kept by the browser too)."""
    try:
        out = mix.peaks(track_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except subprocess.SubprocessError:
        raise HTTPException(500, "Couldn't read the audio")
    return Response(json.dumps(out), media_type="application/json", headers={"Cache-Control": "private, max-age=3600"})



class TracklistBody(BaseModel):
    text: str


class SetPlace(BaseModel):
    key: str
    t: float
    d: float = 0
    at: float                # when, on the device (ms since 1970)


@app.get("/api/set-place")
def get_set_place(key: str) -> dict | None:
    """Where I was last in a DJ set (thread #128), or null."""
    r = db.connect_library().execute("SELECT t, d, at FROM set_places WHERE key = ?", (key,)).fetchone()
    return dict(r) if r else None


@app.post("/api/set-place")
def save_set_place(body: SetPlace) -> dict:
    """Kept unless a later one is already here (a line held up on its way). A device whose clock runs ahead doesn't
    shut the others out: no later than now."""
    at = min(body.at, time.time() * 1000)
    lib = db.connect_library()
    with lib:
        lib.execute("INSERT INTO set_places (key, t, d, at) VALUES (?, ?, ?, ?) ON CONFLICT (key) DO UPDATE"
                    " SET t = excluded.t, d = excluded.d, at = excluded.at WHERE excluded.at >= set_places.at",
                    (body.key[:300], max(0.0, body.t), max(0.0, body.d), at))
    return {"ok": True}


@app.post("/api/sets")
def new_set(body: SetBody) -> dict:
    """A DJ set from a YouTube, Mixcloud or SoundCloud link (§20.11): its tracklist is read and its songs found in the background."""
    conn = db.connect()
    try:
        pid = sets.create(conn, body.link)
        if body.folder_id and body.folder_id > 0:
            library.move_to_folder(conn, pid, body.folder_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    job_id = jobs.enqueue(conn, "set", pid)
    job_runner.kick()
    return {"playlist_id": pid, "job_id": job_id}


@app.post("/api/playlists/{playlist_id}/tracklist")
def paste_tracklist(playlist_id: int, body: TracklistBody) -> dict:
    """Replace a set's tracklist with pasted text (e.g. copied from 1001Tracklists); its songs are found again (songs
    already found keep their match)."""
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] != "set":
        raise HTTPException(400, "Not a set")
    if not sets.parse(body.text):
        raise HTTPException(400, "No songs found in that text: lines like “12:34 Artist - Title”")
    last = jobs.latest_for(conn, playlist_id)
    if last and last["state"] in ("queued", "running"):
        raise HTTPException(409, "The set is still being read; try again once it's done")
    job_id = jobs.enqueue(conn, "set", playlist_id, pasted=body.text)
    job_runner.kick()
    return {"job_id": job_id}


def _set_folder_or_404(conn, folder_id: int) -> None:
    if not conn.execute("SELECT 1 FROM folders WHERE id = ? AND tab = 'sets'", (folder_id,)).fetchone():
        raise HTTPException(404, "No such set folder")


@app.get("/api/folders/{folder_id}/suggested-sets")
def suggested_sets(folder_id: int) -> dict:
    """A set folder's suggested DJ sets (§20.13, §21): found on YouTube, with a tracklist that fits its sets and Liked
    songs, best first."""
    conn = db.connect_library()
    _set_folder_or_404(conn, folder_id)
    set_suggest.run_previews()                         # the sets shown downloaded for a preview (thread #100)
    return set_suggest.suggestions(conn, folder_id)


@app.post("/api/folders/{folder_id}/find-sets")
def start_find_sets(folder_id: int) -> dict:
    """Find sets for a set folder (its Liked sets' button): searches planned at once, the PC woken for them."""
    conn = db.connect_library()
    _set_folder_or_404(conn, folder_id)
    if not conn.execute("SELECT 1 FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
                        " WHERE p.folder_id = ? AND p.kind IN ('liked', 'mix')", (folder_id,)).fetchone():
        raise HTTPException(400, "Add a song to a set or Liked songs first")
    queued = set_suggest.start(conn, folder_id)
    db.log_event(conn, "find_sets_started", folder_id=folder_id, queued=queued)
    if CONFIG["worker"]["mode"] == "remote":
        if not analysis.worker_connected(conn):
            db.log_event(conn, "pc_wake", reason="find_sets", problem=analysis.wake())
    else:
        set_suggest.run_local()
    set_suggest.run_checks()
    return set_suggest.suggestions(conn, folder_id)


@app.post("/api/folders/{folder_id}/suggested-sets/{video_id}/add")
def add_suggested_set(folder_id: int, video_id: str) -> dict:
    """Add a suggested set to the folder's Liked sets: it becomes a normal set (its tracklist already read); its songs
    are found in the background."""
    conn = db.connect_library()
    _set_folder_or_404(conn, folder_id)
    try:
        pid = set_suggest.add(conn, video_id, folder_id)
    except KeyError:
        raise HTTPException(404, "No such suggestion")
    job_id = jobs.enqueue(conn, "set", pid)
    job_runner.kick()
    return {"playlist_id": pid, "job_id": job_id}


@app.post("/api/sets/suggested/{video_id}/dismiss")
def dismiss_suggested_set(video_id: str) -> dict:
    set_suggest.dismiss(db.connect_library(), video_id)
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/import")
def retry_import(playlist_id: int) -> dict:
    """Run the playlist's Spotify import again ("Try again", "Refresh from Spotify"): new tracks on Spotify are added,
    tracks already here are kept, failed ones tried again; tracks removed from this playlist stay out."""
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] == "set":   # a set: read, download and find its songs again
        last = jobs.latest_for(conn, playlist_id)
        if last and last["state"] in ("queued", "running"):
            return {"job_id": last["id"]}
        job_id = jobs.enqueue(conn, "set", playlist_id, again=True)       # (songs not found are looked for again)
        job_runner.kick()
        return {"job_id": job_id}
    last = jobs.latest_for(conn, playlist_id, "import")
    if last is None or not last["payload"].get("link"):
        raise HTTPException(400, "This playlist wasn't imported from Spotify")
    if last["state"] in ("queued", "running"):
        return {"job_id": last["id"]}
    job_id = jobs.enqueue(conn, "import", playlist_id, link=last["payload"]["link"])
    job_runner.kick()
    return {"job_id": job_id}


def _ready_copy(scope: str, playlist_id: int, t, rate: float, eqt: str) -> dict | None:
    """The song's stretched copy if it's already made: the player starts on it straight away instead of asking the Pi
    first (2026-12-13, feedback #153: songs set to a BPM days before still started on the original and switched,
    because a busy Pi took more than the 0.35 s a start waits for its answer — 96 of 1,242 starts up to 7 Dec)."""
    from . import tempo

    if not t["has_audio"] or (rate == 1.0 and not eqt):
        return None
    v = file_version(tempo.target(scope, t["id"], rate, eqt))
    if not v:
        return None
    return {"url": f"/tempo/{t['id']}/audio?rate={rate}&pl={playlist_id}" + (f"&eq={eqt}" if eqt else "") + f"&v={v}",
            "rate": rate, "eq": eqt}


@app.get("/api/playlists/{playlist_id}")
def get_playlist(playlist_id: int) -> dict:
    conn = db.connect()
    p = _playlist_or_404(conn, playlist_id)
    from . import eq, tempo

    tracks = library.playlist_tracks(conn, playlist_id)
    s = tempo.playlist_settings(conn, playlist_id)
    core = tempo.playlist_tempo(conn, playlist_id)
    around = core["center"] if core else tempo.median_bpm(t["bpm"] for t in tracks)

    scope = tempo.scope_for(None, playlist_id)

    def view(t):
        rel = t.pop("file_path")
        rate, note = tempo.rate_for(t["bpm"], s)
        if s["on"] and t["bpm_override"]:                       # this track's own tempo in this playlist wins
            rate = tempo.override_rate(t["bpm"], t["bpm_override"], around) or 1.0
            note = f"Set to {t['bpm_override']:g} BPM"
        e = eq.load(t["eq"])
        return {**t, "eq": e, "audio": audio_url(t["id"], rel) if rel else None,
                "art": f"/art/{t['id']}" if t["has_art"] else None,
                "bpm_shown": tempo.shown_bpm(t["bpm"], around), "rate": rate, "tempo_note": note,
                "copy": _ready_copy(scope, playlist_id, t, rate, eq.tag(e))}
    out = {**_set_folder_view(conn, p, tracks, view),
            "id": p["id"], "name": p["name"], "description": p["description"],
            "image": library.cover_url(p["id"], p["image_path"]),
            "job": _job_view(jobs.latest_for(conn, playlist_id)),
            "deleted": [{**d, "eq": eq.load(d["eq"]), "art": f"/art/{d['id']}" if d["has_art"] else None,
                         "audio": audio_url(d["id"], rel) if (rel := d.pop("file_path")) else None, "rate": 1.0}
                        for d in library.deleted_tracks(conn, playlist_id)],
            "can_refresh": bool((jobs.latest_for(conn, playlist_id, "import") or {}).get("payload", {}).get("link")),
            "tracks": [view(t) for t in tracks], "tempo": _tempo_view(s),
            "others": [{"id": o["id"], "name": o["name"]} for o in library.list_playlists(conn)
                       if o["id"] != playlist_id and o["kind"] == "playlist"],
            "kind": p["kind"], "set": sets.view(conn, playlist_id) if p["kind"] == "set" else None,
            "mix": mix.view(conn, playlist_id, [t["id"] for t in tracks]) if p["kind"] == "mix" else None,
            "eq": _eq_view(), "max_stretch": CONFIG["tempo"].get("play_max_stretch", CONFIG["bpm"]["max_stretch"]), "phone_headroom_db": CONFIG["loudness"]["phone_headroom_db"],
            "back_restart_s": CONFIG["ui"]["back_restart_s"], "sync": sync.state(conn, playlist_id),
            "folder_id": p["folder_id"],
            "folders": [f for f in library.list_folders(conn) if f["tab"] == library.tab_of(p["kind"])],
            "min_stars": db.get_setting(conn, f"min_stars:{playlist_id}", 0)}
    uniqueness.apply(conn, p, out)          # thread #112: songs in more than 2 of the folder's sets, overlapping sets
    return out


def _set_folder_view(conn, p, tracks: list[dict], view) -> dict:
    """§21: what a set folder's pages need beyond a playlist's. My set: locked, and (while unlocked) the folder's Liked
    songs not in it, to add from. Liked sets: the folder's saved DJ sets. A saved DJ set: its Liked sets (back goes
    there). Liked songs and Liked sets: their folder's name."""
    out: dict = {"locked": bool(p["locked"]) if "locked" in p.keys() else False}
    folder = p["folder_id"]
    if folder is not None and p["kind"] in library.FIXED_KINDS + ("mix", "set"):
        f = conn.execute("SELECT name, tab FROM folders WHERE id = ?", (folder,)).fetchone()
        if f and f["tab"] == "sets":
            out["set_folder"] = {"id": folder, "name": f["name"],
                                 "liked": library.folder_part(conn, folder, "liked"),
                                 "likedsets": library.folder_part(conn, folder, "likedsets")}
            if p["kind"] == "set":
                out["up"] = out["set_folder"]["likedsets"]
    if p["kind"] == "mix" and out.get("set_folder") and not out["locked"]:
        lid = out["set_folder"]["liked"]
        have = {t["id"] for t in tracks}
        if lid:
            out["liked_pool"] = [view(t) for t in library.playlist_tracks(conn, lid) if t["id"] not in have]
    if p["kind"] == "likedsets":
        out["djsets"] = [{**dict(r), "image": library.cover_url(r["id"], r["image_path"])} for r in conn.execute(
            "SELECT p.id, p.name, p.image_path, s.channel, s.duration_s, s.source,"
            " (SELECT count(*) FROM set_lines l WHERE l.playlist_id = p.id) AS lines,"
            " (SELECT count(*) FROM set_lines l WHERE l.playlist_id = p.id AND l.status = 'found') AS found"
            " FROM playlists p JOIN sets s ON s.playlist_id = p.id WHERE p.folder_id = ? AND p.kind = 'set'"
            " ORDER BY s.added_at DESC, p.id DESC", (folder,))]
        out["find_sets"] = set_suggest.started(conn, folder) if folder is not None else False
        out["folder_songs"] = conn.execute(
            "SELECT count(DISTINCT pt.track_id) FROM playlist_tracks pt JOIN playlists q ON q.id = pt.playlist_id"
            " WHERE q.folder_id = ? AND q.kind IN ('liked', 'mix')", (folder,)).fetchone()[0]
    return out


class SyncBody(BaseModel):
    on: bool


@app.get("/api/playlists/{playlist_id}/sync")
def get_sync(playlist_id: int) -> dict:
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    return sync.state(conn, playlist_id)


@app.put("/api/playlists/{playlist_id}/sync")
def set_sync(playlist_id: int, body: SyncBody) -> dict:
    """Keep this playlist in the folder Syncthing copies to the laptop."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    sync.set_on(conn, playlist_id, body.on)
    return sync.state(conn, playlist_id)


@app.put("/api/playlists/{playlist_id}/tempo")
def set_playlist_tempo(playlist_id: int, body: TempoBody) -> dict:
    """The playlist's Same BPM: on/off and target. Every track's copy at that target is rendered in the background;
    copies at the old target are deleted (one target per playlist)."""
    from . import tempo

    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    if body.bpm is not None and not 60 <= body.bpm <= 200:
        raise HTTPException(400, "BPM between 60 and 200")
    now = tempo.playlist_settings(conn, playlist_id)
    on = now["on"] if body.on is None else body.on
    if "bpm" in body.model_fields_set:                    # typed (or emptied: back to the playlist's own tempo)
        bpm, typed = body.bpm, body.bpm is not None
    else:
        bpm, typed = now["bpm"], now.get("typed", True)
    # Ticked: the number stays as it is (the playlist's tempo, if none was typed, locked then). Unticked, a number I
    # didn't type goes, so the shown tempo follows the playlist again (#136, 2026-11-25).
    if on and bpm is None:
        bpm, typed = now["auto"], False
    elif not on and not typed:
        bpm = None
    tempo.save(conn, tempo.playlist_key(playlist_id), on, bpm, typed=typed)
    view = _tempo_view(tempo.sync_playlist(conn, playlist_id))
    _after_membership_change(conn, playlist_id)     # a chosen BPM is the playlist's tempo: Find music's filter follows
    return view


@app.get("/api/playlists/{playlist_id}/rate/{track_id}")
def playlist_rate(playlist_id: int, track_id: int) -> dict:
    """The rate a song from elsewhere plays at in this playlist's Set to BPM (one queued from another playlist's page:
    it used to play at its own tempo, #63)."""
    from . import tempo

    conn = db.connect()
    t = conn.execute("SELECT bpm FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is None:
        raise HTTPException(404, "No such track")
    rate, note = tempo.rate_for(t["bpm"], tempo.playlist_settings(conn, playlist_id))
    return {"rate": rate, "tempo_note": note}


class EqBody(BaseModel):
    low: float = 0
    mid: float = 0
    high: float = 0


@app.put("/api/tracks/{track_id}/eq")
def set_track_eq(track_id: int, body: EqBody) -> dict:
    """A song's EQ (2026-12-10), the same in every playlist: saved, then rendered into the copies of every playlist
    it's in (the player asks for the playing song's copy first) and the laptop's files. All zero clears it."""
    from . import eq, tempo

    conn = db.connect()
    if conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone() is None:
        raise HTTPException(404, "No such track")
    value = eq.clean(body.model_dump())
    with conn:
        conn.execute("UPDATE tracks SET eq = ? WHERE id = ?", (eq.dump(value), track_id))
    db.log_event(conn, "eq_changed", track_id=track_id, eq=value)
    pids = [r[0] for r in conn.execute("SELECT playlist_id FROM playlist_tracks WHERE track_id = ?", (track_id,))]

    def follow():
        lib = db.connect_library()
        for pid in pids:
            tempo.sync_playlist(lib, pid)             # the new copies queued, the old EQ's deleted
        sync.request()
    threading.Thread(target=follow, daemon=True).start()
    return {"eq": value, "tag": eq.tag(value)}


class OverrideBody(BaseModel):
    bpm: float | None = None          # null: none (back to the playlist's Set to BPM)


@app.put("/api/playlists/{playlist_id}/tracks/{track_id}/bpm")
def set_track_bpm(playlist_id: int, track_id: int, body: OverrideBody) -> dict:
    """A track's own "Play at … BPM" in this playlist: used instead of the playlist's Set to BPM (while it's on).
    Kept once set; a new value replaces it (its old copy goes); null clears it (Reset BPM)."""
    from . import tempo

    conn = db.connect()
    t = conn.execute("SELECT t.bpm FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
                     " WHERE pt.playlist_id = ? AND pt.track_id = ?", (playlist_id, track_id)).fetchone()
    if t is None:
        raise HTTPException(404, "That track isn't in this playlist")
    if body.bpm is None:                              # Reset BPM: the playlist's Set to BPM again
        with conn:
            conn.execute("UPDATE playlist_tracks SET bpm_override = NULL WHERE playlist_id = ? AND track_id = ?",
                         (playlist_id, track_id))
        tempo.sync_playlist(conn, playlist_id)
        sync.request()
        db.log_event(conn, "bpm_override_cleared", playlist_id=playlist_id, track_id=track_id)
        return {"ok": True, "bpm_override": None}
    if not t["bpm"]:
        raise HTTPException(400, "This track has no measured tempo")
    core = tempo.playlist_tempo(conn, playlist_id)
    around = core["center"] if core else t["bpm"]
    rate = tempo.override_rate(t["bpm"], body.bpm, around)
    limit = CONFIG["tempo"]["max_override_stretch"]
    if not 60 <= body.bpm <= 200 or abs(rate - 1) > limit:
        raise HTTPException(400, f"Pick a tempo within ±{round(limit * 100)}% of the track's own "
                                 f"({tempo.nearest(t['bpm'], around):.0f} BPM)")
    with conn:
        conn.execute("UPDATE playlist_tracks SET bpm_override = ? WHERE playlist_id = ? AND track_id = ?",
                     (round(body.bpm, 1), playlist_id, track_id))
    tempo.sync_playlist(conn, playlist_id)
    sync.request()                                    # its Set to BPM folder on the laptop follows (#148)
    return {"ok": True, "bpm_override": round(body.bpm, 1)}


@app.post("/api/playlists/{playlist_id}/cover")
async def set_playlist_cover(playlist_id: int, request: Request) -> dict:
    """A picture of my own for the playlist (the file itself is the request's body)."""
    _playlist_or_404(db.connect(), playlist_id)
    limit = CONFIG["library"]["cover_max_mb"] * 1024 * 1024
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, "That picture is too big")
    if not library.cover_type(bytes(data[:16])):
        raise HTTPException(400, "That isn't a picture I can read (JPEG, PNG, WebP or GIF)")

    def save() -> str | None:
        conn = db.connect()
        library.set_cover(conn, playlist_id, bytes(data))
        p = _playlist_or_404(conn, playlist_id)
        return library.cover_url(playlist_id, p["image_path"])
    try:
        return {"image": await run_in_threadpool(save)}
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise HTTPException(400, "That picture couldn't be read")


@app.patch("/api/playlists/{playlist_id}")
def rename_playlist(playlist_id: int, body: RenameBody) -> dict:
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    if body.name is not None:
        try:
            library.rename_playlist(conn, playlist_id, body.name)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if "description" in body.model_fields_set:
        library.set_description(conn, playlist_id, body.description)
    sync.request()
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/played")
def playlist_played(playlist_id: int) -> dict:
    """A song of this playlist (or of its Find music) started: the home page lists the most recently played first."""
    conn = db.connect()
    with conn:
        conn.execute("UPDATE playlists SET played_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?", (playlist_id,))
    return {"ok": True}


class MergeBody(BaseModel):
    into: int


@app.post("/api/playlists/{playlist_id}/merge")
def merge_playlist(playlist_id: int, body: MergeBody) -> dict:
    """Merge this playlist into another, then delete it (feedback #44)."""
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] != "playlist" or _playlist_or_404(conn, body.into)["kind"] != "playlist":
        raise HTTPException(400, "Only playlists merge")
    try:
        new = library.merge_into(conn, playlist_id, body.into)
    except ValueError as e:
        raise HTTPException(400, str(e))
    delete_playlist(playlist_id)
    _after_membership_change(conn, body.into)
    return {"ok": True, "new": new}


@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int) -> dict:
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] in library.FIXED_KINDS:
        raise HTTPException(400, "Liked songs and Liked sets go only with their folder")
    _delete_playlist_now(conn, playlist_id)
    return {"ok": True}


def _delete_playlist_now(conn, playlist_id: int) -> None:
    name, kind = conn.execute("SELECT name, kind FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if kind == "set":
        sets.delete(conn, playlist_id)                 # its lines and its audio too (§20.11)
    else:
        library.delete_playlist(conn, playlist_id)
    db.log_event(conn, "playlist_deleted", playlist_id=playlist_id, name=name)
    wait_follow_ups()                                  # its Find music may still be catching up with a change
    _delete_session(playlist_id)


def _delete_session(playlist_id: int) -> None:
    """A deleted playlist's Find music goes too: its worker is forgotten, its pool audio (unless another playlist
    shares it), stretched copies and session database are deleted."""
    from . import tempo

    workers.pop(playlist_id, None)
    if find.started(playlist_id):
        sess = db.connect(playlist_id)
        files = [r[0] for r in sess.execute("SELECT file_path FROM tracks WHERE origin = 'pool' AND file_path IS NOT NULL"
                                            " UNION SELECT undo_path FROM plays WHERE undo_path IS NOT NULL")]
        sess.close()
        base = db.session_path(playlist_id)
        for suffix in ("", "-wal", "-shm"):
            Path(str(base) + suffix).unlink(missing_ok=True)
        lib = db.connect_library()
        for rel in files:
            if rel.startswith(CONFIG["paths"]["cache"] + "/") or rel.startswith(CONFIG["paths"]["data"] + "/undo/"):
                if not db.audio_in_use(rel):
                    resolve(rel).unlink(missing_ok=True)
        db.log_event(lib, "session_deleted", playlist_id=playlist_id, files=len(files))
    for scope in (tempo.scope_for(playlist_id, None), tempo.scope_for(None, playlist_id)):
        tempo._prune(scope, set())


@app.put("/api/playlists/{playlist_id}/tracks/{track_id}")
def star_track(playlist_id: int, track_id: int, body: StarsBody) -> dict:
    conn = db.connect()
    try:
        shared = library.set_stars(conn, playlist_id, track_id, body.stars)
    except ValueError as e:
        raise HTTPException(400, str(e))
    for other in shared:                                      # #113: a DJ set's stars land in Liked songs (and back)
        _sync_tempo(conn, other)
    _after_membership_change(conn, playlist_id)               # stars change the seeds straight away (the folder's
                                                              # Liked songs' Find music follows too)
    return {"ok": True}


_RESCORE = threading.Lock()


def _rescore_all(skip: int | None = None) -> None:
    """Re-score every other started Find music session in the background (a rating anywhere changes artist values
    everywhere, §18.29). Sessions whose own background work is running re-score themselves as it goes."""
    def run():
        if not _RESCORE.acquire(blocking=False):
            return                                    # one pass at a time; the next rating starts another
        try:
            for p in library.list_playlists(db.connect_library()):
                if p["id"] == skip or not find.started(p["id"]) or session_worker(p["id"]).state == "running":
                    continue
                priority.yield_to_player()
                token = db.SESSION.set(p["id"])
                try:
                    find.mark_owned(db.connect_library(), db.connect(p["id"]), p["id"])   # a folder's Offs (#49)
                    veto.update(db.connect(p["id"]))
                finally:
                    db.SESSION.reset(token)
        except Exception as e:  # noqa: BLE001
            db.log_event(db.connect_library(), "rescore_failed", error=str(e)[:200])
        finally:
            _RESCORE.release()
    threading.Thread(target=run, daemon=True, name="rescore").start()


def _extended_soon() -> None:
    """Look for extended mixes of playlist songs not checked yet (extended.py), giving way to Find music."""
    from . import extended
    if CONFIG["worker"]["mode"] == "remote":
        extended.request(busy=lambda: any(w.state == "running" for w in list(workers.values())))


def _maintenance() -> None:
    """Hourly, so nothing waits for me to open a page or rate a track (SPEC.md §18.26): every Find music session is
    re-scored (grace periods run out by time too) and its background work restarted if any is due; Recently deleted
    tracks past their 30 days go; stretched copies follow their playlists."""
    from . import tempo

    while True:
        time.sleep(CONFIG["ui"].get("maintenance_minutes", 60) * 60)
        try:
            lib = db.connect_library()
            library.purge_deleted(lib)
            for p in library.list_playlists(lib):
                if not find.started(p["id"]):
                    continue
                token = db.SESSION.set(p["id"])
                try:
                    if session_worker(p["id"]).state != "running":
                        veto.update(db.connect(p["id"]))
                finally:
                    db.SESSION.reset(token)
                session_worker(p["id"]).start_if_needed()
            tempo.sync_all()
            sync.request()
            _extended_soon()
            # Suggested DJ sets (§20.13): the day's searches, done by the PC worker (or here in local mode).
            if set_suggest.plan_round(lib) and CONFIG["worker"]["mode"] == "remote" \
                    and not analysis.worker_connected(lib):
                db.log_event(lib, "pc_wake", reason="sets", problem=analysis.wake())
            if CONFIG["worker"]["mode"] != "remote" and set_suggest.waiting(lib):
                set_suggest.run_local()
            set_suggest.run_checks()                  # (then the previews of the sets shown, thread #100)
            shazam.run_plan()                         # gaps in DJ sets to Shazam, matches applied (§20.17)
            analysis.wake_for_grids(lib)              # songs in my sets waiting for their beat grids (§20.15)
            # Playlist tracks due for their M4A (SPEC.md §19): the PC only wakes for work.
            if CONFIG["worker"]["mode"] == "remote" and analysis.quality_waiting(lib) \
                    and not analysis.worker_connected(lib):
                db.log_event(lib, "pc_wake", reason="quality", problem=analysis.wake())
        except Exception as e:  # noqa: BLE001 — keep the loop alive
            db.log_event(db.connect_library(), "maintenance_failed", error=str(e)[:200])


_FOLLOW = {}                      # playlist id -> {"lock", "thread", "again"}: Find music catching up, one at a time
_FOLLOW_GUARD = threading.Lock()


def _after_membership_change(conn, playlist_id: int) -> None:
    """Seeds changed (stars set or cleared, a track removed or restored): everything that depends on them follows
    straight away — tempo copies and the playlist's tempo range; in Find music the seeds (a newly starred track is
    pulled for, an unstarred one stops being a seed), the tracks they found (they leave with their seed unless
    another found them too, and return with it), and the veto's scores.

    Find music's part runs in the background (SPEC.md §19: on the Pi it took ~2 s, and the star waited for it). Taps
    in quick succession run it once more after the current pass, not once per tap."""
    _sync_tempo(conn, playlist_id)
    sync.request()                                    # the laptop's folder and ratings follow
    folder = conn.execute("SELECT folder_id FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    if folder and folder[0] is not None:              # the folder's other Find musics stop (or start) offering its
        for (pid,) in conn.execute("SELECT id FROM playlists WHERE folder_id = ? AND id != ?",   # songs (#50)
                                   (folder[0], playlist_id)).fetchall():
            _follow(pid)
    _follow(playlist_id)


def _follow(playlist_id: int) -> None:
    if not find.started(playlist_id):
        return
    with _FOLLOW_GUARD:
        f = _FOLLOW.setdefault(playlist_id, {"thread": None, "again": False})
        if f["thread"] is not None and f["thread"].is_alive():
            f["again"] = True
            return
        f["thread"] = threading.Thread(target=_follow_up, args=(playlist_id,), daemon=True)
        f["thread"].start()


def _follow_up(playlist_id: int) -> None:
    while True:
        token = db.SESSION.set(playlist_id)
        try:
            priority.yield_to_player()
            lib, sess = db.connect_library(), db.connect(playlist_id)
            find.sync_seeds(lib, sess, playlist_id)
            veto.update(sess)
            from . import tempo
            tempo.sync_session(sess, playlist_id)     # its default Set to BPM follows the playlist's tempo
        except Exception as e:                        # the next change or maintenance pass tries again
            db.log_event(db.connect_library(), "follow_up_failed", playlist_id=playlist_id, error=str(e)[:200])
        finally:
            db.SESSION.reset(token)
        session_worker(playlist_id).start_if_needed()        # pull for new seeds, top the pool up
        with _FOLLOW_GUARD:
            f = _FOLLOW[playlist_id]
            if not f["again"]:
                f["thread"] = None
                return
            f["again"] = False


def wait_follow_ups(timeout: float = 30) -> None:
    """Wait for Find music to catch up with playlist changes (tests, and deleting a playlist)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with _FOLLOW_GUARD:
            busy = [f["thread"] for f in _FOLLOW.values() if f["thread"] is not None]
        if not busy:
            return
        busy[0].join(max(0.0, end - time.monotonic()))


@app.delete("/api/playlists/{playlist_id}/tracks/{track_id}")
def remove_track(playlist_id: int, track_id: int, moved: int = 0) -> dict:
    """Move a track to the playlist's Recently deleted list (`moved`: to another playlist, so just out of this one)."""
    conn = db.connect()
    try:
        library.remove_from_playlist(conn, playlist_id, track_id, moved=bool(moved))
    except ValueError as e:
        raise HTTPException(404, str(e))
    _after_membership_change(conn, playlist_id)
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/deleted/{track_id}/restore")
def restore_track(playlist_id: int, track_id: int) -> dict:
    conn = db.connect()
    try:
        library.restore_track(conn, playlist_id, track_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    _after_membership_change(conn, playlist_id)
    return {"ok": True}


@app.delete("/api/playlists/{playlist_id}/deleted/{track_id}")
def delete_track_forever(playlist_id: int, track_id: int) -> dict:
    conn = db.connect()
    library.delete_forever(conn, playlist_id, track_id)
    return {"ok": True}


@app.delete("/api/playlists/{playlist_id}/deleted")
def empty_deleted(playlist_id: int) -> dict:
    """Delete all: everything in Recently deleted goes for good."""
    conn = db.connect()
    ids = [d["id"] for d in library.deleted_tracks(conn, playlist_id)]
    for tid in ids:
        library.delete_forever(conn, playlist_id, tid)
    return {"deleted": len(ids)}


class LinkBody(BaseModel):
    link: str


@app.post("/api/playlists/{playlist_id}/add")
def add_song(playlist_id: int, body: LinkBody) -> dict:
    """Add one song from a Spotify track, YouTube / YouTube Music or SoundCloud link, or every song of a Spotify playlist
    (thread #145), into any playlist's or Liked songs' To rate (downloaded and analysed as a job)."""
    from . import soundcloud, spotify

    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    link = body.link.strip()
    ok = library.youtube_video_id(link) is not None
    if not ok:
        try:
            sc = soundcloud.parse(link)
        except ValueError as e:                     # (a share link that couldn't be followed)
            raise HTTPException(400, str(e))
        if sc:
            ok, link = True, soundcloud.url_of(sc)
    if not ok:
        try:
            kind, sid = spotify.parse(link)
        except ValueError:
            raise HTTPException(400, "Paste a Spotify song or playlist, YouTube / YouTube Music or SoundCloud link")
        if kind == "playlist":                      # read now, so a private or empty one is said straight away
            try:
                found = spotify.playlist_track_ids(sid)
            except Exception as e:  # noqa: BLE001 — gone, private, or Spotify not answering
                raise HTTPException(502, f"Couldn't read that Spotify playlist: {str(e)[:120]}")
            if not found:
                raise HTTPException(400, "No songs found in that Spotify playlist. Is it public?")
    job_id = jobs.enqueue(conn, "add", playlist_id, link=link)
    job_runner.kick()
    return {"job_id": job_id}


@app.post("/api/playlists/{playlist_id}/tracks")
def add_track(playlist_id: int, body: AddTrackBody) -> dict:
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] == "mix":                 # one of my sets: at its end (§20.15)
        return add_mix_song(playlist_id, MixSongBody(track_id=body.track_id))
    try:
        added = library.add_to_playlist(conn, playlist_id, body.track_id, "added")   # lands in "To rate"
        _after_membership_change(conn, playlist_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"added": added}


class AllSongsBody(BaseModel):
    source: int


@app.post("/api/playlists/{playlist_id}/all-songs")
def add_all_songs(playlist_id: int, body: AllSongsBody) -> dict:
    """Every song of another playlist into this playlist, Liked songs or set of mine (thread #143)."""
    conn = db.connect()
    kind = _playlist_or_404(conn, playlist_id)["kind"]
    _playlist_or_404(conn, body.source)
    try:
        r = library.add_all_songs(conn, body.source, playlist_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    for other in r.pop("shared"):                             # #113: Liked songs' stars land in the folder's DJ sets
        _sync_tempo(conn, other)
    if kind == "mix":
        analysis.wake_for_grids(conn)                         # their beat grids, where they haven't one yet
    if r["added"]:
        _after_membership_change(conn, playlist_id)
    return r


@app.post("/api/tracks/{track_id}/similar")
def similar_playlist(track_id: int) -> dict:
    """"Find similar" (feedback #39): a new playlist from this track, with its closest tracks to rate."""
    conn = db.connect()
    try:
        pid = library.similar_playlist(conn, track_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    _after_membership_change(conn, pid)
    return {"playlist_id": pid}


@app.get("/api/playlists/{playlist_id}/find")
def find_state(playlist_id: int) -> dict:
    """Find music for this playlist: none (not started) / preparing (progress) / ready / error."""
    conn = db.connect()
    _playlist_or_404(conn, playlist_id)
    seeds, starred = find.seed_count(conn, playlist_id)
    # No minimum of starred tracks: while none is starred, every track is a seed. (Liked songs, §21: its songs and
    # its folder's sets'.)
    return {**find.state(playlist_id, workers.get(playlist_id)), "seeds": seeds, "starred": starred}


@app.post("/api/playlists/{playlist_id}/find")
def start_find(playlist_id: int) -> dict:
    """First time: create the playlist's session, copy its starred tracks in as seeds, start pulling and filling."""
    conn = db.connect()
    if _playlist_or_404(conn, playlist_id)["kind"] not in ("playlist", "liked"):
        raise HTTPException(400, "Find music isn't for sets")
    if not find.seed_count(conn, playlist_id)[0]:
        raise HTTPException(400, "Add a song first — Find music searches from the playlist's tracks")
    find.sync_seeds(conn, db.connect(playlist_id), playlist_id)
    session_worker(playlist_id).start_if_needed()
    return find_state(playlist_id)


# --- the PC worker's API (SPEC.md §18.4): it asks for tracks to download and analyse, and sends them back ---------

def worker_auth(request: Request) -> None:
    token = analysis.worker_token()
    if not token:
        raise HTTPException(503, "WORKER_TOKEN isn't set on this side")
    if request.headers.get("authorization") != f"Bearer {token}":
        raise HTTPException(401, "Wrong worker token")


def read_token() -> str:
    """A token that can only read the log and which code runs, for Claude's chats about this project (they never see
    WORKER_TOKEN). Derived from WORKER_TOKEN, so the add-on needs no new setting and it changes when that does;
    idle-code works it out the same way on the PC and gives it to the chats as PI_READ_TOKEN."""
    import hashlib
    import hmac

    token = analysis.worker_token()
    return hmac.new(token.encode(), b"music-hunter: read the log", hashlib.sha256).hexdigest() if token else ""


def read_auth(request: Request) -> None:
    """The worker token, or the read-only one."""
    read = read_token()
    if read and request.headers.get("authorization") == f"Bearer {read}":
        return
    worker_auth(request)


@app.post("/api/worker/claim", dependencies=[Depends(worker_auth)])
def worker_claim():
    priority.yield_to_player(max_wait=5)              # the PC's next track waits while the player is busy
    item = analysis.claim(db.connect_library())
    return item if item is not None else Response(status_code=204)


@app.post("/api/worker/{work_id}/file/{kind}", dependencies=[Depends(worker_auth)])
async def worker_file(work_id: int, kind: str, request: Request, ext: str = ""):
    if kind not in ("audio", "art", "embedding"):
        raise HTTPException(404, "Unknown file kind")
    body = await request.body()
    if not analysis.receive_file(db.connect_library(), work_id, kind, body, ext):
        raise HTTPException(409, "Not wanted any more")
    return {"ok": True}


# --- the Android app's updates (SPEC.md §19): the latest build lives on the Pi; the app checks it at launch ---------

def _app_dir() -> Path:
    return path("data") / "app"


# Never cached on the way (Cloudflare caches .apk files by default): a cached older build failed the app's SHA-256
# check. The APK's address also changes with every build, so a copy cached anyway can't stand in for a new one.
_NO_STORE = {"Cache-Control": "no-store"}


@app.get("/app/latest.json")
def app_latest() -> JSONResponse:
    f = _app_dir() / "latest.json"
    if not f.exists():
        raise HTTPException(404, "No app published yet")
    info = json.loads(f.read_text())
    build = f"{info.get('version_code', 0)}-{str(info.get('sha256', ''))[:12]}"
    return JSONResponse({**info, "url": f"/app/music-hunter.apk?v={build}"}, headers=_NO_STORE)


@app.get("/app/music-hunter.apk")
def app_apk() -> FileResponse:
    f = _app_dir() / "music-hunter.apk"
    if not f.exists():
        raise HTTPException(404, "No app published yet")
    return FileResponse(f, media_type="application/vnd.android.package-archive", filename="music-hunter.apk",
                        headers=_NO_STORE)


@app.post("/api/admin/app", dependencies=[Depends(worker_auth)])
async def app_publish(request: Request, version_code: int, version_name: str):
    """A new build of the app, sent from the PC (`music-hunter pi app`)."""
    import hashlib

    body = await request.body()
    if body[:2] != b"PK":
        raise HTTPException(400, "That isn't an APK")
    folder = _app_dir()
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "music-hunter.apk.part"
    tmp.write_bytes(body)
    tmp.replace(folder / "music-hunter.apk")
    info = {"version_code": version_code, "version_name": version_name, "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest()}
    (folder / "latest.json").write_text(json.dumps(info))
    db.log_event(db.connect_library(), "app_published", **info)
    return info


class GridBody(BaseModel):
    grid: dict | None = None
    stretches: list | None = None                      # a swapped song: where its old version sits in this one (align.py)


@app.post("/api/worker/grid/claim", dependencies=[Depends(worker_auth)])
def grid_claim():
    item = analysis.grid_claim(db.connect_library())
    return item if item else Response(status_code=204)


@app.get("/api/worker/carry/{track_id}", dependencies=[Depends(worker_auth)])
def carry_audio(track_id: int):
    """The version a song had before it was swapped, for the PC to line up with the new one (carry.py)."""
    from . import carry
    f = carry.old_file(db.connect_library(), track_id)
    if f is None:
        raise HTTPException(404, "Nothing held")
    return FileResponse(f)


@app.post("/api/worker/grid/{track_id}", dependencies=[Depends(worker_auth)])
def grid_result(track_id: int, body: GridBody) -> dict:
    analysis.grid_receive(db.connect_library(), track_id, body.grid, body.stretches)
    return {"ok": True}


class VocalsBody(BaseModel):
    video_id: str
    features: dict


@app.post("/api/worker/vocals", dependencies=[Depends(worker_auth)])
def vocals_result(body: VocalsBody) -> dict:
    """A track's vocals, measured by the PC after the track was sent (2026-11-24): logged in every Find music that
    has the track, as the 'vocals' event was before."""
    n = 0
    for p in library.list_playlists(db.connect_library()):
        if not find.started(p["id"]):
            continue
        sess = db.connect(p["id"])
        row = sess.execute("SELECT generation FROM tracks WHERE video_id = ? ORDER BY id DESC LIMIT 1", (body.video_id,)).fetchone()
        if row:
            db.log_event(sess, "vocals", generation=row[0], video_id=body.video_id, reason=body.features)
            n += 1
    return {"logged": n}


@app.post("/api/worker/setfind/claim", dependencies=[Depends(worker_auth)])
def setfind_claim():
    """The next suggested-set search or read for the PC worker (§20.13)."""
    lib = db.connect_library()
    db.set_setting(lib, "worker_seen", time.time(), log=False)
    item = set_suggest.claim(lib)
    return item if item else Response(status_code=204)


@app.post("/api/worker/setfind/done", dependencies=[Depends(worker_auth)])
def setfind_done(body: dict) -> dict:
    """What the worker found: a search's results, or a set's tracklist ({"item": …, "result": …})."""
    item, result = body.get("item") or {}, body.get("result") or {}
    if item.get("kind") not in ("search", "read"):
        raise HTTPException(400, "Unknown item")
    set_suggest.receive(db.connect_library(), item, result)
    if item["kind"] == "read":
        set_suggest.run_checks()                 # its songs looked for on YouTube Music before it's shown (#91)
    return {"ok": True}


@app.post("/api/worker/shazam/claim", dependencies=[Depends(worker_auth)])
def shazam_claim():
    """The next set's gaps to Shazam, or a set to download for its clips (§20.17)."""
    lib = db.connect_library()
    db.set_setting(lib, "worker_seen", time.time(), log=False)
    if not shazam.enabled():
        return Response(status_code=404)
    item = shazam.claim(lib)
    return item if item else Response(status_code=204)


@app.get("/api/worker/shazam/clip", dependencies=[Depends(worker_auth)])
def shazam_clip(file: str):
    f = shazam.clip_ok(file)
    if f is None:
        raise HTTPException(404, "No such clip")
    return FileResponse(f, media_type="audio/ogg")


@app.post("/api/worker/shazam/done", dependencies=[Depends(worker_auth)])
def shazam_done(body: dict) -> dict:
    """What Shazam heard ({"item": …, "result": …}); matches are looked for on YouTube Music in the background."""
    item, result = body.get("item") or {}, body.get("result") or {}
    if item.get("kind") not in ("recognise", "download"):
        raise HTTPException(400, "Unknown item")
    return shazam.receive(db.connect_library(), item, result)


@app.post("/api/worker/quality/claim", dependencies=[Depends(worker_auth)])
def quality_claim():
    item = analysis.quality_claim(db.connect_library())
    return item if item else Response(status_code=204)


@app.post("/api/worker/quality/retry", dependencies=[Depends(worker_auth)])
def quality_retry():
    """The worker's YouTube sign-in works again: tracks that only got the ~130 kbps file are tried again now."""
    return {"retry": analysis.quality_retry(db.connect_library())}


@app.post("/api/worker/quality/signin", dependencies=[Depends(worker_auth)])
def quality_signin(state: str):
    """The worker's check of its YouTube sign-in (ok, signed_out, no_cookies, no_token): shown in the app if not ok."""
    analysis.signin_report(db.connect_library(), state)
    return {"ok": True}


@app.get("/api/notices")
def get_notices() -> list[dict]:
    return analysis.notices(db.connect_library())


class CookiesBody(BaseModel):
    text: str


@app.post("/api/youtube-cookies")
def upload_cookies(body: CookiesBody) -> dict:
    """A new YouTube cookies file from the "cookies expired" notice (thread #79): kept for the PC to collect."""
    from . import cookies
    lib = db.connect_library()
    try:
        state = cookies.upload(lib, body.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if state == "waiting" and not analysis.worker_connected(lib):
        threading.Thread(target=lambda: db.log_event(db.connect_library(), "pc_wake", reason="cookies",
                                                     problem=analysis.wake()), daemon=True).start()
    return {"state": state}


@app.get("/api/worker/cookies", dependencies=[Depends(worker_auth)])
def worker_cookies():
    """An uploaded cookies file waiting for the PC (204 if none)."""
    from . import cookies
    p = cookies.pending(db.connect_library())
    return {"text": p[0], "hash": p[1]} if p else Response(status_code=204)


@app.delete("/api/worker/cookies", dependencies=[Depends(worker_auth)])
def worker_cookies_saved(hash: str):
    """The PC has saved the uploaded cookies file: the Pi's copy goes."""
    from . import cookies
    return {"deleted": cookies.collected(db.connect_library(), hash)}


@app.post("/api/worker/quality/{track_id}", dependencies=[Depends(worker_auth)])
async def quality_file(track_id: int, request: Request, ext: str, quality: int, lufs: float, peak: float, gain: float,
                       why: str = ""):
    # Streamed to a file, not held in memory: a DJ set's M4A is 100–350 MB (thread #100), the Pi has ~1.5 GB free.
    tmp = path("cache") / f"quality-{track_id}-{uuid.uuid4().hex[:8]}.part"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        if not analysis.quality_receive(db.connect_library(), track_id, tmp, ext, quality, lufs, peak, gain, why):
            raise HTTPException(409, "Not wanted any more")
    finally:
        tmp.unlink(missing_ok=True)
    sync.request()                                    # now it can go to the laptop
    return {"ok": True}


class WorkDone(BaseModel):
    duration_s: float
    lufs: float
    peak: float
    gain: float
    model: str
    bpm: float | None = None
    published: str | None = None
    timings: dict = {}
    notes: dict = {}
    lane: str | None = None                       # the PC's address it came through ("home", "pia")


@app.post("/api/worker/{work_id}/done", dependencies=[Depends(worker_auth)])
def worker_done(work_id: int, body: WorkDone):
    try:
        ok = analysis.finish(db.connect_library(), work_id, body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(409, "Not wanted any more")
    return {"ok": True}


class WorkFailed(BaseModel):
    stage: str
    error: str
    timings: dict = {}


@app.post("/api/worker/{work_id}/failed", dependencies=[Depends(worker_auth)])
def worker_failed(work_id: int, body: WorkFailed):
    if not analysis.finish(db.connect_library(), work_id, {"stage": body.stage, "timings": body.timings}, body.error):
        raise HTTPException(409, "Not wanted any more")
    return {"ok": True}


@app.post("/api/worker/{work_id}/release", dependencies=[Depends(worker_auth)])
def worker_release(work_id: int, pause_s: float = 0):
    if not analysis.release(db.connect_library(), work_id, pause_s):
        raise HTTPException(409, "Not wanted any more")
    return {"ok": True}


@app.get("/api/worker")
def worker_status() -> dict:
    return analysis.status(db.connect_library())


# --- admin, for the PC (SPEC.md §18.11): moving data in, snapshots out for analysis, log, restart -------------------

def _restart_soon() -> None:
    """Exit shortly; the add-on's start script starts the app again (unpacking an uploaded bundle first)."""
    import os

    from . import background

    def go():
        background.stop()                           # else its processes outlive the app (2026-11-25)
        os._exit(0)
    threading.Timer(1.0, go).start()


@app.get("/api/admin/snapshot", dependencies=[Depends(worker_auth)])
def admin_snapshot():
    import tempfile

    from starlette.background import BackgroundTask

    from . import transfer
    from .config import path as cpath

    tmp = Path(tempfile.mkstemp(suffix=".tar", dir=cpath("data"))[1])
    transfer.bundle(tmp, audio=False, log=True)
    return FileResponse(tmp, media_type="application/x-tar", filename="snapshot.tar",
                        background=BackgroundTask(tmp.unlink, missing_ok=True))


@app.post("/api/admin/restore", dependencies=[Depends(worker_auth)])
async def admin_restore(request: Request, force: int = 0):
    from . import config

    if config.ROOT == config.PROJECT:
        raise HTTPException(400, "Only in the add-on (a separate data folder)")
    if library.list_playlists(db.connect_library()) and not force:
        raise HTTPException(409, "This app already has playlists; send with force to replace them")
    incoming = config.ROOT / "incoming.tar"
    part = incoming.with_suffix(".part")
    with part.open("wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
    part.rename(incoming)
    _restart_soon()
    return {"ok": True, "bytes": incoming.stat().st_size}


@app.post("/api/admin/syncthing", dependencies=[Depends(worker_auth)])
def admin_syncthing(body: dict = Body(...)):
    """The Pi's Syncthing API key (sent by `music-hunter pi syncthing`), so Sync can show the laptop's progress."""
    db.set_setting(db.connect_library(), "syncthing_api_key", str(body.get("key", "")).strip() or None, log=False)
    sync.Laptop.cache = None
    return {"ok": True}


@app.get("/api/admin/share-file", dependencies=[Depends(read_auth)])
def admin_share_file_state(name: str) -> dict:
    """Whether a file sent into "From the PC" (or the share's own rekordbox.xml) has reached the laptop (the Pi's
    Syncthing, asked now), and when the Pi's was last written."""
    rel = "rekordbox.xml" if name == "rekordbox.xml" else f"From the PC/{Path(name).name}"
    f = Path(sync.CFG["folder"]) / rel
    written = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime)) if f.exists() else None
    sync.Laptop._fetch(db.get_setting(db.connect_library(), "syncthing_api_key") or "")
    c = sync.Laptop.cache
    if not c:
        return {"file": rel, "written": written, "laptop": None}
    full = f"{c['prefix']}/{rel}" if c["prefix"] else rel
    return {"file": rel, "written": written, "on_pi": full in c["index"], "connected": c["connected"],
            "laptop_has_it": full in c["index"] and full not in c["need"]}


@app.post("/api/admin/share-file", dependencies=[Depends(worker_auth)])
async def admin_share_file(request: Request, name: str):
    """A file sent from the PC into the Songs share's "From the PC" folder, so it reaches the laptop with the songs
    (2026-12-20: a test rekordbox.xml; the laptop shares nothing else with the PC)."""
    safe = Path(name).name
    if not safe or safe.startswith(".") or Path(safe).suffix.lower() not in (".xml", ".txt"):
        raise HTTPException(400, "an .xml or .txt file name")
    folder = Path(sync.CFG["folder"]) / "From the PC"
    folder.mkdir(parents=True, exist_ok=True)
    body = await request.body()
    tmp = folder / f".{safe}.part"
    tmp.write_bytes(body)
    tmp.replace(folder / safe)
    db.log_event(db.connect_library(), "share_file", file=safe, bytes=len(body))
    return {"ok": True, "path": f"From the PC/{safe}", "bytes": len(body)}


@app.post("/api/admin/rekordbox", dependencies=[Depends(worker_auth)])
async def admin_rekordbox(request: Request):
    """A Rekordbox collection export sent from the PC, read like one dropped in the Songs share's inbox (rekordbox.py):
    each synced song's grid and cues. For when I hand Claude the export instead of saving it to the share."""
    import tempfile

    from . import rekordbox

    body = await request.body()
    lib = db.connect_library()
    with tempfile.NamedTemporaryFile(suffix=".xml") as f:
        f.write(body)
        f.flush()
        try:
            res = rekordbox.import_file(lib, Path(f.name))
        except Exception as e:  # noqa: BLE001 — a damaged file
            raise HTTPException(400, f"couldn't read it: {e}") from e
    db.log_event(lib, "rekordbox_import", file="(sent from the PC)", **res)
    sync.request()
    return res


@app.get("/api/admin/feedback", dependencies=[Depends(worker_auth)])
def admin_feedback() -> list[dict]:
    rows = db.connect_library().execute("SELECT * FROM feedback ORDER BY id").fetchall()
    return [{**dict(r), "context": json.loads(r["context"] or "{}")} for r in rows]


@app.post("/api/admin/artist-history", dependencies=[Depends(worker_auth)])
def admin_artist_history(rows: list[dict] = Body(...)):
    """Ratings from archived runs, for the artist part of the veto score (SPEC.md §18.29); replaces each source's."""
    from . import artist

    n = artist.store(db.connect_library(), rows)
    _rescore_all()
    return {"stored": n}


def _code_status() -> dict:
    """Which code runs: the release, or code pushed from the PC (`pi push`, kept in <data>/code)."""
    import os

    from . import config

    def label(folder):
        f = folder / "PUSHED.json"
        return json.loads(f.read_text()) if f.exists() else None
    release = Path(os.environ.get("MUSIC_HUNTER_RELEASE", "/app")) / "VERSION"
    pushed = label(config.PROJECT) if config.PROJECT == config.ROOT / "code" else None
    return {"release": release.read_text().strip() if release.exists() else "?", "pushed": pushed,
            "failed": None if pushed else label(config.ROOT / "code.failed")}


@app.get("/api/admin/code", dependencies=[Depends(read_auth)])
def admin_code() -> dict:
    return _code_status()


@app.post("/api/admin/code", dependencies=[Depends(worker_auth)])
async def admin_push_code(request: Request):
    """Code pushed from the PC (`music-hunter pi push`): the start script unpacks it and runs the app from it."""
    from . import config

    if config.ROOT == config.PROJECT:
        raise HTTPException(400, "Only in the add-on (a separate data folder)")
    incoming = config.ROOT / "code-incoming.tar"
    part = incoming.with_suffix(".part")
    with part.open("wb") as f:
        async for chunk in request.stream():
            f.write(chunk)
    part.rename(incoming)
    (config.ROOT / "code-revert").unlink(missing_ok=True)
    _restart_soon()
    return {"ok": True}


@app.delete("/api/admin/code", dependencies=[Depends(worker_auth)])
def admin_revert_code():
    """Back to the released code (`music-hunter pi revert`)."""
    from . import config

    if config.ROOT == config.PROJECT:
        raise HTTPException(400, "Only in the add-on (a separate data folder)")
    (config.ROOT / "code-incoming.tar").unlink(missing_ok=True)
    (config.ROOT / "code-revert").touch()
    _restart_soon()
    return {"ok": True}


@app.post("/api/admin/restart", dependencies=[Depends(worker_auth)])
def admin_restart():
    _restart_soon()
    return {"ok": True}


@app.get("/api/admin/grid-check", dependencies=[Depends(read_auth)])
def grid_check() -> dict:
    """Our beat grids against Rekordbox's (§20.15), for tuning grid.py."""
    return mix.compare(db.connect_library())


@app.get("/api/admin/log", dependencies=[Depends(read_auth)])
def admin_log(lines: int = 200):
    from fastapi.responses import PlainTextResponse

    from .config import path as cpath

    f = cpath("data") / "music-hunter.log"
    text = f.read_text(errors="replace").splitlines()[-lines:] if f.exists() else []
    return PlainTextResponse("\n".join(text))


@app.get("/find/{playlist_id}", response_class=HTMLResponse)
def find_page(playlist_id: int, request: Request):
    from fastapi.responses import RedirectResponse

    # Find music plays in the playlist page's bar now (2026-11-11): the old page goes to the playlist.
    return RedirectResponse(f"/playlist/{playlist_id}")


@app.get("/cover/{playlist_id}")
def cover(playlist_id: int) -> FileResponse:
    p = _playlist_or_404(db.connect(), playlist_id)
    if not p["image_path"] or not resolve(p["image_path"]).exists():
        raise HTTPException(404, "No cover")
    return FileResponse(resolve(p["image_path"]))


router = APIRouter()


@router.get("/api/state")
def state() -> dict:
    conn = db.connect()
    unplayed = len(ratings.playable_ids(conn))          # v4: playable tracks with audio ready
    plays = conn.execute("SELECT count(*), count(rating) FROM plays").fetchone()
    first_pull = plays[0] == 0
    complete = ratings.run_complete(conn)
    ready = not complete and unplayed > 0 and \
        (not first_pull or unplayed >= UI["early_start_tracks"] or session_worker().state != "running")
    last = ratings.last_rated(conn)
    return {
        "ready": ready, "run_complete": complete, "unplayed": unplayed, "early_start": UI["early_start_tracks"],
        "pool_target": CONFIG["pool"]["target_size"],
        "plays": plays[0], "rated": plays[1],
        "worker": {"state": session_worker().state, "message": session_worker().message},
        "last": track_info(conn, last) if last else None,
        "labels": ratings.LABELS, "hints": CONFIG["ratings"]["hints"], "add": ratings.ADD,
        "play_to_end": UI["play_to_end"], "preload_next": UI["preload_next"], "stall_log_ms": UI["stall_log_ms"],
        "back_restart_s": UI["back_restart_s"],
        "seeds": conn.execute("SELECT count(*) FROM tracks WHERE origin = 'original_reference'").fetchone()[0],
    }


class NextBody(BaseModel):
    track_id: int | None = None       # the song the player already started (fetched ahead), to be kept


@router.post("/api/next")
def next_track(body: NextBody | None = None) -> dict:
    """The play awaiting a rating, or a new one: a random playable track, or (a control) a random vetoed one. A song
    the player has already started from what it fetched ahead is kept, even if the draw changed meanwhile (#139,
    #140: a rating's re-score redrew the next pick while the fetched-ahead one was starting, so it was cut off)."""
    from .pool import restore_audio

    conn = db.connect()
    play = ratings.current_play(conn)
    if play is None and body is not None and body.track_id:
        ratings.keep_started(conn, body.track_id)
    if play is None:
        if ratings.run_complete(conn):
            raise HTTPException(409, "Run complete")
        track_id = ratings.upcoming(conn)
        if track_id is None:
            session_worker().start_if_needed()
            raise HTTPException(409, "No playable tracks in the pool")
        if not restore_audio(conn, track_id):          # a check's or a lane song's audio, if not fetched ahead
            draw = db.get_setting(conn, "next_draw") or {}
            playable = ratings.playable_ids(conn)
            if not ((draw.get("control") or draw.get("lane")) and playable):   # (a lane song: likewise, §20.7)
                db.set_setting(conn, "next_draw", None, log=False)
                raise HTTPException(503, "Couldn't fetch the next track's audio; try again")
            import random                              # (YouTube refusing, say): a normal pick instead, at once
            db.set_setting(conn, "next_draw", {"control": False, "track_id": random.choice(playable)}, log=False)
        play_id = ratings.show_next(conn)
        play = conn.execute("SELECT * FROM plays WHERE id = ?", (play_id,)).fetchone()
    return track_info(conn, play)


class PlayNextBody(BaseModel):
    track_ids: list[int]


@router.post("/api/play-next")
def play_next(body: PlayNextBody) -> dict:
    """Songs to play next, in order, ahead of the random picks (heard before or not)."""
    return {"queued": ratings.queue_next(db.connect(), body.track_ids)}


@router.post("/api/resume")
def resume() -> dict:
    """Coming back to Find music (2026-11-11): the song that was on air — the latest pick, rated or not — unless it
    got a −; then a new pick, as next does."""
    conn = db.connect()
    last = conn.execute("SELECT * FROM plays ORDER BY id DESC LIMIT 1").fetchone()
    if last is not None and last["rating"] != 1:
        return track_info(conn, last)
    return next_track()


@router.get("/api/upcoming")
def upcoming() -> dict:
    """The track most likely to play next (never names or anything else), for fetching its audio early."""
    conn = db.connect()
    if not UI["preload_next"] or ratings.run_complete(conn):
        raise HTTPException(404, "Nothing to preload")
    track_id = ratings.upcoming(conn)
    if track_id is None:
        raise HTTPException(404, "No unplayed tracks")
    if not conn.execute("SELECT file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()[0]:
        _fetch_in_background(track_id)                 # an injected vetoed track: audio fetched just in time
        raise HTTPException(404, "Audio still being fetched")
    t = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    names = {} if UI["hide_names_until_rated"] else {     # (2026-11-11) shown at once when − / next move on
        "artist": t["artist"], "title": t["title"], "art": f"{_base()}/art/{t['id']}" if t["art_path"] else None,
        "duration_s": t["duration_s"], "gain_db": t["gain_db"] or 0.0, "bpm": t["bpm"], "rating": None}
    return {"track_id": track_id, "audio": audio_url(track_id, t["file_path"], _base()), **_find_rate(conn, t["bpm"]), **names}


_fetching: set[tuple] = set()


def _fetch_in_background(track_id: int) -> None:
    from .pool import restore_audio

    pid = db.SESSION.get()
    if (pid, track_id) in _fetching:
        return
    _fetching.add((pid, track_id))

    def run():
        db.SESSION.set(pid)                      # threads don't inherit the request's session
        try:
            restore_audio(db.connect(), track_id)
        finally:
            _fetching.discard((pid, track_id))
    threading.Thread(target=run, daemon=True).start()


@router.get("/api/previous")
def previous(exclude: int | None = None) -> dict:
    """The track the back button returns to (`exclude`: the track on screen, if already rated).

    can_change: its rating can still be changed, or given late if it was skipped. A skipped
    track stays blind (no names) because it has not been rated.
    """
    conn = db.connect()
    play = ratings.previous_play(conn, exclude)
    if play is None:
        raise HTTPException(404, "No previous track yet")
    latest = ratings.previous_play(conn)
    can_change = latest is not None and latest["id"] == play["id"]
    return {**track_info(conn, play), "can_change": can_change}


@router.get("/api/recent")
def recent(exclude: int | None = None) -> list[dict]:
    """Where back goes (2026-11-11): the last few rated picks, newest first, each still changeable."""
    conn = db.connect()
    return [{**track_info(conn, p), "can_change": True} for p in ratings.recent_rated(conn, exclude)]


@router.post("/api/rate")
def rate(body: RateBody) -> dict:
    conn = db.connect()
    try:
        ratings.rate(conn, body.play_id, body.rating, body.played_seconds, body.played_bpm, body.playback_rate)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _added(conn, body.play_id)                   # a + is in the playlist before the answer goes back
    _after_rating()                              # the rest in the background (2026-11-11: − / + felt slow)
    return track_info(conn, conn.execute("SELECT * FROM plays WHERE id = ?", (body.play_id,)).fetchone())


@router.post("/api/skip")
def skip(body: SkipBody) -> dict:
    """Skipped, or ended without a rating: counts as [ratings] unrated_counts_as (Close), marked automatic.
    With 0, the old rule: the track counts as shown and teaches nothing."""
    conn = db.connect()
    auto = CONFIG["ratings"]["unrated_counts_as"]
    if not auto:
        ratings.skip(conn, body.play_id, body.played_seconds)
        session_worker().start_if_needed()
        return {"ok": True, "rated": False}
    play = conn.execute("SELECT * FROM plays WHERE id = ?", (body.play_id,)).fetchone()
    if play is None:
        raise HTTPException(404, "No such play")
    if play["rating"] is None:
        try:
            ratings.rate(conn, body.play_id, auto, body.played_seconds, auto=True)
        except ValueError as e:
            raise HTTPException(400, str(e))
        db.log_event(conn, "auto_rated", body.play_id, rating=auto)
        _after_rating()
    else:
        session_worker().start_if_needed()
    return {**track_info(conn, conn.execute("SELECT * FROM plays WHERE id = ?", (body.play_id,)).fetchone()),
            "rated": True}


@router.post("/api/change")
def change(body: ChangeBody) -> dict:
    conn = db.connect()
    try:
        heard = body.heard and body.rating == CONFIG["ratings"]["unrated_counts_as"]
        play_id = ratings.change_last_rating(conn, body.rating, heard, body.play_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _added(conn, play_id)                         # an Add joins the playlist / a changed-away Add leaves it
    _after_rating(seeds=True)                     # …and the tracks it found follow it, in the background
    return track_info(conn, conn.execute("SELECT * FROM plays WHERE id = ?", (play_id,)).fetchone())


@router.get("/api/where/{track_id}")
def where(track_id: int) -> list[dict]:
    """Add to… for a pick (thread #155): the same list as for any song, ticked where the song already is."""
    lib = db.connect_library()
    try:
        return library.track_playlists(lib, find.library_track(lib, db.connect(), track_id) or -1)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/api/keep/{track_id}")
def keep(track_id: int) -> dict:
    """Saves a pick to the library, so it can go in another playlist: no − or + here. Returns its library ID."""
    lib, sess = db.connect_library(), db.connect()
    try:
        lid = find.keep_in_library(lib, sess, track_id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    db.log_event(sess, "find_song_kept", track_id=track_id, library_id=lid)
    return {"track_id": lid}


@router.post("/api/tags")
def set_tags(body: TagsBody) -> dict:
    """Optional reason tags for the most recent rating (logged only)."""
    conn = db.connect()
    try:
        ratings.set_tags(conn, body.play_id, body.tags)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return track_info(conn, conn.execute("SELECT * FROM plays WHERE id = ?", (body.play_id,)).fetchone())


@router.get("/api/settings")
def get_settings() -> dict:
    from .scoring import target_bpm, tempo_settings

    conn = db.connect()
    target, source = target_bpm(conn)
    return {**tempo_settings(conn), "effective_target_bpm": target, "target_source": source,
            "max_stretch": CONFIG["tempo"].get("play_max_stretch", CONFIG["bpm"]["max_stretch"])}


@router.post("/api/settings")
def set_settings(body: SettingsBody) -> dict:
    """Target BPM steers ranking (bpm_match) and, with match_tempo, playback speed. Changes are logged.

    Refused while [tempo] locked is on (held steady for the evaluation run; change them in config.toml)."""
    if CONFIG["tempo"]["locked"]:
        raise HTTPException(409, "Tempo settings are locked for this run (config.toml [tempo])")
    conn = db.connect()
    if body.target_bpm is not None and not (40 <= body.target_bpm <= 220):
        raise HTTPException(400, "Target BPM must be between 40 and 220")
    if db.get_setting(conn, "target_bpm") != body.target_bpm:
        db.set_setting(conn, "target_bpm", body.target_bpm)
    if db.get_setting(conn, "match_tempo", False) != body.match_tempo:
        db.set_setting(conn, "match_tempo", body.match_tempo)
    return get_settings()


@router.post("/api/event")
def client_event(body: ClientEvent) -> dict:
    """Player-side events: start latency, stalls, audio errors, track ends, script errors."""
    if body.kind not in CLIENT_EVENTS:
        raise HTTPException(400, f"Unknown event kind {body.kind!r}")
    db.log_event(db.connect(), f"player_{body.kind}", body.play_id, **body.data)
    return {"ok": True}


@router.get("/api/results")
def results() -> dict:
    return results_data(db.connect())


@router.get("/audio/{track_id}")
def audio(track_id: int, v: str = "") -> FileResponse:
    """A song's audio. `v`: the file the address was given for (config.audio_url); 410 once it has been replaced."""
    rel = _audio_path(track_id)
    if rel is None:
        _fetch_missing(track_id)
        raise HTTPException(404, "Audio not available")
    return _file(resolve(rel), v)


_asked: dict[tuple, float] = {}


def _fetch_missing(track_id: int) -> None:
    """A Find music pick whose audio has gone: the player keeps asking for it until it plays (#127), so it's downloaded
    again (at most every 5 minutes, not while YouTube refuses, nor a video that was taken down)."""
    key = (db.SESSION.get(), track_id)
    if key[0] is None or analysis.youtube_paused() or time.monotonic() - _asked.get(key, -1e9) < 300:
        return
    t = db.connect().execute("SELECT veto_state FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is not None and t["veto_state"] != "unavailable":
        _asked[key] = time.monotonic()
        _fetch_in_background(track_id)


def _file(f: Path, v: str, media_type: str | None = None) -> FileResponse:
    """The player fetches a song in pieces and keeps them under its address. When the file was replaced meanwhile (a
    DJ set's M4A arriving a minute after it's added), pieces of both were put together, which can't be played: the set
    stopped at 4:19 (thread #127). Now a piece of a file that's gone is refused at once, and the player asks again for
    the new one from the same place."""
    if v and v != file_version(f):
        raise HTTPException(410, "This audio has been replaced")
    return FileResponse(f, media_type=media_type)


def _audio_path(track_id: int) -> str | None:
    conn = db.connect()
    t = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    held = conn.execute("SELECT undo_path FROM plays WHERE track_id = ? AND undo_path IS NOT NULL",
                        (track_id,)).fetchone()
    rel = (t and t["file_path"]) or (held and held["undo_path"])
    return rel if rel and resolve(rel).exists() else None


@router.get("/tempo/{track_id}")
def tempo_status(track_id: int, rate: float, pl: int | None = None, ahead: int = 0) -> dict:
    """Same BPM: is the stretched copy ready? Queues it if not — first in line unless `ahead` (SPEC.md §18.13).
    `pl` = the playlist, for the playlist page (Find music's session is known from the URL)."""
    from . import tempo

    if not 0.5 <= rate <= 2:
        raise HTTPException(400, "Rate out of range")
    if db.SESSION.get() is None and pl is None:
        raise HTTPException(400, "Which playlist?")
    rel = _audio_path(track_id)
    if rel is None:
        raise HTTPException(404, "Audio not available")
    # A playlist's copies carry the song's EQ (2026-12-10); Find music's picks have none.
    eqt = tempo.song_eq(db.connect(), track_id) if pl is not None and db.SESSION.get() is None else ""
    if pl is not None and db.SESSION.get() is None:  # the rate this song plays at now, if the page's is out of date
        lib = db.connect()                            # (feedback #107: a song started on the original, then switched)
        t = lib.execute("SELECT t.bpm, pt.bpm_override FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
                        " WHERE pt.playlist_id = ? AND pt.track_id = ?", (pl, track_id)).fetchone()
        if t is not None:
            s = tempo.playlist_settings(lib, pl)
            now = tempo.rate_for(t["bpm"], s)[0]
            if s["on"] and t["bpm_override"]:
                core = tempo.playlist_tempo(lib, pl)
                around = core["center"] if core else tempo.median_bpm(r[0] for r in lib.execute(
                    "SELECT t.bpm FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = ?", (pl,)))
                now = tempo.override_rate(t["bpm"], t["bpm_override"], around) or 1.0
            if now == 1.0 and not eqt:
                return {"state": "ready", "url": None, "rate": 1.0, "eq": ""}
            rate = now
    if rate == 1.0 and not eqt:                       # (the original: nothing to make)
        return {"state": "ready", "url": None, "rate": 1.0, "eq": ""}
    scope = tempo.scope_for(db.SESSION.get(), pl)
    st = tempo.status(scope, track_id, rel, rate, urgent=tempo.NEXT if ahead else tempo.NOW, eqt=eqt)
    q = f"rate={rate}" + (f"&pl={pl}" if pl is not None else "") + (f"&eq={eqt}" if eqt else "")
    if st == "ready":
        q += f"&v={file_version(tempo.target(scope, track_id, rate, eqt))}"
    return {"state": st, "url": f"{_base()}/tempo/{track_id}/audio?{q}" if st == "ready" else None, "rate": rate,
            "eq": eqt}


@router.get("/tempo/{track_id}/audio")
def tempo_audio(track_id: int, rate: float, pl: int | None = None, eq: str = "", v: str = "") -> FileResponse:
    from . import tempo

    if eq and tempo.NAME.match(f"x1-1-1.000-e{eq}.webm") is None:
        raise HTTPException(400, "Bad EQ")
    f = tempo.target(tempo.scope_for(db.SESSION.get(), pl), track_id, rate, eq)
    if not f.exists():
        raise HTTPException(404, "Not rendered yet")
    return _file(f, v, "audio/webm")


@router.get("/api/tempo")
def find_tempo() -> dict:
    """Find music's own Same BPM setting (separate from the playlist's)."""
    from . import tempo

    return _tempo_view(tempo.session_settings(db.connect()))


@router.put("/api/tempo")
def set_find_tempo(body: TempoBody) -> dict:
    from . import tempo

    if db.SESSION.get() is None:
        raise HTTPException(404, "Only in a playlist's Find music")
    if body.bpm is not None and not 60 <= body.bpm <= 200:
        raise HTTPException(400, "BPM between 60 and 200")
    conn = db.connect()
    now = tempo.session_settings(conn)
    bpm = body.bpm if "bpm" in body.model_fields_set else now["bpm"]
    if body.on is None:
        body.on = now["on"]
    if bool(body.on) == bool(now["on"]) and bpm == now["bpm"] and (now.get("engaged") or not body.on):
        return _tempo_view(now)                              # unchanged (every Find music start sends it): nothing
    tempo.save(conn, "same_bpm", body.on, bpm)               # to redo, and the song starts sooner (2026-11-18)
    tempo.sync_session(conn, db.SESSION.get())               # copies at another target are deleted
    pid = db.SESSION.get()

    def rescore():                                           # a chosen BPM moves the tempo filter
        token = db.SESSION.set(pid)
        try:
            veto.update(db.connect(pid))
        finally:
            db.SESSION.reset(token)
    threading.Thread(target=rescore, daemon=True).start()
    return _tempo_view(tempo.session_settings(conn))


@router.get("/api/tempo/{track_id}")
def find_track_tempo(track_id: int) -> dict:
    from . import tempo

    conn = db.connect()
    t = conn.execute("SELECT bpm FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is None:
        raise HTTPException(404, "No such track")
    rate, note = tempo.rate_for(t[0], tempo.session_settings(conn))
    return {"rate": rate, "tempo_note": note}


@router.get("/art/{track_id}")
def art(track_id: int) -> FileResponse:
    """Cover art: library tracks always; Find music pool tracks only once rated (blind until then)."""
    conn = db.connect()
    t = conn.execute("SELECT art_path, rating, origin FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not t or not t["art_path"] or (UI["hide_names_until_rated"] and t["rating"] is None and t["origin"] == "pool"):
        raise HTTPException(404, "No artwork")
    if not resolve(t["art_path"]).exists():
        raise HTTPException(404, "No artwork")
    return FileResponse(resolve(t["art_path"]))


# The listening interface's endpoints: at the root for the single database of earlier versions (and tests), and per
# playlist under /find/<id>/… for v5 sessions (SPEC.md §18.2).
async def use_session(playlist_id: int) -> None:
    if not find.started(playlist_id):
        raise HTTPException(404, "Find music hasn't been started for this playlist")
    db.SESSION.set(playlist_id)


app.include_router(router)
app.include_router(router, prefix="/find/{playlist_id}", dependencies=[Depends(use_session)])


def serve() -> None:
    """Listens on [ui] host and any extra_hosts (e.g. the Tailscale address, for the phone)."""
    import socket

    import uvicorn

    db.setup_logging()
    sockets = []
    for host in [UI["host"], *UI.get("extra_hosts", [])]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, UI["port"]))
        except OSError as e:                       # e.g. Tailscale not running: carry on without that address
            print(f"Can't listen on {host}:{UI['port']} ({e}); skipping it")
            sock.close()
            continue
        sockets.append(sock)
        print(f"Player: http://{host}:{UI['port']}")
    print("Log: data/music-hunter.log")
    uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_keep_alive=75)).run(sockets=sockets)
