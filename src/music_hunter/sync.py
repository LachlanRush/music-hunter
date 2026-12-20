"""Playlists on the laptop (SPEC.md §19): a Sync switch per playlist keeps <folder>/<playlist name>/<Artist - Title>.m4a
in my Songs share, which Syncthing keeps the same on the laptop, plus a rekordbox.xml with the playlists and stars.
Since 2026-12-10 the playlist's folder holds each song as it plays there (Set to BPM's stretch, the song's EQ), and
Originals/<the same path>/ the originals.
A file deleted on the laptop comes back while it's still in the playlist; other songs in the share are never touched.

Only M4A files go in (Rekordbox can't read the Opus the app downloads at first), so a track appears once the PC has
fetched its M4A. To rate tracks aren't synced. A track that leaves the playlist leaves the folder, and only files this
code put there are ever deleted (each playlist's list is kept in data/sync/); switching Sync off leaves the files.
"""

import json
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import quoteattr

from . import db
from .config import CONFIG, path, resolve
from .ratings import _safe

CFG = CONFIG["sync"]
_lock = threading.Lock()
_thread: threading.Thread | None = None
_again = False


def setting(pid: int) -> str:
    return f"sync:{pid}"


def is_on(lib, pid: int) -> bool:
    return bool(db.get_setting(lib, setting(pid), False))


def set_on(lib, pid: int, on: bool) -> None:
    db.set_setting(lib, setting(pid), bool(on))
    request()


def _list_file(pid: int) -> Path:
    return path("data") / "sync" / f"{pid}.json"


def _load(pid: int) -> dict:
    f = _list_file(pid)
    return json.loads(f.read_text()) if f.exists() else {"folder": None, "tracks": {}}


def _save(pid: int, state: dict) -> None:
    f = _list_file(pid)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".part")
    tmp.write_text(json.dumps(state))
    tmp.replace(f)


def _tracks(lib, pid: int) -> list:
    """The playlist's tracks that belong on the laptop (reviewed, not To rate), best stars first."""
    return lib.execute(
        "SELECT t.id, t.artist, t.title, t.file_path, t.art_path, t.duration_s, t.bpm, t.quality, t.eq, pt.stars"
        " FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
        " WHERE pt.playlist_id = ? AND pt.status != 'added' ORDER BY pt.stars IS NULL, pt.stars DESC, t.id",
        (pid,)).fetchall()


def state(lib, pid: int) -> dict:
    """For the Sync button: how many of the playlist's tracks are in the folder on the Pi, and (2026-12-07) how many
    of those the laptop has (None while unknown: Syncthing not reachable or no API key)."""
    tracks, st = _tracks(lib, pid), _upgrade(pid, _load(pid))
    kept = st["tracks"]
    on = is_on(lib, pid)
    plan = _plan(lib, pid, tracks) if on else {}
    ready = sum(1 for t in tracks if (d := kept.get(str(t["id"]))) and d["source"] == t["file_path"]
                and (not on or (d.get("rate") == plan[str(t["id"])]["rate"] and d.get("eq", "") == plan[str(t["id"])]["eq"])))
    out = {"on": on, "tracks": len(tracks), "ready": ready, "laptop": None}
    if on and st["folder"]:
        ids = {str(t["id"]) for t in tracks}
        out["laptop"] = Laptop.progress(lib, st["folder"], [d for k, d in kept.items() if k in ids])
    return out


