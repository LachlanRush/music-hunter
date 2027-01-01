"""My own sets (SPEC.md §20.15, thread #105): songs in my order, each mixing into the next as it plays.

A set is a playlist of kind 'mix' (its songs ordered by playlist_tracks.position). Between each pair of songs there is
a transition: saved (the `transitions` table, per pair of songs, so it's reused wherever the pair is next to each
other) or automatic. It's counted in each song's own bars, from its beat grid, so it holds at any tempo:

- B comes in at its bar `b_in_bar` when A reaches its bar `a_out_bar`;
- they overlap for `bars` bars (16, 32 or 64), a bass swap (thread #225): B comes in at half volume without its bass,
  is at full from halfway; a high-pass filter sweeps up on A over the last quarter; at the overlap's end B's bass comes
  in and A is cut (at its bar a_out_bar + bars).

The player mixes live (no saved copy of the set): it's told one step ahead where A's out point is, where B comes in,
how long the overlap lasts and how fast B must run to stay on A's beat (web/src/core/player.ts, engine.ts; the app's
AudioBridge.kt). With Set to BPM off and the tempos different, B runs at A's tempo through the overlap, then goes back
to its own tempo on the overlap's last downbeat.

Beat grids: Rekordbox's own, worked out on the PC (rbgrid.py, §20.21; ours, grid.py, for a song that can't be read).
Tempo, beats and bars are always the grid's. Which bars start a new 8 is found by the PC too, or marked by me (a song's
⋯ → 8 bars…, a setting of the song like its EQ): one mark sets them for the whole song; another later in the song, where
bars were added in the middle, counts from there on.
"""

import json
import subprocess
from pathlib import Path

import numpy as np

from . import db
from . import grid as grid_mod
from .config import CONFIG, path, resolve

CFG = CONFIG.get("mix", {})
LENGTHS = (16, 32, 64)                                # the editor's choices (thread #226)
OLD_LENGTHS = (8, 24)                                 # not offered any more; a transition saved with one plays as saved


def _bars_default() -> int:
    b = int(CFG.get("auto_bars", 16))
    return b if b in LENGTHS else 16


# --- beat grids -------------------------------------------------------------------------------------------------------

def load_marks(raw: str | None) -> list[float]:
    """My 8-bar marks (tracks.grid_fix, {"eights": [s, …]}: times in the song's own audio), in order."""
    try:
        f = json.loads(raw) if raw else {}
    except ValueError:
        f = {}
    return sorted(float(t) for t in f.get("eights") or [] if isinstance(t, (int, float)))


def _nearest(bars: list[float], t: float) -> int:
    return min(range(len(bars)), key=lambda i: abs(bars[i] - t))


def eight_lines(n: int, starts: list[int]) -> list[int]:
    """The bars (of n) that start a new 8: counted from each of `starts` on to the next, from the first back to the
    song's start too (web/src/core/eights.ts does the same)."""
    out: list[int] = []
    for k, at in enumerate(starts):
        to = starts[k + 1] if k + 1 < len(starts) else n
        out += range(at % 8 if k == 0 else at, to, 8)
    return out


def grid_of(t, automatic: bool = False) -> dict | None:
    """A song's bars: {bpm, markers ([[s, BPM, beat in the bar], …]), bars: [start of each bar, s], eights: [the bars
    that start a new 8], marks: [the bars I marked], end (the 8-bar line its music ends on; None: not found), source
    ('rekordbox' | 'ours')}, times in the song's own audio. None until its grid is known. `automatic`: my marks left out."""
    g = json.loads(t["grid"]) if t["grid"] else None
    dur = float(t["duration_s"] or 0)
    if not g or not g.get("bpm") or not dur:
        return None
    if not g.get("markers"):                         # (a grid from before 2026-12-31, until the PC has done it again)
        if g.get("first_beat") is None:
            return None
        g = {**g, "markers": [[g["first_beat"], g["bpm"], 1]], "line_s": g.get("drop")}
    bar = 240.0 / float(g["bpm"])
    bars = grid_mod.downbeats(g["markers"], dur)
    if not bars:
        return None
    while bars[0] - bar >= -0.02:                     # (the first beat isn't a bar's first: the bars before it)
        bars.insert(0, bars[0] - bar)
    bars = [round(max(0.0, b), 4) for b in bars if b >= -0.02]
    marks = [] if automatic else sorted({_nearest(bars, m) for m in load_marks(t["grid_fix"])})
    at = {}
    for k in ("end", "split"):                       # (the end can be one past the last bar)
        x = g.get(f"{k}_s")
        at[k] = None if x is None else (_nearest(bars, x) if x < bars[-1] + bar / 2
                                        else len(bars) - 1 + round((x - bars[-1]) / bar))
    if marks:
        starts = marks[:1] + [m for a, m in zip(marks, marks[1:]) if (m - a) % 8]
    else:
        starts = [_nearest(bars, g["line_s"]) % 8 if g.get("line_s") is not None else 0]
        if at["split"] is not None and (at["split"] - starts[0]) % 8:
            starts.append(at["split"])
    end = at["end"]
    if marks and end is not None and (end - starts[-1]) % 8:
        end = None                                    # (off my lines: they go on to the end)
    return {"bpm": round(float(g["bpm"]), 4), "markers": g["markers"], "bars": bars, "eights": eight_lines(len(bars), starts),
            "marks": marks, "end": end, "source": "rekordbox" if g.get("by") == "rekordbox" else "ours"}


