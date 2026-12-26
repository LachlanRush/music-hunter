"""Shazam for the gaps in DJ sets — SPEC.md §20.17 (2026-12-22, thread #106).

A tracklist leaves gaps: IDs, songs marked unreleased (with or without a title), songs not on YouTube Music. Shazam can
name some of them (a song that came out after the set, one the commenter didn't know). Through `shazamio`, an
unofficial client of Shazam's own recognition (free, no key; may break if Shazam changes it).

- **Which sets**: every saved DJ set first, then every suggested set that fits a set folder (shown or not, under
  [set_suggest] min_found too), best-fitting first — the same order the Pi searches them in (set_suggest.check_one).
- **Which lines**: timed lines with no song found: IDs, unreleased (with or without a title), not on YouTube Music.
  Untimed lines are left out (no stretch of the set to listen to).
- **Clips**: `clips` short clips (`clip_s`, Shazam's own 12 s window) inside each gap's stretch of the set, away from
  its edges (`edge_s`: where the songs either side are mixed in). Kept on the Pi (data/shazam/, 16 kHz mono Opus,
  ~50 KB each) while the gap is unmatched, so the monthly check (`recheck_days`) needs no download.
- **Audio**: a saved set's audio and a downloaded preview are on the Pi: it cuts the clips itself. Other sets are
  downloaded by the PC (paced as any download, at most `sets_per_day`), which cuts the clips, sends them back and
  deletes the audio. A set wanted for a preview waits for its preview instead of being downloaded twice.
- **Recognition**: on the PC worker (`/api/worker/shazam/…`), one request every `request_gap_s` at most
  `requests_per_day`; Shazam answers 429 to bursts (2026-12-22: after ~13 requests a few seconds apart, for ~10 min),
  so a 429 pauses it (`blocked_pause_minutes`). The middle clip first; a gap stops once a song has `min_agree` clips,
  or after two clips with nothing (not in a stretch longer than a song). Clips that named songs without settling the gap
  get follow-ups `follow_s` either side of them (thread #132: Shazam called 10:55 of Bryson Hill – I Want You "De
  Barrio"), cut by the Pi from the set's audio, or by the PC while it has a downloaded set.
- **A match**: the song most clips agree on, with at least `min_agree` clips (counted across checks, so one clip now
  and one next month add up), or one clip when it confirms the line's own text, or is by the artist of a line
  with no title ("Unreleased - Bryson Hill"). A match that is the song played just before or after (a mix running into the clip) doesn't count. The song is then
  looked for on YouTube Music (as a tracklist line is: sets.find_song); found, it counts as found: in a suggestion it
  raises the share on YouTube Music and feeds Liked songs' Find music (djsets.py); in a saved set it is downloaded and
  checked by sound like any other song. A match not on YouTube Music is looked for again each `recheck_days`.
"""

import base64
import json
from urllib.parse import quote, unquote
import subprocess
import threading
import time
from pathlib import Path

from . import db, names
from .config import CONFIG, path, relative, resolve

CFG = CONFIG.get("shazam", {})


def enabled() -> bool:
    return bool(CFG.get("enabled"))


# --- where the clips go -------------------------------------------------------------------------

