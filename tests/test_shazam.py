"""Shazam for the gaps in DJ sets (SPEC.md §20.17): which lines are gaps, where the clips go, when the clips agree on a
song, a suggestion's share rising with what Shazam names, a saved set's line found and queued, hidden sets downloaded
for their clips (kept for the monthly check), the day's limits and Shazam's 429 — no network."""

import json
import subprocess

import pytest

import music_hunter.config as config
from music_hunter import db, library, set_suggest, sets, shazam
from music_hunter.config import CONFIG

from test_set_suggest import FOLDER, find_all, lines, setup_mine


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    conn = db.connect_library()
    set_suggest.forget()
    monkeypatch.setattr(shazam, "run_plan", lambda: None)            # no threads: plan() is called by hand
    monkeypatch.setattr(shazam, "apply_soon", lambda: None)
    monkeypatch.setitem(CONFIG["shazam"], "enabled", True)
    monkeypatch.setitem(CONFIG["set_suggest"], "min_lines", 2)        # (short tracklists, to keep the tests small)
    yield conn
    set_suggest.forget()


def audio(path, seconds=600):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "libopus", "-b:a", "24k", str(path)], check=True)
    return path


def hears(songs):
    """Shazam stand-in: `songs(start)` -> (artist, title, offset) or None, for the clip starting at `start` in the set."""
    calls = []

    def hear(wav, start):
        calls.append(start)
        got = songs(start)
        if got is None:
            return None
        a, t, off = got
        return {"k": f"{a}|{t}", "a": a, "t": t, "isrc": None, "offset": off, "skew": 0.0}
    hear.calls = calls
    return hear


def test_clip_starts():
    assert shazam.clip_starts(0, 180) == [84.0, 37.3, 130.7]          # three, 20 s in from each end, middle first
    assert shazam.clip_starts(100, 160) == [137.0, 111.0]             # a short stretch: two, closer to its ends
    assert shazam.clip_starts(0, 30) == [9.0]                         # very short: one in the middle
    assert shazam.clip_starts(0, 10) == []                            # shorter than a clip


def test_decide_needs_clips_that_line_up():
    m = lambda start, off, t="Song", a="Someone": {"start": start, "at": "", "k": f"{a}|{t}", "a": a, "t": t,
                                                   "offset": off}
    assert shazam.decide([m(100, 40), m(150, 91)], [], None)["t"] == "Song"            # 50 s apart, 51 s in the song
    assert shazam.decide([m(100, 40), m(190, 300)], [], None) is None                  # 2026-12-22's Jeff Mills case
    assert shazam.decide([m(100, 40)], [], None) is None                               # one clip isn't enough …
    assert shazam.decide([m(100, 40)], [], ["Someone", "Song"])["n"] == 1              # … unless the line names it
    assert shazam.decide([m(100, 40)], [], ["Song", "Someone"]) is not None            # (either way round)
    assert shazam.decide([m(100, 40), m(150, 90)], [["Someone", "Song"]], None) is None  # the song next to it
    # the same clip heard again next month counts once
    assert shazam.decide([m(100, 40), m(100, 40)], [], None) is None
    # Sam Alfred – Paradise City (2026-12-22, real answers): Shazam knows the edit, the set plays a longer version
    s = lambda start, off, skew, t: {**m(start, off, t), "skew": skew}
    bryson = [s(689.0, 81.9, 0.0299, "I Want You"), s(615.7, 20.8, 0.0302, "I Want You"),
              s(762.3, 142.9, 0.0300, "I Want You")]
    assert shazam.decide(bryson, [], None)["n"] == 3
    assert shazam.decide([s(871.8, 21.5, 0.01, "Feel 4 Me"), s(937.5, 90.7, 0.01, "Feel 4 Me")], [], None)
    assert shazam.decide([s(90, 249.0, 0.0163, "Late Night"), s(180, 164.4, 0.0160, "Late Night")], [], None) is None
    assert shazam.decide([s(90, 40, 0.0, "X"), s(150, 100, 0.08, "X")], [], None) is None   # heard at other speeds


