"""A song's beat grid and transitions, kept when it's swapped for another version (thread #164, extended.py).

When a song in one of my sets (or with Rekordbox's grid, or my grid fix) is swapped, what it had is held in
`tracks.carry`: the old file, its bars as the app had them, Rekordbox's grid, my fix and its saved transitions. The PC lines
up the old file with the new one (align.py) when it works out the new one's grid; then `finish` moves everything to the
same moments of the music:

- **Rekordbox's grid** moves along and goes on, at its tempo, over the bars that were added. It's trusted only if the two
  versions' bars stay in step (every stretch that lines up is a whole number of bars from the others, within 15 ms, for
  nearly all of the song). An export of the new file, once Rekordbox has analysed it, replaces it.
- **Without one**: the grid worked out on the new file; for a song with a saved transition, the old one's bars, moved
  along, since I've heard those in the mix.
- **My grid fix** becomes a tap on the same moment.
- **A saved transition** keeps its place and length: its bars are renumbered. If the new version doesn't have that part of
  the song (or the two can't be lined up), it goes back to automatic.

Until then the song has no grid, so a set plays it without mixing; it's a matter of minutes with the PC on.
"""

import json
from pathlib import Path

import numpy as np

from . import db, mix, rekordbox
from .config import resolve

IN_STEP_S = 0.015          # stretches this close to a whole number of bars apart are in step
MOST = 0.85                # of what lines up has to be in step
TRIES = 4                  # times the PC is asked before the old file is let go


def hold(lib, track_id: int) -> str | None:
    """What the song has now, to be carried to the version about to replace it (JSON), or None if there's nothing."""
    t = lib.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not t["file_path"] or not resolve(t["file_path"]).exists():
        return None
    g = mix.grid_of(t)
    if g is None:
        return None
    trans = [dict(r) for r in lib.execute("SELECT a_track, b_track, a_out_bar, b_in_bar, bars FROM transitions"
                                          " WHERE a_track = ? OR b_track = ?", (track_id, track_id))]
    rb = json.loads(t["rb_grid"]) if t["rb_grid"] else None
    rb = rb if rekordbox.valid(rb, t["file_path"]) else None
    if not trans and rb is None and not t["grid_fix"]:
        return None                                   # (its grid is simply worked out on the new file)
    return json.dumps({"file": t["file_path"], "duration_s": t["duration_s"], "grid": g, "rb": rb,
                       "fix": json.loads(t["grid_fix"]) if t["grid_fix"] else None, "transitions": trans, "tries": 0})