def clip_starts(at: float, end: float, n: int | None = None) -> list[float]:
    """Where the clips of a gap start, middle first: up to `n` (default `clips`) clips spread over the gap's stretch,
    `edge_s` in from either end (where the songs either side are mixed in); a short stretch gets two clips closer to
    its edges, a very short one a single clip in the middle; none if shorter than a clip."""
    n = n or CFG.get("clips", 3)
    clip, edge, tight = CFG.get("clip_s", 12), CFG.get("edge_s", 20), CFG.get("tight_edge_s", 4)
    length = end - at
    if length < clip:
        return []
    k = min(n, int((length - 2 * edge) // clip))
    if k < 2:
        edge, k = tight, min(2, int((length - 2 * tight) // clip))
    if k < 2:
        return [round(at + (length - clip) / 2, 1)]
    lo, hi = at + edge, end - edge
    step = (hi - lo) / k
    starts = [round(lo + step * (j + 0.5) - clip / 2, 1) for j in range(k)]
    mid = len(starts) // 2
    return [starts[mid]] + starts[:mid] + starts[mid + 1:]


def line_artist(raw: str | None) -> str | None:
    """The artist a line names when it names no title ("9:25 - Unreleased - Bryson Hill", "Clouds - ID"): a clip heard
    as a song by them is taken on its own (thread #132)."""
    from .sets import _is_unknown, parse_line

    p = parse_line(raw or "")
    if p is None or not p.is_id:
        return None
    return next((x for x in (p.artist, p.title) if x and not _is_unknown(x)), None)


def is_long(at: float, end: float | None) -> bool:
    """A stretch longer than a song: its clips may be in different songs, so all are heard, not only two."""
    return bool(end) and end - at > CONFIG["sets"]["default_song_s"]


def follow_starts(at: float, end: float, answers: list[dict], near: list, heard: list[float]) -> list[float]:
    """Where to listen next when the clips don't settle a gap: `follow_s` before and after each clip that named a song
    (not one of the songs either side), inside the stretch, at most `follow_max` beyond the gap's first clips. A song
    clipped once is heard again close by; a clip Shazam got wrong often has the right song next to it (thread #132,
    2026-12-24)."""
    step, clip = CFG.get("follow_s", 25), CFG.get("clip_s", 12)
    left = CFG.get("clips", 3) + CFG.get("follow_max", 4) - len(set(heard))
    sides, out = _sides(near), []
    for m in answers:
        if not m.get("t") or m.get("f") or _is_side(m, sides):
            continue
        for st in (round(m["start"] - step, 1), round(m["start"] + step, 1)):
            if at <= st <= end - clip and all(abs(st - x) >= clip / 2 for x in [*heard, *out]):
                out.append(st)
    return out[:max(0, left)]


def _folder(key: str) -> Path:
    from .sets import file_key
    return path("data") / "shazam" / file_key(key)


def _clip_file(key: str, at: int, start: float) -> Path:
    return _folder(key) / f"{at}-{int(round(start * 10))}.ogg"


def cut(src: Path, start: float, dest: Path) -> None:
    """One clip of a set's audio: `clip_s` seconds from `start`, 16 kHz mono Opus (what Shazam listens at)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-i", str(src), "-t", str(CFG.get("clip_s", 12)),
                    "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", CFG.get("clip_bitrate", "32k"), str(dest)],
                   check=True, capture_output=True, timeout=120)


def _drop_clips(clips: list) -> None:
    for c in clips or []:
        if c.get("file"):
            resolve(c["file"]).unlink(missing_ok=True)


# --- which sets and which lines -----------------------------------------------------------------

def _window_ends(starts: list[float | None], duration: float | None) -> list[float | None]:
    out = []
    for i, s in enumerate(starts):
        if s is None:
            out.append(None)
            continue
        nxt = next((x for x in starts[i + 1:] if x is not None and x > s), None)
        end = nxt if nxt is not None else s + CONFIG["sets"]["default_song_s"]
        out.append(min(end, duration) if duration else end)
    return out


def _near(names_: list[tuple[str, str] | None], i: int) -> list[list[str]]:
    """The songs either side of line i (a mix running into a clip is Shazam'd as them)."""
    out = []
    for j in (i - 1, i + 1):
        if 0 <= j < len(names_) and names_[j]:
            out.append(list(names_[j]))
    return out


def saved_gaps(lib, playlist_id: int) -> list[dict]:
    """A saved set's gaps: {at, end_s, raw, near, text}."""
    from .sets import NOT_ON_YTM

    s = lib.execute("SELECT duration_s FROM sets WHERE playlist_id = ?", (playlist_id,)).fetchone()
    rows = lib.execute("SELECT l.*, t.artist AS fa, t.title AS ft FROM set_lines l LEFT JOIN tracks t"
                       " ON t.id = l.track_id AND l.status = 'found' WHERE l.playlist_id = ? ORDER BY l.position",
                       (playlist_id,)).fetchall()
    starts = [r["start_s"] if not r["estimated"] else None for r in rows]
    ends = _window_ends(starts, s and s["duration_s"])
    known = [(r["fa"], r["ft"]) if r["fa"] else ((r["artist"], r["title"]) if r["artist"] and r["title"] else None)
             for r in rows]
    out, seen = [], set()
    for i, r in enumerate(rows):
        gap = r["status"] == "id" or (r["status"] == "not_found" and (r["reason"] or "").startswith(NOT_ON_YTM))
        if not gap or starts[i] is None or int(starts[i]) in seen:
            continue
        seen.add(int(starts[i]))
        out.append({"at": int(starts[i]), "end_s": ends[i], "raw": r["raw"], "near": _near(known, i),
                    "text": [r["artist"], r["title"]] if r["artist"] and r["title"] else None})
    return out


def _pending(lib, playlist_id: int) -> set[int]:
    """The times of a saved set's lines its job is still looking for: gaps there are kept until it's done."""
    return {int(r[0]) for r in lib.execute("SELECT start_s FROM set_lines WHERE playlist_id = ? AND status = 'pending'"
                                           " AND start_s IS NOT NULL AND estimated = 0", (playlist_id,))}


def candidate_gaps(r) -> list[dict]:
    """A checked suggestion's gaps (lines with nothing found on YouTube Music)."""
    ls = json.loads(r["lines"] or "[]")
    hits = json.loads(r["checked"] or "null")
    if not isinstance(hits, list) or len(hits) != len(ls):
        return []
    starts = [ln.get("start_s") for ln in ls]
    ends = _window_ends(starts, r["duration_s"])
    known = [(h["a"], h["t"]) if h else ((ln.get("artist"), ln.get("title")) if ln.get("artist") and ln.get("title")
                                         and not ln.get("is_id") else None) for ln, h in zip(ls, hits)]
    out, seen = [], set()
    for i, (ln, h) in enumerate(zip(ls, hits)):
        if h or starts[i] is None or int(starts[i]) in seen:
            continue
        seen.add(int(starts[i]))
        out.append({"at": int(starts[i]), "end_s": ends[i], "raw": ln.get("raw"), "near": _near(known, i),
                    "text": [ln["artist"], ln["title"]] if ln.get("artist") and ln.get("title") and not ln.get("is_id")
                    else None})
    return out


def targets(lib) -> list[dict]:
    """Every set to listen to, best first: saved DJ sets, then suggestions that fit a set folder (any share found)."""
    from . import set_suggest

    out = []
    for r in lib.execute("SELECT s.playlist_id, s.key, s.track_id FROM sets s ORDER BY s.playlist_id DESC"):
        out.append({"key": r["key"], "playlist_id": r["playlist_id"], "audio": set_suggest._preview_file(lib, r["track_id"]),
                    "gaps": saved_gaps(lib, r["playlist_id"]), "pending": _pending(lib, r["playlist_id"])})
    saved = {t["key"] for t in out}
    ks = [set_suggest.known(lib, f) for (f,) in lib.execute("SELECT id FROM folders WHERE tab = 'sets' ORDER BY id")]
    ranked = []
    for r in lib.execute("SELECT * FROM set_candidates WHERE state = 'read' AND checked IS NOT NULL"):
        if r["video_id"] in saved:
            continue
        ls = json.loads(r["lines"] or "[]")
        best = None
        for k in ks:
            parts = set_suggest.score(k, ls)
            if set_suggest.shown(parts):
                key = (set_suggest.value(parts, r["found"], len(ls)), parts["artists"])
                best = key if best is None or key > best else best
        if best is not None:
            ranked.append((best, r))
    ranked.sort(key=lambda x: (-x[0][0], -x[0][1], x[1]["video_id"]))
    for _, r in ranked:
        out.append({"key": r["video_id"], "candidate": True, "audio": set_suggest._preview_file(lib, r["preview_track_id"]),
                    "preview_failed": bool(r["preview_error"]), "gaps": candidate_gaps(r)})
    return out


# --- planning (on the Pi) -----------------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _day_count(lib, what: str) -> int:
    v = db.get_setting(lib, f"shazam_{what}") or {}
    return int(v.get("n", 0)) if v.get("day") == time.strftime("%Y-%m-%d", time.gmtime()) else 0


def _count(lib, what: str, n: int) -> None:
    db.set_setting(lib, f"shazam_{what}", {"day": time.strftime("%Y-%m-%d", time.gmtime()),
                                           "n": _day_count(lib, what) + n}, log=False)


def plan(lib) -> dict:
    """Bring the gaps up to date: new gaps recorded, clips cut where the set's audio is on the Pi (else its download
    queued), unmatched gaps due their monthly check made ready, matches applied. Returns counts."""
    from . import set_suggest

    if not enabled():
        return {}
    counts = {"sets": 0, "gaps": 0, "cut": 0, "downloads": 0, "due": 0}
    wanted = set()
    try:
        wanted = set(set_suggest.wanted_previews(lib))
    except Exception:  # noqa: BLE001 — previews are optional here
        pass
    ts = targets(lib)
    keys = set()
    for rank, t in enumerate(ts):
        keys.add(t["key"])
        gaps = [g for g in t["gaps"] if g["end_s"] and clip_starts(g["at"], g["end_s"])]
        have = {r["at"]: dict(r) for r in lib.execute("SELECT * FROM shazam_gaps WHERE key = ?", (t["key"],))}
        with lib:
            for g in gaps:
                old = have.get(g["at"])
                if old and old["state"] == "claimed":
                    continue                           # (being heard now: brought up to date on the next pass)
                if old and old["state"] != "matched" and old["end_s"] and abs(old["end_s"] - g["end_s"]) > 5:
                    # Its stretch changed (a line added after it, thread #132): the clips no longer fit it
                    _drop_clips(json.loads(old["clips"] or "[]"))
                    lib.execute("UPDATE shazam_gaps SET state = 'new', clips = NULL, matches = NULL WHERE key = ?"
                                " AND at = ?", (t["key"], g["at"]))
                    lib.execute("UPDATE shazam_sets SET tried_at = NULL WHERE key = ?", (t["key"],))
                if old:
                    lib.execute("UPDATE shazam_gaps SET end_s = ?, near = ?, text = ?, raw = ?, rank = ? WHERE key = ?"
                                " AND at = ?", (g["end_s"], json.dumps(g["near"]), json.dumps(g["text"]), g["raw"],
                                                rank, t["key"], g["at"]))
                else:
                    lib.execute("INSERT INTO shazam_gaps (key, at, end_s, raw, near, text, state, rank) VALUES"
                                " (?, ?, ?, ?, ?, ?, 'new', ?)", (t["key"], g["at"], g["end_s"], g["raw"],
                                                                  json.dumps(g["near"]), json.dumps(g["text"]), rank))
            ats = {g["at"] for g in gaps} | t.get("pending", set())
            for at, row in have.items():               # no longer a gap (found by its text since): its clips go
                if at not in ats and row["state"] != "matched":
                    _drop_clips(json.loads(row["clips"] or "[]"))
                    lib.execute("DELETE FROM shazam_gaps WHERE key = ? AND at = ?", (t["key"], at))
            lib.execute("UPDATE shazam_gaps SET state = 'ready' WHERE key = ? AND state = 'unmatched'"
                        " AND next_at <= ? AND clips IS NOT NULL", (t["key"], _now()))
            counts["due"] += lib.execute("SELECT changes()").fetchone()[0]
            lib.execute("UPDATE shazam_gaps SET state = 'new', clips = NULL WHERE key = ? AND state = 'unmatched'"
                        " AND next_at <= ? AND clips IS NULL", (t["key"], _now()))
        counts["sets"] += bool(gaps)
        counts["gaps"] += len(gaps)
        new = [dict(r) for r in lib.execute("SELECT * FROM shazam_gaps WHERE key = ? AND state = 'new'", (t["key"],))]
        if not new:
            continue
        if t["audio"]:                                 # the set's audio is here: the clips are cut on the Pi
            from . import priority
            src = resolve(t["audio"])
            for g in new:
                priority.yield_to_player()             # (ffmpeg on the Pi: the player first)
                kept = json.loads(g["clips"] or "[]")
                answers = json.loads(g["matches"] or "[]")
                # Clips and answers already: only the follow-ups round what was heard (follow_starts)
                starts = follow_starts(g["at"], g["end_s"], answers, json.loads(g["near"] or "[]"),
                                       [c["start"] for c in kept]) if kept else clip_starts(g["at"], g["end_s"])
                if not starts:
                    with lib:
                        lib.execute("UPDATE shazam_gaps SET state = 'unmatched' WHERE key = ? AND at = ?",
                                    (t["key"], g["at"]))
                    continue
                clips = []
                try:
                    for st in starts:
                        f = _clip_file(t["key"], g["at"], st)
                        cut(src, st, f)
                        clips.append({"start": st, "file": relative(f), **({"f": 1, "new": 1} if kept else {})})
                except (subprocess.SubprocessError, OSError) as e:
                    db.log_event(lib, "shazam_cut_failed", key=t["key"], at=g["at"], error=str(e)[:200])
                    _drop_clips(clips)
                    break
                with lib:
                    lib.execute("UPDATE shazam_gaps SET clips = ?, state = 'ready' WHERE key = ? AND at = ?",
                                (json.dumps(kept + clips), t["key"], g["at"]))
                counts["cut"] += 1
            continue
        with lib:                                      # its audio went before the follow-ups were cut: next month
            lib.execute("UPDATE shazam_gaps SET state = 'unmatched' WHERE key = ? AND state = 'new'"
                        " AND clips IS NOT NULL", (t["key"],))
        if t.get("candidate") and t["key"] in wanted and not t.get("preview_failed"):
            continue                                   # its preview is on its way: clipped from that, not downloaded
        else:
            was = lib.execute("SELECT state FROM shazam_sets WHERE key = ?", (t["key"],)).fetchone()
            with lib:
                lib.execute("INSERT INTO shazam_sets (key, state, rank) VALUES (?, 'queued', ?) ON CONFLICT(key)"
                            " DO UPDATE SET rank = excluded.rank, state = CASE WHEN state IN ('done', 'failed')"
                            " AND (tried_at IS NULL OR tried_at <= ?) THEN 'queued' ELSE state END",
                            (t["key"], rank, _retry_before()))
            now = lib.execute("SELECT state FROM shazam_sets WHERE key = ?", (t["key"],)).fetchone()
            counts["downloads"] += now["state"] == "queued" and (was is None or was["state"] != "queued")
    # Sets no longer around (deleted, dismissed): their gaps and clips go
    for (key,) in lib.execute("SELECT DISTINCT key FROM shazam_gaps").fetchall():
        if key not in keys and not lib.execute("SELECT 1 FROM set_candidates WHERE video_id = ? AND state IN"
                                               " ('read', 'added')", (key,)).fetchone():
            forget(lib, key)
    with lib:
        lib.execute("DELETE FROM shazam_sets WHERE state = 'queued' AND key NOT IN (SELECT key FROM shazam_gaps"
                    " WHERE state = 'new')")
    apply(lib)
    return counts


def _retry_before() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - CFG.get("recheck_days", 30) * 86400))


def forget(lib, key: str) -> None:
    """A set gone (deleted, dismissed): its gaps and clips go."""
    for r in lib.execute("SELECT clips FROM shazam_gaps WHERE key = ?", (key,)).fetchall():
        _drop_clips(json.loads(r["clips"] or "[]"))
    with lib:
        lib.execute("DELETE FROM shazam_gaps WHERE key = ?", (key,))
        lib.execute("DELETE FROM shazam_sets WHERE key = ?", (key,))


def waiting(lib) -> bool:
    """Work for the PC: gaps ready to be Shazam'd, or a set to download for its clips (within today's limits)."""
    if not enabled() or _paused(lib) or _day_count(lib, "requests") >= CFG.get("requests_per_day", 600):
        return False
    if lib.execute("SELECT 1 FROM shazam_gaps WHERE state = 'ready' LIMIT 1").fetchone():
        return True
    return _day_count(lib, "downloads") < CFG.get("sets_per_day", 20) and \
        lib.execute("SELECT 1 FROM shazam_sets WHERE state = 'queued' LIMIT 1").fetchone() is not None


def _paused(lib) -> bool:
    return float(db.get_setting(lib, "shazam_paused_until", 0) or 0) > time.time()


# --- in the background on the Pi --------------------------------------------------------------

_PLAN = {"thread": None, "again": False}
_LOCAL = {"thread": None}


def run_plan() -> None:
    """plan() in a background thread (cutting clips takes a while the first time), then the PC woken if it has work,
    or (local mode) the work done here."""
    if not enabled():
        return
    t = _PLAN["thread"]
    if t is not None and t.is_alive():
        _PLAN["again"] = True
        return

    def loop():
        from . import analysis, priority

        lib = db.connect_library()
        try:
            while True:
                _PLAN["again"] = False
                priority.yield_to_player()
                counts = plan(lib)
                if counts.get("cut") or counts.get("downloads") or counts.get("due"):
                    db.log_event(lib, "shazam_planned", **counts)
                if not _PLAN["again"]:
                    break
            if waiting(lib):
                if CONFIG["worker"]["mode"] == "remote":
                    if not analysis.worker_connected(lib):
                        db.log_event(lib, "pc_wake", reason="shazam", problem=analysis.wake())
                else:
                    run_local()
        except Exception as e:  # noqa: BLE001 — the next maintenance pass tries again
            db.log_event(lib, "shazam_plan_failed", error=str(e)[:200])
        finally:
            lib.close()
    _PLAN["thread"] = threading.Thread(target=loop, daemon=True, name="shazam-plan")
    _PLAN["thread"].start()


def run_local() -> None:
    """Local mode (no PC worker): the waiting work done here, in a background thread."""
    t = _LOCAL["thread"]
    if t is not None and t.is_alive():
        return

    def loop():
        lib = db.connect_library()
        try:
            while (item := claim(lib)) is not None:
                body = do(item, lambda url: clip_ok(unquote(url.split("file=", 1)[1])).read_bytes(), path("cache") / "shazam")
                receive(lib, item, body)
                if body.get("blocked"):
                    break
        except Exception as e:  # noqa: BLE001
            db.log_event(lib, "shazam_failed", error=str(e)[:200])
        finally:
            lib.close()
    _LOCAL["thread"] = threading.Thread(target=loop, daemon=True, name="shazam-local")
    _LOCAL["thread"].start()


# --- the work: claimed by the PC worker ---------------------------------------------------------

def claim(lib) -> dict | None:
    """The next piece of work: one set's ready gaps (clips on the Pi), else one set to download for its clips."""
    if not enabled() or _paused(lib):
        return None
    left = CFG.get("requests_per_day", 600) - _day_count(lib, "requests")
    if left <= 0:
        return None
    stale = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - CFG.get("claim_timeout_minutes", 60) * 60))
    with lib:
        lib.execute("UPDATE shazam_gaps SET state = CASE WHEN clips IS NULL THEN 'new' ELSE 'ready' END"
                    " WHERE state = 'claimed' AND claimed_at < ?", (stale,))
        lib.execute("UPDATE shazam_sets SET state = 'queued' WHERE state = 'claimed' AND claimed_at < ?", (stale,))
    r = lib.execute("SELECT key FROM shazam_gaps WHERE state = 'ready' ORDER BY rank, key LIMIT 1").fetchone()
    if r:
        key = r["key"]
        gaps = [dict(g) for g in lib.execute("SELECT * FROM shazam_gaps WHERE key = ? AND state = 'ready' ORDER BY at",
                                             (key,))]
        with lib:
            lib.execute("UPDATE shazam_gaps SET state = 'claimed', claimed_at = ? WHERE key = ? AND state = 'ready'",
                        (_now(), key))
        return {"kind": "recognise", "key": key, "max_requests": left, "gaps": [
            {**_about(g), "clips": [{"start": c["start"], "f": c.get("f"),
                                     "url": "/api/worker/shazam/clip?file=" + quote(c["file"])}
                                    for c in _to_hear(g)]} for g in gaps]}
    if _day_count(lib, "downloads") >= CFG.get("sets_per_day", 20):
        return None
    s = lib.execute("SELECT key FROM shazam_sets WHERE state = 'queued' ORDER BY rank, key LIMIT 1").fetchone()
    if s is None:
        return None
    key = s["key"]
    gaps = [dict(g) for g in lib.execute("SELECT * FROM shazam_gaps WHERE key = ? AND state = 'new' ORDER BY at",
                                         (key,))]
    with lib:
        lib.execute("UPDATE shazam_sets SET state = 'claimed', claimed_at = ?, tried_at = ? WHERE key = ?",
                    (_now(), _now(), key))
        lib.execute("UPDATE shazam_gaps SET state = 'claimed', claimed_at = ? WHERE key = ? AND state = 'new'",
                    (_now(), key))
    _count(lib, "downloads", 1)
    return {"kind": "download", "key": key, "max_requests": left,
            "gaps": [{**_about(g), "starts": clip_starts(g["at"], g["end_s"])} for g in gaps]}


def _to_hear(g: dict) -> list[dict]:
    """A gap's clips to hear: those not heard yet ("new": follow-ups), else all of them (the monthly check)."""
    clips = json.loads(g["clips"] or "[]")
    return [c for c in clips if c.get("new")] or clips


def _about(g: dict) -> dict:
    """What the worker needs to know to stop early: its stretch, the songs either side, the line's own text (or only
    its artist), earlier answers."""
    return {"at": g["at"], "end_s": g["end_s"], "artist": line_artist(g["raw"]), "near": json.loads(g["near"] or "[]"), "text": json.loads(g["text"] or "null"),
            "before": [m for m in json.loads(g["matches"] or "[]") if m.get("t")]}


def _next_check() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + CFG.get("recheck_days", 30) * 86400))


