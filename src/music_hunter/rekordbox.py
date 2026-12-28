"""Rekordbox's own beat grids, read back from the laptop (2026-11-14, feedback #54, my choice): our phrase marks go on
Rekordbox's grid rather than ours, since its bar 1 is right more often (checked against my hand-set drops: our phrase
lines passed through 12 of 14 on its bars, 9 on ours).

I export Rekordbox's collection (File > Export Collection in xml format) into a folder in my Songs share; Syncthing
brings it to the Pi, which reads each synced song's grid and cues from it and deletes the file. The PC then finds the
phrases on those bars (grid.phrases), and rekordbox.xml carries memory cues on them (ends()): on my own cues' phrases
when I've set some, else on those the PC found. Rekordbox's grid and my own cues are written back as they were, so
importing rekordbox.xml doesn't change them.

2026-12-20: the laptop's files are each song as it plays in its playlist, so a set at 142 BPM sends Rekordbox copies
sped up to 142: an export's times and tempos are converted back to the original's (the grid is kept once per song, in
the original's time, and read at whatever speed it's played). My cues give the 8-bar phrases (only their spacing: a
hot cue on bar 25 means phrases start on bars 1, 9, 17 …), and rekordbox.xml carries Rekordbox's grid and unnamed
memory cues every 16 bars, 5 from the start and 5 back from the end (ends()), my hot cues left out.
"""
import mmap
import struct
from collections import Counter

import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

from . import db
from .config import CONFIG, path, resolve

OURS = re.compile(r"^([+-]\d+|0|Drop)$")      # names of the memory cues we write (and the hot cue A we once wrote)
_failed: set = set()
_seen: set = set()


def inbox() -> Path:
    return Path(CONFIG["sync"]["rekordbox_inbox"])


def _shift() -> float:
    return CONFIG.get("grid", {}).get("rekordbox_shift_s", 0.048)