class Laptop:
    """What the laptop has, from the Pi's Syncthing: a file counts once Syncthing has scanned it at the size we wrote
    and the laptop no longer needs it. Two requests for every playlist together (the folder's index under Playlists and
    the laptop's still-needed list), refreshed in the background at most every syncthing_check_s, so the playlist's
    own request never waits on Syncthing."""

    cache: dict | None = None          # {"at", "index": {path: size}, "need": set, "connected", "prefix"}
    busy = False
    lock = threading.Lock()

    @classmethod
    def progress(cls, lib, rel: str, files: list[dict]) -> dict | None:
        cls._refresh(lib)
        c = cls.cache
        if not c:
            return None
        base = f"{c['prefix']}/{rel}" if c["prefix"] else rel
        done = 0
        for d in files:
            name = f"{base}/{d['file']}"
            if c["index"].get(name) == d.get("size") and name not in c["need"]:
                done += 1
        return {"done": done, "connected": c["connected"]}

    @classmethod
    def _refresh(cls, lib) -> None:
        import time

        if cls.cache and time.time() - cls.cache["at"] < CFG.get("syncthing_check_s", 10):
            return
        key = db.get_setting(lib, "syncthing_api_key") or __import__("os").environ.get("SYNCTHING_API_KEY")
        if not key or not CFG.get("syncthing_url"):
            return
        with cls.lock:
            if cls.busy:
                return
            cls.busy = True
        threading.Thread(target=cls._fetch, args=(key,), daemon=True).start()

    @classmethod
    def _fetch(cls, key: str) -> None:
        import time

        import requests

        try:
            url, folder, dev = CFG["syncthing_url"].rstrip("/"), CFG["syncthing_folder"], CFG["syncthing_device"]
            h = {"X-API-Key": key}

            def get(p, **params):
                r = requests.get(f"{url}{p}", headers=h, params=params, timeout=15)
                r.raise_for_status()
                return r.json()
            root = Path(get(f"/rest/config/folders/{folder}")["path"])
            try:
                prefix = Path(CFG["folder"]).relative_to(root).as_posix()
            except ValueError:
                return
            prefix = "" if prefix == "." else prefix
            index: dict = {}

            def walk(items, at):
                for it in items or []:
                    name = f"{at}/{it['name']}" if at else it["name"]
                    if "DIRECTORY" in it.get("type", ""):
                        walk(it.get("children"), name)
                    else:
                        index[name] = it.get("size")
            walk(get("/rest/db/browse", folder=folder, prefix=prefix, levels=6), prefix)
            need, page = set(), 1
            while True:
                r = get("/rest/db/remoteneed", folder=folder, device=dev, page=page, perpage=2000)
                files = r.get("files") or []
                need |= {f["name"] for f in files}
                if len(files) < 2000:
                    break
                page += 1
            conn = (get("/rest/system/connections").get("connections") or {}).get(dev) or {}
            cls.cache = {"at": time.time(), "index": index, "need": need, "connected": bool(conn.get("connected")),
                         "prefix": prefix}
        except Exception as e:  # noqa: BLE001 — unknown stays unknown
            print(f"sync: Syncthing not reachable: {str(e)[:150]}", flush=True)
            cls.cache = None
        finally:
            cls.busy = False


def _temp(dest: Path) -> Path:
    """A file being written, named as Syncthing's own temporary files are, so it isn't copied half-made."""
    return dest.with_name(f".syncthing.{dest.name}.tmp")


TAGS = 2   # what's written into a copy; a copy made under an older version is written again (2: no album, 2026-11-12)


