"""Download and analysis of one track — the heavy work (SPEC.md §18.4).

`backend().analyse(video_id, bpm_prior)` downloads a track's full audio and measures it: loudness, MAEST fingerprint,
BPM and cover art. Where that happens depends on [worker] mode:
- local: in this process (the PC on its own; also what the PC worker itself runs);
- remote: queued in the library's `work` table for the PC worker (the Pi). If no worker has asked for work lately,
  the PC is woken through Home Assistant; the worker downloads and analyses, then sends the audio, fingerprint and
  measurements back (web.py, /api/worker/…), and the caller carries on as if it had done the work itself.
Pulls, YouTube matching, the veto and scoring stay where the app runs: they're light (web requests and arithmetic).
"""

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import requests

from . import db
from .config import CONFIG, path, resolve

CFG = CONFIG["worker"]


class DownloadFailed(Exception):
    def __init__(self, message: str, **timings):
        super().__init__(message)
        self.timings = timings


class AnalysisFailed(DownloadFailed):
    pass


@dataclass
class Result:
    file: Path
    duration_s: float
    lufs: float
    peak: float
    gain: float
    embedding: object                 # embedding.TrackEmbedding (or anything with .track, .chunks, .spans)
    model: str
    bpm: float | None = None
    art: Path | None = None
    published: str | None = None
    timings: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)     # {'bpm_failed': reason, 'art_failed': reason}


@dataclass
class Embedding:
    track: np.ndarray
    chunks: np.ndarray
    spans: list


HOME = {"name": "home", "proxy": None}
SOUNDCLOUD = {"name": "soundcloud", "proxy": None}      # §20.19: from home too, paced on its own


def lanes() -> list[dict]:
    """Where the PC worker downloads from (2026-11-11): my home connection, and — when PIA's proxy login is in .env —
    PIA's Netherlands SOCKS5 proxy as a second address, each at its own pace, so twice the downloads without either
    address seeing more than before. Signed-in fetches (256 kbps) always use home."""
    out = [HOME]
    user, pw = os.environ.get("PIA_SOCKS_USER"), os.environ.get("PIA_SOCKS_PASS")
    if user and pw and "pia" in CFG.get("lanes", ["home", "pia"]):
        pia = {"name": "pia", "proxy": f"socks5://{user}:{pw}@{CFG.get('pia_proxy', 'proxy-nl.privateinternetaccess.com:1080')}"}
        out += [pia] * max(1, CFG.get("pia_loops", 1))   # (2026-11-24: two loops, so one downloads while one is analysed)
    return [x for x in out if x["name"] in CFG.get("lanes", ["home", "pia"])]


def _per_lane(key: str, name: str, default: float) -> float:
    """A pacing setting that is one number for every address, or {address: number}."""
    v = CFG.get(key, default)
    return float(v.get(name, default) if isinstance(v, dict) else v)


class Local:
    """Does the work here. Downloads are paced per address (no bursts); the analysis (GPU) runs one track at a time,
    so with two addresses one track downloads while another is analysed."""

    gpu = threading.Lock()
    pace: dict[str, threading.Lock] = {}
    last_start: dict[str, float] = {}
    last_end: dict[str, float] = {}

    def __init__(self, folder: Path | None = None):
        self.vocals_later = None    # the PC worker: (file, video_id) -> measured afterwards, off the critical path
        self.embedder = None
        self.yts = {}
        self.folder = folder        # the PC worker's own folder: its files are deleted once sent, so never cache/

    @staticmethod
    def paced(lane: dict, fn):
        """Run one download from this address, keeping its gap after the last one ends and its minimum interval
        between starts (`[worker] lane_interval_seconds`: at most 3600/interval downloads an hour per address)."""
        name = lane["name"]
        lock = Local.pace.setdefault(name, threading.Lock())
        with lock:
            now = time.monotonic()
            wait = max(_per_lane("lane_gap_seconds", name, CONFIG["pool"]["download_delay_seconds"])
                       - (now - Local.last_end.get(name, -1e9)),
                       _per_lane("lane_interval_seconds", name, 0) - (now - Local.last_start.get(name, -1e9)), 0)
            if wait > 0:
                time.sleep(wait)
            Local.last_start[name] = time.monotonic()
            try:
                return fn(), wait
            finally:
                Local.last_end[name] = time.monotonic()

    def analyse(self, video_id: str, bpm_prior: float | None = None, status=None, lane: dict | None = None) -> Result:
        from . import artwork, audio
        from .bpm import estimate
        from .pool import download, loudness

        from . import soundcloud

        sc = soundcloud.is_key(video_id)
        lane = SOUNDCLOUD if sc else lane or HOME      # (its own pace: YouTube's limits aren't SoundCloud's)
        t0 = time.monotonic()
        try:
            file, wait = Local.paced(lane, lambda: download(video_id, self.folder,
                                                             {"proxy": lane["proxy"]} if lane["proxy"] else None))
        except Exception as e:  # yt-dlp raises DownloadError and friends
            raise DownloadFailed(str(e), download_s=time.monotonic() - t0) from e
        download_s = time.monotonic() - t0 - wait      # without the pacing wait
        # (2026-11-24) Only the audio model needs the GPU one track at a time, and the vocals helper takes one track
        # at a time; loudness, tempo and cover art run alongside, and several tracks (one per download loop) at once.
        # Before, everything ran under one lock: ~6–7 s a track, one track at a time.
        with Local.setup:
            if self.embedder is None:
                from .embedding import Embedder
                self.embedder = Embedder()
            if not sc and lane["name"] not in self.yts:
                from .sources import YouTubeMusic
                self.yts[lane["name"]] = YouTubeMusic(lane["proxy"])
        yt = None if sc else self.yts[lane["name"]]
        t1 = time.monotonic()
        side = Local.helpers()
        loud = side.submit(loudness, file)
        bpm_sr = CONFIG["bpm"]["analysis_sample_rate"]
        # §20.11: a DJ set (an hour or more) gets no tempo or vocals: one tempo means nothing for a set, and the
        # vocals helper would time out on it.
        long = (audio.duration(file) or 0) > CONFIG["sets"]["long_minutes"] * 60
        bpm = side.submit(lambda: None if long else estimate(audio.decode(file, bpm_sr), bpm_sr, bpm_prior))
        cover = side.submit(artwork.fetch, yt, video_id, self.folder and self.folder / "art")
        vocal = None if self.vocals_later or long else side.submit(Local.vocals, file)
        if self.vocals_later and not long:
            self.vocals_later(file, video_id)          # measured after the result is sent (the PC worker)
        try:
            sr = self.embedder.sample_rate
            samples = audio.decode(file, sr)
            with Local.gpu:
                emb = self.embedder.embed_track(samples)
            lufs, peak, gain = loud.result()
        except Exception as e:
            raise AnalysisFailed(str(e), download_s=download_s, analysis_s=time.monotonic() - t1) from e
        notes, tempo = {}, None
        try:
            tempo = bpm.result()
        except Exception as e:
            notes["bpm_failed"] = str(e)[:200]
        vocals = vocal.result() if vocal else None     # §18.34: logged on the Pi for the replay test
        if vocals:
            notes["vocals"] = vocals
        t2 = time.monotonic()
        art, published = None, None
        try:
            art, published = cover.result()
        except Exception as e:
            notes["art_failed"] = str(e)[:200]
        return Result(file, len(samples) / sr, lufs, peak, gain, emb, self.embedder.model_name, tempo, art,
                      published, {"download_s": download_s, "analysis_s": t2 - t1, "waited_s": max(wait, 0)},
                      notes)

    setup = threading.Lock()
    vocal_lock = threading.Lock()
    _helpers = None

    @staticmethod
    def helpers():
        """Threads for the parts of an analysis that run alongside the audio model."""
        if Local._helpers is None:
            from concurrent.futures import ThreadPoolExecutor
            Local._helpers = ThreadPoolExecutor(CFG.get("analysis_threads", 8), thread_name_prefix="analyse")
        return Local._helpers

    @staticmethod
    def vocals(file):
        with Local.vocal_lock:                         # (one helper process, one track at a time)
            return Vocals.measure(file)


