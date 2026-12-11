"""Candidate sources: Last.fm artist similarity, YouTube Music radio, "You might also like" and
search, Deezer artist radio and TIDAL similar tracks (SPEC.md §4.1, §15.5, §16.3); SoundCloud related
tracks under test (not used by pulls).

Calls are paced by [sources] api_delay_seconds. These return lists only — no downloads.
"""

import os
import time
from dataclasses import dataclass
from itertools import zip_longest

import requests

from . import config
from .config import CONFIG
from .names import fold, parse_upload, split_artists

CFG = CONFIG["sources"]
LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"


@dataclass
class Item:
    artist: str             # display artist(s), comma-separated
    title: str
    duration_s: float | None
    video_id: str | None = None   # YouTube Music ID, when known
    via: str | None = None        # Last.fm: the similar artist; Deezer: the artist whose radio
    isrc: str | None = None       # Deezer (via details) and TIDAL: industry track ID (exact duplicates)
    release_date: str | None = None
    deezer_id: int | None = None
    kind: str | None = None       # YouTube Music's video type: ATV (official track), OMV (official video), UGC (upload)
    urn: str | None = None        # SoundCloud's track ID (test source, 2026-12-11)


def _pause() -> None:
    time.sleep(CFG["api_delay_seconds"])


class CallStats:
    """Counts and times API calls (excluding the pacing pause) for the operational log."""

    def __init__(self):
        self.calls, self.errors, self.seconds = 0, 0, 0.0

    def timed(self, fn, *args, **kwargs):
        start = time.monotonic()
        self.calls += 1
        try:
            return fn(*args, **kwargs)
        except Exception:
            self.errors += 1
            raise
        finally:
            self.seconds += time.monotonic() - start

    def as_dict(self) -> dict:
        return {"calls": self.calls, "errors": self.errors, "seconds": round(self.seconds, 1)}


def load_env() -> None:
    env = config.ROOT / ".env"
    if not env.exists():
        env = config.PROJECT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def _seconds(length: str | None) -> float | None:
    if not length:
        return None
    secs = 0
    for part in length.split(":"):
        secs = secs * 60 + int(part)
    return float(secs)


class YouTubeMusic:
    def __init__(self, proxy: str | None = None):
        from ytmusicapi import YTMusic

        self.api = YTMusic(proxies={"http": proxy, "https": proxy} if proxy else None)
        self.stats = CallStats()

    @staticmethod
    def _item(r: dict) -> Item:
        artist = ", ".join(a["name"] for a in r.get("artists") or [])
        title = r["title"]
        if r.get("videoType") == "MUSIC_VIDEO_TYPE_UGC":
            artist, title = parse_upload(artist, title)
        duration = r.get("duration_seconds") or _seconds(r.get("length") or r.get("duration"))
        kind = (r.get("videoType") or "").replace("MUSIC_VIDEO_TYPE_", "") or None
        return Item(artist, title, duration, r.get("videoId"), kind=kind)

    def search_songs(self, query: str) -> list[Item]:
        _pause()
        results = self.stats.timed(self.api.search, query, filter="songs", limit=CFG["yt_search_limit"])
        items = [self._item(r) for r in results[:CFG["yt_search_limit"]] if r.get("videoId")]
        for it in items:
            it.kind = it.kind or "ATV"                   # the songs filter only returns official tracks
        return items

    def search_videos(self, query: str) -> list[Item]:
        """Uploads (e.g. a label's channel): artist and title from an 'Artist - Title' video title."""
        _pause()
        results = self.stats.timed(self.api.search, query, filter="videos", limit=CFG["yt_search_limit"])
        out = []
        for r in results[:CFG["yt_search_limit"]]:
            if not r.get("videoId"):
                continue
            it = self._item(r)
            if " - " in r["title"] and r.get("videoType") != "MUSIC_VIDEO_TYPE_UGC":
                it = Item(*parse_upload(it.artist, r["title"]), it.duration_s, it.video_id, kind=it.kind)
            out.append(it)
        return out

    def radio(self, video_id: str) -> list[Item]:
        """Radio for a seed, excluding the seed itself, capped at ytmusic_radio_limit."""
        _pause()
        playlist = self.stats.timed(self.api.get_watch_playlist, video_id, radio=True,
                                    limit=CFG["ytmusic_radio_limit"] + 1)
        items = [self._item(t) for t in playlist.get("tracks", []) if t.get("videoId") != video_id]
        return items[:CFG["ytmusic_radio_limit"]]

    def related(self, video_id: str) -> list[Item]:
        """"You might also like" for a seed (v3): the related page's first section of songs. No durations."""
        _pause()
        browse_id = self.stats.timed(self.api.get_watch_playlist, video_id, limit=1).get("related")
        if not browse_id:
            return []
        _pause()
        try:
            sections = self.stats.timed(self.api.get_song_related, browse_id)
        except KeyError:            # "No extra content available" page (seen for new releases)
            return []
        songs = next((sec["contents"] for sec in sections
                      if sec.get("contents") and all(c.get("videoId") for c in sec["contents"])), [])
        items = [self._item(t) for t in songs if t["videoId"] != video_id]
        return items[:CFG["ytmusic_related_limit"]]