def _audio(lib, key: str) -> str | None:
    """A set's audio file if it's here: a saved set's, or a suggestion's preview."""
    from . import set_suggest

    r = lib.execute("SELECT track_id FROM sets WHERE key = ? UNION ALL SELECT preview_track_id FROM set_candidates"
                    " WHERE video_id = ? AND preview_track_id IS NOT NULL LIMIT 1", (key, key)).fetchone()
    return set_suggest._preview_file(lib, r[0]) if r and r[0] else None


def redecide(lib) -> dict:
    """Once (thread #132, 2026-12-26): gaps heard before the line's artist counted, all clips of a long stretch were
    heard and follow-ups were cut are judged again from what Shazam already answered. Settled ones are matched now;
    those with clips never heard, or worth a follow-up with their audio here, are heard next."""
    if not enabled() or db.get_setting(lib, "shazam_redecided"):
        return {}
    n = {"matched": 0, "again": 0}
    for row in [dict(r) for r in lib.execute("SELECT * FROM shazam_gaps WHERE state = 'unmatched'")]:
        answers, near = json.loads(row["matches"] or "[]"), json.loads(row["near"] or "[]")
        clips = json.loads(row["clips"] or "[]")
        result = decide(answers, near, json.loads(row["text"] or "null"), line_artist(row["raw"]))
        if result:
            _drop_clips(clips)
            with lib:
                lib.execute("UPDATE shazam_gaps SET state = 'matched', result = ?, clips = NULL, yt = NULL, yt_at = NULL"
                            " WHERE key = ? AND at = ?", (json.dumps(result), row["key"], row["at"]))
            db.log_event(lib, "shazam_matched", key=row["key"], at=row["at"], artist=result["a"], title=result["t"],
                         clips=result["n"], line=row["raw"])
            n["matched"] += 1
            continue
        if not clips or not row["end_s"]:
            continue
        heard = {a["start"] for a in answers}
        unheard = [c for c in clips if c["start"] not in heard]
        if unheard and is_long(row["at"], row["end_s"]):
            for c in unheard:
                c["new"] = 1
            state = "ready"
        elif _audio(lib, row["key"]) and follow_starts(row["at"], row["end_s"], answers, near,
                                                       [c["start"] for c in clips]):
            state = "new"
        else:
            continue
        with lib:
            lib.execute("UPDATE shazam_gaps SET state = ?, clips = ? WHERE key = ? AND at = ?",
                        (state, json.dumps(clips), row["key"], row["at"]))
        n["again"] += 1
    db.set_setting(lib, "shazam_redecided", True, log=False)
    db.log_event(lib, "shazam_redecided", **n)
    return n


