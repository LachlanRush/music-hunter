"""Search YouTube Music and SoundCloud for every song's other versions, once, from the PC (thread #164): the app's own
search (extended.versions), so the names and lengths are matched by the same code. What it finds ships as
src/music_hunter/versions_found.json (track IDs, lengths and keys only); the Pi tries those and checks them by sound.

    python tastetest/replays/versions_sweep.py [http://<the Pi>:8765] [out.json]

Read-only: it reads the playlists as the app's pages do. Set folders first, then the other playlists. Carries on from
what's in the output already; stops after 5 refusals in a row.
"""

import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

import requests

from music_hunter import extended
from music_hunter.sources import YouTubeMusic

PI = sys.argv[1] if len(sys.argv) > 1 else "http://100.90.89.29:8765"
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else extended.FOUND


def songs() -> list[dict]:
    get = lambda u: requests.get(PI + u, timeout=60).json()
    sets = {f["id"] for f in get("/api/folders") if f.get("tab") == "sets"}
    lists = get("/api/playlists")
    out = {}
    for p in sorted(lists, key=lambda p: p.get("folder_id") not in sets):
        for t in get(f"/api/playlists/{p['id']}")["tracks"]:
            if t["has_audio"] and t["duration_s"]:
                out.setdefault(t["id"], t)
    return list(out.values())


def main() -> None:
    done = json.loads(OUT.read_text()) if OUT.exists() else {}
    yt, bad = YouTubeMusic(), 0
    todo = songs()
    for i, t in enumerate(todo, 1):
        if str(t["id"]) in done:
            continue
        try:
            found = extended.versions(yt, t["artist"], t["title"], t["duration_s"])
            bad = 0
        except Exception as e:  # noqa: BLE001 — not in the file: the Pi searches it itself
            bad += 1
            print(f"{i}/{len(todo)} {t['artist']} – {t['title']}: {str(e)[:120]}", flush=True)
            if bad >= 5:
                raise SystemExit("Refused 5 times in a row: stopping")
            time.sleep(60 * bad)
            continue
        done[str(t["id"])] = {"d": round(t["duration_s"], 1), "found": [asdict(v) for v in found]}
        OUT.write_text("{\n" + ",\n".join(f'"{k}": {json.dumps(v, separators=(",", ":"))}' for k, v in done.items()) + "\n}\n")
        print(f"{i}/{len(todo)} {t['duration_s']:.0f}s q{t['quality']}/{t['kbps']} {t['artist']} – {t['title']}: "
              + (", ".join(f"{v.duration_s:.0f}s {v.kbps}k {v.kind}" for v in found) or "-"), flush=True)
        time.sleep(1.5)


if __name__ == "__main__":
    main()