def old_file(lib, track_id: int) -> Path | None:
    row = lib.execute("SELECT carry FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if row is None or not row["carry"]:
        return None
    f = resolve(json.loads(row["carry"])["file"])
    return f if f.exists() else None


def claimed(lib, track_id: int) -> bool:
    """The PC takes the song on: False once it has tried often enough (it's then finished without lining up)."""
    row = lib.execute("SELECT carry FROM tracks WHERE id = ?", (track_id,)).fetchone()
    held = json.loads(row["carry"])
    held["tries"] = held.get("tries", 0) + 1
    if held["tries"] > TRIES or not resolve(held["file"]).exists():
        return False
    with lib:
        lib.execute("UPDATE tracks SET carry = ? WHERE id = ?", (json.dumps(held), track_id))
    return True


def drop(lib, track_id: int) -> None:
    """The song is gone (merged into another): nothing to carry."""
    row = lib.execute("SELECT carry FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if row and row["carry"]:
        with lib:
            lib.execute("UPDATE tracks SET carry = NULL WHERE id = ?", (track_id,))
        db.release_audio(lib, json.loads(row["carry"])["file"])


# --- moving times ---------------------------------------------------------------------------------------------------------

def in_step(stretches: list, bar_s: float) -> list:
    """The stretches whose bars stay in step with each other, if they're nearly all of what lines up; else []."""
    if not stretches or not bar_s:
        return []
    long = lambda ss: sum(b - a for a, b, _ in ss)
    best: list = []
    for _, _, ref in stretches:
        off = [abs((o - ref + bar_s / 2) % bar_s - bar_s / 2) for _, _, o in stretches]
        group = [s for s, d in zip(stretches, off) if d <= IN_STEP_S]
        if long(group) > long(best):
            best = group
    return best if long(best) >= MOST * long(stretches) else []


def moved(stretches: list, t: float, until: float | None = None, slack: float = 0.0) -> float | None:
    """Where moment t of the old version is in the new one; None if it isn't there, or not on to `until` without a
    break (`slack`: this much can be missing at either end)."""
    for a, b, off in stretches:
        if a - max(slack, 0.05) <= t <= b and (until is None or until - slack <= b):
            return t + off
    return None


def _phrase_line(g: dict, stretches: list) -> float | None:
    """One of the old version's 8-bar lines, as a time in the new one (from the longest stretch)."""
    for a, b, off in sorted(stretches, key=lambda s: s[0] - s[1]):
        for i, t in enumerate(g["bars"]):
            if i % 8 == g["anchor"] % 8 and a <= t <= b:
                return t + off
    return None


def carried_rekordbox(rb: dict, g: dict, stretches: list, new_file: str, duration: float) -> dict | None:
    """Rekordbox's grid for the new version, from the old one's."""
    s_old = rekordbox.shift_of(rb)
    s_new = rekordbox.lead_in(resolve(new_file))
    s_new = rekordbox._shift() if s_new is None else s_new
    main = max(stretches, key=lambda s: s[1] - s[0])[2]
    marks = sorted(rb["markers"])
    out = []
    for i, (start, bpm, beat) in enumerate(marks):
        t = start - s_old
        to = moved(stretches, t)
        if to is None:
            if len(marks) > 1 and i > 0:
                return None                            # (the tempo changes somewhere the new version doesn't have)
            to = t + main
        out.append([to, bpm, int(beat)])
    first, bpm, beat = out[0]
    p = 60.0 / bpm
    n = int(np.floor((first + 0.02) / p))              # back to the first beat of the new version (or on to it)
    out[0] = [first - n * p, bpm, (beat - 1 - n) % 4 + 1]
    if any(b[0] <= a[0] for a, b in zip(out, out[1:])):
        return None
    cues = []
    for c in rb.get("cues") or []:
        try:
            to = moved(stretches, float(c["Start"]) - s_old)
            end = moved(stretches, float(c["End"]) - s_old) if "End" in c else None
        except (KeyError, ValueError):
            continue
        if to is not None and ("End" not in c or end is not None):
            cues.append({**c, "Start": f"{to + s_new:.3f}", **({"End": f"{end + s_new:.3f}"} if end is not None else {})})
    line = _phrase_line(g, stretches) if g.get("phrase") in ("cues", "tap") else None
    return {"source": new_file, "duration": duration, "markers": [[round(max(0.0, t + s_new), 4), b, n] for t, b, n in out],
            "cues": cues, "shift": round(s_new, 4), "phrase": round(line + s_new, 4) if line is not None else None,
            "carried": True}


# --- the end ----------------------------------------------------------------------------------------------------------------

def finish(lib, track_id: int, grid: dict | None, stretches: list | None) -> None:
    """The PC's results for a swapped song: `grid` worked out on the new version, `stretches` where the old one sits in
    it ([] or None: they couldn't be lined up)."""
    from .analysis import GRID_VERSION

    t = lib.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    held = json.loads(t["carry"])
    old = held["grid"]
    bar = 240.0 / old["bpm"]
    good = in_step([list(map(float, s)) for s in stretches or []], bar)
    rb = carried_rekordbox(held["rb"], old, good, t["file_path"], float(t["duration_s"] or 0)) if held["rb"] and good else None
    fix = None
    if good and held["fix"]:
        f = mix.load_fix(json.dumps(held["fix"]))
        if rb is not None and f["tap"] is None:
            fix = held["fix"]                          # (whole beats and ms on the same bars)
        elif (line := _phrase_line(old, good)) is not None:
            bpm = f["bpm"] if f["tap"] is not None else old["bpm"]
            fix = {"tap": round(line, 4), **({"bpm": bpm} if bpm else {})}
    if good and rb is None and fix is None and held["transitions"]:
        line = _phrase_line(old, good)
        if line is not None:
            grid = {**(grid or {"v": GRID_VERSION, "phrase_bars": 8, "agreement": 0.0}), "bpm": old["bpm"],
                    "first_beat": round((line + 0.02) % bar - 0.02, 4), "drop": round(line, 3), "carried": True}
    with lib:
        lib.execute("UPDATE tracks SET grid = ?, grid_fix = ?, rb_grid = coalesce(?, rb_grid),"
                    " rb_grid_at = CASE WHEN ? THEN datetime('now') ELSE rb_grid_at END, carry = NULL,"
                    " grid_checked_at = datetime('now') WHERE id = ?",
                    (json.dumps(grid) if grid else None, json.dumps(fix) if fix else None,
                     json.dumps(rb) if rb else None, rb is not None, track_id))
    new = mix.grid_of(lib.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone())
    kept = lost = 0
    for tr in held["transitions"]:
        ok = True
        for side, col in (("a_track", "a_out_bar"), ("b_track", "b_in_bar")):
            if tr[side] != track_id:
                continue
            at = mix._at_bar(old, tr[col])
            to = moved(good, at, mix._at_bar(old, tr[col] + tr["bars"]), slack=bar) if new else None
            i = min(range(len(new["bars"])), key=lambda i: abs(new["bars"][i] - to)) if to is not None else None
            if i is None or abs(new["bars"][i] - to) > 0.06:
                ok = False
                break
            with lib:
                lib.execute(f"UPDATE transitions SET {col} = ? WHERE a_track = ? AND b_track = ?",
                            (i, tr["a_track"], tr["b_track"]))
        if ok:
            kept += 1
        else:
            lost += 1
            with lib:
                lib.execute("DELETE FROM transitions WHERE a_track = ? AND b_track = ?", (tr["a_track"], tr["b_track"]))
            db.log_event(lib, "transition_reset", a=tr["a_track"], b=tr["b_track"], reason="not in the new version")
    db.release_audio(lib, held["file"])
    db.log_event(lib, "grid_carried", track_id=track_id, stretches=stretches or [], in_step=bool(good),
                 rekordbox=None if held["rb"] is None else rb is not None, fix=None if not held["fix"] else fix is not None,
                 transitions_kept=kept, transitions_reset=lost)