def clip_ok(rel: str) -> Path | None:
    """A clip file the worker may fetch (only under data/shazam/)."""
    f = resolve(rel).resolve()
    root = (path("data") / "shazam").resolve()
    return f if root in f.parents and f.is_file() else None


def receive(lib, item: dict, body: dict) -> dict:
    """What the worker heard. Each gap's answers are added to what it heard before; a gap with a match is applied,
    one without keeps its clips for the monthly check."""
    key = item.get("key")
    if body.get("requests"):
        _count(lib, "requests", int(body["requests"]))
    if body.get("blocked"):                            # Shazam answered 429: paused, the rest tried later
        db.set_setting(lib, "shazam_paused_until", time.time() + CFG.get("blocked_pause_minutes", 30) * 60, log=False)
    if item.get("kind") == "download":
        if body.get("error"):
            with lib:
                lib.execute("UPDATE shazam_gaps SET state = 'new' WHERE key = ? AND state = 'claimed'", (key,))
                lib.execute("UPDATE shazam_sets SET state = ?, error = ? WHERE key = ?",
                            ("queued" if body.get("retry") else "failed", body["error"][:300], key))
            db.log_event(lib, "shazam_download_failed", key=key, error=body["error"][:200])
            return {"matched": 0}
        with lib:
            lib.execute("UPDATE shazam_sets SET state = 'done', error = NULL WHERE key = ?", (key,))
    with lib:                                          # clips gone from the Pi: cut (or downloaded) again
        for at in body.get("missing") or []:
            lib.execute("UPDATE shazam_gaps SET state = 'new', clips = NULL WHERE key = ? AND at = ?", (key, at))
    matched, heard, follow, said = 0, 0, False, []
    for g in body.get("gaps") or []:
        row = lib.execute("SELECT * FROM shazam_gaps WHERE key = ? AND at = ?", (key, g["at"])).fetchone()
        if row is None:
            continue
        row = dict(row)
        clips = json.loads(row["clips"] or "[]")
        for c in g.get("clips") or []:                 # cut on the PC (a downloaded set): kept here
            f = _clip_file(key, row["at"], c["start"])
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(base64.b64decode(c["data"]))
            clips = [x for x in clips if x["start"] != c["start"]] + [
                {"start": c["start"], "file": relative(f), **({"f": 1} if c.get("f") else {})}]
        tries = g.get("tries") or []
        now = {t["start"] for t in tries}
        for c in clips:
            if c["start"] in now:
                c.pop("new", None)
        second = {c["start"] for c in clips if c.get("f")}
        heard += len(tries)
        answers = json.loads(row["matches"] or "[]") + [
            {"start": t["start"], "at": _now(), **({"f": 1} if t["start"] in second else {}), **({x: t["match"].get(x) for x in ("k", "a", "t", "isrc", "offset", "skew")}
                                                   if t.get("match") else {})} for t in tries]
        if not tries:                                  # (not heard: the day's requests ran out, or Shazam paused us)
            state = "ready" if clips else "new"
            with lib:
                lib.execute("UPDATE shazam_gaps SET state = ?, clips = ? WHERE key = ? AND at = ?",
                            (state, json.dumps(clips) if clips else None, key, row["at"]))
            continue
        said += [[row["at"], t["start"], f"{t['match'].get('a')} – {t['match'].get('t')}" if t.get("match") else None]
                 for t in tries]
        near = json.loads(row["near"] or "[]")
        result = decide(answers, near, json.loads(row["text"] or "null"), line_artist(row["raw"]))
        if result:
            _drop_clips(clips)
            with lib:
                lib.execute("UPDATE shazam_gaps SET state = 'matched', matches = ?, result = ?, clips = NULL,"
                            " tries = tries + 1, tried_at = ?, yt = NULL, yt_at = NULL WHERE key = ? AND at = ?",
                            (json.dumps(answers), json.dumps(result), _now(), key, row["at"]))
            matched += 1
            db.log_event(lib, "shazam_matched", key=key, at=row["at"], artist=result["a"], title=result["t"],
                         clips=result["n"], line=row["raw"])
        else:
            nxt = _next_check()
            # Something was heard but not settled, and the set's audio is here: more clips close by (plan cuts them)
            more = item.get("kind") == "recognise" and bool(clips) and _audio(lib, key) is not None and bool(
                follow_starts(row["at"], row["end_s"], answers, near, [c["start"] for c in clips]))
            follow = follow or more
            with lib:
                lib.execute("UPDATE shazam_gaps SET state = ?, matches = ?, clips = ?, tries = tries + 1,"
                            " tried_at = ?, next_at = ? WHERE key = ? AND at = ?",
                            ("new" if more else "unmatched", json.dumps(answers), json.dumps(clips) if clips else None,
                             _now(), nxt, key, row["at"]))
    with lib:                                          # gaps the worker didn't get to: ready (or new) again
        lib.execute("UPDATE shazam_gaps SET state = CASE WHEN clips IS NULL THEN 'new' ELSE 'ready' END"
                    " WHERE key = ? AND state = 'claimed'", (key,))
    db.log_event(lib, "shazam_heard", key=key, what=item.get("kind"), clips=heard, matched=matched,
                 requests=body.get("requests"), blocked=bool(body.get("blocked")), said=said)
    if matched:
        apply_soon()
    if follow:
        run_plan()
    return {"matched": matched}