def _tag(src: Path, art: Path | None, dest: Path, title: str, artist: str) -> None:
    """A copy with its names and cover written in (same audio, no re-encoding). No album: we don't know the real one,
    and the playlist's name there made every song look like it came from an album of that name (2026-11-12)."""
    tmp = _temp(dest)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if art is not None and art.exists():
        cmd += ["-i", str(art), "-map", "0:a", "-map", "1:v", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += ["-c", "copy", "-map_metadata", "-1", "-metadata", f"title={title}", "-metadata", f"artist={artist}",
            "-f", "mp4", str(tmp)]
    subprocess.run(cmd, check=True, capture_output=True)
    tmp.replace(dest)


ORIGINALS = "Originals"   # 2026-12-10: the plain originals, in the same folder/playlist layout, at the top


def _move(root: Path, old: str | None, new: str) -> None:
    """A folder that was renamed or moved (its playlist or home page folder renamed, or moved to another folder)."""
    if old and old != new and (root / old).exists() and not (root / new).exists():
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        (root / old).rename(root / new)
        gone = (root / old).parent
        while gone != root and gone.exists() and not any(gone.iterdir()):
            gone.rmdir()                                         # (a folder it left empty)
            gone = gone.parent


def _upgrade(pid: int, st: dict) -> dict:
    """The list as kept before 2026-12-10: the playlist folder held the originals (plain copies, still right for a
    song at its own tempo with no EQ) and a "<target> BPM" subfolder the stretched ones, which goes now (only the
    files put there)."""
    if st.get("v") == 2:
        return st
    root = Path(CFG["folder"])
    old = st.get("bpm")
    if old and old.get("name") and st.get("folder"):
        sub = root / st["folder"] / old["name"]
        for d in old["tracks"].values():
            (sub / d["file"]).unlink(missing_ok=True)
        if sub.exists() and not any(sub.iterdir()):
            sub.rmdir()
    tracks = {k: {**d, "rate": 1.0, "eq": "", "tags": PLAY_TAGS if d.get("tags") == TAGS else d.get("tags")}
              for k, d in st.get("tracks", {}).items()}
    return {"v": 2, "folder": st.get("folder"), "tracks": tracks, "originals_folder": None, "originals": {}}


def _plan(lib, pid: int, rows: list) -> dict:
    """Each song's playlist version: {track id: {"rate", "bpm" (the tempo it plays at), "eq" (eq.tag)}} — the
    player's own rule: Set to BPM while ticked (the playlist's target, or the song's own "Play at … BPM"), and the
    song's EQ."""
    from . import eq, tempo

    s = tempo.playlist_settings(lib, pid)
    on = s["on"] and s.get("target")
    core = tempo.playlist_tempo(lib, pid) if on else None
    overrides = dict(lib.execute("SELECT track_id, bpm_override FROM playlist_tracks WHERE playlist_id = ?"
                                 " AND bpm_override IS NOT NULL", (pid,)).fetchall()) if on else {}
    around = core["center"] if core else s.get("target")
    plan = {}
    for t in rows:
        bpm, rate, plays_at = t["bpm"], 1.0, t["bpm"]
        if on:
            own = overrides.get(t["id"])
            rate = (own and tempo.override_rate(bpm, own, around)) or tempo.rate_for(bpm, s)[0]
            plays_at = (own or s["target"]) if rate != 1.0 else bpm and tempo.nearest(bpm, s["target"])
        plan[str(t["id"])] = {"rate": round(rate, tempo.RATE_DP), "bpm": round(plays_at, 2) if plays_at else None,
                              "eq": eq.tag(eq.load(t["eq"]))}
    return plan


def sync_playlist(lib, pid: int, name: str, parent: str | None = None, stop=lambda: False,
                  made=lambda tracks: None) -> dict:
    """Bring one playlist's folders up to date (inside its home page folder's, if it's in one: `parent`):
    - <playlist>/: each song as it plays in the playlist: stretched to Set to BPM while that's ticked (pitch kept),
      with its EQ; a song needing neither is a plain copy of the original;
    - Originals/<same path>/: every song's original (2026-12-10).
    Plain copies go first (quick); stretched / EQ'd songs are rendered after (slow on the Pi), `stop()` asked between
    them, what's done kept for the next pass. Until a song's version is made, the version already there (if any)
    stays. `made(list)`: called after each song rendered, with the list so far. Returns the playlist folder's list:
    {track id: details}."""
    from . import eq

    root = Path(CFG["folder"])
    rel = f"{_safe(parent)}/{_safe(name)}" if parent else _safe(name)
    orel = f"{ORIGINALS}/{rel}"
    st = _upgrade(pid, _load(pid))
    _move(root, st["folder"], rel)
    _move(root, st.get("originals_folder"), orel)
    folder, ofolder = root / rel, root / orel
    folder.mkdir(parents=True, exist_ok=True)
    ofolder.mkdir(parents=True, exist_ok=True)
    kept, okept = st["tracks"], st["originals"]
    rows = [t for t in _tracks(lib, pid) if t["file_path"] and Path(t["file_path"]).suffix.lower() == ".m4a"]
    plan = _plan(lib, pid, rows)                                 # (songs still waiting for their M4A aren't here)
    files, used = {}, set()
    for t in rows:                                               # one name per song, the same in both folders
        tid = str(t["id"])
        stem = _safe(f"{t['artist']} - {t['title']}")
        file, n = f"{stem}.m4a", 2
        while file in used:
            file = f"{stem} ({n}).m4a"
            n += 1
        used.add(file)
        files[tid] = file
    for tid, d in kept.items():                                  # a song renamed or gone: its old files go
        if files.get(tid) != d["file"]:
            (folder / d["file"]).unlink(missing_ok=True)
    for tid, d in okept.items():
        if files.get(tid) != d["file"]:
            (ofolder / d["file"]).unlink(missing_ok=True)
    kept = {k: d for k, d in kept.items() if files.get(k) == d["file"]}
    okept = {k: d for k, d in okept.items() if files.get(k) == d["file"]}
    info = lambda t: {"stars": t["stars"], "artist": t["artist"], "title": t["title"], "duration_s": t["duration_s"]}

    def save():
        _save(pid, {"v": 2, "folder": rel, "tracks": kept, "originals_folder": orel, "originals": okept})

    renders = []
    for t in rows:
        tid, src, file = str(t["id"]), t["file_path"], files[str(t["id"])]
        art = t["art_path"] and resolve(t["art_path"])
        o = okept.get(tid)
        if not (o and o["source"] == src and o.get("tags") == TAGS and (ofolder / file).exists()):
            _tag(resolve(src), art, ofolder / file, t["title"], t["artist"])
        okept[tid] = {"file": file, "source": src, "tags": TAGS, "size": (ofolder / file).stat().st_size}
        p, have = plan[tid], kept.get(tid)
        up = (have and have["source"] == src and have.get("rate") == p["rate"] and have.get("eq", "") == p["eq"]
              and have.get("tags") == PLAY_TAGS and (folder / file).exists())
        if up:
            kept[tid] = {**have, **info(t), "bpm": p["bpm"]}
        elif p["rate"] == 1.0 and not p["eq"]:
            _tag(resolve(src), art, folder / file, t["title"], t["artist"])
            kept[tid] = {"file": file, "source": src, "rate": 1.0, "eq": "", "tags": PLAY_TAGS, **info(t),
                         "bpm": p["bpm"], "size": (folder / file).stat().st_size}
        else:
            if have:
                kept[tid] = {**have, **info(t)}                  # (the old version stays until the new one is made)
            renders.append((t, art))
    save()
    for t, art in renders:
        if stop():
            break
        tid, src, file = str(t["id"]), t["file_path"], files[str(t["id"])]
        p = plan[tid]
        try:
            _render(resolve(src), art, folder / file, p["rate"], t["title"], t["artist"], eq.from_tag(p["eq"]))
        except subprocess.CalledProcessError as e:
            db.log_event(lib, "sync_render_failed", playlist_id=pid, track_id=int(tid),
                         error=(e.stderr or b"").decode(errors="replace")[-300:])
            continue
        kept[tid] = {"file": file, "source": src, "rate": p["rate"], "eq": p["eq"], "tags": PLAY_TAGS, **info(t),
                     "bpm": p["bpm"], "size": (folder / file).stat().st_size, "exact": True}   # (5-decimal speed)
        save()                                                   # (kept song by song: a restart carries on)
        made({k: d for k, d in kept.items() if k in plan})
    return {k: d for k, d in kept.items() if k in plan}


PLAY_TAGS = 1   # what's written into a playlist version (as TAGS)


def _render(src: Path, art: Path | None, dest: Path, rate: float, title: str, artist: str,
            eq_: dict | None = None) -> None:
    """A copy stretched to `rate`, pitch kept (Rubber Band, as the player's copies), and EQ'd (a limiter catching
    the peaks a boost pushes over full scale), as 256 kbps AAC for Rekordbox."""
    from . import eq

    tmp = _temp(dest)
    cmd = ["nice", "-n", "15", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if art is not None and art.exists():
        cmd += ["-i", str(art), "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    af = ([f"rubberband=tempo={rate}:pitchq=quality"] if rate != 1.0 else []) + eq.filters(eq_, with_headroom=False)
    if eq.headroom(eq_):
        af.append("alimiter=limit=0.966:attack=5:release=50:level=false")
    cmd += ["-af", ",".join(af or ["anull"]), "-c:a", "aac", "-b:a", "256k", "-map_metadata", "-1",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-f", "mp4", str(tmp)]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def _style(tid: str) -> str:
    """The marks' style for a song in rekordbox.xml (rekordbox.STYLES): [grid] mark_style, or mark_styles' for it
    (2026-12-20: four songs of the Untitled set, one style each, to choose from)."""
    g = CONFIG.get("grid", {})
    return (g.get("mark_styles") or {}).get(str(tid), g.get("mark_style", "plain"))


def _marks(grid: dict | None, duration: float, rb: dict | None = None, source: str | None = None,
           g_: dict | None = None, rate: float = 1.0, lead: float | None = None, style: str = "plain") -> str:
    """A track's beat grid and phrase marks for Rekordbox (feedback #54). On Rekordbox's own grid when it has sent it
    (rekordbox.py; [grid] only_on_rekordbox: only then); else our grid (TEMPO: the first bar's first beat and the
    tempo), a hot cue A on the drop, and memory cues every [grid] cue_bars bars counted from the drop, named by their
    distance from it ("-16", "Drop", "+16" …), at most [grid] max_memory_cues."""
    from . import rekordbox

    g = CONFIG.get("grid", {})
    if not g.get("write_xml", True):
        return ""
    if rekordbox.valid(rb, source):
        return rekordbox.marks(rb, g_, duration, rate, lead, style)
    if not grid or grid.get("rb") or g.get("only_on_rekordbox", False) or rate != 1.0:
        return ""
    # Rekordbox counts time from the start of the M4A's audio including the encoder's lead-in (2112 samples, 48 ms),
    # which our decoder skips: measured on 32 songs, its beats sat 48 ms after ours (2026-11-14).
    shift = g.get("rekordbox_shift_s", 0.048)
    grid = {**grid, "first_beat": grid["first_beat"] + shift, "drop": grid["drop"] + shift}
    bar = 60.0 / grid["bpm"] * 4
    step = bar * g.get("cue_bars", 16)
    first = grid["drop"] - step * int(grid["drop"] // step)
    cues = []
    t = first
    while t < duration - bar and len(cues) < g.get("max_memory_cues", 10):
        n = round((t - grid["drop"]) / bar)
        cues.append(f'      <POSITION_MARK Name="{"Drop" if n == 0 else f"{n:+d}"}" Type="0" Start="{t:.3f}" Num="-1"/>')
        t += step
    return (f'\n      <TEMPO Inizio="{grid["first_beat"]:.3f}" Bpm="{grid["bpm"]:.2f}" Metro="4/4" Battito="1"/>'
            f'\n      <POSITION_MARK Name="Drop" Type="0" Start="{grid["drop"]:.3f}" Num="0"/>\n' + "\n".join(cues) + "\n    ")


def _lead(f: Path) -> float | None:
    """A laptop file's lead-in (rekordbox.lead_in), read once per version of the file."""
    from . import rekordbox
    try:
        st = f.stat()
    except OSError:
        return None
    k = (str(f), st.st_size, st.st_mtime)
    if k not in _LEADS:
        _LEADS[k] = rekordbox.lead_in(f)
    return _LEADS[k]


_LEADS: dict = {}


def _rekordbox(playlists: list[tuple], grids: dict | None = None, last: dict | None = None) -> str:
    """rekordbox.xml: every synced track with its stars (0, 51 … 255) and the playlists, inside their home page
    folders (as Rekordbox folders), for File > Import. `last`: the latest Rekordbox export read back (rekordbox.py),
    named at the top of the list with how many of its songs have their marks yet, so I can tell it has come back."""
    laptop = CFG["laptop_folder"].replace("\\", "/").rstrip("/")
    seen, entries, nodes = {}, [], []
    groups: dict = {}
    marked = 0
    for name, folder, tracks, *parent in playlists:
        keys = []
        for tid, d in tracks.items():
            if tid not in seen:
                seen[tid] = str(len(seen) + 1)
                d0 = d                                            # (the song's own length, for its marks)
                if (d.get("rate") or 1) != 1:                     # (stretched to Set to BPM: its own length)
                    d = {**d, "duration_s": (d["duration_s"] or 0) / d["rate"], "bpm": d["bpm"]}
                where = quote(f"{laptop}/{folder}/{d['file']}", safe="/:")
                entries.append(
                    f'    <TRACK TrackID="{seen[tid]}" Name={quoteattr(d["title"])} Artist={quoteattr(d["artist"])}'
                    f' Kind="M4A File" Size="{d["size"]}" TotalTime="{round(d["duration_s"] or 0)}"'
                    f' AverageBpm="{d["bpm"] or 0:.2f}" Rating="{(d["stars"] or 0) * 51}"'
                    f' Location="file://localhost/{where}"'
                    + (f'>{marks}</TRACK>' if (marks := _marks(
                        (gr := (grids or {}).get(tid, (None, None, None)))[0], d0["duration_s"] or 0, gr[1],
                        d["source"], gr[2], d.get("rate") or 1.0, _lead(Path(CFG["folder"]) / folder / d["file"]),
                        _style(tid)))
                       else '/>'))
                marked += 'Num="-1"' in marks
            keys.append(f'      <TRACK Key="{seen[tid]}"/>')
        node = (f'    <NODE Name={quoteattr(name)} Type="1" KeyType="0" Entries="{len(keys)}">\n'
                + "\n".join(keys) + "\n    </NODE>")
        if parent and parent[0]:
            groups.setdefault(parent[0], []).append(node)
        else:
            nodes.append(node)
    for fname, inner in groups.items():
        nodes.insert(0, f'    <NODE Type="0" Name={quoteattr(fname)} Count="{len(inner)}">\n' + "\n".join(inner)
                     + "\n    </NODE>")
    if last and CONFIG.get("grid", {}).get("write_xml", True):   # (an empty playlist, just its name)
        nodes.insert(0, f'    <NODE Name={quoteattr(f"Marks from {last['file']}: {marked} of {last['songs']} songs")}'
                        ' Type="1" KeyType="0" Entries="0">\n    </NODE>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<DJ_PLAYLISTS Version="1.0.0">\n'
            '  <PRODUCT Name="Music Hunter" Version="1" Company=""/>\n'
            f'  <COLLECTION Entries="{len(entries)}">\n' + "\n".join(entries) + "\n  </COLLECTION>\n"
            f'  <PLAYLISTS>\n  <NODE Type="0" Name="ROOT" Count="{len(nodes)}">\n' + "\n".join(nodes)
            + "\n  </NODE>\n  </PLAYLISTS>\n</DJ_PLAYLISTS>\n")


def run_once(lib) -> None:
    from . import library

    done = []
    folders = {f["id"]: f["name"] for f in library.list_folders(lib)}
    on = [(p, folders.get(p["folder_id"])) for p in library.list_playlists(lib) if is_on(lib, p["id"])]
    # Plain copies first for every playlist, then the renders (slow on the Pi; a change waiting stops them between
    # songs, so the plain copies of the change go first; the next pass carries on).
    for p, parent in on:
        tracks = sync_playlist(lib, p["id"], p["name"], parent, stop=lambda: True)
        done.append((p["name"], _load(p["id"])["folder"], tracks, parent))
    if not done:
        return
    _write_xml(lib, done)
    for i, (p, parent) in enumerate(on):
        def made(tracks, i=i, p=p, parent=parent):
            # rekordbox.xml follows each copy as it's made (2026-12-20: written only at the pass's end, it lagged the
            # copies by the whole render queue; imported then, 9 songs got the old copies' tempo on the new files).
            done[i] = (p["name"], _load(p["id"])["folder"], tracks, parent)
            _write_xml(lib, done)
        done[i] = (p["name"], _load(p["id"])["folder"], sync_playlist(lib, p["id"], p["name"], parent,
                                                                       stop=lambda: _again, made=made), parent)
        if _again:
            break
    _write_xml(lib, done)


def _write_xml(lib, done: list) -> None:
    xml = Path(CFG["folder"]) / "rekordbox.xml"
    tmp = _temp(xml)
    from . import mix
    grids = {str(r["id"]): (json.loads(r["grid"]) if r["grid"] else None, json.loads(r["rb_grid"]) if r["rb_grid"] else None,
                            mix.grid_of(r) if r["rb_grid"] else None)
             for r in lib.execute("SELECT id, duration_s, bpm, file_path, grid, rb_grid, grid_fix FROM tracks"
                                  " WHERE grid IS NOT NULL OR rb_grid IS NOT NULL")}
    tmp.write_text(_rekordbox(done, grids, db.get_setting(lib, "rekordbox_last_import")), encoding="utf-8")
    tmp.replace(xml)


def request() -> None:
    """Update the folders in the background; a change while it runs gets one more pass."""
    global _thread, _again
    if shutil.which("ffmpeg") is None:
        return
    with _lock:
        if _thread is not None:                      # running, or just started (it clears this when it ends)
            _again = True
            return
        _thread = t = threading.Thread(target=_work, daemon=True)
    t.start()                                        # (outside the lock: the pass takes it when it ends)


def _work() -> None:
    global _again, _thread
    while True:
        lib = db.connect_library()
        try:
            run_once(lib)
        except Exception as e:                                   # the next change or maintenance pass tries again
            db.log_event(lib, "sync_failed", error=str(e)[:300])
        with _lock:
            if not _again:
                _thread = None
                return
            _again = False


def wait(timeout: float = 30) -> None:
    """For tests."""
    t = _thread
    if t is not None:
        t.join(timeout)
