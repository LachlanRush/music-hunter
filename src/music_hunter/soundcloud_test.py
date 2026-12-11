"""Offline test of SoundCloud as a sixth source (2026-12-11, feedback #149): does it find the seeds, how many related
tracks does it give, how many do the current sources already suggest, how many are already rated or in the playlist,
and how many can be found on YouTube Music. Reads a playlist's Find music session; changes nothing.

Run on a snapshot of the Pi's data:
    MUSIC_HUNTER_ROOT=runs/pi/<time> uv run music-hunter --playlist <id> soundcloud-test
"""

import json
import time
from collections import Counter, defaultdict

from . import db, names
from .config import PROJECT
from .pull import TOLERANCE, seeds
from .sources import Item, SoundCloud, YouTubeMusic

RATING = {1: "Off", 2: "Close", 3: "Add"}


class SongIndex:
    """Songs by normalised title, so a SoundCloud track can be looked up the way pulls merge (same title, a shared
    artist), or by ISRC."""

    def __init__(self):
        self.by_title: dict[str, list[tuple[frozenset, object]]] = defaultdict(list)
        self.by_isrc: dict[str, set] = defaultdict(set)

    def add(self, artist: str, title: str, value, isrc: str | None = None) -> None:
        s = names.song(artist, title)
        self.by_title[s.title].append((s.artists, value))
        if isrc:
            self.by_isrc[isrc].add(value)

    def find(self, item: Item) -> set:
        s = names.song(item.artist, item.title)
        out = {v for artists, v in self.by_title.get(s.title, []) if artists & s.artists}
        if item.isrc:
            out |= self.by_isrc.get(item.isrc, set())
        return out


def _youtube(yt: YouTubeMusic, item: Item) -> str:
    """'matched' or why not, with the rules Matcher uses for Last.fm/Deezer/TIDAL suggestions (songs search, same
    song, duration within tolerance when the source gives one)."""
    target = names.song(item.artist, item.title)
    results = yt.search_songs(f"{item.artist} {item.title}")
    if not results:
        return "no_results"
    same = [r for r in results if r.duration_s and names.song(r.artist, r.title).same_song(target)]
    if not same:
        return "no_name_match"
    if item.duration_s and not any(abs(r.duration_s - item.duration_s) <= TOLERANCE for r in same):
        return "duration_mismatch"
    return "matched"