def _consistent(a: dict, b: dict) -> bool:
    """Two clips heard as the same song agree only if the later one is further into the song, by no more than the set
    moved on (allowing the DJ's speed, `max_rate_change`), and Shazam heard both at the same speed (time skew within
    `skew_slack`). Not exactly as far: Shazam often knows the edit while the DJ plays a longer version, so repeated
    sections match the edit's — 2026-12-22, Sam Alfred – Paradise City: Bryson Hill – I Want You, three clips 73 s apart
    61 s apart in the song; The Trip – Make Me Wanna 150 s apart, 40 s in the song. A wrong match can go backwards
    (DART & NewTone – Feel The Pressure heard twice as Jeff Mills – Late Night, 85 s back)."""
    if a.get("offset") is None or b.get("offset") is None or a["start"] == b["start"]:
        return False
    if a["start"] > b["start"]:
        a, b = b, a
    gap, moved = b["start"] - a["start"], b["offset"] - a["offset"]
    slack = CFG.get("offset_slack_s", 3)
    # A follow-up is close by, so the song must really have moved on: a loop two songs share stays put (thread #132)
    if (a.get("f") or b.get("f")) and gap <= 2 * CFG.get("follow_s", 25) and moved < 0.5 * gap:
        return False
    skews = [x["skew"] for x in (a, b) if isinstance(x.get("skew"), (int, float))]
    if len(skews) == 2 and abs(skews[0] - skews[1]) > CFG.get("skew_slack", 0.03):
        return False
    return -slack <= moved <= (1 + CFG.get("max_rate_change", 0.3)) * gap + slack