def _at_bar(g: dict, i: int) -> float:
    """Where bar i starts (beyond the grid's last bar, counted on from it)."""
    bars = g["bars"]
    if 0 <= i < len(bars):
        return bars[i]
    bar = 240.0 / g["bpm"]
    return bars[-1] + (i - len(bars) + 1) * bar if i >= len(bars) else bars[0] + i * bar


def music_end(g: dict, duration: float) -> int:
    """The 8-bar line where a song's music ends: the one found (grid.end_phrases), else the last before the end of its
    last whole bar."""
    end = last_bar(g, duration) + 1
    if g.get("end") is not None and 0 < g["end"] <= end:
        return int(g["end"])
    lines = g["eights"] + [g["eights"][-1] + 8]       # (one can fall just past the last bar)
    return max((i for i in lines if i <= end), default=lines[0])


def last_bar(g: dict, duration: float) -> int:
    """The last bar that ends before the song does: an overlap can run to its end at most."""
    bar = 240.0 / g["bpm"]
    full = [i for i, b in enumerate(g["bars"]) if b + bar <= duration + 0.05]
    return full[-1] if full else len(g["bars"]) - 1


# --- transitions ------------------------------------------------------------------------------------------------------

def auto(ga: dict, dur_a: float, gb: dict, bars: int | None = None) -> dict:
    """The automatic transition: the overlap ends where A's music ends, on its end's phrases (music_end), and B comes in
    at its first 8-bar line, `bars` bars before that."""
    bars = bars or _bars_default()
    e = music_end(ga, dur_a)
    end = last_bar(ga, dur_a) + 1
    if e - bars < 0:
        e = min(end, bars)
    a_out = max(0, e - bars)
    return {"a_out_bar": a_out, "b_in_bar": gb["eights"][0], "bars": bars}


def clamp(ga: dict, dur_a: float, gb: dict, dur_b: float, a_out: int, b_in: int, bars: int) -> tuple[int, int, int]:
    bars = bars if bars in LENGTHS + OLD_LENGTHS else _bars_default()
    end_a = last_bar(ga, dur_a) + 1
    end_b = last_bar(gb, dur_b) + 1
    bars = min(bars, max(1, end_a), max(1, end_b)) if end_a < bars or end_b < bars else bars
    a_out = max(0, min(int(a_out), end_a - bars))
    b_in = max(0, min(int(b_in), end_b - bars))
    return a_out, b_in, bars


def _track(conn, tid: int):
    return conn.execute("SELECT id, artist, title, duration_s, bpm, file_path, grid, grid_fix FROM tracks"
                        " WHERE id = ?", (tid,)).fetchone()


def transition(conn, a: int, b: int, ta=None, tb=None, grids: dict | None = None) -> dict:
    """The transition from song a to song b, ready for the player: saved or automatic, in each song's own seconds."""
    ta = ta or _track(conn, a)
    tb = tb or _track(conn, b)
    if ta is None or tb is None:
        return {"a": a, "b": b, "ok": False, "reason": "missing"}
    grids = grids if grids is not None else {}
    ga = grids[a] if a in grids else grid_of(ta)
    gb = grids[b] if b in grids else grid_of(tb)
    dur_a, dur_b = float(ta["duration_s"] or 0), float(tb["duration_s"] or 0)
    if ga is None or gb is None or not dur_a or not dur_b:
        return {"a": a, "b": b, "ok": False, "reason": "grid"}
    row = conn.execute("SELECT a_out_bar, b_in_bar, bars FROM transitions WHERE a_track = ? AND b_track = ?",
                       (a, b)).fetchone()
    t = dict(row) if row else auto(ga, dur_a, gb)
    a_out, b_in, bars = clamp(ga, dur_a, gb, dur_b, t["a_out_bar"], t["b_in_bar"], t["bars"])
    a_out_s, a_end_s = _at_bar(ga, a_out), min(_at_bar(ga, a_out + bars), dur_a)
    b_in_s, b_end_s = _at_bar(gb, b_in), min(_at_bar(gb, b_in + bars), dur_b)
    return {"a": a, "b": b, "ok": bool(a_end_s > a_out_s and b_end_s > b_in_s), "saved": row is not None,
            "a_out_bar": a_out, "b_in_bar": b_in, "bars": bars,
            "a_out_s": round(a_out_s, 4), "a_end_s": round(a_end_s, 4),
            "b_in_s": round(b_in_s, 4), "b_end_s": round(b_end_s, 4),
            "a_bpm": ga["bpm"], "b_bpm": gb["bpm"]}


