"""A song's EQ (2026-12-10): lows / mids / highs in dB, one per song (every playlist, the laptop copies).

While it's being set the player applies it live; once chosen it's rendered into the song's copies (tempo.py: the
Set to BPM copy, or a copy at the song's own tempo when only the EQ differs) and the laptop's files (sync.py). The
same three RBJ biquads everywhere (a low shelf, a wide bell, a high shelf; shelves at Q 0.707, which is the slope Web
Audio's shelves use), so what's heard live is what's rendered.

A rendered copy with a boost is made `headroom` dB quieter (the largest boost), so nothing clips; the player adds it
back to the song's levelling gain.
"""

import json

from .config import CONFIG

CFG = CONFIG["eq"]
BANDS = ("low", "mid", "high")


def clean(eq: dict | None) -> dict | None:
    """Valid band values (clamped, rounded to step_db), or None for flat."""
    if not eq:
        return None
    step, top = CFG["step_db"], CFG["max_db"]
    out = {}
    for b in BANDS:
        v = float(eq.get(b) or 0)
        out[b] = max(-top, min(top, round(v / step) * step)) + 0.0
    return out if any(out.values()) else None


def load(text: str | None) -> dict | None:
    try:
        return clean(json.loads(text)) if text else None
    except (ValueError, TypeError):
        return None


def dump(eq: dict | None) -> str | None:
    eq = clean(eq)
    return json.dumps(eq) if eq else None


def tag(eq: dict | None) -> str:
    """For file names and URLs: "3_0_-1.5"; "" for flat."""
    eq = clean(eq)
    return "_".join(f"{eq[b]:g}" for b in BANDS) if eq else ""


def from_tag(t: str | None) -> dict | None:
    if not t:
        return None
    try:
        return clean(dict(zip(BANDS, (float(x) for x in t.split("_")))))
    except ValueError:
        return None


def headroom(eq: dict | None) -> float:
    eq = clean(eq)
    return max([0.0] + list(eq.values())) if eq else 0.0


def filters(eq: dict | None, with_headroom: bool = True) -> list[str]:
    """ffmpeg audio filters for the EQ (empty for flat)."""
    eq = clean(eq)
    if not eq:
        return []
    out = []
    h = headroom(eq)
    if with_headroom and h:
        out.append(f"volume={-h:g}dB")
    if eq["low"]:
        out.append(f"lowshelf=f={CFG['low_hz']}:t=q:w=0.7071:g={eq['low']:g}")
    if eq["mid"]:
        out.append(f"equalizer=f={CFG['mid_hz']}:t=q:w={CFG['mid_q']}:g={eq['mid']:g}")
    if eq["high"]:
        out.append(f"highshelf=f={CFG['high_hz']}:t=q:w=0.7071:g={eq['high']:g}")
    return out


def view() -> dict:
    """For the page: the bands' frequencies and range."""
    return {"low_hz": CFG["low_hz"], "mid_hz": CFG["mid_hz"], "mid_q": CFG["mid_q"], "high_hz": CFG["high_hz"],
            "max_db": CFG["max_db"], "step_db": CFG["step_db"]}
