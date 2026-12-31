"""Rekordbox's beat grid for a song, worked out on the PC without Rekordbox (SPEC.md §20.21, thread #202).

`rbgrid/built/rbgrid` is the beat-grid part of DEADBEA7, an open copy of Rekordbox 7's analysis (rbgrid/build.py builds
it). With Rekordbox's "Use high precision BeatGrid analysis" on, its grids are Rekordbox's: on 7 songs analysed afresh in
7.2.19 (2026-12-31) every marker was the same to the millisecond, beat numbers too.

It reads MP3, FLAC and M4A; anything else (the .webm files YouTube gives) goes through FLAC first. Rekordbox counts time
from the start of an M4A's encoded audio, the player from where its lead-in ends (rekordbox.lead_in): the markers given
here are in the player's time.
"""

import json
import math
import subprocess
from pathlib import Path

from .config import CONFIG
from .rekordbox import lag, lead_in

HOME = Path(__file__).resolve().parents[2] / "rbgrid" / "built"
OFF_MS = 1.0               # a beat further than this off the beats so far starts a new marker
TIMEOUT_S = 180


def available() -> bool:
    return bool(CONFIG.get("grid", {}).get("rekordbox_analysis", True)) and (HOME / "rbgrid").exists() \
        and (HOME / "assets" / "dbn_tables.bin").exists()


def markers(beats: list) -> list[list]:
    """Rekordbox's TEMPO markers [ms, BPM, beat in the bar] from its beats [[ms, beat in the bar, BPM × 100], …]: one,
    and another only where the beats leave its line or the count breaks. (Its own exports add some for rounding, under
    a millisecond.)"""
    out: list[list] = []
    for ms, n, bpm in beats:
        ms, n = math.floor(ms), int(n)
        if out:
            start, b, first = out[-1]
            p = 60000.0 / b
            k = round((ms - start) / p)
            if abs(ms - (start + k * p)) <= OFF_MS and (first - 1 + k) % 4 + 1 == n:
                continue
        out.append([ms, bpm / 100.0, n])
    return out


def run(file: Path) -> dict:
    """{"bpm", "markers": [[s, BPM, beat in the bar], …] in the player's time, "phrases": [s, …] where Rekordbox's own
    phrases (intro, verse, chorus …) start}. Raises if the song can't be analysed."""
    made = None
    try:
        head = file.read_bytes()[:12]
        m4a = head[4:8] == b"ftyp"
        name = file
        if m4a or head[:4] == b"fLaC":
            if file.suffix.lower() != (".m4a" if m4a else ".flac"):    # (the tool goes by the name)
                name = made = file.with_name(file.name + (".m4a" if m4a else ".flac"))
                made.unlink(missing_ok=True)
                made.symlink_to(file.resolve())
        else:
            name = made = file.with_name(file.name + ".flac")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(file), "-vn", "-c:a", "flac", "-sample_fmt", "s16",
                            str(made)], check=True, capture_output=True, timeout=TIMEOUT_S)
        r = subprocess.run([str(HOME / "rbgrid"), "-assets", str(HOME / "assets"), str(name)], capture_output=True,
                           text=True, timeout=TIMEOUT_S, env={"GOMAXPROCS": "4"})   # (nothing of ours: no tokens)
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[-200:] or f"exit {r.returncode}")
        got = json.loads(r.stdout)
        if len(got["beats"]) < 8:
            raise RuntimeError("no beats found")
        shift = lead_in(file) if m4a else None
        shift = lag() if shift is None else shift
        at = lambda ms: round(ms / 1000.0 - shift, 5)
        beats = got["beats"]
        return {"bpm": got["bpm"], "markers": [[at(ms), b, n] for ms, b, n in markers(beats)],
                "phrases": [at(beats[b - 1][0]) for b, _ in got.get("phrases") or [] if 1 <= b <= len(beats)]}
    finally:
        if made is not None:
            made.unlink(missing_ok=True)


def eight_line(bars: list[float], phrases: list[float], before: float | None = None) -> tuple[int, float] | None:
    """Which bars start a new 8, from where Rekordbox's phrases start: they nearly all fall on those lines. Returns a
    bar on them (0–7) and the share of phrases that agree, or None with too few to tell. `before`: only the phrases up
    to there (s), where bars added mid-song move the later ones. On the 23 songs whose 8s I'd set by hand (2026-12-31)
    it was right on all; counting from bar 1 on 22, the biggest changes in the sound (grid.phrases) on 20."""
    def vote(until: float) -> list[int]:
        out = []
        for t in phrases:
            i = min(range(len(bars)), key=lambda k: abs(bars[k] - t))
            if t < until and abs(bars[i] - t) < 0.05:
                out.append(i % 8)
        return out
    if not bars:
        return None
    got = vote(before if before is not None else math.inf)
    if len(got) < 3 and before is not None:
        got = vote(math.inf)
    if len(got) < 3:
        return None
    best = max(range(8), key=lambda k: (got.count(k), -k))      # (a tie: the earlier bar)
    return best, got.count(best) / len(got)