def shift_of(rb: dict) -> float:
    """How much later Rekordbox's times are than ours for the audio its grid is in (the original's)."""
    return float(rb.get("shift", _shift()))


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
    to skip (Rekordbox doesn't), plus [grid] rekordbox_lag_s. 2026-12-20: the 0.048 s taken for every song since
    2026-11-14 is right for the usual 1600-sample lead-in (36 ms + 12); four songs with none sat 35 ms out, and our own
    sped-up copies have 1024. None: not an M4A we can read."""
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
                        return media_time / scale + CONFIG.get("grid", {}).get("rekordbox_lag_s", 0.012)
    except (OSError, ValueError, struct.error, IndexError):
        return None
    return None


def fill_shifts(lib) -> int:
    """Rekordbox grids read before 2026-12-20 took a 48 ms lead-in for every song: each gets its own file's."""
    n = 0
    for t in lib.execute("SELECT id, file_path, rb_grid FROM tracks WHERE rb_grid IS NOT NULL").fetchall():
        rb = json.loads(t["rb_grid"])
        if "shift" in rb or not valid(rb, t["file_path"]):
            continue
        s = lead_in(resolve(t["file_path"]))
        if s is None:
            continue
        with lib:
            lib.execute("UPDATE tracks SET rb_grid = ? WHERE id = ?", (json.dumps({**rb, "shift": round(s, 4)}), t["id"]))
        n += 1
    return n


def phrase_of(markers: list, cues: list, duration: float) -> float | None:
    """A bar that starts an 8-bar phrase, from my cues' spacing: the bars my hot cues sit on (else my memory cues),
    counted in 8s; the most common count wins. Where in the song I put them means nothing (2026-12-20)."""
    from .grid import rekordbox_downbeats

    bars = rekordbox_downbeats(markers, duration + 1)
    hot = [c for c in cues if c.get("Type", "0") == "0" and c.get("Num", "-1") != "-1"]
    votes = Counter()
    for c in hot or [c for c in cues if c.get("Type", "0") == "0"]:
        try:
            t = float(c["Start"])
        except (KeyError, ValueError):
            continue
        if not bars:
            break
        i = min(range(len(bars)), key=lambda j: abs(bars[j] - t))
        if abs(bars[i] - t) <= 0.06:
            votes[i % 8] += 1
    if not votes:
        return None
    k = votes.most_common(1)[0][0]
    return round(bars[k], 4) if k < len(bars) else None

def _synced() -> dict:
    """Every synced file, by its path on the laptop (lower case): (track id, the audio it was copied from, the speed
    it was copied at, the file in the share, the tempo it was made for if made to 5 decimals: sync.py's "exact")."""
    laptop = CONFIG["sync"]["laptop_folder"].replace("\\", "/").rstrip("/")
    root = Path(CONFIG["sync"]["folder"])
    out = {}
    for f in (path("data") / "sync").glob("*.json"):
        st = json.loads(f.read_text())
        for tid, d in st.get("tracks", {}).items():
            out[f"{laptop}/{st['folder']}/{d['file']}".lower()] = (
                int(tid), d["source"], float(d.get("rate") or 1.0), root / st["folder"] / d["file"],
                d.get("bpm") if d.get("exact") else None)
    return out


def _location(loc: str) -> str:
    loc = unquote(loc)
    for p in ("file://localhost/", "file:///"):
        if loc.startswith(p):
            loc = loc[len(p):]
    return loc.replace("\\", "/").lower()


def _is_ours(m: dict) -> bool:
    return bool(OURS.match(m.get("Name", ""))) and m.get("Num") in ("-1", "0")


def import_file(lib, f: Path) -> dict:
    """Read one Rekordbox collection export: each synced song's grid (TEMPO markers) and my own cues."""
    from . import mix

    synced = _synced()
    found = changed = stale = 0
    seen: set = set()
    root = ET.parse(f).getroot()
    for t in root.iterfind("./COLLECTION/TRACK"):
        hit = synced.get(_location(t.get("Location", "")))
        if hit is None:
            continue
        tid, source, rate, copy, made_for = hit
        raw = [[float(m.get("Inizio")), float(m.get("Bpm")), int(m.get("Battito", "1"))] for m in t.iterfind("TEMPO")]
        if not raw:
            continue                                 # not analysed in Rekordbox yet
        if rate != 1.0 and made_for and abs(sorted(m[1] for m in raw)[len(raw) // 2] - made_for) > 0.005:
            # A copy made to the exact tempo, read at another: Rekordbox's grid is still the one for the copy before
            # (made again since, at another speed). Its Size isn't a guide: Rekordbox kept the old one (Planet Groove).
            # An exact copy reads exactly its tempo (written as 142.00); 2026-12-20's stale ones read 141.84–142.03.
            stale += 1
            continue
        if tid in seen:
            continue                                 # (a song in two synced playlists: its first copy)
        row = lib.execute("SELECT rb_grid, file_path FROM tracks WHERE id = ?", (tid,)).fetchone()
        if row is None or row["file_path"] != source:
            continue
        # Into the original's time: our copy's lead-in off, the speed undone, the original's lead-in on.
        s_c, s_o = lead_in(copy), lead_in(resolve(source))
        s_o = _shift() if s_o is None else s_o
        s_c = s_o if s_c is None or rate == 1.0 else s_c
        conv = lambda x: round((float(x) - s_c) * rate + s_o, 4)
        markers = [[conv(i), round(b / rate, 2), n] for i, b, n in raw]
        cues = [{**c, **({"Start": f"{conv(c['Start']):.3f}"} if "Start" in c else {}),
                 **({"End": f"{conv(c['End']):.3f}"} if "End" in c else {})}
                for c in (dict(m.attrib) for m in t.iterfind("POSITION_MARK")) if not _is_ours(c)]
        duration = float(t.get("TotalTime") or 0) * rate
        new = {"source": source, "duration": duration, "markers": markers, "cues": cues, "shift": round(s_o, 4),
               "phrase": phrase_of(markers, cues, duration)}
        old = json.loads(row["rb_grid"]) if row["rb_grid"] else None
        found += 1
        seen.add(tid)
        with lib:
            if old is None or old["markers"] != markers or old["source"] != source:
                changed += 1                         # the PC finds the phrases on the new bars
                lib.execute("UPDATE tracks SET rb_grid = ?, rb_grid_at = datetime('now') WHERE id = ?",
                            (json.dumps(new), tid))
            elif old != new:
                lib.execute("UPDATE tracks SET rb_grid = ? WHERE id = ?", (json.dumps(new), tid))
        mix.true_bpm(lib, tid)                       # the song's tempo is its grid's: Set to BPM's copies follow
    return {"songs": found, "new_grids": changed, "stale": stale}


def valid(rb: dict | None, file_path: str | None) -> bool:
    """Rekordbox's grid still describes the audio we have (not if the song was swapped for another version since)."""
    return bool(rb and rb.get("markers") and rb.get("source") == file_path)


def for_new_file(lib, track_id: int, new: str) -> str | None:
    """Rekordbox's grid for the same recording in another file (its ~256 kbps M4A in place of the ~130): the times moved
    by the difference between the two files' lead-ins. None if there's none that holds."""
    t = lib.execute("SELECT rb_grid, file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    rb = json.loads(t["rb_grid"]) if t["rb_grid"] else None
    if not valid(rb, t["file_path"]):
        return None
    lead = lead_in(resolve(new))
    lead = _shift() if lead is None else lead
    d = lead - shift_of(rb)
    out = {**rb, "source": new, "shift": round(lead, 4),
           "markers": [[round(max(0.0, m[0] + d), 4), *m[1:]] for m in rb["markers"]],
           "cues": [{**c, **{k: f"{float(c[k]) + d:.3f}" for k in ("Start", "End") if k in c}} for c in rb.get("cues") or []]}
    if rb.get("phrase") is not None:
        out["phrase"] = round(rb["phrase"] + d, 4)
    return json.dumps(out)


def downbeats(rb: dict, duration: float) -> list[float]:
    from .grid import rekordbox_downbeats

    return rekordbox_downbeats(rb["markers"], max(duration, rb.get("duration") or 0) + 1)


def key(rb: dict) -> str:
    """Which grid a phrase result belongs to."""
    return json.dumps(rb["markers"])


def marks(rb: dict, g: dict | None, duration: float, rate: float = 1.0, lead: float | None = None) -> str:
    """rekordbox.xml's part for one song, as its copy on the laptop plays (sped up by `rate`; `lead`: that file's
    lead-in, lead_in()): Rekordbox's grid, and unnamed memory cues every [grid] cue_bars bars on the song's phrases as
    the app has them (g: mix.grid_of, my 8-bar spacing from my cues, or my tap in the app), ends() of them. My hot cues
    aren't written (2026-12-20, my choice)."""
    s_o = shift_of(rb)
    s_c = s_o if lead is None or rate == 1.0 else lead
    back = lambda t: (t - s_o) / rate + s_c                   # the original's Rekordbox time → the copy's
    out = [f'      <TEMPO Inizio="{max(0.0, back(m[0])):.3f}" Bpm="{m[1] * rate:.2f}" Metro="4/4" Battito="{m[2]}"/>'
           for m in rb["markers"]]
    if g and g.get("bars"):
        bars = g["bars"]                                          # (our time: Rekordbox's less its lead-in)
        out += [f'      <POSITION_MARK Name="" Type="0" Start="{bars[i] / rate + s_c:.3f}" Num="-1"/>'
                for i in ends(g, duration)]
    return "\n" + "\n".join(out) + "\n    "


def ends(g: dict, duration: float) -> list[int]:
    """The bars that get a memory cue (2026-12-20, my choice): every [grid] cue_bars bars counted from the song's first
    phrase line and back from its last, [grid] cues_each_end each side, neither of those two lines marked. The last is
    where the music ends, on the end's own phrases when they're off the start's (mix.music_end, as for a transition);
    counted back from it, a cue that would fall on or before the start's last one is left out. When the end's phrases
    are off the start's (bars added mid-song: grid.end_phrases), they're counted back only to where they begin
    (`split`), and the start's go on before that, less a line in the 8 bars before it (the added bars).
    Rekordbox keeps 10 memory cues a song, loops included (2026-12-20: 28 written, 10 imported), shows no names on the
    waveform and drops their colours."""
    from . import mix

    cfg = CONFIG.get("grid", {})
    step, each = int(cfg.get("cue_bars", 16)), int(cfg.get("cues_each_end", 5))
    first = g["anchor"] % 8
    last = mix.music_end(g, duration)
    split = g.get("split")
    if split is not None and (last - first) % 8 and first < split < last:
        lines = list(range(first + step, split - 7, step)) + list(range(last - step, split - 1, -step))[::-1]
        head = lines[:each]
        return head + [i for i in lines[-each:] if i > (head[-1] if head else first)]
    head = [i for i in (first + step * n for n in range(1, each + 1)) if i < last]
    tail = [i for i in (last - step * n for n in range(each, 0, -1)) if i > (head[-1] if head else first)]
    return head + tail


def check() -> None:
    """Read any export waiting in the folder, then delete it. A file still being written (changed in the last 15 s)
    waits for the next look."""
    box = inbox()
    if not box.parent.exists():
        return                                       # (not on the Pi)
    if not box.exists():
        box.mkdir()
        db.log_event(db.connect_library(), "rekordbox_inbox_made", folder=str(box))
    for f in sorted(box.iterdir()):
        if f.name not in _seen:                      # what arrives (Syncthing's own temporary files included)
            _seen.add(f.name)
            db.log_event(db.connect_library(), "rekordbox_inbox_file", file=f.name, bytes=f.stat().st_size)
        if f.name.startswith(".") or f.suffix.lower() != ".xml" or not f.is_file():
            continue
        st = f.stat()
        if time.time() - st.st_mtime < 15 or (f.name, st.st_mtime, st.st_size) in _failed:
            continue
        lib = db.connect_library()
        try:
            res = import_file(lib, f)
        except Exception as e:  # noqa: BLE001 — a damaged file stays (and isn't tried again until it changes)
            _failed.add((f.name, st.st_mtime, st.st_size))
            db.log_event(lib, "rekordbox_import_failed", file=f.name, error=str(e)[:300])
            continue
        f.unlink(missing_ok=True)
        db.set_setting(lib, "rekordbox_last_import", {"file": f.stem, **res})   # named in rekordbox.xml (sync.py)
        db.log_event(lib, "rekordbox_import", file=f.name, **res)
        from . import sync
        sync.request()


def _watch() -> None:
    while True:
        try:
            check()
        except Exception as e:  # noqa: BLE001 — never stops
            db.log_event(db.connect_library(), "rekordbox_watch_failed", error=str(e)[:200])
        time.sleep(CONFIG["sync"].get("rekordbox_check_s", 30))


def start() -> None:
    box = inbox()
    db.log_event(db.connect_library(), "rekordbox_inbox", folder=str(box), share=box.parent.exists(), exists=box.exists(),
                 files=sorted(f.name for f in box.iterdir()) if box.exists() else None)
    threading.Thread(target=_watch, daemon=True, name="rekordbox-inbox").start()