class Quality:
    """The PC side of playlist tracks' M4A files (SPEC.md §19). Only tracks in a playlist come here."""

    @staticmethod
    def cookies() -> Path:
        """My YouTube sign-in: secrets/ in the project (git-ignored, never sent to the Pi), or an absolute path."""
        from .config import PROJECT

        return PROJECT / Path(CONFIG["quality"]["cookies_file"]).expanduser()

    signed_in_at: tuple[float, bool] | None = None   # (when checked, signed in?)
    announced = False                                # the app knows the sign-in works (it retries the ~130 kbps ones)
    reported: str | None = None                      # the last state the app was told (state())

    @staticmethod
    def state() -> str:
        """ok, signed_out, no_cookies or no_token: whether 256 kbps fetches can work, for the app's notice."""
        if not Quality.cookies().exists():
            return "no_cookies"
        if not Quality.premium_ready():
            return "no_token"
        return "ok" if Quality.signed_in() else "signed_out"

    @staticmethod
    def premium_ready() -> bool:
        """My sign-in and the token tool are both there."""
        q = CONFIG["quality"]
        if not Quality.cookies().exists():
            return False
        try:
            return requests.get(q["token_provider"].rstrip("/") + "/ping", timeout=3).ok
        except requests.RequestException:
            return False

    @staticmethod
    def session_id() -> str:
        """Which sign-in the cookies file holds (a hash of its SID cookie, which stays the same for a session)."""
        import hashlib

        try:
            for line in Quality.cookies().read_text().splitlines():
                f = line.split("\t")
                if len(f) >= 7 and f[5] == "SID":
                    return hashlib.sha256(f[6].encode()).hexdigest()[:16]
        except OSError:
            pass
        return ""

    @staticmethod
    def signed_in() -> bool:
        """Does the cookies file still sign in to YouTube Music? Checked at most once an hour (one page request).
        2026-11-10: YouTube signed the exported session out (cookies copied from a browser that kept using them get
        rotated out); every 256 kbps fetch then failed with "format not available" until the cookies were exported
        again. Not signed in: no 256 kbps attempts, and each track's note says why."""
        import http.cookiejar

        now, file = time.time(), Quality.cookies()
        fresh = Quality.signed_in_at and now - Quality.signed_in_at[0] < CONFIG["quality"].get("signin_check_minutes", 60) * 60
        if fresh and not (not Quality.signed_in_at[1] and file.stat().st_mtime > Quality.signed_in_at[0]):
            return Quality.signed_in_at[1]                 # (a newly saved cookies file is checked straight away)
        ok = True                                      # can't tell (network): try, as before
        try:
            jar = http.cookiejar.MozillaCookieJar(str(file))
            jar.load(ignore_discard=True, ignore_expires=True)
            r = requests.get("https://music.youtube.com/", cookies=jar, timeout=20, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"})
            if '"LOGGED_IN":false' in r.text:
                ok = False
        except Exception:
            pass
        if not ok:
            Quality.announced = False                    # tell the app again once the sign-in is back
        Quality.signed_in_at = (now, ok)
        return ok

    @staticmethod
    def fetch(video_id: str, folder: Path) -> tuple[Path, int, str | None]:
        """(file, quality, why not the good one). A refusal by YouTube is raised, to pause as other downloads do."""
        from .pool import download

        q, why = CONFIG["quality"], "the sign-in file or token tool isn't there"

        def fetch():
            nonlocal why
            if Quality.premium_ready() and not Quality.signed_in():
                why = "signed out of YouTube Music: export the cookies again"
            elif Quality.premium_ready():
                try:
                    return download(video_id, folder, {
                        "format": q["format"], "cookiefile": str(Quality.cookies()),
                        "extractor_args": {"youtube": {"player_client": ["web_music"]},
                                           # the token tool's address (its yt-dlp plugin otherwise assumes
                                           # 127.0.0.1, which in the worker's container is the container)
                                           "youtubepot-bgutilhttp": {"base_url": [q["token_provider"]]}},
                        # YouTube's web player needs its JavaScript challenge solved; yt-dlp only tries Deno by
                        # default, which this PC hasn't got (2026-11-11: every premium fetch failed on it).
                        "js_runtimes": {"node": {}, "deno": {}},
                    }), 2, None
                except Exception as e:
                    if refusal(str(e)) == "blocked":
                        raise
                    why = str(e)[:200]
            return download(video_id, folder, {"format": q["free_format"]}), 1, why

        return Local.paced(HOME, fetch)[0]          # my sign-in only ever from home


class Vocals:
    """How much of a track is vocals, and how happy, bright and approachable it sounds (SPEC.md §18.34).

    Measured by a helper in the taste-test environment (tastetest/vocals_server.py: Demucs and Essentia, which the
    app's environment doesn't carry), started once and kept running. Only where that environment exists (the PC);
    anywhere else, or if it fails, tracks are simply not measured."""

    proc = None
    broken = False

    @classmethod
    def measure(cls, file: Path) -> dict | None:
        import json
        import select
        import subprocess

        if not CONFIG.get("vocals", {}).get("enabled", True) or cls.broken:
            return None
        from .config import PROJECT

        python = PROJECT / "tastetest" / ".venv" / "bin" / "python"
        if not python.exists():
            return None
        try:
            if cls.proc is None or cls.proc.poll() is not None:
                cls.proc = subprocess.Popen([str(python), "vocals_server.py"], cwd=PROJECT / "tastetest", text=True,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                if cls._read(cls.proc, 180).get("ready") is not True:
                    raise RuntimeError("the vocals helper didn't start")
            cls.proc.stdin.write(f"{file}\n")
            cls.proc.stdin.flush()
            out = cls._read(cls.proc, CONFIG.get("vocals", {}).get("timeout_s", 120))
            return out.get("features")
        except Exception as e:
            print(f"Vocals not measured ({e}); the helper is off until the worker restarts", flush=True)
            cls.broken = True
            if cls.proc:
                cls.proc.kill()
            return None

    @staticmethod
    def _read(proc, timeout: float) -> dict:
        """The helper's next JSON answer (Essentia prints its own lines on the same output; those are skipped)."""
        import json
        import select

        end = time.monotonic() + timeout
        while time.monotonic() < end:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.0, end - time.monotonic()))
            if not ready:
                break
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("the vocals helper stopped")
            if line.startswith("{"):
                return json.loads(line)
        raise TimeoutError("the vocals helper took too long")


class VocalsLater:
    """(2026-11-24) The vocals helper takes ~7 s a track, one at a time, and every track waited for it before being
    sent: the analysis ran at ~7 s a track. Now the worker keeps a copy of the audio, sends the track at once, and
    measures vocals here in turn, posting each result to the app (logged there as before). At most
    [vocals] backlog copies wait; beyond that a track isn't measured."""

    def __init__(self, folder: Path, http, base: str):
        import queue
        self.folder, self.http, self.base = folder, http, base
        self.q: "queue.Queue" = queue.Queue()
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*"):                   # (copies left by a restart: measured again)
            self.q.put((old, old.stem.split("~")[0]))

    def add(self, file: Path, video_id: str) -> None:
        import shutil
        if self.q.qsize() >= CONFIG.get("vocals", {}).get("backlog", 300):
            return
        from .sets import file_key
        copy = self.folder / f"{file_key(video_id)}~{file.name}"
        shutil.copy2(file, copy)
        self.q.put((copy, video_id))

    def run(self) -> None:
        while True:
            copy, video_id = self.q.get()
            try:
                features = Local.vocals(copy)
                if features:
                    self.http.post(f"{self.base}/vocals", json={"video_id": video_id, "features": features}, timeout=60)
            except Exception as e:  # noqa: BLE001 — never stops the worker; that track just isn't measured
                print(f"  vocals for {video_id}: {str(e)[:120]}", flush=True)
            finally:
                copy.unlink(missing_ok=True)


