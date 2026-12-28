"""My own sets (SPEC.md §20.15, thread #105): songs in my order, each mixing into the next as it plays.

A set is a playlist of kind 'mix' (its songs ordered by playlist_tracks.position). Between each pair of songs there is
a transition: saved (the `transitions` table, per pair of songs, so it's reused wherever the pair is next to each
other) or automatic. It's counted in each song's own bars, from its beat grid, so it holds at any tempo:

- B comes in at its bar `b_in_bar` when A reaches its bar `a_out_bar`;
- they overlap for `bars` bars (8, 16, 24 or 32): B fades in over the first half, A fades out over the second;
- A stops at the end of the overlap (its bar a_out_bar + bars); B carries on.

The player mixes live (no saved copy of the set): it's told one step ahead where A's out point is, where B comes in,
how long the overlap lasts and how fast B must run to stay on A's beat (web/src/core/player.ts, engine.ts; the app's
AudioBridge.kt). With Set to BPM off and the tempos different, B runs at A's tempo through the overlap, then goes back
to its own tempo on the overlap's last downbeat.

Beat grids: Rekordbox's own (from its exports, rekordbox.py) when there is one for the audio we have, else ours
(grid.py, worked out on the PC), with my fix on top, a setting of the song like its EQ (its ⋯ → Beat grid…): taps on
the first beat of each new 8 bars while it plays (the bars line up on them, and with two or more 8-bar lines tapped,
take their tempo too), or, from before 2026-12-18, bar 1 moved by whole beats and a nudge in ms.
"""

import json
import subprocess
from pathlib import Path

import numpy as np

from . import db
from . import grid as grid_mod
from .config import CONFIG, path, resolve

CFG = CONFIG.get("mix", {})
LENGTHS = (8, 16, 24, 32)


def _bars_default() -> int:
    b = int(CFG.get("auto_bars", 16))
    return b if b in LENGTHS else 16


# --- beat grids -------------------------------------------------------------------------------------------------------

def load_fix(raw: str | None) -> dict:
    try:
        f = json.loads(raw) if raw else {}
    except ValueError:
        f = {}
    tap = f.get("tap")
    bpm = f.get("bpm")
    return {"beats": int(f.get("beats") or 0), "ms": float(f.get("ms") or 0),
            "tap": round(float(tap), 4) if isinstance(tap, (int, float)) else None,
            "bpm": round(float(bpm), 3) if isinstance(bpm, (int, float)) and bpm > 0 else None}