def _sides(near: list) -> list:
    return [x for x in (names.song(a or "", t or "") for a, t in near) if x.artists and x.title]


def _is_side(m: dict, sides: list) -> bool:
    s = names.song(m.get("a") or "", m["t"])
    return any(s.same_song(x) or s.near_song(x) for x in sides)


def decide(answers: list[dict], near: list, text: list | None, artist: str | None = None) -> dict | None:
    """The song the clips agree on, or None: `min_agree` clips heard as the same song at consistent places in it, or one
    clip when the line's own text names that song, or names only an artist (`artist`, line_artist) and the song is
    theirs. The song the line speaks for wins, then the one most clips agree on. Matches that are the songs either side
    (a mix running into the clip) don't count."""
    need, sides = CFG.get("min_agree", 2), _sides(near)
    line = [x for x in (names.song(a or "", t or "") for a, t in
                        ([(text[0], text[1]), (text[1], text[0])] if text else [])) if x.artists and x.title]
    theirs = names.split_artists(artist or "")
    tally: dict[str, list[dict]] = {}
    for m in answers:
        if m.get("t") and not _is_side(m, sides):
            s = names.song(m.get("a") or "", m["t"])
            tally.setdefault(m.get("k") or f"{names.fold(m.get('a') or '')}|{s.title}", []).append(m)
    best = None
    for ms in tally.values():
        # the most clips that agree with one of them (clips at the same place in the set, from a later check, too)
        n = max(len({x["start"] for x in ms if x is m or x["start"] == m["start"] or _consistent(m, x)}) for m in ms)
        s = names.song(ms[-1].get("a") or "", ms[-1]["t"])
        says_so = any(s.same_song(x) or s.near_song(x) for x in line) or bool(theirs & s.artists)
        if (n >= need or says_so) and (best is None or (says_so, n) > best[0]):
            best = ((says_so, n), ms[-1])
    if best is None:
        return None
    (_, n), m = best
    return {"k": m.get("k"), "a": m.get("a"), "t": m["t"], "isrc": m.get("isrc"), "n": n}


# --- applying a match ---------------------------------------------------------------------------

_APPLY = {"thread": None, "again": False}