class LastFM:
    def __init__(self):
        load_env()
        self.key = os.environ.get("LASTFM_API_KEY", "")
        self.stats = CallStats()
        if not self.key:
            raise RuntimeError("LASTFM_API_KEY is not set in .env")

    def _call(self, method: str, **params) -> dict:
        _pause()
        resp = self.stats.timed(requests.get, LASTFM_URL, timeout=30, params={
            "method": method, **params, "autocorrect": 1, "api_key": self.key, "format": "json"})
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Last.fm {method} error {data['error']}: {data.get('message')}")
        return data

    def similar_by_artist(self, seed_artist: str) -> list[Item]:
        """artist.getSimilar -> artist.getTopTracks (SPEC.md §4.1 step 2).

        Items carry the similar artist they came through in `via`, and no duration
        (getTopTracks has none; see `duration`).
        """
        own = split_artists(seed_artist)
        primary = seed_artist.split(",")[0].strip()
        similar = self._call("artist.getSimilar", artist=primary,
                             limit=CFG["lastfm_similar_artists"] + 5)["similarartists"]["artist"]
        artists, seen = [], set()
        for a in similar:
            key = split_artists(a["name"])
            if key & own or fold(a["name"]) in seen:
                continue
            seen.add(fold(a["name"]))
            artists.append(a["name"])
        # Similar artists Last.fm can't return tracks for (e.g. "Omar+") are skipped,
        # so up to lastfm_similar_artists artists with tracks are used.
        items, used = [], 0
        for name in artists:
            if used == CFG["lastfm_similar_artists"]:
                break
            try:
                tracks = self._call("artist.getTopTracks", artist=name,
                                    limit=CFG["lastfm_top_tracks"])["toptracks"]["track"]
            except RuntimeError as e:
                print(f"    Last.fm: skipping similar artist {name!r}: {e}")
                continue
            if tracks:
                used += 1
                items += [Item(t["artist"]["name"], t["name"], None, via=name)
                          for t in tracks[:CFG["lastfm_top_tracks"]]]
        return items

    def duration(self, artist: str, title: str) -> float | None:
        """Track length from track.getInfo, or None when Last.fm doesn't know it."""
        try:
            ms = int(self._call("track.getInfo", artist=artist, track=title)["track"].get("duration") or 0)
        except RuntimeError:
            return None
        return ms / 1000 if ms else None


DEEZER_URL = "https://api.deezer.com"