def suggestion(lib, vid, ls, found):
    """A read suggestion with its lines checked (`found`: which line numbers YouTube Music had)."""
    with lib:
        lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
    set_suggest.receive_read(lib, vid, {"title": vid, "channel": "Ch", "duration": 60.0 * len(ls) + 60,
                                        "source": "comment", "details": {}, "lines": ls})
    hits = [{"v": f"v{i}", "a": ln["artist"], "t": ln["title"]} if i in found else None for i, ln in enumerate(ls)]
    with lib:
        lib.execute("UPDATE set_candidates SET checked = ?, found = ?, checked_at = datetime('now') WHERE video_id = ?",
                    (json.dumps(hits), len(found), vid))


def with_preview(lib, tmp_path, vid):
    f = audio(tmp_path / "library" / "sets" / f"preview-{vid}.opus")
    with lib:
        tid = lib.execute("INSERT INTO tracks (artist, title, origin, file_path) VALUES ('Ch', ?, 'set', ?)",
                          (vid, config.relative(f))).lastrowid
        lib.execute("UPDATE set_candidates SET preview_track_id = ? WHERE video_id = ?", (tid, vid))


class FakeYT:
    def __init__(self, songs):
        self.songs = songs

    def search_songs(self, query):
        from music_hunter import names
        from music_hunter.sources import Item
        return [Item(a, t, None, f"yt-{t}") for a, t in self.songs
                if names.strip_versions(t)[0].lower() in query.lower()]

    def search_videos(self, query):
        return []