def apply_soon() -> None:
    t = _APPLY["thread"]
    if t is not None and t.is_alive():
        _APPLY["again"] = True
        return

    def loop():
        lib = db.connect_library()
        try:
            while True:
                _APPLY["again"] = False
                apply(lib)
                if not _APPLY["again"]:
                    break
        except Exception as e:  # noqa: BLE001 — the next maintenance pass tries again
            db.log_event(lib, "shazam_apply_failed", error=str(e)[:200])
        finally:
            lib.close()
    _APPLY["thread"] = threading.Thread(target=loop, daemon=True, name="shazam-apply")
    _APPLY["thread"].start()


def apply(lib, yt=None) -> int:
    """Each match looked for on YouTube Music (once, then every `recheck_days` while not there), and written into its
    set: a suggestion's line counts as found; a saved set's line takes the song's name and is found and downloaded by
    the set's job. Returns how many lines changed."""
    from . import priority, sets

    due = _retry_before()
    changed = 0
    for row in [dict(r) for r in lib.execute("SELECT * FROM shazam_gaps WHERE state = 'matched'")]:
        res = json.loads(row["result"] or "{}")
        if not res.get("t"):
            continue
        hit = json.loads(row["yt"]) if row["yt"] else None
        if row["yt_at"] is None or (not hit and row["yt_at"] <= due):
            priority.yield_to_player()
            try:
                if yt is None:
                    from .sources import YouTubeMusic
                    yt = YouTubeMusic()
                item, _ = sets.find_song(yt, res.get("a") or "", res["t"])
            except Exception as e:  # noqa: BLE001 — tried again on the next pass
                db.log_event(lib, "shazam_search_failed", key=row["key"], error=str(e)[:200])
                continue
            hit = {"v": item.video_id, "a": item.artist, "t": item.title, "by": "shazam"} if item else {}
            with lib:
                lib.execute("UPDATE shazam_gaps SET yt = ?, yt_at = ? WHERE key = ? AND at = ?",
                            (json.dumps(hit), _now(), row["key"], row["at"]))
        changed += _write(lib, row["key"], row["at"], res, hit or None)
    return changed


def carry(lib, key: str) -> int:
    """A suggestion just added: the gaps Shazam named for it go into the new set's lines."""
    n = 0
    for row in lib.execute("SELECT * FROM shazam_gaps WHERE key = ? AND state = 'matched'", (key,)).fetchall():
        res = json.loads(row["result"] or "{}")
        if res.get("t"):
            n += _write(lib, key, row["at"], res, (json.loads(row["yt"]) if row["yt"] else None) or None,
                        enqueue=False)        # (add's own job finds them)
    return n


def _write(lib, key: str, at: int, res: dict, hit: dict | None, enqueue: bool = True) -> int:
    """A match into the suggestion and / or the saved set it belongs to. Returns lines changed."""
    from . import jobs
    from .sets import NOT_ON_YTM

    shz = {"a": res.get("a"), "t": res["t"], "isrc": res.get("isrc"), "n": res.get("n")}
    changed = 0
    c = lib.execute("SELECT * FROM set_candidates WHERE video_id = ?", (key,)).fetchone()
    if c and c["lines"]:
        ls, hits = json.loads(c["lines"]), json.loads(c["checked"] or "null")
        if isinstance(hits, list) and len(hits) == len(ls):
            i = next((j for j, ln in enumerate(ls) if ln.get("start_s") is not None and int(ln["start_s"]) == at
                      and (not hits[j] or hits[j].get("by") == "shazam")), None)
            if i is not None and (ls[i].get("shazam") != shz or (hit and hits[i] != hit)):
                ls[i]["shazam"] = shz
                if hit:
                    hits[i] = hit
                with lib:
                    lib.execute("UPDATE set_candidates SET lines = ?, checked = ?, found = ?, checked_at = ?"
                                " WHERE video_id = ?", (json.dumps(ls), json.dumps(hits), sum(1 for h in hits if h),
                                                        _now(), key))
                changed += 1
    s = lib.execute("SELECT playlist_id FROM sets WHERE key = ?", (key,)).fetchone()
    if s:
        pid = s["playlist_id"]
        ln = lib.execute("SELECT * FROM set_lines WHERE playlist_id = ? AND start_s IS NOT NULL AND estimated = 0"
                         " AND CAST(start_s AS INTEGER) = ? AND status IN ('id', 'not_found', 'pending')"
                         " ORDER BY position LIMIT 1", (pid, at)).fetchone()
        if ln is not None:
            new = (json.loads(ln["shazam"]) if ln["shazam"] else None) != shz
            arrived = bool(hit) and ln["status"] == "not_found" and (ln["reason"] or "").startswith(NOT_ON_YTM)
            if new or arrived:
                with lib:
                    lib.execute("UPDATE set_lines SET shazam = ?, artist = ?, title = ?, status = ?, reason = ?,"
                                " hint = ?, track_id = NULL WHERE playlist_id = ? AND position = ?"
                                " AND CAST(start_s AS INTEGER) = ?",
                                (json.dumps(shz), res.get("a"), res["t"], "pending" if hit else "not_found",
                                 None if hit else NOT_ON_YTM, json.dumps(hit) if hit else None, pid, ln["position"], at))
                changed += 1
                from . import soundcloud           # (not on YouTube Music: its job looks on SoundCloud, §20.19)
                if (hit or soundcloud.enabled()) and enqueue and not lib.execute("SELECT 1 FROM jobs WHERE playlist_id = ? AND state IN"
                                           " ('queued', 'running')", (pid,)).fetchone():
                    jobs.enqueue(lib, "set", pid)     # found, downloaded and checked by sound like any song
    if changed:
        db.log_event(lib, "shazam_applied", key=key, at=at, artist=res.get("a"), title=res["t"],
                     on_youtube_music=bool(hit))
    return changed


# --- on the PC: listening ------------------------------------------------------------------------

class Blocked(Exception):
    """Shazam answered 429 (too many requests)."""


_LAST = {"at": -1e9}
_LOCK = threading.Lock()