def save(conn, a: int, b: int, a_out_bar: int, b_in_bar: int, bars: int) -> dict:
    ta, tb = _track(conn, a), _track(conn, b)
    if ta is None or tb is None:
        raise ValueError("No such song")
    ga, gb = grid_of(ta), grid_of(tb)
    if ga is None or gb is None:
        raise ValueError("The beat grid isn't ready yet")
    if bars not in LENGTHS + OLD_LENGTHS:
        raise ValueError("16, 32 or 64 bars")
    a_out, b_in, bars = clamp(ga, float(ta["duration_s"] or 0), gb, float(tb["duration_s"] or 0), a_out_bar, b_in_bar, bars)
    with conn:
        conn.execute("INSERT INTO transitions (a_track, b_track, a_out_bar, b_in_bar, bars) VALUES (?, ?, ?, ?, ?)"
                     " ON CONFLICT(a_track, b_track) DO UPDATE SET a_out_bar = excluded.a_out_bar,"
                     " b_in_bar = excluded.b_in_bar, bars = excluded.bars, saved_at = datetime('now')",
                     (a, b, a_out, b_in, bars))
    db.log_event(conn, "transition_saved", a=a, b=b, a_out_bar=a_out, b_in_bar=b_in, bars=bars)
    return transition(conn, a, b, ta, tb, {a: ga, b: gb})


def forget(conn, a: int, b: int) -> None:
    """Back to the automatic transition."""
    with conn:
        conn.execute("DELETE FROM transitions WHERE a_track = ? AND b_track = ?", (a, b))
    db.log_event(conn, "transition_reset", a=a, b=b)


def set_marks(conn, track_id: int, at: list[float]) -> dict:
    """Mark where a new 8 bars starts in a song (s, in its own audio): each mark goes to the nearest bar. None: back to
    the lines the PC found."""
    t = _track(conn, track_id)
    if t is None:
        raise ValueError("No such song")
    g = grid_of(t)
    if g is None:
        raise ValueError("The beat grid isn't ready yet")
    times = [g["bars"][i] for i in sorted({_nearest(g["bars"], max(0.0, float(x))) for x in at})]
    with conn:
        conn.execute("UPDATE tracks SET grid_fix = ? WHERE id = ?",
                     (json.dumps({"eights": times}) if times else None, track_id))
    db.log_event(conn, "eights_marked", track_id=track_id, at=times)
    return song_grid(conn, track_id)


def clean_slate(conn) -> None:
    """Once (2026-12-31, my decision, thread #202): every beat grid is worked out again as Rekordbox's own, and my
    grid fixes, saved transitions and the grids read from Rekordbox's exports go."""
    if db.get_setting(conn, "grids_clean_slate"):
        return
    from . import carry
    for (i,) in conn.execute("SELECT id FROM tracks WHERE carry IS NOT NULL").fetchall():
        carry.drop(conn, i)
    fixes = conn.execute("SELECT count(*) FROM tracks WHERE grid_fix IS NOT NULL").fetchone()[0]
    with conn:
        saved = conn.execute("DELETE FROM transitions").rowcount
        n = conn.execute("UPDATE tracks SET grid_fix = NULL, rb_grid = NULL, rb_grid_at = NULL, grid_checked_at = NULL"
                         " WHERE grid IS NOT NULL OR rb_grid IS NOT NULL OR grid_fix IS NOT NULL"
                         " OR grid_checked_at IS NOT NULL").rowcount
    db.set_setting(conn, "grids_clean_slate", True, log=False)
    db.log_event(conn, "grids_clean_slate", songs=n, fixes=fixes, transitions=saved)


def true_bpm(conn, track_id: int, resync: bool = True) -> float | None:
    """A song's tempo is its beat grid's, not the first reading: that was up to 0.16 BPM out, and Set to BPM's copies
    with it (2026-12-20), or 2:3 of the tempo (2026-12-31: Spaceman read 94, really 141). Its copies are made again at
    the new speed (`resync`)."""
    t = _track(conn, track_id)
    g = grid_of(t) if t is not None else None
    if not g or not g.get("bpm"):
        return None
    bpm = round(float(g["bpm"]), 3)
    lo, hi = grid_mod.tempo_range()
    if g.get("source") == "ours" and not lo <= bpm <= hi:
        return None                                      # a 3:2 misread (#164)
    if t["bpm"] and abs(float(t["bpm"]) - bpm) < 0.0005:
        return bpm
    with conn:
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (bpm, track_id))
    db.log_event(conn, "track_bpm_from_grid", track_id=track_id, was=t["bpm"], bpm=bpm, source=g["source"])
    if resync:
        from . import sync, tempo
        for (pid,) in conn.execute("SELECT DISTINCT playlist_id FROM playlist_tracks WHERE track_id = ?",
                                   (track_id,)).fetchall():
            tempo.sync_playlist(conn, pid)
        sync.request()
    return bpm