class Remote:
    """Queues the work for the PC worker and waits for it, waking the PC when no worker is about."""

    def analyse(self, video_id: str, bpm_prior: float | None = None, status=None) -> Result:
        say = status or (lambda text: None)
        lib = db.connect_library()
        with lib:
            wid = lib.execute("INSERT INTO work (video_id, bpm_prior) VALUES (?, ?)", (video_id, bpm_prior)).lastrowid
        t0, woken = time.monotonic(), None
        try:
            while True:
                w = lib.execute("SELECT * FROM work WHERE id = ?", (wid,)).fetchone()
                if w["state"] == "done":
                    return self._collect(lib, w, time.monotonic() - t0)
                if w["state"] == "failed":
                    with lib:
                        lib.execute("UPDATE work SET state = 'collected' WHERE id = ?", (wid,))
                    err = json.loads(w["result"] or "{}")
                    cls = DownloadFailed if err.get("stage") == "download" else AnalysisFailed
                    raise cls(w["error"] or "failed on the PC", **err.get("timings", {}))
                if not worker_connected(lib):
                    if woken is None or time.monotonic() - woken > CFG["rewake_minutes"] * 60:
                        problem = wake()
                        woken = time.monotonic()
                        WAKE["problem"] = problem
                        db.log_event(lib, "pc_wake", work_id=wid, entity=WAKE.get("entity"), problem=problem)
                    say("waiting for the PC to wake up")
                elif w["state"] == "queued":
                    paused = db.get_setting(lib, "worker_paused_until") or 0
                    say(f"YouTube is refusing downloads for now; trying again in {max(1, round((paused - time.time()) / 60))} min"
                        if paused > time.time() else "waiting for the PC")
                elif w["state"] == "claimed":
                    say("downloading and analysing on the PC")      # (so a slow track shows it's being worked on)
                time.sleep(CFG["wait_poll_seconds"])
        except BaseException:
            # Not collected (stopped, or failed above): the worker's upload is refused, the item dropped.
            w = lib.execute("SELECT * FROM work WHERE id = ?", (wid,)).fetchone()
            if w["state"] in ("queued", "claimed", "done"):
                _discard(lib, w)
            raise
        finally:
            lib.close()

    @staticmethod
    def _collect(lib, w, waited: float) -> Result:
        meta = json.loads(w["result"])
        emb_file = resolve(w["embedding_path"])
        with np.load(emb_file) as z:
            emb = Embedding(z["track"], z["chunks"], [tuple(s) for s in z["spans"]])
        emb_file.unlink(missing_ok=True)
        with lib:
            lib.execute("UPDATE work SET state = 'collected' WHERE id = ?", (w["id"],))
        timings = {**meta.get("timings", {}), "remote_s": waited}
        return Result(resolve(w["file_path"]), meta["duration_s"], meta["lufs"], meta["peak"], meta["gain"], emb,
                      meta["model"], meta.get("bpm"), w["art_path"] and resolve(w["art_path"]), meta.get("published"),
                      timings, meta.get("notes", {}))


_local = Local()


def backend():
    return Remote() if CFG["mode"] == "remote" else _local


def worker_connected(lib) -> bool:
    """A worker asked for work lately, or is pausing on purpose (YouTube blocking downloads): no need to wake the PC."""
    seen = db.get_setting(lib, "worker_seen")
    paused = db.get_setting(lib, "worker_paused_until") or 0
    return (seen is not None and time.time() - seen < CFG["connected_seconds"]) or time.time() < paused


def youtube_paused(pause_minutes: float | None = None) -> bool:
    """Whether downloads are paused because YouTube refused this home connection (set by the PC worker's hand-backs
    or by the app's own downloads); with pause_minutes, start such a pause now."""
    lib = db.connect_library()
    if pause_minutes:
        db.set_setting(lib, "worker_paused_until", time.time() + pause_minutes * 60, log=False)
        db.log_event(lib, "youtube_paused", minutes=pause_minutes)
    return time.time() < (db.get_setting(lib, "worker_paused_until") or 0)


# Only YouTube's bot check means it's refusing this address. "Sign in to confirm your age" (2026-11-18) is one
# age-restricted video: counted as blocked, it paused both addresses for 5, 10, 20, then 40 min while that one video
# was handed back again and again, holding up everything behind it (an import waited ~45 min, #77).
BLOCKED = ("confirm you’re not a bot", "confirm you're not a bot")
TEMPORARY = ("HTTP Error 403", "HTTP Error 429")


def refusal(error: str) -> str | None:
    """'blocked' (YouTube refusing every download for now), 'temporary' (one refused download), or None."""
    if any(k in error for k in BLOCKED):
        return "blocked"
    if any(k in error for k in TEMPORARY):
        return "temporary"
    return None


def wake() -> str | None:
    """Ask Home Assistant to wake the PC: turn on its Wake-on-LAN switch ([worker.wake]). Returns what went wrong,
    or None. With no entity set, the switch is looked for among Home Assistant's switches (name or ID mentioning
    wake / WoL / LAN); the one found is logged (`pc_wake`), so it can be set explicitly if the guess is wrong."""
    from .sources import load_env

    load_env()
    w = CFG["wake"]
    supervisor = os.environ.get("SUPERVISOR_TOKEN")          # inside a Home Assistant add-on
    token = os.environ.get("HA_TOKEN") or supervisor
    url = (w["url"] or ("http://supervisor/core" if supervisor else "")).rstrip("/")
    if not (url and token):
        return "Home Assistant not set up ([worker.wake] url and HA_TOKEN)"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        entity = w.get("entity_id") or find_wake_switch(url, headers)
        if isinstance(entity, list):
            return f"which switch wakes the PC? candidates: {', '.join(entity) or 'none found'}"
        domain = entity.split(".")[0]
        r = requests.post(f"{url}/api/services/{domain}/turn_on" if domain != "button" else f"{url}/api/services/button/press",
                          json={"entity_id": entity}, timeout=15, headers=headers)
        r.raise_for_status()
    except requests.RequestException as e:
        return str(e)[:200]
    WAKE["entity"] = entity
    return None


WAKE: dict = {}


def find_wake_switch(url: str, headers: dict) -> str | list[str]:
    """The Wake-on-LAN switch (or button) among Home Assistant's entities: the entity ID, or the candidates if
    there isn't exactly one."""
    r = requests.get(f"{url}/api/states", headers=headers, timeout=15)
    r.raise_for_status()
    hits = []
    for s in r.json():
        eid = s["entity_id"]
        if eid.split(".")[0] not in ("switch", "button"):
            continue
        text = f"{eid} {s.get('attributes', {}).get('friendly_name', '')}".lower()
        if any(k in text for k in ("wake", "wol", "_lan", " lan", "magic")):
            hits.append(eid)
    return hits[0] if len(hits) == 1 else hits


def worker_token() -> str:
    from .sources import load_env

    load_env()
    return os.environ.get("WORKER_TOKEN", "")


# --- the PC worker ----------------------------------------------------------------------------------------------

class Inhibitor:
    """Keeps the PC from sleeping while there's work (a systemd-logind inhibitor lock); released when idle, so the
    PC's own power settings take over again."""

    def __init__(self):
        self.proc, self.unavailable = None, False
        self.lock = threading.Lock()   # one address's loop releasing while another holds killed a loop (2026-11-12)

    def hold(self) -> None:
        with self.lock:
            self._hold()

    def _hold(self) -> None:
        import subprocess

        if self.unavailable or (self.proc is not None and self.proc.poll() is None):
            return
        try:
            self.proc = subprocess.Popen(["systemd-inhibit", "--what=sleep:idle", "--who=music-hunter",
                                          "--why=Downloading and analysing tracks", "--mode=block",
                                          "sleep", "infinity"], stderr=subprocess.PIPE)
            time.sleep(0.2)
            if self.proc.poll() is not None:       # e.g. not allowed outside a desktop session (polkit)
                raise OSError(self.proc.stderr.read().decode(errors="replace").strip()[:200])
        except OSError as e:
            print(f"Can't keep the PC awake while working ({e}); carrying on", flush=True)
            self.proc, self.unavailable = None, True

    def release(self) -> None:
        with self.lock:
            if self.proc is not None:
                self.proc.terminate()
                self.proc.wait()
                self.proc = None