def recognise(wav: Path, start: float | None = None) -> dict | None:
    """One clip through Shazam: {k, a, t, isrc, offset, skew} or None. Paced: at least `request_gap_s` between
    requests. From the home address (Shazam's limit isn't YouTube's)."""
    import asyncio
    import random
    import uuid

    import requests
    from shazamio.converter import Converter
    from shazamio.misc import Device, ShazamUrl
    from shazamio.user_agent import USER_AGENTS
    from shazamio_core import Recognizer

    async def signature():                         # (the recogniser wants a running event loop)
        return await Recognizer(segment_duration_seconds=CFG.get("clip_s", 12)).recognize_path(value=str(wav))
    sig = asyncio.run(signature())
    data = Converter.data_search(sig.timezone, sig.signature.uri, sig.signature.samples, sig.timestamp)
    url = ShazamUrl.SEARCH_FROM_FILE.format(language="en-US", device=Device.IPHONE.value, endpoint_country="GB",
                                            uuid_1=str(uuid.uuid4()).upper(), uuid_2=str(uuid.uuid4()).upper())
    headers = {"X-Shazam-Platform": "IPHONE", "X-Shazam-AppVersion": "14.1.0", "Accept": "*/*",
               "Accept-Language": "en-US", "Accept-Encoding": "gzip, deflate",
               "User-Agent": random.choice(USER_AGENTS)}  # noqa: S311
    with _LOCK:
        wait = CFG.get("request_gap_s", 20) - (time.monotonic() - _LAST["at"])
        if wait > 0:
            time.sleep(wait)
        try:
            r = requests.post(url, json=data, headers=headers, timeout=30)
        finally:
            _LAST["at"] = time.monotonic()
    if r.status_code == 429:
        raise Blocked("429")
    r.raise_for_status()
    j = r.json()
    tr, ms = j.get("track"), j.get("matches") or []
    if not tr or not ms:
        return None
    return {"k": str(tr.get("key") or ""), "a": tr.get("subtitle"), "t": tr.get("title"), "isrc": tr.get("isrc"),
            "offset": ms[0].get("offset"), "skew": ms[0].get("timeskew")}


def _to_wav(src: Path, dest: Path) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-ac", "1", "-ar", "16000", str(dest)],
                   check=True, capture_output=True, timeout=120)


def listen(gap: dict, clips: list, wav: Path, heard: dict, max_requests: int, hear=None,
           more=None) -> tuple[list[dict], bool]:
    """One gap's clips through Shazam, in order (middle first): stops once they settle on a song (decide), after two
    clips with nothing (all are heard in a stretch longer than a song), or when the day's requests run out.
    clips: [(start, file, is it a follow-up)]. `more(start)` cuts another clip, where the set's audio is at hand: then
    a gap not settled gets its follow-ups straight away (follow_starts). Returns ([{start, match}], blocked)."""
    hear = hear or recognise
    near, tries, queue = gap.get("near") or [], [], list(clips)
    long = is_long(gap["at"], gap.get("end_s"))
    while queue:
        start, file, second = queue.pop(0)
        if heard["requests"] >= max_requests:
            break
        _to_wav(file, wav)
        heard["requests"] += 1
        try:
            m = hear(wav, start)
        except Blocked:
            return tries, True
        tries.append({"start": start, "match": m, **({"f": 1} if second else {})})
        answers = gap.get("before", []) + [{"start": t["start"], "at": "", **({"f": 1} if t.get("f") else {}),
                                            **t["match"]} for t in tries if t["match"]]
        if decide(answers, near, gap.get("text"), gap.get("artist")):
            break
        if len(tries) >= 2 and not any(t["match"] for t in tries) and not (long or second):
            break
        if not queue and more and gap.get("end_s"):
            starts = [*(c[0] for c in clips), *(t["start"] for t in tries)]
            queue += [(st, more(st), True) for st in follow_starts(gap["at"], gap["end_s"], answers, near, starts)]
            more = None                                # (once)
    return tries, False


def do(item: dict, fetch, folder: Path, lane: dict | None = None, hear=None) -> dict:
    """Carry out a claimed item on the PC. `fetch(url) -> bytes` gets a clip from the Pi; a set to download comes
    through `lane` (paced like any download), its clips cut (follow-ups too) and the audio deleted once
    heard. Returns the body to send back: per gap what was heard, and (for a download) its clips, which the Pi keeps for later checks."""
    from .analysis import HOME, Local, refusal
    from .pool import download

    lane = lane or HOME
    folder.mkdir(parents=True, exist_ok=True)
    wav = folder / "clip.wav"
    heard, blocked = {"requests": 0}, False
    work = []                                          # (gap, [(start, file, follow-up)], clips to send)
    audio = None                                       # a downloaded set's audio, until its gaps are heard
    out_missing = []                                   # gaps whose clips the Pi no longer has
    try:
        if item["kind"] == "recognise":
            for g in item["gaps"]:
                files, missing = [], False
                for c in g["clips"]:
                    f = folder / f"in-{g['at']}-{len(files)}.ogg"
                    try:
                        f.write_bytes(fetch(c["url"]))
                    except Exception:  # noqa: BLE001 — gone from the Pi: it cuts or downloads them again
                        missing = True
                        break
                    files.append((c["start"], f, bool(c.get("f"))))
                if missing:
                    out_missing.append(g["at"])
                    continue
                work.append((g, files, None))
        else:
            try:
                audio, _ = Local.paced(lane, lambda: download(item["key"], folder,
                                                              {"proxy": lane["proxy"]} if lane.get("proxy") else None))
            except Exception as e:  # noqa: BLE001 — yt-dlp raises many kinds
                return {"error": str(e)[:300], "retry": refusal(str(e)) == "blocked", "requests": 0}

            def clip(g: dict, sent: list, st: float, second: bool = False) -> Path:
                f = folder / f"in-{g['at']}-{int(st * 10)}.ogg"
                cut(audio, st, f)
                sent.append({"start": st, "data": base64.b64encode(f.read_bytes()).decode(),
                             **({"f": 1} if second else {})})
                return f
            for g in item["gaps"]:
                sent = []
                work.append((g, [(st, clip(g, sent, st), False) for st in g["starts"]], sent))
        out = []
        for g, files, sent in work:
            tries = []
            if not blocked:
                more = (lambda st, g=g, sent=sent: clip(g, sent, st, True)) if audio else None
                tries, blocked = listen(g, files, wav, heard, item["max_requests"], hear, more)
            out.append({"at": g["at"], "tries": tries, **({"clips": sent} if sent is not None else {})})
        return {"gaps": out, "requests": heard["requests"], "blocked": blocked, "missing": out_missing}
    finally:
        if audio is not None:
            audio.unlink(missing_ok=True)              # (the set's audio isn't kept: only its clips, on the Pi)
        wav.unlink(missing_ok=True)
        for f in folder.glob("in-*.ogg"):
            f.unlink(missing_ok=True)