def run(playlist_id: int, max_seeds: int | None, youtube_sample: int, sc: SoundCloud | None = None,
        yt: YouTubeMusic | None = None) -> dict:
    conn, lib = db.connect(), db.connect_library()
    sc = sc or SoundCloud()
    if youtube_sample and yt is None:
        yt = YouTubeMusic()

    # What the current sources suggested, per seed and over the whole session (ISRCs from the candidates).
    per_seed: dict[int, SongIndex] = defaultdict(SongIndex)
    anywhere = SongIndex()
    for r in conn.execute("SELECT s.seed_track_id, s.source, s.artist, s.title, c.isrc FROM suggestions s"
                          " LEFT JOIN candidates c ON c.id = s.candidate_id"):
        per_seed[r["seed_track_id"]].add(r["artist"], r["title"], r["source"], r["isrc"])
        anywhere.add(r["artist"], r["title"], r["source"], r["isrc"])
    # Rated in Find music (the latest rating of each track), and already in the playlist.
    rated = SongIndex()
    for r in conn.execute("SELECT t.artist, t.title, p.rating, p.auto_rated FROM plays p JOIN tracks t"
                          " ON t.id = p.track_id WHERE p.rating IS NOT NULL ORDER BY p.id"):
        rated.add(r["artist"], r["title"], ("heard" if r["auto_rated"] else RATING.get(r["rating"], "?")))
    in_playlist = SongIndex()
    for r in lib.execute("SELECT t.artist, t.title FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id"
                         " WHERE pt.playlist_id = ?", (playlist_id,)):
        in_playlist.add(r["artist"], r["title"], "playlist")

    chosen = sorted(seeds(conn), key=lambda s: -s.stars)[:max_seeds] if max_seeds else seeds(conn)
    report = {"playlist_id": playlist_id, "at": time.strftime("%Y-%m-%d %H:%M"), "seeds": []}
    print(f"SoundCloud test — playlist {playlist_id}, {len(chosen)} seeds\n")
    for seed in chosen:
        entry = {"seed": seed.label, "stars": seed.stars}
        report["seeds"].append(entry)
        try:
            found = sc.find(seed.artist, seed.title, seed.duration_s)
        except Exception as e:
            entry["error"] = str(e)[:200]
            print(f"  {seed.label}: error {entry['error']}")
            continue
        if not found:
            entry["found"] = None
            print(f"  {seed.label}: not found on SoundCloud")
            continue
        entry["found"] = {"artist": found.artist, "title": found.title, "urn": found.urn, "access": found.kind}
        related = sc.related(found.urn)
        mine = per_seed.get(seed.track_id, SongIndex())
        tracks, by_source, overlap_seed, overlap_any = [], Counter(), 0, 0
        ratings, playlist_hits, access = Counter(), 0, Counter(it.kind for it in related)
        for it in related:
            srcs = mine.find(it)
            elsewhere = anywhere.find(it)
            r = rated.find(it)
            in_pl = bool(in_playlist.find(it))
            overlap_seed += bool(srcs)
            overlap_any += bool(elsewhere)
            by_source.update(srcs)
            ratings.update(r)
            playlist_hits += in_pl
            tracks.append({"artist": it.artist, "title": it.title, "duration_s": it.duration_s, "isrc": it.isrc,
                           "access": it.kind, "same_seed_sources": sorted(srcs), "any_seed_sources": sorted(elsewhere),
                           "rated": sorted(r), "in_playlist": in_pl})
        yt_outcomes = Counter()
        if youtube_sample:
            for t, it in zip(tracks[:youtube_sample], related[:youtube_sample]):
                if t["any_seed_sources"]:                # already a suggestion: its YouTube match is known
                    t["youtube"] = "known"
                    continue
                try:
                    t["youtube"] = _youtube(yt, it)
                except Exception as e:
                    t["youtube"] = f"error: {str(e)[:80]}"
                yt_outcomes[t["youtube"]] += 1
        entry.update({"related": len(related), "also_suggested_for_this_seed": overlap_seed,
                      "also_suggested_any_seed": overlap_any, "by_source": dict(by_source),
                      "rated": dict(ratings), "in_playlist": playlist_hits, "access": dict(access),
                      "youtube": dict(yt_outcomes), "tracks": tracks})
        srcs = ", ".join(f"{k} {v}" for k, v in by_source.most_common()) or "none"
        yt_line = " · YouTube " + ", ".join(f"{k} {v}" for k, v in yt_outcomes.most_common()) if yt_outcomes else ""
        print(f"  {seed.label} ({seed.stars:g}★) → {found.artist} – {found.title} [{found.kind}]\n"
              f"    related {len(related)} · same seed's sources {overlap_seed} ({srcs}) · any seed {overlap_any}"
              f" · in playlist {playlist_hits} · rated {dict(ratings) or 0}{yt_line}")

    done = [e for e in report["seeds"] if e.get("found")]
    total = sum(e["related"] for e in done)
    yt_all = sum((Counter(e["youtube"]) for e in done), Counter())
    report["summary"] = {
        "seeds": len(chosen), "found": len(done), "related": total,
        "also_suggested_for_this_seed": sum(e["also_suggested_for_this_seed"] for e in done),
        "also_suggested_any_seed": sum(e["also_suggested_any_seed"] for e in done),
        "in_playlist": sum(e["in_playlist"] for e in done),
        "rated": dict(sum((Counter(e["rated"]) for e in done), Counter())),
        "youtube": dict(yt_all), "calls": {"soundcloud": sc.stats.as_dict(),
                                           "youtube": yt.stats.as_dict() if yt else None}}
    s = report["summary"]
    print(f"\nFound {s['found']} of {s['seeds']} seeds · {total} related tracks · already suggested for the same seed"
          f" {s['also_suggested_for_this_seed']}, for any seed {s['also_suggested_any_seed']} · in the playlist"
          f" {s['in_playlist']} · rated {s['rated'] or 0}")
    if yt_all:
        print(f"YouTube Music (new ones, first {youtube_sample} per seed): "
              + ", ".join(f"{k} {v}" for k, v in yt_all.most_common()))
    out = PROJECT / "runs" / "soundcloud-test" / f"playlist-{playlist_id}-{time.strftime('%Y-%m-%d_%H%M')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False))
    print(f"Details: {out}")
    return report