def true_bpms(conn) -> None:
    """At start-up: every song with a grid gets its tempo (the copies follow in the start-up's own pass)."""
    for (i,) in conn.execute("SELECT id FROM tracks WHERE grid IS NOT NULL").fetchall():
        true_bpm(conn, i, resync=False)


def song_grid(conn, track_id: int) -> dict:
    """A song's bars on their own (its ⋯ → 8 bars…), with the 8-bar lines the PC found beside mine (`auto`)."""
    t = _track(conn, track_id)
    if t is None:
        raise ValueError("No such song")
    g = grid_of(t)
    return {"id": t["id"], "artist": t["artist"], "title": t["title"], "duration_s": t["duration_s"],
            "grid": g, "auto": grid_of(t, automatic=True)["eights"] if g else None,
            "last_bar": last_bar(g, float(t["duration_s"] or 0)) if g else None}


def editor(conn, a: int, b: int) -> dict:
    """What the transition editor draws: both songs' grids and lengths, and the transition (saved or automatic)."""
    ta, tb = _track(conn, a), _track(conn, b)
    if ta is None or tb is None:
        raise ValueError("No such song")
    ga, gb = grid_of(ta), grid_of(tb)

    def song(t, g):
        return {"id": t["id"], "artist": t["artist"], "title": t["title"], "duration_s": t["duration_s"],
                "grid": g, "last_bar": last_bar(g, float(t["duration_s"] or 0)) if g else None}
    return {"a": song(ta, ga), "b": song(tb, gb), "transition": transition(conn, a, b, ta, tb, {a: ga, b: gb}),
            "lengths": list(LENGTHS)}


def view(conn, playlist_id: int, track_ids: list[int]) -> dict:
    """A set's transitions between each song and the next, for the set's page and the player."""
    rows = {t["id"]: t for t in (_track(conn, i) for i in track_ids) if t is not None}
    grids = {i: grid_of(r) for i, r in rows.items()}
    out = []
    for a, b in zip(track_ids, track_ids[1:]):
        if a in rows and b in rows:
            out.append(transition(conn, a, b, rows[a], rows[b], grids))
    return {"transitions": out,
            "grids": {str(i): (None if g is None else {"source": g["source"], "bpm": g["bpm"]}) for i, g in grids.items()},
            "preview_bars": int(CFG.get("preview_bars", 4)),
            "swap": {k: float(CFG.get(k, d)) for k, d in (("in_level", 0.5), ("bass_hz", 110), ("bass_cut_db", -32),
                                                                  ("out_from", 0.75), ("sweep_from_hz", 30), ("sweep_to_hz", 1500),
                                                                  ("sweep_q", 2.5))}}


# --- waveforms --------------------------------------------------------------------------------------------------------

PEAKS_PER_S = 50


def peaks(track_id: int) -> dict:
    """A song's waveform for the editor: the loudest sample in each 1/50 s (0–255), from its own audio, cached."""
    conn = db.connect_library()
    t = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if t is None or not t["file_path"] or not resolve(t["file_path"]).exists():
        raise FileNotFoundError("No audio for that song")
    src = resolve(t["file_path"])
    folder = path("cache") / "peaks"
    folder.mkdir(parents=True, exist_ok=True)
    key = f"{track_id}-{int(src.stat().st_mtime)}-{src.stat().st_size}"
    f = folder / f"{key}.json"
    if f.exists():
        return json.loads(f.read_text())
    rate = 4000
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                         capture_output=True, check=True, timeout=180).stdout
    x = np.abs(np.frombuffer(raw, dtype=np.int16).astype(np.float32))
    step = rate // PEAKS_PER_S
    n = len(x) // step
    p = x[:n * step].reshape(n, step).max(axis=1) if n else np.zeros(0)
    top = float(np.percentile(p, 99.5)) if n else 1.0
    q = np.clip(np.round(255 * p / max(top, 1.0)), 0, 255).astype(np.uint8)
    out = {"per_s": PEAKS_PER_S, "peaks": __import__("base64").b64encode(q.tobytes()).decode()}
    for old in folder.glob(f"{track_id}-*.json"):
        old.unlink(missing_ok=True)
    tmp = f.with_suffix(".part")
    tmp.write_text(json.dumps(out))
    tmp.replace(f)
    return out