def run_worker(server: str, once: bool = False, http=None, local=None) -> int:
    """The PC side: ask the app for work, do it, send the results back. One loop per download address (lanes(): home,
    and PIA's proxy when set up), so one track downloads while another is analysed. Never exits on its own unless
    `once` (then: when the queue has stayed empty for once_grace_seconds — jobs queue one track at a time). Returns the
    number of tracks done. `http` (a requests.Session-like object) and `local` are for tests."""
    token = worker_token()
    if not token:
        raise SystemExit("WORKER_TOKEN isn't set (in .env, the same on the PC and the Pi)")
    given = http

    def session():
        h = given or requests.Session()                # each address its own connection pool
        h.headers["Authorization"] = f"Bearer {token}"
        return h
    http = session()
    local = local or Local(path("cache") / "worker")
    base = server.rstrip("/") + "/api/worker"
    shared = {"inhibitor": Inhibitor(), "done": 0, "last_work": time.monotonic(), "announced": False,
              "lock": threading.Lock()}
    ls = lanes()
    if len(ls) > 1:
        print(f"Downloading from {len(ls)} addresses: " + ", ".join(x["name"] for x in ls), flush=True)
    threads = [threading.Thread(target=_lane, args=(lane, server, base, session(), local, once, shared), daemon=True,
                                name=f"lane-{lane['name']}") for lane in ls[1:]]
    if not once:                                     # playlist songs' 256 kbps copies alongside the analysis
        threads.append(threading.Thread(target=_quality_loop, args=(session(), base, local, shared), daemon=True,
                                        name="quality"))
    if not once and CONFIG.get("set_suggest", {}).get("enabled"):     # suggested DJ sets' searches (§20.13)
        threads.append(threading.Thread(target=_setfind_loop, args=(session(), base, shared), daemon=True,
                                        name="setfind"))
    if not once and CONFIG.get("shazam", {}).get("enabled"):          # Shazam for the gaps in DJ sets (§20.17)
        threads.append(threading.Thread(target=_shazam_loop, args=(session(), base, shared), daemon=True,
                                        name="shazam"))
    if not once and hasattr(local, "vocals_later") and local.folder:   # vocals measured after each track is sent
        later = VocalsLater(local.folder / "vocals", session(), base)
        local.vocals_later = later.add
        threads.append(threading.Thread(target=later.run, daemon=True, name="vocals"))
    for t in threads:
        t.start()
    _lane(ls[0], server, base, http, local, once, shared)
    for t in threads:
        t.join()
    return shared["done"]


def _lane(lane: dict, server: str, base: str, http, local, once: bool, shared: dict) -> None:
    """One address's loop; an unexpected error is printed and the loop starts again (a loop that died left that
    address idle until the worker restarted, 2026-11-12)."""
    while True:
        try:
            return _lane_loop(lane, server, base, http, local, once, shared)
        except Exception as e:  # noqa: BLE001
            import traceback
            print(f"  {lane['name']} loop: {e!r}; starting it again", flush=True)
            traceback.print_exc()
            if once:
                raise
            time.sleep(10)


def _lane_loop(lane: dict, server: str, base: str, http, local, once: bool, shared: dict) -> None:
    home = lane["name"] == "home"
    blocked_streak, attempts, quality_next, idle_since = 0, {}, 0.0, time.monotonic()

    def worked():
        nonlocal idle_since
        idle_since = shared["last_work"] = time.monotonic()

    while True:
        try:
            r = http.post(f"{base}/claim", timeout=60)
        except requests.RequestException as e:
            print(f"Can't reach {server}: {e}", flush=True)
            time.sleep(CFG["idle_poll_seconds"])
            continue
        if r.status_code == 204:
            if home and once and time.monotonic() >= quality_next:
                pause = _quality_one(http, base, local)       # (--once: playlist tracks' M4A files only when idle)
                if pause == 0:
                    worked()
                    continue
                quality_next = time.monotonic() + pause
            idle = time.monotonic() - shared["last_work"]
            if home and idle > CFG["idle_minutes"] * 60 and shared["inhibitor"].proc is not None:
                shared["inhibitor"].release()
                print("Queue empty: the PC may sleep again", flush=True)
            if once and time.monotonic() - idle_since > CFG["once_grace_seconds"]:
                return
            if home and not shared["announced"]:
                print(f"Connected to {server}; waiting for work", flush=True)
                shared["announced"] = True
            time.sleep(CFG["poll_seconds"] if idle < CFG["idle_minutes"] * 60 else CFG["idle_poll_seconds"])
            continue
        r.raise_for_status()
        item = r.json()
        shared["inhibitor"].hold()
        wid = item["id"]
        sc = item["video_id"].startswith("soundcloud:")    # (says nothing about YouTube's pause)
        try:
            res = (local.analyse(item["video_id"], item.get("bpm_prior"), lane=lane) if not home
                   else local.analyse(item["video_id"], item.get("bpm_prior")))
        except DownloadFailed as e:
            stage = "analysis" if isinstance(e, AnalysisFailed) else "download"
            kind = None if stage == "analysis" else refusal(str(e))
            attempts[wid] = attempts.get(wid, 0) + 1
            if kind == "blocked" or (kind == "temporary" and attempts[wid] <= CFG["retry_attempts"]):
                pauses = CFG["blocked_pause_minutes"]
                pause = pauses[min(blocked_streak, len(pauses) - 1)] * 60 if kind == "blocked" else 30
                # Only my home address's pause holds back the app's own downloads (they share that address).
                if _release(http, base, wid, pause if home and not sc else 0):   # back in the queue; nothing fails
                    blocked_streak += kind == "blocked"
                    print(f"  {item['video_id']}: {"SoundCloud" if sc else "YouTube"} refused ({kind}, {lane['name']}); handed back, pausing "
                          f"{pause // 60 or 0.5} min", flush=True)
                    worked()
                    time.sleep(pause)
                    continue
            print(f"  {item['video_id']}: {stage} failed: {str(e)[:120]}", flush=True)
            _post(http, f"{base}/{wid}/failed", json={"stage": stage, "error": str(e)[:500], "timings": e.timings})
            worked()
            continue
        blocked_streak = 0
        try:
            _send(http, base, wid, res, "soundcloud" if sc else lane["name"])
            with shared["lock"]:
                shared["done"] += 1
                n = shared["done"]
            print(f"  [{n}] {item['video_id']} sent ({res.duration_s / 60:.1f} min, {lane['name']})", flush=True)
        except requests.RequestException as e:
            print(f"  {item['video_id']}: couldn't send ({e}); the app will ask again", flush=True)
        finally:
            for f in (res.file, res.art):
                if f is not None:
                    Path(f).unlink(missing_ok=True)       # the app keeps the copies
        worked()


def _ends(y, downbeats: list[float]) -> dict:
    """Where the music ends on the end's own phrases and where those begin (grid.end_phrases), as times in the song's
    audio ({end_s, split_s}; {} when not found): times, so they sit on whichever bars the app goes by."""
    from .grid import SR, end_phrases

    found = end_phrases(y, SR, downbeats)
    if found is None:
        return {}
    bar = float(np.median(np.diff(downbeats)))
    at = lambda i: round(float(downbeats[i] if i < len(downbeats) else downbeats[-1] + (i - len(downbeats) + 1) * bar), 3)
    return {"end_s": at(found[0]), "split_s": at(found[1]) if found[1] is not None else None}


def _said(ends: dict) -> str:
    if not ends:
        return ""
    return f", music ends at {ends['end_s']:.1f} s" + (f" (its phrases from {ends['split_s']:.1f} s)" if ends["split_s"] else "")


