"""What Rekordbox needs in rekordbox.xml for one song (sync.py): its beat grid and memory cues on its 8-bar lines, in the
time of the file on the laptop.

The grids are Rekordbox's own, worked out on the PC (rbgrid.py, SPEC.md §20.21). Until 2026-12-31 they came from exports of
its collection dropped in the Songs share; those aren't read any more.

Rekordbox's times are later than the player's by an M4A's lead-in (lead_in), and the laptop's files are each song as it
plays in its playlist, so a set at 142 BPM has copies sped up to 142: grids are kept in the player's time for the original
and written for each copy at its speed.
"""

import mmap
import struct
from pathlib import Path

from .config import CONFIG

USUAL_LEAD_S = 0.048       # an M4A whose lead-in can't be read


def lag() -> float:
    """How much later still Rekordbox puts its beats than we hear them ([grid] rekordbox_lag_s)."""
    return float(CONFIG.get("grid", {}).get("rekordbox_lag_s", 0.012))


def _atoms(buf, start: int, end: int):
    while start + 8 <= end:
        size, kind = struct.unpack(">I4s", buf[start:start + 8])
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", buf[start + 8:start + 16])[0], 16
        elif size == 0:
            size = end - start
        if size < head:
            return
        yield kind, start + head, min(start + size, end)
        start += size


def lead_in(f: Path) -> float | None:
    """How much later Rekordbox's times are than ours in this M4A: the encoder's lead-in its edit list tells our decoder
    to skip (Rekordbox doesn't), plus lag(). Usually 1600 samples (36 ms + 12), sometimes none; our own sped-up copies
    have 1024. None: not an M4A we can read."""
    try:
        with open(f, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as buf:
            for kind, a, b in _atoms(buf, 0, len(buf)):
                if kind != b"moov":
                    continue
                for tk, ta, tb in _atoms(buf, a, b):
                    if tk != b"trak":
                        continue
                    media_time, scale, sound = 0, None, False
                    for k, x, y in _atoms(buf, ta, tb):
                        if k == b"edts":
                            for ek, ex, ey in _atoms(buf, x, y):
                                if ek == b"elst":
                                    v, n = buf[ex], struct.unpack(">I", buf[ex + 4:ex + 8])[0]
                                    for i in range(n):
                                        o = ex + 8 + i * (20 if v else 12)
                                        mt = (struct.unpack(">q", buf[o + 8:o + 16]) if v else
                                              struct.unpack(">i", buf[o + 4:o + 8]))[0]
                                        if mt >= 0:
                                            media_time = mt
                                            break
                        elif k == b"mdia":
                            for mk, mx, my in _atoms(buf, x, y):
                                if mk == b"mdhd":
                                    scale = struct.unpack(">I", buf[mx + (20 if buf[mx] else 12):][:4])[0]
                                elif mk == b"hdlr":
                                    sound = buf[mx + 8:mx + 12] == b"soun"
                    if sound and scale:
                        return media_time / scale + lag()
    except (OSError, ValueError, struct.error, IndexError):
        return None
    return None


def marks(g: dict, duration: float, rate: float = 1.0, lead: float | None = None) -> str:
    """rekordbox.xml's part for one song, as its copy on the laptop plays (sped up by `rate`; `lead`: that file's
    lead-in, lead_in()): the beat grid (g: mix.grid_of), and unnamed memory cues on its 8-bar lines (cues())."""
    s = USUAL_LEAD_S if lead is None else lead
    at = lambda t: max(0.0, t / rate + s)
    out = [f'      <TEMPO Inizio="{at(t):.3f}" Bpm="{bpm * rate:.2f}" Metro="4/4" Battito="{int(beat)}"/>'
           for t, bpm, beat in g["markers"]]
    out += [f'      <POSITION_MARK Name="" Type="0" Start="{at(g["bars"][i]):.3f}" Num="-1"/>' for i in cues(g, duration)]
    return "\n" + "\n".join(out) + "\n    "


def cues(g: dict, duration: float) -> list[int]:
    """The bars that get a memory cue (2026-12-20, my choice): 8-bar lines [grid] cue_bars bars apart, counted from the
    song's first and back from the one its music ends on (mix.music_end), [grid] cues_each_end each side, neither of
    those two marked. Counted back, a cue that would fall on or before the start's last one is left out, and so is a
    line cut short by bars added mid-song. Rekordbox keeps 10 memory cues a song (2026-12-20: 28 written, 10 imported),
    shows no names on the waveform and drops their colours."""
    from . import mix

    cfg = CONFIG.get("grid", {})
    step, each = int(cfg.get("cue_bars", 16)), int(cfg.get("cues_each_end", 5))
    lines = g["eights"]
    if not lines:
        return []
    first, last = lines[0], mix.music_end(g, duration)
    whole = [i for i, n in zip(lines, [*lines[1:], lines[-1] + 8]) if first < i < last and min(n, last) - i >= 8]

    def walk(order: list[int], start: int) -> list[int]:
        out, at = [], start
        for i in order:
            if abs(i - at) >= step and len(out) < each:
                out.append(i)
                at = i
        return out
    head = walk(whole, first)
    return head + [i for i in reversed(walk(whole[::-1], last)) if i > (head[-1] if head else first)]
