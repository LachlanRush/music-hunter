"""My 8-bar marks and transitions, kept when a song is swapped for another version (thread #164, extended.py).

When a song I've marked, or saved a transition for, is swapped, what it had is held in `tracks.carry`: the old file, its
bars, my marks and its saved transitions. The PC lines up the old file with the new one (align.py) when it works out the
new one's beat grid; then `finish` moves everything to the same moments of the music:

- **The beat grid** is the new file's own (Rekordbox's, rbgrid.py).
- **My marks** go to the same moments.
- **A saved transition** keeps its place and length: its bars are renumbered. If the new version doesn't have that part of
  the song (or the two can't be lined up), it goes back to automatic.

Until then the song has no grid, so a set plays it without mixing; it's a matter of minutes with the PC on.
"""

import json
from pathlib import Path

from . import db, mix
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
    if not trans and not g["marks"]:
        return None                                   # (its grid is simply worked out on the new file)
    return json.dumps({"file": t["file_path"], "duration_s": t["duration_s"], "transitions": trans, "tries": 0,
                       "grid": {"bpm": g["bpm"], "bars": g["bars"]}, "marks": [g["bars"][i] for i in g["marks"]]})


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


# --- the end ----------------------------------------------------------------------------------------------------------------

def finish(lib, track_id: int, grid: dict | None, stretches: list | None) -> None:
    """The PC's results for a swapped song: `grid` worked out on the new version, `stretches` where the old one sits in
    it ([] or None: they couldn't be lined up)."""
    t = lib.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    held = json.loads(t["carry"])
    old = held["grid"]
    bar = 240.0 / old["bpm"]
    good = in_step([list(map(float, s)) for s in stretches or []], bar)
    marks = [to for m in held.get("marks") or [] if (to := moved(good, m)) is not None]
    with lib:
        lib.execute("UPDATE tracks SET grid = ?, grid_fix = ?, carry = NULL, grid_checked_at = datetime('now') WHERE id = ?",
                    (json.dumps(grid) if grid else None,
                     json.dumps({"eights": [round(m, 4) for m in marks]}) if marks else None, track_id))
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
                 marks_kept=len(marks), marks_lost=len(held.get("marks") or []) - len(marks),
                 transitions_kept=kept, transitions_reset=lost)