def _grid_one(http, base: str, local) -> float:
    """Work out one playlist song's beat grid from the Pi's copy of it. Returns seconds to wait before asking again."""
    from . import audio as audio_mod
    from .grid import SR, analyse

    try:
        r = http.post(f"{base}/grid/claim", timeout=60)
    except requests.RequestException:
        return 60
    if r.status_code in (404, 204):
        return 120 if r.status_code == 204 else 3600     # (a song just added to a set gets its grid within minutes)
    r.raise_for_status()
    item = r.json()
    root = base.rsplit("/api/worker", 1)[0]
    folder = local.folder or path("cache")
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / f"grid-{item['track_id']}.audio"
    try:
        a = http.get(root + item["audio"], timeout=120) if hasattr(http, "get") else None
        if a is None or a.status_code != 200:
            raise RuntimeError(f"audio {a.status_code if a is not None else '-'}")
        f.write_bytes(a.content)
        if item.get("downbeats"):                      # Rekordbox's bars: only the phrases to find
            from .grid import phrases
            with Local.gpu:
                y = audio_mod.decode(f, SR)
                ph = phrases(y, SR, item["downbeats"])
                ends = _ends(y, item["downbeats"]) if ph is not None else {}
            out = None if ph is None else {"v": GRID_VERSION, "rb": item["rb"], "anchor_bar": ph[0],
                                           "phrase_bars": 8, "agreement": round(ph[1], 3), **ends}
            _post(http, f"{base}/grid/{item['track_id']}", json={"grid": out})
            print(f"  phrases for song {item['track_id']} on Rekordbox's grid: "
                  + (f"drop at bar {ph[0]}{_said(ends)}" if ph else "none"), flush=True)
            return 0
        with Local.gpu:                                # (shares the CPU-heavy turn with the analysis)
            y = audio_mod.decode(f, SR)
            g = analyse(y, SR, item.get("bpm"))
            ends = _ends(y, list(np.arange(g.first_beat, len(y) / SR, 240.0 / g.bpm))) if g is not None else {}
        stretches = None
        if item.get("old_audio"):                      # just swapped: where the version it had sits in this one
            from .align import align
            old = http.get(root + item["old_audio"], timeout=120)
            old.raise_for_status()
            f.write_bytes(old.content)
            stretches = align(audio_mod.decode(f, SR), y)
            print(f"  song {item['track_id']}: {len(stretches)} stretches of the old version found in the new one", flush=True)
        out = None if g is None else {"v": GRID_VERSION, "bpm": round(g.bpm, 4), "first_beat": round(g.first_beat, 4),
                                      "drop": round(g.drop, 3), "phrase_bars": g.phrase_bars,
                                      "agreement": round(g.agreement, 3), **ends}
        _post(http, f"{base}/grid/{item['track_id']}", json={"grid": out, "stretches": stretches})
        print(f"  grid for song {item['track_id']}: "
              + (f"{g.bpm:.2f} BPM, drop {g.drop:.1f} s{_said(ends)}" if g else "none"), flush=True)
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"  grid for song {item['track_id']}: {str(e)[:120]}", flush=True)
        return 30
    finally:
        f.unlink(missing_ok=True)


def _setfind_loop(http, base: str, shared: dict) -> None:
    """Suggested DJ sets (§20.13): the app's searches and reads, through PIA when it's set up (so my home address
    isn't spent on them), taking turns with that address's downloads at its pace."""
    lane = next((x for x in lanes() if x["name"] == "pia"), HOME)
    while True:
        try:
            pause = _setfind_one(http, base, lane)
        except Exception as e:  # noqa: BLE001 — never stops the worker
            print(f"  set search: {str(e)[:120]}", flush=True)
            pause = 300
        if pause == 0:
            shared["last_work"] = time.monotonic()
        time.sleep(pause or 1)


def _setfind_one(http, base: str, lane: dict) -> float:
    """One search or read. Returns seconds to wait before asking again (0: straight away)."""
    from . import set_suggest

    try:
        r = http.post(f"{base}/setfind/claim", timeout=60)
    except requests.RequestException:
        return 60
    if r.status_code == 404:
        return 3600                                      # an app that doesn't do this yet
    if r.status_code == 204:
        return 300
    r.raise_for_status()
    item = r.json()
    result, _ = Local.paced(lane, lambda: set_suggest.do(item, lane["proxy"]))
    _post(http, f"{base}/setfind/done", json={"item": item, "result": result})
    what = (f"search {item['query']!r}: {len(result.get('entries') or [])} results" if item["kind"] == "search" else
            f"set {item['video_id']}: " + (result.get("error", "")[:80] or f"{len(result.get('lines') or [])} lines"))
    print(f"  {what} ({lane['name']})", flush=True)
    if result.get("retry"):
        return CFG["blocked_pause_minutes"][0] * 60
    return 0


def _shazam_loop(http, base: str, shared: dict) -> None:
    """Shazam for the gaps in DJ sets (§20.17): a set's clips heard (from the Pi), or a set the Pi doesn't have
    downloaded (through PIA when it's set up, at that address's pace), its clips cut and sent back, its audio deleted."""
    lane = next((x for x in lanes() if x["name"] == "pia"), HOME)
    while True:
        try:
            pause = _shazam_one(http, base, lane)
        except Exception as e:  # noqa: BLE001 — never stops the worker
            print(f"  Shazam: {str(e)[:120]}", flush=True)
            pause = 300
        if pause == 0:
            shared["last_work"] = time.monotonic()
        time.sleep(pause or 1)


def _shazam_one(http, base: str, lane: dict) -> float:
    """One claimed item. Returns seconds to wait before asking again (0: straight away)."""
    from . import shazam

    try:
        r = http.post(f"{base}/shazam/claim", timeout=60)
    except requests.RequestException:
        return 60
    if r.status_code == 404:
        return 3600                                      # an app that doesn't do this yet (or it's off there)
    if r.status_code == 204:
        return 300
    r.raise_for_status()
    item = r.json()
    root = base.rsplit("/api/worker", 1)[0]

    def fetch(url: str) -> bytes:
        g = http.get(root + url, timeout=60)
        g.raise_for_status()
        return g.content
    result = shazam.do(item, fetch, path("cache") / "worker" / "shazam", lane)
    _post(http, f"{base}/shazam/done", json={"item": item, "result": result})
    heard = sum(len(g.get("tries") or []) for g in result.get("gaps") or [])
    got = sum(1 for g in result.get("gaps") or [] for t in g.get("tries") or [] if t.get("match"))
    print(f"  Shazam {item['kind']} {item['key']}: " + (result.get("error", "")[:80] or
                                                     f"{heard} clips, {got} named") + f" ({lane['name']})", flush=True)
    if result.get("blocked"):
        return CONFIG["shazam"].get("blocked_pause_minutes", 30) * 60
    if result.get("error"):
        return CFG["blocked_pause_minutes"][0] * 60 if result.get("retry") else 60
    return 0


def _quality_loop(http, base: str, local, shared: dict) -> None:
    """Playlist songs' 256 kbps copies, fetched alongside Find music's analysis (2026-11-11; before, only once the
    queue was empty, so new playlists filling held them back for hours). They share the home address's pace with
    its pool downloads (Local.paced), so home sees no more downloads an hour than before; they just take turns."""
    while True:
        try:
            pause = _quality_one(http, base, local)
            if pause:                                  # no 256 kbps work: a beat grid instead (no YouTube needed)
                pause = min(pause, _grid_one(http, base, local)) if grids_on() else pause
        except Exception as e:  # noqa: BLE001 — never stops the worker
            print(f"  M4A fetch: {str(e)[:120]}", flush=True)
            pause = 60
        if pause == 0:
            shared["last_work"] = time.monotonic()
        time.sleep(pause or 1)


_COOKIES_ASKED = [0.0]