def test_hidden_suggestion_rises_past_the_floor(lib, tmp_path):
    """A set under the 50% floor (not shown): its gaps are clipped from its preview, heard, found on YouTube Music,
    and it then shows; the songs Shazam named count as found for Liked songs' Find music too (djsets)."""
    setup_mine(lib)
    vid = "hidden00001"
    ls = lines(("X CLUB.", "At Night"), ("A1", "T1"), ("ID", "ID"), ("ID", "ID"), ("B1", "T2"), ("ID", "ID"),
               ("C1", "T3"), ("ID", "ID"))
    suggestion(lib, vid, ls, {0, 1, 4})                                  # 3 of 8: under the floor
    assert set_suggest.suggestions(lib, FOLDER["id"])["items"] == []
    with_preview(lib, tmp_path, vid)
    counts = shazam.plan(lib)
    assert counts["gaps"] == 5 and counts["cut"] == 5 and counts["downloads"] == 0
    assert len(list((tmp_path / "data" / "shazam").rglob("*.ogg"))) == 11     # two per 60 s stretch, three for the last (120 s)
    item = shazam.claim(lib)
    assert item["kind"] == "recognise" and len(item["gaps"]) == 5

    named = {120: ("Newly", "Out"), 180: ("Other", "Released"), 300: ("Gone", "Never")}   # line times → songs

    def songs(start):
        at = int(start // 60 * 60)
        return named[at] + (start - at,) if at in named else None
    hear = hears(songs)
    clips = {c["url"]: config.resolve(c["url"].split("file=")[1].replace("%20", " ")) for g in item["gaps"]
             for c in g["clips"]}
    body = shazam.do(item, lambda url: clips[url].read_bytes(), tmp_path / "work", hear=hear)
    assert body["requests"] == len(hear.calls) and not body["blocked"]
    assert shazam.receive(lib, item, body) == {"matched": 3}
    # matched: clips gone; unmatched: clips kept for next month
    states = dict(lib.execute("SELECT at, state FROM shazam_gaps WHERE key = ?", (vid,)))
    assert states == {120: "matched", 180: "matched", 300: "matched", 360: "unmatched", 420: "unmatched"}
    kept = json.loads(lib.execute("SELECT clips FROM shazam_gaps WHERE at = 420").fetchone()[0])
    assert len(kept) == 3 and all(config.resolve(c["file"]).exists() for c in kept)

    assert shazam.apply(lib, yt=FakeYT([("Newly", "Out"), ("Other", "Released")])) == 3   # (Gone – Never: named only)
    r = lib.execute("SELECT found, checked, lines FROM set_candidates WHERE video_id = ?", (vid,)).fetchone()
    assert r["found"] == 5
    assert json.loads(r["checked"])[2] == {"v": "yt-Out", "a": "Newly", "t": "Out", "by": "shazam"}
    assert json.loads(r["lines"])[5]["shazam"]["t"] == "Never"           # named, but not on YouTube Music
    items = set_suggest.suggestions(lib, FOLDER["id"])["items"]
    assert [x["video_id"] for x in items] == [vid]                       # 5 of 8: shown now
    assert {"a": "Newly", "t": "Out", "s": 120.0} in [{k: x[k] for k in ("a", "t", "s")} for x in items[0]["tl"]]
    # Liked songs' Find music gets the songs Shazam named and YouTube Music has (#120)
    from music_hunter import djsets
    liked = lib.execute("SELECT id FROM playlists WHERE folder_id = ? AND kind = 'liked'", (FOLDER["id"],)).fetchone()[0]
    got = {x.title for d in djsets.folder_sets(lib, liked) for x in d.songs}
    assert {"Out", "Released"} <= got and "Never" not in got
    # applying again changes nothing
    assert shazam.apply(lib, yt=FakeYT([])) == 0


def test_added_suggestion_carries_its_matches(lib, tmp_path, monkeypatch):
    setup_mine(lib)
    find_all(monkeypatch)
    vid = "carried0001"
    ls = lines(("X CLUB.", "At Night"), ("A1", "T1"), ("ID", "ID"), ("B1", "T2"))
    suggestion(lib, vid, ls, {0, 1, 3})
    with lib:
        lib.execute("INSERT INTO shazam_gaps (key, at, end_s, state, result, yt, yt_at) VALUES (?, 120, 180,"
                    " 'matched', ?, ?, datetime('now'))",
                    (vid, json.dumps({"a": "Newly", "t": "Out", "n": 2}),
                     json.dumps({"v": "yt-Out", "a": "Newly", "t": "Out", "by": "shazam"})))
    pid = set_suggest.add(lib, vid, FOLDER["id"])
    ln = lib.execute("SELECT * FROM set_lines WHERE playlist_id = ? AND position = 2", (pid,)).fetchone()
    assert (ln["status"], ln["artist"], ln["title"]) == ("pending", "Newly", "Out")
    assert json.loads(ln["hint"])["v"] == "yt-Out" and json.loads(ln["shazam"])["t"] == "Out"
    assert lib.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0  # (add's own job finds it)
    assert sets.view(lib, pid)["lines"][2]["shazam"]["a"] == "Newly"


def test_added_suggestion_misses_not_searched_again(lib, monkeypatch):
    """Thread #126: scouting looked for every song, so one it didn't find is not found from the start; a set not
    checked (again) yet has it searched by its job."""
    setup_mine(lib)
    find_all(monkeypatch)
    ls = lines(("X CLUB.", "At Night"), ("A1", "T1"), ("ID", "ID"))
    for vid, status in (("checked0001", "not_found"), ("recheck0001", "pending")):
        suggestion(lib, vid, ls, {0})
        if status == "pending":
            with lib:
                lib.execute("UPDATE set_candidates SET checked_at = NULL WHERE video_id = ?", (vid,))
        pid = set_suggest.add(lib, vid, FOLDER["id"])
        v = sets.view(lib, pid)["lines"]
        assert [x["status"] for x in v] == ["pending", status, "id"] and [x["known"] for x in v] == [True, False, False]
        assert status == "pending" or v[1]["reason"] == sets.NOT_ON_YTM


def saved_set(lib, tmp_path, rows):
    pid = sets.create(lib, "https://www.youtube.com/watch?v=savedset001")
    f = audio(tmp_path / "library" / "sets" / "set-saved.opus")
    with lib:
        tid = lib.execute("INSERT INTO tracks (artist, title, origin, file_path) VALUES ('Ch', 'Set', 'set', ?)",
                          (config.relative(f),)).lastrowid
        lib.execute("UPDATE sets SET track_id = ?, duration_s = 600 WHERE playlist_id = ?", (tid, pid))
        for i, (start, raw, artist, title, status, reason) in enumerate(rows):
            lib.execute("INSERT INTO set_lines (playlist_id, position, start_s, raw, artist, title, status, reason)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (pid, i, start, raw, artist, title, status, reason))
    return pid


def test_saved_set_gaps_found_and_queued(lib, tmp_path):
    """IDs, unreleased lines and songs not on YouTube Music are heard; a match on YouTube Music goes to the set's job
    (downloaded and checked by sound), one that isn't stays not found, named by Shazam."""
    pid = saved_set(lib, tmp_path, [
        (0, "Known - Song", "Known", "Song", "found", None),
        (120, "ID - ID", None, None, "id", None),
        (240, "Someone - Later [unreleased]", "Someone", "Later", "not_found", sets.NOT_ON_YTM),
        (360, "Untimed - Line", "Untimed", "Line", "not_found", "download failed (x)"),   # not a gap: not Shazam's
        (480, "Last - One", "Last", "One", "not_found", sets.NOT_ON_YTM)])
    gaps = shazam.saved_gaps(lib, pid)
    assert [g["at"] for g in gaps] == [120, 240, 480]
    assert gaps[0]["near"] == [["Known", "Song"], ["Someone", "Later"]]
    assert gaps[1]["text"] == ["Someone", "Later"]
    shazam.plan(lib)
    item = shazam.claim(lib)
    clips = {c["url"]: config.resolve(c["url"].split("file=")[1]) for g in item["gaps"] for c in g["clips"]}

    def songs(start):
        if 240 <= start < 360:
            return ("Someone", "Later (Extended Mix)", start - 240)       # out now, and the line named it
        if 120 <= start < 240:
            return ("Known", "Song", start + 200)                         # the song before, mixed in: not a match
        return None
    shazam.receive(lib, item, shazam.do(item, lambda u: clips[u].read_bytes(), tmp_path / "w", hear=hears(songs)))
    assert dict(lib.execute("SELECT at, state FROM shazam_gaps")) == {120: "unmatched", 240: "matched", 480: "unmatched"}
    shazam.apply(lib, yt=FakeYT([("Someone", "Later (Extended Mix)")]))
    ln = lib.execute("SELECT * FROM set_lines WHERE playlist_id = ? AND position = 2", (pid,)).fetchone()
    assert ln["status"] == "pending" and json.loads(ln["hint"])["v"] == "yt-Later (Extended Mix)"
    assert [tuple(r) for r in lib.execute("SELECT kind, playlist_id FROM jobs")] == [("set", pid)]
    # the set's job keeps Shazam's names (the line's raw text is still an ID's / unreleased)
    with lib:
        lib.execute("UPDATE set_lines SET status = 'not_found', reason = ? WHERE playlist_id = ? AND position = 2",
                    (sets.NOT_ON_YTM, pid))
    sets.orient_set(lib, pid)
    assert lib.execute("SELECT title FROM set_lines WHERE position = 2").fetchone()[0] == "Later (Extended Mix)"


def test_hidden_set_downloaded_for_its_clips_then_monthly(lib, tmp_path, monkeypatch):
    """A suggestion with no audio on the Pi: the PC downloads it (paced), cuts and sends its clips, deletes the audio;
    the Pi keeps the clips, so next month's check needs no download. At most `sets_per_day` a day."""
    from music_hunter import analysis, pool

    setup_mine(lib)
    monkeypatch.setitem(CONFIG["shazam"], "sets_per_day", 1)
    for vid in ("download001", "download002"):
        suggestion(lib, vid, lines(("X CLUB.", "At Night"), ("ID", "ID"), ("A1", "T1"), ("ID", "ID")), {0})
                                                                         # (1 of 4: hidden, so no preview either)
    counts = shazam.plan(lib)
    assert counts["downloads"] == 2 and counts["cut"] == 0
    item = shazam.claim(lib)
    assert item["kind"] == "download" and [g["at"] for g in item["gaps"]] == [60, 120, 180]
    assert shazam.claim(lib) is None                                     # one set a day
    downloaded = []

    def fake_download(key, folder, extra=None):
        downloaded.append(key)
        return audio(folder / f"{key}.opus", 300)
    monkeypatch.setattr(pool, "download", fake_download)
    monkeypatch.setattr(analysis.Local, "paced", staticmethod(lambda lane, fn: (fn(), 0)))
    body = shazam.do(item, None, tmp_path / "pc", hear=hears(lambda s: None))
    assert downloaded == [item["key"]] and not list((tmp_path / "pc").glob("*.opus"))   # the audio deleted
    assert [len(g["clips"]) for g in body["gaps"]] == [2, 2, 3]
    shazam.receive(lib, item, body)
    rows = lib.execute("SELECT state, clips, next_at FROM shazam_gaps WHERE key = ?", (item["key"],)).fetchall()
    assert [r["state"] for r in rows] == ["unmatched"] * 3
    assert all(config.resolve(c["file"]).exists() for r in rows for c in json.loads(r["clips"]))
    # a month on: heard again from the kept clips, no download
    with lib:
        lib.execute("UPDATE shazam_gaps SET next_at = '2000-01-01 00:00:00' WHERE key = ?", (item["key"],))
    assert shazam.plan(lib)["due"] == 3
    again = shazam.claim(lib)
    assert again["kind"] == "recognise" and again["key"] == item["key"]


def test_limits_and_429(lib, tmp_path):
    setup_mine(lib)
    vid = "limited0001"
    suggestion(lib, vid, lines(("X CLUB.", "At Night"), ("ID", "ID"), ("ID", "ID"), ("A1", "T1")), {0, 3})
    with_preview(lib, tmp_path, vid)
    shazam.plan(lib)
    item = shazam.claim(lib)
    clips = {c["url"]: config.resolve(c["url"].split("file=")[1]) for g in item["gaps"] for c in g["clips"]}

    def blocked(wav, start):
        raise shazam.Blocked("429")
    body = shazam.do(item, lambda u: clips[u].read_bytes(), tmp_path / "w", hear=blocked)
    assert body["blocked"] and body["requests"] == 1
    shazam.receive(lib, item, body)
    assert set(r[0] for r in lib.execute("SELECT state FROM shazam_gaps")) == {"ready"}    # not heard: ready again
    assert shazam.claim(lib) is None and not shazam.waiting(lib)                         # paused after a 429
    db.set_setting(lib, "shazam_paused_until", 0, log=False)
    shazam._count(lib, "requests", CONFIG["shazam"]["requests_per_day"])
    assert shazam.claim(lib) is None                                                     # the day's requests used


def test_gone_sets_lose_their_clips(lib, tmp_path):
    setup_mine(lib)
    vid = "dismissed01"
    suggestion(lib, vid, lines(("X CLUB.", "At Night"), ("ID", "ID"), ("A1", "T1")), {0, 2})
    with_preview(lib, tmp_path, vid)
    shazam.plan(lib)
    assert list((tmp_path / "data" / "shazam").rglob("*.ogg"))
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'dismissed' WHERE video_id = ?", (vid,))
    shazam.plan(lib)
    assert not list((tmp_path / "data" / "shazam").rglob("*.ogg"))
    assert lib.execute("SELECT count(*) FROM shazam_gaps").fetchone()[0] == 0


def test_worker_endpoints(lib, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    setup_mine(lib)
    vid = "endpoint001"
    suggestion(lib, vid, lines(("X CLUB.", "At Night"), ("ID", "ID"), ("A1", "T1")), {0, 2})
    with_preview(lib, tmp_path, vid)
    shazam.plan(lib)
    monkeypatch.setenv("WORKER_TOKEN", "secret")
    client = TestClient(web.app)
    auth = {"Authorization": "Bearer secret"}
    assert client.post("/api/worker/shazam/claim").status_code == 401
    item = client.post("/api/worker/shazam/claim", headers=auth).json()
    url = item["gaps"][0]["clips"][0]["url"]
    assert client.get(url, headers=auth).content[:4] == b"OggS"
    assert client.get("/api/worker/shazam/clip?file=data/music_hunter.db", headers=auth).status_code == 404
    got = client.post("/api/worker/shazam/done", headers=auth, json={"item": item, "result": {
        "requests": 2, "gaps": [{"at": 60, "tries": [{"start": 87.0, "match": None}, {"start": 61.0, "match": None}]}]}})
    assert got.json() == {"matched": 0}
    assert client.post("/api/worker/shazam/claim", headers=auth).status_code == 204