def grid_of(t) -> dict | None:
    """A song's bars: {bpm, bars: [start of each bar, s, in the song's own audio], anchor (a bar that starts an
    8-bar phrase), end (the line where the music ends on the end's own phrases, grid.end_phrases; None: not found,
    the start's phrases go on to the end), split (where the end's phrases begin; None: the whole song), source
    ('rekordbox' | 'ours'), fix}. None until a grid is known."""
    from . import rekordbox

    dur = float(t["duration_s"] or 0)
    fix = load_fix(t["grid_fix"])
    rb = json.loads(t["rb_grid"]) if t["rb_grid"] else None
    ours = json.loads(t["grid"]) if t["grid"] else None
    anchor_t, phrase = None, "ours"
    ends_t = {k: float(ours[f"{k}_s"]) for k in ("end", "split") if ours and ours.get(f"{k}_s") is not None}
    if rb and rekordbox.valid(rb, t["file_path"]):
        shift = rekordbox.shift_of(rb)
        bars = [b - shift for b in rekordbox.downbeats(rb, dur)]
        bpm = float(np.median([m[1] for m in rb["markers"]]))
        source = "rekordbox"
        if rb.get("phrase") is not None:                 # my cues' 8-bar spacing (2026-12-20)
            anchor_t = float(rb["phrase"]) - shift
            phrase = "cues"
        elif ours and ours.get("rb") == rekordbox.key(rb) and ours.get("anchor_bar") is not None:
            i = int(ours["anchor_bar"])
            anchor_t = bars[i] if 0 <= i < len(bars) else None
        elif ours and ours.get("drop") is not None:      # our own grid's drop: a phrase line on Rekordbox's bars
            anchor_t = float(ours["drop"])
    elif ours and ours.get("bpm") and ours.get("first_beat") is not None:
        bpm = float(ours["bpm"])
        bar = 240.0 / bpm
        bars = [float(x) for x in np.arange(float(ours["first_beat"]), dur, bar)] if dur else []
        source = "ours"
        if ours.get("drop") is not None:
            anchor_t = float(ours["drop"])
    else:
        return None
    if not bars or not bpm:
        return None
    if fix["tap"] is not None and fix["bpm"]:          # my tapped tempo: even bars through my tap
        bpm = fix["bpm"]
        step = 240.0 / bpm
        first = fix["tap"] - (fix["tap"] // step) * step
        bars = [float(x) for x in np.arange(first, max(dur, first + step), step)]
    beat = 60.0 / bpm
    bar = 4 * beat
    if fix["tap"] is not None:                         # my tap: the nearest bar moves to it, and starts a phrase
        tap = fix["tap"]
        shift = tap - min(bars, key=lambda b: abs(b - tap))
        anchor_t = tap - shift
        phrase = "tap"
    else:
        shift = fix["beats"] * beat + fix["ms"] / 1000.0
    bars = [b + shift for b in bars]
    while bars and bars[0] - bar >= -0.02:            # (bar 1 moved later: the bar before it starts the song)
        bars.insert(0, bars[0] - bar)
    bars = [b for b in bars if b >= -0.02]
    if anchor_t is not None:
        anchor_t += shift
    at = {}
    for k, x in ends_t.items():                       # (on the bars as moved; the end can be one past the last)
        x += shift
        at[k] = (min(range(len(bars)), key=lambda i: abs(bars[i] - x)) if x < bars[-1] + bar / 2
                 else len(bars) - 1 + round((x - bars[-1]) / bar))
    # (the bar nearest the phrase line, counted along the bars: Rekordbox's can skip a beat mid-song)
    anchor = min(range(len(bars)), key=lambda i: abs(bars[i] - anchor_t)) % 8 if anchor_t is not None and bars else 0
    return {"bpm": round(float(bpm), 4), "bars": [round(max(0.0, float(b)), 4) for b in bars], "anchor": anchor,
            "end": at.get("end"), "split": at.get("split"), "source": source, "phrase": phrase, "fix": fix}


def _at_bar(g: dict, i: int) -> float:
    """Where bar i starts (beyond the grid's last bar, counted on from it)."""
    bars = g["bars"]
    if 0 <= i < len(bars):
        return bars[i]
    bar = 240.0 / g["bpm"]
    return bars[-1] + (i - len(bars) + 1) * bar if i >= len(bars) else bars[0] + i * bar


def music_end(g: dict, duration: float) -> int:
    """The phrase line where a song's music ends: the one found on its end's own phrases (grid.end_phrases: a song with
    bars added mid-song), else the last 8-bar line counted from its start before the end of its last whole bar."""
    end = last_bar(g, duration) + 1
    if g.get("end") is not None and 0 < g["end"] <= end:
        return int(g["end"])
    k = g["anchor"] % 8
    return k + 8 * ((end - k) // 8)


def last_bar(g: dict, duration: float) -> int:
    """The last bar that ends before the song does: an overlap can run to its end at most."""
    bar = 240.0 / g["bpm"]
    full = [i for i, b in enumerate(g["bars"]) if b + bar <= duration + 0.05]
    return full[-1] if full else len(g["bars"]) - 1


# --- transitions ------------------------------------------------------------------------------------------------------

def auto(ga: dict, dur_a: float, gb: dict, bars: int | None = None) -> dict:
    """The automatic transition: the overlap ends where A's music ends, on its end's phrases (music_end), and B comes in
    at its first phrase line, `bars` bars before that."""
    bars = bars or _bars_default()
    e = music_end(ga, dur_a)
    end = last_bar(ga, dur_a) + 1
    if e - bars < 0:
        e = min(end, bars)
    a_out = max(0, e - bars)
    return {"a_out_bar": a_out, "b_in_bar": gb["anchor"] % 8, "bars": bars}


def clamp(ga: dict, dur_a: float, gb: dict, dur_b: float, a_out: int, b_in: int, bars: int) -> tuple[int, int, int]:
    bars = bars if bars in LENGTHS else _bars_default()
    end_a = last_bar(ga, dur_a) + 1
    end_b = last_bar(gb, dur_b) + 1
    bars = min(bars, max(1, end_a), max(1, end_b)) if end_a < bars or end_b < bars else bars
    a_out = max(0, min(int(a_out), end_a - bars))
    b_in = max(0, min(int(b_in), end_b - bars))
    return a_out, b_in, bars


def _track(conn, tid: int):
    return conn.execute("SELECT id, artist, title, duration_s, bpm, file_path, grid, rb_grid, grid_fix FROM tracks"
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
    if bars not in LENGTHS:
        raise ValueError("8, 16, 24 or 32 bars")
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


def set_fix(conn, track_id: int, beats: int, ms: float, tap: float | None = None, bpm: float | None = None) -> dict:
    """My fix to a song's beat grid: `tap`, where I tapped the first beat of a phrase (s, in the song's own audio),
    with `bpm` the tempo my taps gave (or none: the grid's own); or bar 1 moved by whole beats (−3 … 3) and a nudge
    (±200 ms). Nothing: back to the grid as worked out."""
    if tap is not None:
        beats, ms, tap = 0, 0.0, round(max(0.0, float(tap)), 4)
        bpm = round(float(bpm), 3) if bpm and 40 <= bpm <= 250 else None
        fix = {"tap": tap, **({"bpm": bpm} if bpm else {})}
    else:
        beats = int(max(-3, min(3, beats)))
        ms = float(max(-200.0, min(200.0, round(ms, 1))))
        fix = {"beats": beats, "ms": ms} if beats or ms else None
    with conn:
        n = conn.execute("UPDATE tracks SET grid_fix = ? WHERE id = ?",
                         (json.dumps(fix) if fix else None, track_id)).rowcount
    if not n:
        raise ValueError("No such song")
    db.log_event(conn, "grid_fixed", track_id=track_id, beats=beats, ms=ms, tap=tap, bpm=bpm if tap is not None else None)
    true_bpm(conn, track_id)
    return {"beats": beats, "ms": ms, "tap": tap, "bpm": bpm if tap is not None else None}


def true_bpm(conn, track_id: int, resync: bool = True) -> float | None:
    """A song's tempo is its beat grid's (Rekordbox's, my tapped one, else ours), not the first reading: that was up
    to 0.16 BPM out, and Set to BPM's copies with it (2026-12-20: the Untitled set's copies for 142 read 141.84–142.07
    in Rekordbox; the grids' tempos matched Rekordbox's on 43 of 44 songs). Its copies are made again at the new
    speed (`resync`)."""
    t = _track(conn, track_id)
    g = grid_of(t) if t is not None else None
    if not g or not g.get("bpm"):
        return None
    bpm = round(float(g["bpm"]), 3)
    lo, hi = grid_mod.tempo_range()
    if g.get("source") == "ours" and not lo <= bpm <= hi:
        return None                                      # a 3:2 misread (#164): reworked at start-up, not kept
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


def reset_misread_grids(conn) -> int:
    """Our own grids at a tempo outside [bpm] min–max + 2 are 3:2 misreads of the reading they started from (the
    grid's 3:2 check could go up to 200: Late Monday (Olivier Berge Remix), read 130, became 195, #164): the song gets
    the reading back (the grid's tempo ÷ 1.5, or × 1.5 below the range) and its grid is worked out again."""
    lo, hi = grid_mod.tempo_range()
    n = 0
    for r in conn.execute("SELECT id, bpm, grid FROM tracks WHERE grid IS NOT NULL").fetchall():
        try:
            g = json.loads(r["grid"])
        except ValueError:
            continue
        gb = g.get("bpm") if isinstance(g, dict) else None
        if not gb or lo <= float(gb) <= hi:
            continue
        back = float(gb) / 1.5 if float(gb) > hi else float(gb) * 1.5
        with conn:
            conn.execute("UPDATE tracks SET bpm = ?, grid = NULL, grid_checked_at = NULL WHERE id = ?",
                         (round(back, 3), r["id"]))
        db.log_event(conn, "grid_out_of_range_reset", track_id=r["id"], grid_bpm=gb, was=r["bpm"], bpm=round(back, 3))
        n += 1
    return n


def true_bpms(conn) -> int:
    """At start-up: every song with a grid gets its tempo (the copies follow in the start-up's own pass)."""
    reset_misread_grids(conn)
    ids = [r[0] for r in conn.execute("SELECT id FROM tracks WHERE grid IS NOT NULL OR rb_grid IS NOT NULL")]
    before = dict(conn.execute("SELECT id, bpm FROM tracks WHERE grid IS NOT NULL OR rb_grid IS NOT NULL").fetchall())
    for i in ids:
        true_bpm(conn, i, resync=False)
    after = dict(conn.execute("SELECT id, bpm FROM tracks WHERE grid IS NOT NULL OR rb_grid IS NOT NULL").fetchall())
    return sum(before[i] != after[i] for i in ids)


def song_grid(conn, track_id: int) -> dict:
    """A song's beat grid on its own (its ⋯ → Beat grid…)."""
    t = _track(conn, track_id)
    if t is None:
        raise ValueError("No such song")
    g = grid_of(t)
    return {"id": t["id"], "artist": t["artist"], "title": t["title"], "duration_s": t["duration_s"],
            "grid": g, "last_bar": last_bar(g, float(t["duration_s"] or 0)) if g else None}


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
            "preview_bars": int(CFG.get("preview_bars", 8))}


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


# --- our grids against Rekordbox's --------------------------------------------------------------------------------

def compare(conn) -> dict:
    """Our beat grid against Rekordbox's, on every song that has both (§20.15: tuning grid.py towards Rekordbox's).
    Per song: the tempo difference, how far our beats sit from Rekordbox's (ms, within a beat), and whether our bar 1
    is Rekordbox's (else how many beats out)."""
    from . import rekordbox

    rows = []
    for t in conn.execute("SELECT id, artist, title, duration_s, file_path, grid, rb_grid FROM tracks"
                          " WHERE grid IS NOT NULL AND rb_grid IS NOT NULL"):
        rb, ours = json.loads(t["rb_grid"]), json.loads(t["grid"])
        if rb.get("carried") or not rekordbox.valid(rb, t["file_path"]) or not ours.get("bpm") or ours.get("first_beat") is None:
            continue
        dur = float(t["duration_s"] or 0)
        rbars = [b - rekordbox.shift_of(rb) for b in rekordbox.downbeats(rb, dur)]
        rbpm = float(rb["markers"][0][1])
        beat = 60.0 / rbpm
        # Our beats and bars, against Rekordbox's, in the middle of the song (where both are settled).
        mid = rbars[len(rbars) // 2]
        p = 60.0 / float(ours["bpm"])
        k = round((mid - float(ours["first_beat"])) / p)
        our_beat = float(ours["first_beat"]) + k * p
        off = (our_beat - mid + beat / 2) % beat - beat / 2
        our_bar = float(ours["first_beat"]) + 4 * p * round((mid - float(ours["first_beat"])) / (4 * p))
        beats_out = int(round(((our_bar - mid) / beat))) % 4
        rows.append({"id": t["id"], "song": f"{t['artist']} – {t['title']}", "bpm_ours": round(float(ours["bpm"]), 2),
                     "bpm_rekordbox": round(rbpm, 2), "bpm_diff": round(float(ours["bpm"]) - rbpm, 3),
                     "beat_ms": round(1000 * off, 1), "bar1_beats_out": beats_out if beats_out < 3 else -1,
                     "same_bar1": beats_out == 0})
    n = len(rows)
    return {"songs": n,
            "tempo_within_0_05": sum(abs(r["bpm_diff"]) <= 0.05 for r in rows),
            "beats_within_25ms": sum(abs(r["beat_ms"]) <= 25 for r in rows),
            "same_bar1": sum(r["same_bar1"] for r in rows),
            "rows": rows}