def _collect_cookies(http, base: str) -> bool:
    """A cookies file uploaded in the app (thread #79), waiting on the Pi: saved over the PC's, the Pi told to delete
    its copy, and the sign-in checked again straight away. Asked at most every 30 s."""
    if time.monotonic() - _COOKIES_ASKED[0] < 30:
        return False
    _COOKIES_ASKED[0] = time.monotonic()
    try:
        r = http.get(f"{base}/cookies", timeout=60)
        if r.status_code != 200:
            return False                                 # 204: none waiting (404: an older app)
        got = r.json()
        file = Quality.cookies()
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_name(file.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(got["text"])
        os.replace(tmp, file)
        Quality.signed_in_at = None                      # check the new sign-in now
        Quality.announced = False                        # and retry the ~130 kbps songs once it works
        http.delete(f"{base}/cookies", params={"hash": got["hash"]}, timeout=60)
        print("  New YouTube cookies from the app", flush=True)
        return True
    except (requests.RequestException, OSError, ValueError, KeyError) as e:
        print(f"  Cookies from the app: {str(e)[:120]}", flush=True)
        return False


def _quality_one(http, base: str, local) -> float:
    """Fetch one playlist track's M4A and send it. Returns seconds to wait before asking again (0: ask straight away)."""
    from .pool import loudness

    if not CONFIG["quality"]["enabled"]:
        return 3600
    _collect_cookies(http, base)
    state = Quality.state()
    if state != Quality.reported:                        # the app shows it until it's fixed
        try:
            if http.post(f"{base}/quality/signin", params={"state": state}, timeout=60).status_code == 200:
                Quality.reported = state
        except requests.RequestException:
            pass
    if state == "ok" and not Quality.announced:
        # A new sign-in (a freshly exported cookies file): the ~130 kbps songs go first, not in 24 h. Only once per
        # sign-in: after a mere worker restart, songs YouTube has no 256 kbps file for were tried again for nothing.
        mark = local.folder / ".quality_signin" if local.folder else None
        sid = Quality.session_id()
        if mark is not None and mark.exists() and mark.read_text() == sid:
            Quality.announced = True
        else:
            try:
                if http.post(f"{base}/quality/retry", timeout=60).status_code == 200:
                    Quality.announced = True
                    if mark is not None:
                        mark.parent.mkdir(parents=True, exist_ok=True)
                        mark.write_text(sid)
            except requests.RequestException:
                pass
    try:
        r = http.post(f"{base}/quality/claim", timeout=60)
    except requests.RequestException:
        return 60
    if r.status_code == 404:
        return 600                                       # an app that doesn't do this yet
    if r.status_code == 204:
        return 60
    r.raise_for_status()
    item = r.json()
    file = None
    try:
        file, quality, why = Quality.fetch(item["video_id"], local.folder or path("cache"))
        lufs, peak, gain = loudness(file)
        with open(file, "rb") as f:
            _post(http, f"{base}/quality/{item['track_id']}", data=f, params={
                "ext": file.suffix, "quality": quality, "lufs": lufs, "peak": peak, "gain": gain, "why": why or ""})
        print(f"  {item['video_id']} {'~256' if quality == 2 else '~130'} kbps M4A sent"
              + (f" ({why[:100]})" if why else ""), flush=True)
        return 0
    except Exception as e:
        print(f"  {item['video_id']}: no M4A: {str(e)[:160]}", flush=True)
        return CONFIG["worker"]["blocked_pause_minutes"][0] * 60 if refusal(str(e)) == "blocked" else 0
    finally:
        if file is not None:
            Path(file).unlink(missing_ok=True)


def _release(http, base: str, wid: int, pause_s: int) -> bool:
    """Hand an item back to the queue and tell the app the worker is pausing. False if the app can't (older app)."""
    try:
        r = http.post(f"{base}/{wid}/release", params={"pause_s": pause_s}, timeout=60)
    except requests.RequestException:
        return False
    return r.status_code == 200


def _post(http, url, **kw):
    r = http.post(url, timeout=300, **kw)
    if r.status_code == 409:
        return r                                         # the app no longer wants it (stopped meanwhile)
    r.raise_for_status()
    return r


def _send(http, base: str, wid: int, res: Result, lane: str | None = None) -> None:
    import io

    buf = io.BytesIO()
    np.savez(buf, track=np.asarray(res.embedding.track, dtype=np.float32),
             chunks=np.asarray(res.embedding.chunks, dtype=np.float32), spans=np.asarray(res.embedding.spans))
    with open(res.file, "rb") as f:
        if _post(http, f"{base}/{wid}/file/audio", params={"ext": Path(res.file).suffix}, data=f).status_code == 409:
            return
    if res.art is not None:
        with open(res.art, "rb") as f:
            _post(http, f"{base}/{wid}/file/art", data=f)
    _post(http, f"{base}/{wid}/file/embedding", data=buf.getvalue())
    meta = {"duration_s": res.duration_s, "lufs": res.lufs, "peak": res.peak, "gain": res.gain, "bpm": res.bpm,
            "model": res.model, "published": res.published, "timings": res.timings, "notes": res.notes,
            "lane": lane}
    _post(http, f"{base}/{wid}/done", json=meta)


# --- the app side of the worker API (called from web.py) -------------------------------------------------------

def claim(lib) -> dict | None:
    """The next queued item for the worker (and note that the worker is about). Items claimed too long ago without
    a result go back to the queue first."""
    db.set_setting(lib, "worker_seen", time.time(), log=False)
    with lib:
        lib.execute("UPDATE work SET state = 'queued' WHERE state = 'claimed'"
                    " AND claimed_at < datetime('now', ?)", (f"-{CFG['item_timeout_minutes']} minutes",))
        w = lib.execute("SELECT * FROM work WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
        if w is None:
            return None
        lib.execute("UPDATE work SET state = 'claimed', claimed_at = datetime('now'), updated_at = datetime('now')"
                    " WHERE id = ?", (w["id"],))
    return {"id": w["id"], "video_id": w["video_id"], "bpm_prior": w["bpm_prior"]}


# Due for its M4A: a playlist song not tried lately, or a saved DJ set's own audio not tried since the last sign-in
# (thread #100; quality_retry clears quality_tried_at when a new sign-in works). One parameter: the retry age.
_QUALITY_DUE = ("coalesce(t.quality, 0) < 2 AND t.video_id NOT LIKE 'soundcloud:%' AND ((t.id IN " + db.KEEPERS + " AND (t.quality_tried_at IS NULL"
                " OR t.quality_tried_at < datetime('now', ?))) OR (t.id IN " + db.SET_AUDIO
                + " AND t.quality_tried_at IS NULL))")


def quality_claim(lib) -> dict | None:
    """The next track in a playlist still without its good M4A (not tried lately)."""
    db.set_setting(lib, "worker_seen", time.time(), log=False)
    with lib:
        w = lib.execute(
            "SELECT t.id, t.video_id FROM tracks t WHERE t.video_id IS NOT NULL AND t.file_path IS NOT NULL"
            " AND " + _QUALITY_DUE + " ORDER BY t.id LIMIT 1",
            (f"-{CONFIG['quality']['retry_hours']} hours",)).fetchone()
        if w is None:
            return None
        lib.execute("UPDATE tracks SET quality_tried_at = datetime('now') WHERE id = ?", (w["id"],))
    return {"track_id": w["id"], "video_id": w["video_id"]}


def quality_retry(lib) -> int:
    with lib:
        n = lib.execute("UPDATE tracks SET quality_tried_at = NULL WHERE coalesce(quality, 0) < 2"
                        " AND quality_tried_at IS NOT NULL AND video_id NOT LIKE 'soundcloud:%'").rowcount
    db.log_event(lib, "quality_retry", tracks=n)
    signin_report(lib, "ok")
    return n


SIGNIN_STATES = ("ok", "signed_out", "no_cookies", "no_token")


def signin_report(lib, state: str) -> None:
    """Whether the PC can fetch 256 kbps (2026-12-07: the sign-in lapsed on 2026-11-25 and only the Pi's log said so,
    for two weeks). Reported by the worker at each check, and read from each fetch's result; shown in the app while
    it isn't "ok" (notices())."""
    if state not in SIGNIN_STATES:
        return
    old = db.get_setting(lib, "youtube_signin") or {}
    if old.get("state") == state:
        return
    since = time.time()
    if state == "signed_out":                        # from the first fetch it spoilt, if the log shows one
        row = lib.execute(
            "SELECT min(at) FROM events WHERE kind = 'track_quality' AND json_extract(data, '$.why') LIKE 'signed out%'"
            " AND at > coalesce((SELECT max(at) FROM events WHERE kind = 'track_quality'"
            "  AND json_extract(data, '$.quality') >= 2), '')").fetchone()
        if row and row[0]:
            import calendar
            since = calendar.timegm(time.strptime(row[0][:19], "%Y-%m-%d %H:%M:%S"))
    db.set_setting(lib, "youtube_signin", {"state": state, "since": since}, log=False)
    db.log_event(lib, "youtube_signin", state=state, was=old.get("state"))


def notices(lib) -> list[dict]:
    """Problems I should know about, shown at the top of Home and every playlist until they're fixed."""
    out = []
    s = db.get_setting(lib, "youtube_signin") or {}
    if CONFIG["quality"]["enabled"] and s.get("state") in SIGNIN_STATES[1:]:
        n = lib.execute("SELECT count(*) FROM tracks WHERE file_path IS NOT NULL AND coalesce(quality, 0) < 2"
                        " AND id IN " + db.KEEPERS).fetchone()[0]
        what = {"signed_out": "YouTube cookies expired", "no_cookies": "YouTube cookies missing",
                "no_token": "YouTube token tool not running"}[s["state"]]
        if s["state"] != "no_token" and db.get_setting(lib, "youtube_cookies_pending"):
            what = "YouTube cookies waiting for the PC"      # uploaded in the app (thread #79), not collected yet
        out.append({"id": "youtube_signin", "title": what,
                    "text": f"{n} playlist songs at ~130 kbps instead of 256",
                    "upload": s["state"] != "no_token"})             # tap: upload a new cookies file
    return out


def quality_receive(lib, track_id: int, body: bytes | Path, ext: str, quality: int, lufs: float, peak: float,
                    gain: float, why: str = "") -> bool:
    """A playlist track's M4A has come back: it replaces the track's audio (the fingerprint stays: same recording).
    `body`: the file's bytes, or a file it was streamed to (a DJ set's 1–3 hours, thread #100), moved into place."""
    from .config import relative

    t = lib.execute("SELECT file_path, quality FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is None or not t["file_path"] or (t["quality"] or 0) >= quality:
        return False
    old = t["file_path"]
    ext = ext if ext.startswith(".") and ext[1:].isalnum() and len(ext) <= 6 else ".m4a"
    dest = resolve(old).with_suffix(ext)
    if dest == resolve(old):
        dest = dest.with_name(f"{dest.stem}.q{quality}{ext}")
    tmp = dest.with_name(dest.name + ".part")
    if isinstance(body, Path):
        import shutil
        shutil.move(body, tmp)
        size = tmp.stat().st_size
    else:
        tmp.write_bytes(body)
        size = len(body)
    tmp.replace(dest)
    from . import rekordbox
    rb = rekordbox.for_new_file(lib, track_id, relative(dest))   # (the same recording: its Rekordbox grid still holds)
    with lib:
        if rb:
            lib.execute("UPDATE tracks SET rb_grid = ? WHERE id = ?", (rb, track_id))
        lib.execute("UPDATE tracks SET file_path = ?, quality = ?, loudness_lufs = ?, true_peak_db = ?, gain_db = ?"
                    " WHERE id = ?", (relative(dest), quality, lufs, peak, gain, track_id))
    if relative(dest) != old:
        db.release_audio(lib, old)
    from . import tempo
    tempo.refresh_track(lib, track_id)                # its Set to BPM copies, from the new file
    db.log_event(lib, "track_quality", track_id=track_id, quality=quality, bytes=size, why=why[:200] or None)
    if quality >= 2:
        signin_report(lib, "ok")
    elif why.startswith("signed out"):
        signin_report(lib, "signed_out")
    return True


GRID_VERSION = 8   # grids worked out before this are done again (2: tempo read at the playlist's tempo; 4: 3:2 tempo check;
#                    5: bar 1 on the first beat the low end comes in on, whole BPM taken more readily; 6, 7: where the
#                    music ends, on the end's own phrases (grid.end_phrases), in both kinds; 8: the beat or the off-beat
#                    by the kick's body (grid._on_the_beat) — 2026-12-20)


def phrase_marks() -> bool:
    """Phrase and drop marks for Rekordbox (§19.6; dropped 2026-11-27, #147): grids on Rekordbox's bars, for cues."""
    return bool(CONFIG.get("grid", {}).get("enabled", True))


def grids_on() -> bool:
    """Beat grids worked out on the PC: for the phrase marks, or (§20.15) for mixing my own sets."""
    return phrase_marks() or bool(CONFIG.get("mix", {}).get("grids", True))


# A song just swapped for another version, whose grid and transitions wait to be carried over (carry.py): once its M4A
# has been asked for (that replaces the file), and again if the PC didn't answer.
_CARRY = ("(t.carry IS NOT NULL AND (t.quality_tried_at IS NOT NULL OR NOT t.id IN " + db.KEEPERS + ")"
          " AND (t.grid_checked_at IS NULL OR t.grid_checked_at < datetime('now', '-15 minutes')))")


def _grid_due(phrase: bool) -> str:
    """Songs whose grid is to be worked out (again): never done (a swap for another version clears it), an older
    version of ours, or one to be carried over from the version it had."""
    return ("((t.grid_checked_at IS NULL AND t.carry IS NULL)"
            f" OR (t.grid IS NOT NULL AND coalesce(json_extract(t.grid, '$.v'), 1) < {GRID_VERSION})"
            " OR " + _CARRY
            + (" OR t.grid_checked_at < t.rb_grid_at)" if phrase else
               # (our own grid, not phrases on Rekordbox's bars: those stored by the phrase marks are done again)
               " OR (t.grid IS NOT NULL AND json_extract(t.grid, '$.bpm') IS NULL))"))


def _grid_scope(phrase: bool, synced: list[int] = ()) -> str:
    """Which songs get grids: every playlist song for the phrase marks; else (§20.15) the songs in my own sets, then
    songs with Rekordbox's grid (ours beside it, to compare: mix.compare), and (2026-12-20) the songs synced to the
    laptop while rekordbox.xml's marks can be on our own grid ([grid] only_on_rekordbox off)."""
    if phrase:
        return "t.id IN (SELECT track_id FROM playlist_tracks)"
    g = CONFIG.get("grid", {})
    own = g.get("write_xml", True) and not g.get("only_on_rekordbox", False) and synced
    return ("(t.id IN (SELECT pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
            " WHERE p.kind = 'mix') OR t.rb_grid IS NOT NULL OR t.carry IS NOT NULL"
            + (f" OR t.id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id IN"
               f" ({','.join(str(int(i)) for i in synced)}))" if own else "") + ")")


def grids_waiting(lib) -> bool:
    """A song in one of my sets waiting for its beat grid (the PC is woken for it)."""
    if not grids_on():
        return False
    return lib.execute(
        "SELECT 1 FROM tracks t JOIN playlist_tracks pt ON pt.track_id = t.id JOIN playlists p ON p.id = pt.playlist_id"
        " WHERE p.kind = 'mix' AND t.file_path IS NOT NULL AND t.merged_into IS NULL AND " + _grid_due(phrase_marks())
        + " LIMIT 1").fetchone() is not None


def wake_for_grids(lib) -> None:
    if CFG["mode"] == "remote" and grids_waiting(lib) and not worker_connected(lib):
        db.log_event(lib, "pc_wake", reason="grids", problem=wake())


def grid_claim(lib) -> dict | None:
    """The next song without a beat grid (songs in my own sets first, then synced playlists'): the PC works it out
    from the Pi's own copy of the audio, so no YouTube download is involved."""
    from . import sync

    db.set_setting(lib, "worker_seen", time.time(), log=False)
    if not grids_on():
        return None
    phrase = phrase_marks()
    synced = [p["id"] for p in lib.execute("SELECT id FROM playlists").fetchall() if sync.is_on(lib, p["id"])] or [-1]
    with lib:
        w = lib.execute(
            "SELECT t.id, t.bpm, t.file_path, t.duration_s, t.rb_grid, t.carry IS NOT NULL AS carry,"
            " (SELECT pt.playlist_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
            "  WHERE pt.track_id = t.id ORDER BY p.kind = 'mix' DESC LIMIT 1) AS playlist_id,"
            " EXISTS (SELECT 1 FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
            "  WHERE pt.track_id = t.id AND p.kind = 'mix') AS in_mix,"
            f" EXISTS (SELECT 1 FROM playlist_tracks pt WHERE pt.track_id = t.id AND pt.playlist_id IN"
            f"  ({','.join('?' * len(synced))})) AS synced"
            " FROM tracks t WHERE t.file_path IS NOT NULL AND t.merged_into IS NULL"
            f" AND {_grid_scope(phrase, synced)} AND {_grid_due(phrase)}"
            " ORDER BY carry DESC, in_mix DESC, synced DESC, t.id LIMIT 1", synced).fetchone()
        if w is None:
            return None
        lib.execute("UPDATE tracks SET grid_checked_at = datetime('now') WHERE id = ?", (w["id"],))
    bpm = w["bpm"]
    if bpm and w["playlist_id"]:                     # read at the playlist's tempo: a half or 2:3 reading counts as
        from . import tempo                          # the tempo it really is (Love Again's 93.6 is 140.4)
        core = tempo.playlist_tempo(lib, w["playlist_id"])
        if core and core.get("center"):
            bpm = tempo.nearest(bpm, core["center"])
    item = {"track_id": w["id"], "audio": f"/audio/{w['id']}", "bpm": bpm}
    if w["carry"]:
        from . import carry
        if carry.claimed(lib, w["id"]):
            item["old_audio"] = f"/api/worker/carry/{w['id']}"
        else:                                        # (tried often enough: its grid is simply worked out afresh)
            carry.finish(lib, w["id"], None, None)
    rb = json.loads(w["rb_grid"]) if w["rb_grid"] else None
    from . import rekordbox
    if phrase and rekordbox.valid(rb, w["file_path"]):   # phrases on Rekordbox's bars (in our time: without its lead-in)
        item["rb"] = rekordbox.key(rb)
        item["downbeats"] = [round(t - rekordbox.shift_of(rb), 4) for t in rekordbox.downbeats(rb, w["duration_s"] or 0)]
    return item


def grid_receive(lib, track_id: int, grid: dict | None, stretches: list | None = None) -> None:
    """`stretches`: where the version it had before sits in this one (align.py), for a song just swapped."""
    from . import sync

    row = lib.execute("SELECT carry FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if row and row["carry"]:
        if stretches is None:
            return                                   # (a PC worker from before this: asked again in a few minutes)
        from . import carry
        carry.finish(lib, track_id, grid, stretches)
    else:
        with lib:
            lib.execute("UPDATE tracks SET grid = ? WHERE id = ?", (json.dumps(grid) if grid else None, track_id))
    db.log_event(lib, "track_grid", track_id=track_id,
                 **({k: grid[k] for k in ("bpm", "first_beat", "drop", "anchor_bar", "agreement") if k in grid} if grid else {}))
    from . import mix
    mix.true_bpm(lib, track_id)                      # the song's tempo is its grid's (Set to BPM's copies follow)
    if phrase_marks() or CONFIG.get("grid", {}).get("write_xml", True):
        sync.request()                               # rekordbox.xml gets its marks (they follow the grid, mix.grid_of)


def quality_waiting(lib) -> bool:
    """Whether a playlist track is due for its M4A (the app wakes the PC for it)."""
    return lib.execute(
        "SELECT 1 FROM tracks t WHERE t.video_id IS NOT NULL AND t.file_path IS NOT NULL"
        " AND " + _QUALITY_DUE + " LIMIT 1", (f"-{CONFIG['quality']['retry_hours']} hours",)).fetchone() is not None


def release(lib, wid: int, pause_s: float) -> bool:
    """The worker hands a claimed item back (YouTube refused it for now) and pauses; nothing is failed."""
    with lib:
        n = lib.execute("UPDATE work SET state = 'queued', claimed_at = NULL, updated_at = datetime('now')"
                        " WHERE id = ? AND state = 'claimed'", (wid,)).rowcount
    if n:
        until = max(time.time() + max(0.0, pause_s), float(db.get_setting(lib, "worker_paused_until", 0) or 0))
        db.set_setting(lib, "worker_paused_until", until, log=False)   # (a PIA refusal never shortens home's pause)
        db.log_event(lib, "work_released", work_id=wid, pause_s=pause_s)
    return bool(n)


def receive_file(lib, wid: int, kind: str, body: bytes, ext: str = "") -> bool:
    """Store an uploaded file for a claimed item. False if the item isn't wanted any more."""
    w = lib.execute("SELECT * FROM work WHERE id = ? AND state = 'claimed'", (wid,)).fetchone()
    if w is None:
        return False
    from .config import relative
    from .sets import file_key

    if kind == "audio":
        ext = ext if ext.startswith(".") and ext[1:].isalnum() and len(ext) <= 6 else ".audio"
        dest, col = path("cache") / f"{file_key(w['video_id'])}{ext}", "file_path"
    elif kind == "art":
        dest, col = path("cache") / "art" / f"{file_key(w['video_id'])}.jpg", "art_path"
    else:
        dest, col = path("data") / "work" / f"{wid}.npz", "embedding_path"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    with lib:
        lib.execute(f"UPDATE work SET {col} = ?, updated_at = datetime('now') WHERE id = ?", (relative(dest), wid))
    return True


def finish(lib, wid: int, meta: dict | None = None, error: str | None = None) -> bool:
    """Mark a claimed item done (all files in) or failed. False if it isn't wanted any more."""
    w = lib.execute("SELECT * FROM work WHERE id = ? AND state = 'claimed'", (wid,)).fetchone()
    if w is None:
        return False
    if error is None and not (w["file_path"] and w["embedding_path"]):
        raise ValueError("audio and fingerprint must be sent before done")
    with lib:
        lib.execute("UPDATE work SET state = ?, result = ?, error = ?, updated_at = datetime('now') WHERE id = ?",
                    ("failed" if error is not None else "done", json.dumps(meta or {}), error, wid))
    if error is None and (meta or {}).get("lane") == "home" and youtube_paused():
        db.set_setting(lib, "worker_paused_until", 0, log=False)   # home's downloads work again: so do the app's
        db.log_event(lib, "youtube_unpaused", work_id=wid)
    return True


def _discard(lib, w) -> None:
    """Cancel an item and delete whatever was uploaded for it."""
    for col in ("file_path", "art_path", "embedding_path"):
        if w[col]:
            resolve(w[col]).unlink(missing_ok=True)
    with lib:
        lib.execute("UPDATE work SET state = 'cancelled', updated_at = datetime('now') WHERE id = ?", (w["id"],))


def drop_unfinished(lib) -> int:
    """At start-up: nobody is waiting for items queued before a restart (their jobs start again and queue anew)."""
    rows = lib.execute("SELECT * FROM work WHERE state IN ('queued', 'claimed', 'done', 'failed')").fetchall()
    for w in rows:
        _discard(lib, w)
    return len(rows)


def status(lib) -> dict:
    counts = dict(lib.execute("SELECT state, count(*) FROM work WHERE state IN ('queued', 'claimed')"
                              " GROUP BY state").fetchall())
    return {"mode": CFG["mode"], "connected": worker_connected(lib), "queued": counts.get("queued", 0),
            "working": counts.get("claimed", 0), "wake_entity": WAKE.get("entity"),
            "wake_problem": WAKE.get("problem")}