class Deezer:
    """Deezer's public API (no key). Source: the artist radio of every artist credited on a seed."""

    def __init__(self):
        self.stats = CallStats()

    def _get(self, path: str, **params) -> dict:
        _pause()
        resp = self.stats.timed(requests.get, DEEZER_URL + path, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Deezer {path}: {data['error'].get('message')}")
        return data

    def find(self, artist: str, title: str, duration_s: float) -> dict | None:
        """The seed on Deezer: same normalised song, length within tolerance. Full track object."""
        from .names import song

        target = song(artist, title)
        hits = self._get("/search", q=f"{artist.split(',')[0]} {title}").get("data", [])
        close = [h for h in hits if song(h["artist"]["name"], h["title"]).same_song(target)
                 and abs(h["duration"] - duration_s) <= CFG["duration_tolerance_seconds"]]
        if not close:
            return None
        best = min(close, key=lambda h: abs(h["duration"] - duration_s))
        return self._get(f"/track/{best['id']}")

    def artist_radio(self, seed_track: dict) -> list[Item]:
        """Interleaved artist radio of each credited artist, without repeats, capped at deezer_radio_limit."""
        contributors = seed_track.get("contributors") or [seed_track["artist"]]
        lists = []
        for artist in contributors:
            radio = self._get(f"/artist/{artist['id']}/radio", limit=CFG["deezer_radio_limit"]).get("data", [])
            lists.append([(t, artist["name"]) for t in radio if t["id"] != seed_track["id"]])
        items, seen = [], set()
        for row in zip_longest(*lists):
            for entry in row:
                if entry and entry[0]["id"] not in seen:
                    seen.add(entry[0]["id"])
                    t, via = entry
                    items.append(Item(t["artist"]["name"], t["title"], float(t["duration"]), via=via,
                                      deezer_id=t["id"]))
        return items[:CFG["deezer_radio_limit"]]

    def details(self, item: Item) -> None:
        """Fill in ISRC and release date (one call per track, only for tracks that get this far)."""
        t = self._get(f"/track/{item.deezer_id}")
        item.isrc, item.release_date = t.get("isrc") or None, t.get("release_date") or None


TIDAL_AUTH = "https://auth.tidal.com/v1/oauth2/token"
TIDAL_URL = "https://openapi.tidal.com/v2"


def _iso_seconds(duration: str | None) -> float | None:
    """ISO 8601 duration ("PT3M38S") in seconds."""
    import re

    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", duration or "")
    if not m:
        return None
    h, mins, secs = m.groups()
    return int(h or 0) * 3600 + int(mins or 0) * 60 + float(secs or 0)


class Tidal:
    """TIDAL's developer API, app-only access (client ID and secret in .env). Source: similar tracks.

    Seeds are found exactly by ISRC (from Deezer); suggestions come with ISRCs and durations.
    """

    def __init__(self):
        load_env()
        self.client = (os.environ.get("TIDAL_CLIENT_ID", ""), os.environ.get("TIDAL_CLIENT_SECRET", ""))
        if not all(self.client):
            raise RuntimeError("TIDAL_CLIENT_ID / TIDAL_CLIENT_SECRET are not set in .env")
        self.stats = CallStats()
        self.token, self.expires = None, 0.0

    def _headers(self) -> dict:
        if not self.token or time.monotonic() > self.expires - 60:
            resp = self.stats.timed(requests.post, TIDAL_AUTH, data={"grant_type": "client_credentials"},
                                    auth=self.client, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            self.token, self.expires = data["access_token"], time.monotonic() + data.get("expires_in", 3600)
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.api+json"}

    def _get(self, url: str, params: dict | None = None) -> dict:
        _pause()
        resp = self.stats.timed(requests.get, url if url.startswith("http") else TIDAL_URL + url,
                                params=params, headers=self._headers(), timeout=30)
        if resp.status_code == 401:                     # token expired early: fetch a new one once
            self.token = None
            resp = self.stats.timed(requests.get, url if url.startswith("http") else TIDAL_URL + url,
                                    params=params, headers=self._headers(), timeout=30)
        resp.raise_for_status()
        return resp.json()

    def find(self, isrc: str) -> str | None:
        """TIDAL track ID for an ISRC, or None."""
        data = self._get("/tracks", {"countryCode": CFG["tidal_country"], "filter[isrc]": isrc}).get("data", [])
        return data[0]["id"] if data else None

    def similar(self, track_id: str) -> list[Item]:
        """Similar tracks, following pages until tidal_similar_limit."""
        url = f"/tracks/{track_id}/relationships/similarTracks"
        params = {"countryCode": CFG["tidal_country"], "include": "similarTracks.artists"}
        items: list[Item] = []
        while url and len(items) < CFG["tidal_similar_limit"]:
            page = self._get(url, params)
            included = {(d["type"], d["id"]): d for d in page.get("included", [])}
            for ref in page.get("data", []):
                t = included.get(("tracks", ref["id"]))
                if not t:
                    continue
                a = t.get("attributes", {})
                artists = [included.get(("artists", x["id"]), {}).get("attributes", {}).get("name")
                           for x in t.get("relationships", {}).get("artists", {}).get("data", [])]
                title = a.get("title", "")
                if a.get("version"):                    # e.g. "Extended Mix": kept so versions are recognised
                    title = f"{title} ({a['version']})"
                items.append(Item(", ".join(n for n in artists if n), title, _iso_seconds(a.get("duration")),
                                  isrc=a.get("isrc") or None))
            url, params = page.get("links", {}).get("next"), None   # the next link carries its own query
        return items[:CFG["tidal_similar_limit"]]


SOUNDCLOUD_AUTH = "https://secure.soundcloud.com/oauth/token"
SOUNDCLOUD_URL = "https://api.soundcloud.com"


class SoundCloud:
    """SoundCloud's public API, app-only access (client ID and secret in .env; registering an app needs Artist Pro).
    Being tested as a source (2026-12-11): related tracks. Not used by pulls yet.

    Seeds are found by search (same song, duration within tolerance). A track's artist is the uploader's
    "artist" metadata when given, else read from an "Artist - Title" title, else the uploader's name.
    """

    def __init__(self):
        load_env()
        self.client = (os.environ.get("SOUNDCLOUD_CLIENT_ID", ""), os.environ.get("SOUNDCLOUD_CLIENT_SECRET", ""))
        if not all(self.client):
            raise RuntimeError("SOUNDCLOUD_CLIENT_ID / SOUNDCLOUD_CLIENT_SECRET are not set in .env")
        self.stats = CallStats()
        self.token, self.expires = None, 0.0    # one token per run: SoundCloud allows 50 per app per 12 hours

    def _headers(self) -> dict:
        if not self.token or time.monotonic() > self.expires - 60:
            resp = self.stats.timed(requests.post, SOUNDCLOUD_AUTH, data={"grant_type": "client_credentials"},
                                    auth=self.client, headers={"accept": "application/json; charset=utf-8"},
                                    timeout=30)
            resp.raise_for_status()
            data = resp.json()
            self.token, self.expires = data["access_token"], time.monotonic() + data.get("expires_in", 3600)
        return {"Authorization": f"OAuth {self.token}", "accept": "application/json; charset=utf-8"}

    def _get(self, url: str, params: dict | None = None) -> dict | list:
        _pause()
        full = url if url.startswith("http") else SOUNDCLOUD_URL + url
        resp = self.stats.timed(requests.get, full, params=params, headers=self._headers(), timeout=30)
        if resp.status_code == 401:                     # token expired early: fetch a new one once
            self.token = None
            resp = self.stats.timed(requests.get, full, params=params, headers=self._headers(), timeout=30)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _item(t: dict) -> Item:
        title = t.get("title") or ""
        uploader = (t.get("user") or {}).get("username") or ""
        if t.get("metadata_artist"):
            artist = t["metadata_artist"]
        else:
            artist, title = parse_upload(uploader, title)
        duration = t["duration"] / 1000 if t.get("duration") else None
        item = Item(artist, title, duration, isrc=t.get("isrc") or None, urn=t.get("urn"))
        item.kind = t.get("access")                     # playable | preview | blocked
        return item

    def _pages(self, url: str, params: dict, limit: int) -> list[Item]:
        items: list[Item] = []
        while url and len(items) < limit:
            page = self._get(url, params)
            collection = page.get("collection", []) if isinstance(page, dict) else page
            items += [self._item(t) for t in collection if t.get("urn")]
            url, params = (page.get("next_href") if isinstance(page, dict) else None), None
        return items[:limit]

    def search(self, query: str) -> list[Item]:
        return self._pages("/tracks", {"q": query, "limit": CFG["soundcloud_search_limit"],
                                       "linked_partitioning": "true"}, CFG["soundcloud_search_limit"])

    def find(self, artist: str, title: str, duration_s: float | None) -> Item | None:
        """The seed on SoundCloud: same song (names.song), duration within tolerance when both are known."""
        from . import names

        target = names.song(artist, title)
        same = [r for r in self.search(f"{artist} {title}")
                if names.song(r.artist, r.title).same_song(target)]
        if duration_s:
            tol = CFG["duration_tolerance_seconds"]
            same = [r for r in same if r.duration_s is None or abs(r.duration_s - duration_s) <= tol]
            same.sort(key=lambda r: abs((r.duration_s or 0) - duration_s))
        return same[0] if same else None

    def related(self, urn: str) -> list[Item]:
        """Related tracks (the seed itself excluded), following pages until soundcloud_related_limit."""
        limit = CFG["soundcloud_related_limit"]
        items = self._pages(f"/tracks/{urn}/related", {"limit": min(limit, 200), "linked_partitioning": "true"},
                            limit + 1)
        return [it for it in items if it.urn != urn][:limit]
