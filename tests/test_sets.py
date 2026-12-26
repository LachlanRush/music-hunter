"""DJ sets (SPEC.md §20.11): tracklist parsing on saved YouTube metadata, and the set's job with a stand-in for the
download/analysis backend and YouTube Music — no network."""

import json
from pathlib import Path

import numpy as np
import pytest

import music_hunter.config as config
from music_hunter import analysis, db, library, sets

DATA = Path(__file__).parent / "data" / "sets"


def info(name):
    return json.loads((DATA / f"{name}.json").read_text())


def test_links():
    assert sets.parse_link("https://www.youtube.com/watch?v=pRnr9hRooAM&t=10") == (
        "youtube", "pRnr9hRooAM", "https://www.youtube.com/watch?v=pRnr9hRooAM")
    assert sets.parse_link("https://youtu.be/Cb74XSNMMz0")[1] == "Cb74XSNMMz0"
    assert sets.parse_link("https://www.mixcloud.com/spartacus/party-time/") == (
        "mixcloud", "mixcloud:spartacus/party-time", "https://www.mixcloud.com/spartacus/party-time/")
    assert sets.parse_link("https://open.spotify.com/track/abc") is None
    assert sets.file_key("mixcloud:spartacus/party-time") == "mixcloud_spartacus_party-time"
    assert sets.download_url("mixcloud:a/b") == "https://www.mixcloud.com/a/b/"


def test_lines():
    ln = sets.parse_line("[00:00] Oliver Smith & Amy J Pryce - Open Up [ANJUNABEATS]")
    assert (ln.start_s, ln.artist, ln.title, ln.extra["label"]) == (0, "Oliver Smith & Amy J Pryce", "Open Up", "ANJUNABEATS")
    ln = sets.parse_line("2:12 KAYTRAMINÉ – Who He Iz")
    assert (ln.start_s, ln.artist, ln.title) == (132, "KAYTRAMINÉ", "Who He Iz")
    assert sets.parse_line("1:02:03 Artist - Song (X Remix) [feat. Y]").title == "Song (X Remix) [feat. Y]"
    ln = sets.parse_line("00:00 - 01:45 southstar - (unreleased)")
    assert ln.is_id and ln.artist == "southstar" and ln.start_s == 0
    assert sets.parse_line("31:46 - 34:52 Bovskey & southstar - Cruel Summer Remix (unreleased)").title == "Cruel Summer Remix"
    assert sets.parse_line("45:00 ID - ID").is_id
    assert sets.parse_line("12. Artist - Title").start_s is None
    assert sets.parse_line("10:00 this drop is insane") is None
    assert sets.parse_line("Listen - https://on.soundcloud.com/x") is None


def test_pasted_1001tracklists_style():
    lines = sets.parse("00:00\n01\nChicane - Saltwater\nMODENA\n04:12\n02\nID - ID\n03\nAndrew Bayer - Destiny\n")
    assert [(ln.start_s, ln.artist, ln.is_id) for ln in lines] == [(0, "Chicane", False), (252, "ID", True),
                                                                   (None, "Andrew Bayer", False)]
    w = sets.parse("18:30 Tangerine Dream - Love On A Real Train\nw/ PROFF - Love On A Real Train")
    assert w[1].together and w[1].start_s == 1110


def test_choose_on_real_sets():
    src, lines, details = sets.choose(info("0dSsRJFil2Q"))                 # a top comment, label in brackets
    assert src == "comment" and len(lines) == 26 and lines[1].start_s == 270 and details["likes"] == 8
    src, lines, _ = sets.choose(info("pRnr9hRooAM"))                        # en dashes, a 4,500-like comment
    assert src == "comment" and lines[0].title == "Twin Flame" and lines[-1].start_s == 3406
    src, lines, _ = sets.choose(info("4aX_KcGDOyw"))                        # chapters ("Title - Artist")
    assert src == "chapters" and len(lines) == 15 and lines[0].is_id and lines[1].start_s == 234
    src, lines, _ = sets.choose(info("Cb74XSNMMz0"))                        # ranges, unreleased lines as IDs
    assert src == "comment" and len(lines) == 16 and sum(ln.is_id for ln in lines) == 3
    assert sets.choose(info("aApaZAJVHhs"))[0] is None                      # no tracklist anywhere


class Item:
    def __init__(self, artist, title, vid, duration=200):
        self.artist, self.title, self.video_id, self.duration_s, self.kind = artist, title, vid, duration, "ATV"


class FakeYT:
    def __init__(self, catalogue):
        self.catalogue = catalogue

    def search_songs(self, q):
        return [it for it in self.catalogue if it.title.split(" (")[0].lower() in q.lower()]

    def search_videos(self, q):
        return []


def vec(i, dim=8):
    v = np.zeros(dim, np.float32)
    v[i] = 1
    return v


class FakeBackend:
    """Downloads nothing: writes a stand-in file and returns a fingerprint whose sections are given per key."""

    def __init__(self, root, prints):
        self.root, self.prints, self.calls = root, prints, []

    def analyse(self, key, bpm_prior=None, status=None):
        from music_hunter.analysis import Embedding, Result
        self.calls.append(key)
        chunks = self.prints[key]
        f = self.root / "cache" / f"{sets.file_key(key)}.webm"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"audio")
        spans = [(30.0 * i, 30.0 * (i + 1)) for i in range(len(chunks))]
        mean = np.mean(chunks, axis=0)
        return Result(f, 30.0 * len(chunks), -14, -1, 0, Embedding(mean / np.linalg.norm(mean), np.stack(chunks), spans),
                      "test", 140.0)


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    return tmp_path, db.connect()


def test_set_job(scratch, monkeypatch):
    root, conn = scratch
    meta = {"title": "Big Set", "channel": "Boiler Room", "duration": 600, "thumbnail": None, "chapters": [],
            "description": "", "comments": [{"text": "0:00 Alpha - One\n2:00 ID - ID\n4:00 Beta - Two\n"
                                                     "6:00 Gamma - Three\n8:00 Delta - Missing", "like_count": 3}]}
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: meta)
    # the set: sections 0-3 sound like Alpha (dim 0), 4-7 like an unknown song (dim 5), 8-11 like Beta (dim 1),
    # 12-15 like Gamma (dim 2), 16-19 like Delta (dim 3)
    set_prints = [vec(0)] * 4 + [vec(5)] * 4 + [vec(1)] * 4 + [vec(2)] * 4 + [vec(3)] * 4
    backend = FakeBackend(root, {"vidSET00000": set_prints, "alpha000001": [vec(0)] * 6, "beta0000002": [vec(1)] * 6,
                                 "gamma000003": [vec(7)] * 6})
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = FakeYT([Item("Alpha", "One (Extended Mix)", "alpha000001"), Item("Alpha", "One", "alpha0radio"),
                 Item("Beta", "Two", "beta0000002"), Item("Gamma", "Three", "gamma000003")])
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)
    # an analysed library song that sounds like the ID part
    other = library.create_playlist(conn, "mine")
    f = root / "library" / "Known - Song.webm"
    f.write_bytes(b"a")
    with conn:
        known = conn.execute("INSERT INTO tracks (artist, title, file_path, origin) VALUES ('Known', 'Song', ?,"
                             " 'library')", ("library/Known - Song.webm",)).lastrowid
    db.store_embedding(conn, known, "test", analysis.Embedding(vec(5), np.stack([vec(5)]), [(0, 30)]))
    library.add_to_playlist(conn, other, known)

    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    out = sets.run(conn, pid)
    assert out["found"] == 3 and [f["title"] for f in out["failures"]] == ["Missing"]
    assert backend.calls[0] == "vidSET00000" and "alpha000001" in backend.calls      # the extended version
    v = sets.view(conn, pid)
    assert v["title"] == "Big Set" and v["tracklist"] == "comment" and v["track_id"]
    st = {ln["title"] or ln["artist"]: ln for ln in v["lines"]}
    assert st["One"]["heard"] and st["Two"]["heard"] and not st["Three"]["heard"]   # Gamma doesn't sound like it
    assert st["ID"]["status"] == "id" and st["ID"]["suggestion"]["title"] == "Song"
    assert st["Missing"]["status"] == "not_found"
    tracks = library.playlist_tracks(conn, pid)
    assert [t["title"] for t in tracks] == ["One (Extended Mix)", "Two", "Three"]    # in tracklist order
    assert conn.execute("SELECT origin, bpm FROM tracks WHERE id = ?", (v["track_id"],)).fetchone()[:] == ("set", None)
    assert pid not in [p["id"] for p in library.track_playlists(conn, known)]         # sets aren't Add to playlist targets

    # pasting a new tracklist: Alpha keeps its match (no new download), Beta leaves the set, an untimed song is placed
    backend.prints["delta000004"] = [vec(3)] * 6
    yt.catalogue.append(Item("Delta", "Missing", "delta000004"))
    calls = len(backend.calls)
    sets.run(conn, pid, pasted="0:00 Alpha - One\nDelta - Missing\n")
    assert backend.calls[calls:] == ["delta000004"]
    v = sets.view(conn, pid)
    delta = v["lines"][1]
    assert delta["estimated"] and delta["start_s"] == 480 and v["tracklist"] == "pasted"
    assert [t["title"] for t in library.playlist_tracks(conn, pid)] == ["One (Extended Mix)", "Missing"]

    # a song I remove stays out when the songs are found again, and comes back in its place when restored
    one = library.playlist_tracks(conn, pid)[0]["id"]
    library.remove_from_playlist(conn, pid, one)
    sets.run(conn, pid)
    assert [t["title"] for t in library.playlist_tracks(conn, pid)] == ["Missing"]
    library.restore_track(conn, pid, one)
    assert [t["title"] for t in library.playlist_tracks(conn, pid)] == ["One (Extended Mix)", "Missing"]

    # deleting the set deletes its audio; songs in no other playlist lose theirs
    set_file = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (v["track_id"],)).fetchone()[0]
    sets.delete(conn, pid)
    assert not (root / set_file).exists()
    assert not conn.execute("SELECT 1 FROM playlists WHERE id = ?", (pid,)).fetchone()
    assert conn.execute("SELECT file_path FROM tracks WHERE id = ?", (known,)).fetchone()[0]


def test_set_api(scratch, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    root, conn = scratch
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    client = TestClient(web.app)
    assert client.post("/api/sets", json={"link": "https://open.spotify.com/x"}).status_code == 400
    r = client.post("/api/sets", json={"link": "https://www.mixcloud.com/someone/a-show/"}).json()
    pid = r["playlist_id"]
    assert conn.execute("SELECT kind FROM jobs WHERE id = ?", (r["job_id"],)).fetchone()[0] == "set"
    p = client.get(f"/api/playlists/{pid}").json()
    assert p["kind"] == "set" and p["set"]["source"] == "mixcloud" and p["set"]["lines"] == []
    assert [x["kind"] for x in client.get("/api/playlists").json()] == ["set"]
    assert client.post(f"/api/playlists/{pid}/tracklist", json={"text": "nothing here"}).status_code == 400
    assert client.post(f"/api/playlists/{pid}/tracklist", json={"text": "0:00 A - B"}).status_code == 409   # still queued
    conn.execute("UPDATE jobs SET state = 'done'")
    conn.commit()
    j = client.post(f"/api/playlists/{pid}/tracklist", json={"text": "0:00 A - B"}).json()
    assert json.loads(conn.execute("SELECT payload FROM jobs WHERE id = ?", (j["job_id"],)).fetchone()[0])["pasted"]
    assert client.post(f"/api/playlists/{pid}/find").status_code == 400
    assert client.delete(f"/api/playlists/{pid}").status_code == 200


class WhiteLabelYT(FakeYT):
    """Uploads found by their video title, as YouTube Music's video search gives them (thread #91)."""

    def __init__(self, catalogue, uploads):
        super().__init__(catalogue)
        self.uploads, self.queries = uploads, []

    def search_songs(self, q):
        self.queries.append(q)
        return super().search_songs(q)

    def search_video_titles(self, q):
        self.queries.append(q)
        return [(raw, Item("soundBots", raw, vid)) for raw, vid in self.uploads]


def test_white_labels_unreleased_and_hints(scratch, monkeypatch):
    root, conn = scratch
    wl = sets.parse_line("12:30 Unknown - Untitled A [STE001]")
    assert not wl.is_id and wl.extra["catalogue"] == "STE001" and wl.title == "Untitled A"
    assert sets.parse_line("12:30 Unknown - Untitled [Some Label]").is_id       # a label isn't a catalogue number
    assert sets.parse_line("1:00 Someone - Thing [unreleased]").extra["unreleased"]

    meta = {"title": "Paradise", "channel": "Radio", "duration": 600, "thumbnail": None, "chapters": [],
            "description": "", "comments": [{"text": "0:00 Alpha - One\n2:00 Unknown - Untitled A [STE001]\n"
                                                     "4:00 Beta - Two [unreleased]\n6:00 Gamma - Three", "like_count": 1}]}
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: meta)
    backend = FakeBackend(root, {"vidSET00000": [vec(0)] * 20, "alpha000001": [vec(0)] * 6,
                                 "wl000000001": [vec(1)] * 6, "hint0000003": [vec(2)] * 6})
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = WhiteLabelYT([Item("Alpha", "One", "alpha000001")],
                      [("Unknown ─ Untitled B [STE001]", "wrong000001"), ("Unknown ─ Untitled A [STE001]", "wl000000001")])
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)

    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    # Gamma was found when the set was suggested: its video is used without searching (§20.13)
    sets.save_lines(conn, pid, sets.parse(meta["comments"][0]["text"]), "comment", {})
    with conn:
        conn.execute("UPDATE sets SET tracklist = 'comment' WHERE playlist_id = ?", (pid,))
        conn.execute("UPDATE set_lines SET hint = ? WHERE playlist_id = ? AND title = 'Three'",
                     (json.dumps({"v": "hint0000003", "a": "Gamma", "t": "Three"}), pid))
    sets.run(conn, pid)
    assert "wl000000001" in backend.calls and "hint0000003" in backend.calls and "wrong000001" not in backend.calls
    assert not any("Three" in q for q in yt.queries)
    st = {ln["position"]: ln for ln in sets.view(conn, pid)["lines"]}
    assert st[1]["status"] == "found" and st[2]["status"] == "not_found" and st[2]["unreleased"]
    assert not st[0]["unreleased"] and st[3]["status"] == "found"
    assert "Untitled A [STE001]" in [t["title"] for t in library.playlist_tracks(conn, pid)]

    # a set saved before the parser knew white labels: its job runs again at start-up and finds it
    with conn:
        conn.execute("UPDATE set_lines SET status = 'id', artist = '', title = '', track_id = NULL"
                     " WHERE playlist_id = ? AND position = 1", (pid,))
        conn.execute("UPDATE jobs SET state = 'done'")
    assert sets.requeue_new_finds(conn) == [pid]
    assert sets.requeue_new_finds(conn) == []                              # already queued
    sets.run(conn, pid)
    assert sets.view(conn, pid)["lines"][1]["status"] == "found"
    with conn:
        conn.execute("UPDATE jobs SET state = 'done'")
    assert sets.requeue_new_finds(conn) == []


def test_songs_are_looked_for_once(scratch, monkeypatch):
    """Thread #126: a song not on YouTube Music isn't searched again when the set's job runs again (e.g. for one Shazam
    named), only on Try again; a song found is known, and only its download is left."""
    from fastapi.testclient import TestClient
    from music_hunter import jobs, web

    root, conn = scratch
    meta = {"title": "Set", "channel": "Ch", "duration": 600, "thumbnail": None, "chapters": [], "description": "",
            "comments": [{"text": "0:00 Alpha - One\n2:00 Beta - Gone\n4:00 Gamma - Three\n6:00 Delta - Four",
                          "like_count": 1}]}
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: meta)
    backend = FakeBackend(root, {"vidSET00000": [vec(0)] * 20, "alpha000001": [vec(0)] * 6, "gamma000003": [vec(2)] * 6,
                                 "delta000004": [vec(3)] * 6})
    fails = {"gamma000003"}
    real = backend.analyse

    def analyse(video_id, *a, **k):
        if video_id in fails:
            raise analysis.DownloadFailed("gone for now")
        return real(video_id, *a, **k)
    monkeypatch.setattr(backend, "analyse", analyse)
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = WhiteLabelYT([Item("Alpha", "One", "alpha000001"), Item("Gamma", "Three", "gamma000003"),
                       Item("Delta", "Four", "delta000004")], [])
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)

    def run_queued():
        job = jobs._row(conn.execute("SELECT * FROM jobs WHERE state = 'queued'").fetchone())
        yt.queries.clear()
        jobs.run_job(conn, job)
        job = jobs.get(conn, job["id"])
        assert job["state"] == "done", job["error"]
        return job

    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    jobs.enqueue(conn, "set", pid)
    job = run_queued()
    assert any("Gone" in q for q in yt.queries)
    assert [f["title"] for f in job["progress"]["failures"]] == ["Gone", "Three"]
    st = lambda: {ln["title"]: ln["status"] for ln in sets.view(conn, pid)["lines"]}
    assert st() == {"One": "found", "Gone": "not_found", "Three": "not_found", "Four": "found"}

    # Shazam names another line: the job runs again for it alone, straight to its download
    with conn:
        conn.execute("UPDATE set_lines SET status = 'pending', track_id = NULL WHERE playlist_id = ? AND position = 3", (pid,))
    assert [ln["known"] for ln in sets.view(conn, pid)["lines"]] == [True, False, True, True]
    seen = []
    sets.run(conn, pid, lambda done, total, msg, **more: seen.append((done, total, more.get("position"), more.get("known"))))
    assert (0, 1, 3, True) in seen and (1, 1, None, True) in seen
    jobs.enqueue(conn, "set", pid)
    job = run_queued()
    assert yt.queries == [] and st()["Four"] == "found"
    assert [f["title"] for f in job["progress"]["failures"]] == ["Gone", "Three"]      # still listed (for Try again)

    # Try again: the missing song searched, the failed download made without searching
    fails.clear()
    yt.catalogue.append(Item("Beta", "Gone", "alpha000001"))
    TestClient(web.app).post(f"/api/playlists/{pid}/import")
    job = run_queued()
    assert st() == {"One": "found", "Gone": "found", "Three": "found", "Four": "found"}
    assert not any("Three" in q for q in yt.queries) and job["progress"]["failures"] == []


class SearchYT:
    """YouTube Music's answers for a query: every item whose artist is named in it (thread #102)."""

    def __init__(self, songs, videos=()):
        self.songs, self.videos, self.queries = songs, list(videos), []

    def search_songs(self, q):
        self.queries.append(("songs", q))
        return [it for it in self.songs if it.artist.split(",")[0].lower() in q.lower()]

    def search_videos(self, q):
        self.queries.append(("videos", q))
        return [it for it in self.videos if it.artist.split(",")[0].lower() in q.lower()]


def test_near_names_and_unreleased_titles():
    # "Backward Step - Sam Alfred" (title first, a letter short): found as Backwards Step, its extended mix preferred
    yt = SearchYT([Item("Sam Alfred", "Backwards Step", "bs000000001"),
                   Item("Sam Alfred", "Backwards Step (Extended Mix)", "bs000000002"),
                   Item("Sam Alfred", "Spaceman", "sp000000001"), Item("Sam Alfred", "Spaceman 2", "sp000000002")])
    ln = sets.parse_line("1:23:10 - Backward Step - Sam Alfred")
    best, _ = sets.find_song(yt, ln.artist, ln.title)
    assert best.video_id == "bs000000002"
    assert sets.find_song(yt, "Sam Alfred", "Space Bear")[0] is None          # a different title isn't taken
    assert sets.find_song(yt, "Sam Alfred", "Spaceman 3")[0] is None          # nor another number
    # an exact name wins over a near one, and searches aren't repeated
    yt = SearchYT([Item("X", "Feel The Pressures", "near0000001"), Item("X", "Feel The Pressure", "same0000001")])
    assert sets.find_song(yt, "X", "Feel The Pressure")[0].video_id == "same0000001"
    assert len(yt.queries) == len(set(yt.queries))
    # "Unreleased - Bryson Hill": the artist's unreleased song, not a song called Unreleased
    for raw in ("9:25 - Unreleased - Bryson Hill", "9:25 Bryson Hill - (unreleased)", "9:25 Bryson Hill - Unreleased"):
        ln = sets.parse_line(raw)
        assert ln.is_id and ln.extra.get("unreleased") and ln.artist == "Bryson Hill", raw
    assert sets.parse_line("1:00 ID - Unreleased").is_id


def test_gaps_named_by_other_comments():
    """Thread #107: Sam Alfred at Paradise City. The tracklist comment has "37:27 - Unreleased - Sam Alfred" and
    "33:22 - ID"; other comments name them: "37:27 Sam Alfred - No More [unreleased]", "33:22 keep on dancin' -
    perpetual motion". "13:45 - unreleased- The Trip" (a hyphen with a space after only) is read too."""
    src, lines, details = sets.choose(info("o7ZOoZx-xg4"))
    assert src == "comment" and details["gaps_checked"] and details["filled"] == 2
    by_time = {ln.start_s: ln for ln in lines}
    assert {by_time[2247].artist, by_time[2247].title} == {"Sam Alfred", "No More"} and not by_time[2247].is_id
    assert sets.parse_line(by_time[2247].raw).title == "No More"          # its raw re-reads as the same song
    assert {by_time[2002].artist, by_time[2002].title} == {"keep on dancin", "perpetual motion"}
    assert by_time[825].is_id and by_time[825].artist == "The Trip"       # nobody names it: stays unreleased
    assert by_time[565].is_id and by_time[3031].is_id and by_time[4410].is_id
    assert sets.parse_line("2:15 is Make Me Wanna (unreleased) - The Trip").artist == "Make Me Wanna"


def test_gap_takes_only_the_lines_artist():
    lines = sets.parse("0:00 A - One\n5:00 Unreleased - Sam Alfred\n10:00 B - Two")
    meta = {"comments": [{"text": "5:10 Someone Else - Other", "like_count": 50},
                         {"text": "4:50 Sam Alfred - No More", "like_count": 1},
                         {"text": "9:40 Sam Alfred - Too Late", "like_count": 9}]}   # nearer 10:00: not this gap
    assert sets.fill_gaps(lines, meta) == 1
    assert (lines[1].artist, lines[1].title, lines[1].start_s) == ("Sam Alfred", "No More", 300)


def test_saved_set_gaps_filled_once(scratch, monkeypatch):
    """Thread #107: a set saved before gaps were named from other comments reads its comments again (once, queued at
    start-up) and looks for the songs they name."""
    root, conn = scratch
    meta = {"title": "Paradise", "channel": "Radio", "duration": 900, "thumbnail": None, "chapters": [],
            "description": "", "comments": [
                {"text": "0:00 Alpha - One\n5:00 Unreleased - Sam Alfred\n10:00 Gamma - Three", "like_count": 9},
                {"text": "5:02 Sam Alfred - No More [unreleased]", "like_count": 1}]}
    reads = []
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: reads.append(comments) or meta)
    backend = FakeBackend(root, {"vidSET00000": [vec(0)] * 30, "alpha000001": [vec(0)] * 6,
                                 "nomore00001": [vec(1)] * 6, "gamma000001": [vec(2)] * 6})
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = SearchYT([Item("Alpha", "One", "alpha000001"), Item("Sam Alfred", "No More", "nomore00001"),
                   Item("Gamma", "Three", "gamma000001")])
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)
    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    with conn:
        conn.execute("UPDATE sets SET title = 'Paradise', tracklist = 'comment' WHERE playlist_id = ?", (pid,))
    sets.save_lines(conn, pid, sets.parse(meta["comments"][0]["text"]), "comment", {"likes": 9})
    assert sets.view(conn, pid)["lines"][1]["status"] == "id"
    assert sets.requeue_new_finds(conn) == [pid]
    sets.run(conn, pid)
    ln = sets.view(conn, pid)["lines"][1]
    assert ln["status"] == "found" and ln["title"] == "No More" and ln["start_s"] == 300 and reads == [True]
    assert sets.view(conn, pid)["info"]["filled"] == 1
    with conn:
        conn.execute("UPDATE jobs SET state = 'done'")
    assert sets.requeue_new_finds(conn) == []                              # once
    sets.run(conn, pid)
    assert reads == [True]


PARADISE = ("0:00 - Feel the friction - Sam Alfred\n4:00 - Din da da - Wolters\n8:00 - Unreleased - Bryson Hill\n"
            "12:00 - Higher (Unreleased) - Sam Alfred x Interpol\n16:00 - Space Bear - Sam Alfred")


def test_title_first_tracklists_turned_round():
    """Thread #104: Paradise City's comment wrote "Title - Artist"; the songs found say which way round it is."""
    raws = PARADISE.splitlines()
    found = [("Sam Alfred", "Feel The Friction (Extended Mix)"), ("WOLTERS", "Din Da Da"), None, None, None]
    ways, title_first = sets.orient(list(zip(raws, found)))
    assert title_first
    assert ways == [("Sam Alfred", "Feel the friction"), ("Wolters", "Din da da"), None,
                    ("Sam Alfred x Interpol", "Higher"), ("Sam Alfred", "Space Bear")]
    # written the usual way: left alone; a found song speaks for its own line even against the majority
    ways, title_first = sets.orient([("0:00 A - One", ("A", "One")), ("2:00 B - Two", ("B", "Two")),
                                     ("4:00 Three - C", ("C", "Three")), ("6:00 D - Four", None)])
    assert not title_first and ways == [("A", "One"), ("B", "Two"), ("C", "Three"), ("D", "Four")]
    # nothing found yet: as written
    assert sets.orient([(raws[0], None)]) == ([("Feel the friction", "Sam Alfred")], False)


def test_set_job_turns_title_first_lines(scratch, monkeypatch):
    root, conn = scratch
    meta = {"title": "Paradise City", "channel": "Radio", "duration": 1200, "thumbnail": None, "chapters": [],
            "description": "", "comments": [{"text": PARADISE, "like_count": 1}]}
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: meta)
    backend = FakeBackend(root, {"vidSET00000": [vec(0)] * 40, "ff000000001": [vec(1)] * 6,
                                 "dd000000001": [vec(2)] * 6})
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = SearchYT([Item("Sam Alfred", "Feel The Friction", "ff000000001"), Item("Wolters", "Din Da Da", "dd000000001")])
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)
    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    sets.save_lines(conn, pid, sets.parse(PARADISE), "comment", {})
    with conn:
        conn.execute("UPDATE sets SET tracklist = 'comment' WHERE playlist_id = ?", (pid,))
    sets.run(conn, pid)
    got = [(ln["artist"], ln["title"], ln["status"], ln["unreleased"]) for ln in sets.view(conn, pid)["lines"]]
    assert got == [("Sam Alfred", "Feel the friction", "found", False), ("Wolters", "Din da da", "found", False),
                   ("Bryson Hill", None, "id", True), ("Sam Alfred x Interpol", "Higher", "not_found", True),
                   ("Sam Alfred", "Space Bear", "not_found", False)]
    assert sets.orient_set(conn, pid) == 0                               # the right way round stays so
    sets.run(conn, pid)
    assert [(ln["artist"], ln["title"]) for ln in sets.view(conn, pid)["lines"]] == [g[:2] for g in got]


def test_saved_and_suggested_sets_turned_once(scratch):
    from music_hunter import set_suggest

    root, conn = scratch
    pid = sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000")
    sets.save_lines(conn, pid, sets.parse(PARADISE), "comment", {})
    with conn:
        tid = conn.execute("INSERT INTO tracks (artist, title, origin) VALUES ('Sam Alfred', 'Feel The Friction',"
                           " 'library')").lastrowid
        conn.execute("UPDATE set_lines SET status = 'found', track_id = ? WHERE playlist_id = ? AND position = 0",
                     (tid, pid))
    ls = [{"start_s": ln.start_s, "raw": ln.raw, "artist": ln.artist, "title": ln.title, "is_id": ln.is_id,
           "together": ln.together} for ln in sets.parse(PARADISE)]
    hits = [{"v": "ff000000001", "a": "Sam Alfred", "t": "Feel The Friction"},
            {"v": "dd000000001", "a": "Wolters", "t": "Din Da Da"}, None, None, None]
    with conn:
        conn.execute("INSERT INTO set_candidates (video_id, title, state, lines, checked) VALUES"
                     " ('sugg0000001', 'Paradise', 'read', ?, ?)", (json.dumps(ls), json.dumps(hits)))
    assert sets.orient_all(conn) == 2
    assert sets.orient_all(conn) == 0                                    # once
    assert [(ln["artist"], ln["title"]) for ln in sets.view(conn, pid)["lines"]][3] == ("Sam Alfred x Interpol", "Higher")
    stored = json.loads(conn.execute("SELECT lines FROM set_candidates").fetchone()[0])
    assert [(ln["artist"], ln["title"]) for ln in stored][:2] == [("Sam Alfred", "Feel the friction"),
                                                                  ("Wolters", "Din da da")]
    assert set_suggest._orient(stored, hits) == 0


def test_place_in_a_set(tmp_path, monkeypatch):
    """Where I was last in a set (thread #128): the latest one saved wins, and a clock running ahead can't lock it."""
    import time

    from fastapi.testclient import TestClient

    import music_hunter.config as config
    from music_hunter import web

    monkeypatch.setattr(config, "ROOT", tmp_path)
    client = TestClient(web.app)
    key, now = "mixcloud:a/b c", time.time() * 1000
    get = lambda: client.get("/api/set-place", params={"key": key}).json()   # noqa: E731
    put = lambda t, at: client.post("/api/set-place", json={"key": key, "t": t, "d": 3600, "at": at})   # noqa: E731
    assert get() is None
    assert put(600, now - 5000).status_code == 200
    put(300, now - 9000)                                       # held up on its way: not the latest
    assert get()["t"] == 600
    put(700, now + 3_600_000)                                  # a device an hour ahead
    assert get()["at"] <= time.time() * 1000
    put(800, time.time() * 1000)
    assert get()["t"] == 800


def test_lines_an_older_parser_missed_are_added(scratch, monkeypatch):
    """Thread #132: Paradise City was read before "13:45 - unreleased- The Trip" could be, so the song before it looked
    twice as long. Read again once: the line goes in its place, everything found stays."""
    root, conn = scratch
    meta = info("o7ZOoZx-xg4")
    reads = []
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: reads.append(1) or meta)
    monkeypatch.setattr(analysis, "backend", lambda: FakeBackend(root, {"o7ZOoZx-xg4": [vec(0)] * 180}))
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: SearchYT([]))
    pid = sets.create(conn, "https://www.youtube.com/watch?v=o7ZOoZx-xg4")
    _, lines, details = sets.choose(meta)
    old = [ln for ln in lines if ln.start_s != 825]
    details = {k: v for k, v in details.items() if k != "reader"}
    sets.save_lines(conn, pid, old, "comment", details)
    with conn:
        conn.execute("UPDATE sets SET title = 'Paradise', tracklist = 'comment', duration_s = 5381 WHERE playlist_id = ?",
                     (pid,))
        tid = conn.execute("INSERT INTO tracks (artist, title, origin, file_path) VALUES ('Sam Alfred', 'Higher',"
                           " 'library', 'library/x.m4a')").lastrowid
        conn.execute("UPDATE set_lines SET status = 'found', track_id = ? WHERE playlist_id = ? AND start_s = 1062",
                     (tid, pid))
        # as the old parser had it: looked for as a song called Bryson Hill
        conn.execute("UPDATE set_lines SET status = 'not_found', reason = ?, artist = 'Unreleased', title = 'Bryson Hill'"
                     " WHERE playlist_id = ? AND start_s = 565", (sets.NOT_ON_YTM, pid))
    assert sets.requeue_new_finds(conn) == [pid]
    sets.run(conn, pid)
    got = sets.view(conn, pid)["lines"]
    assert len(got) == 21 and [ln["position"] for ln in got] == list(range(21))
    assert [ln["start_s"] for ln in got] == sorted(ln["start_s"] for ln in got)
    at = {ln["start_s"]: ln for ln in got}
    assert (at[825]["status"], at[825]["artist"], at[825]["title"]) == ("id", "The Trip", None)
    assert (at[565]["status"], at[565]["artist"], at[565]["title"]) == ("id", "Bryson Hill", None)
    assert (at[1062]["status"], at[1062]["track_id"]) == ("found", tid)
    from music_hunter import shazam
    gaps = {g["at"]: g["end_s"] for g in shazam.saved_gaps(conn, pid)}
    assert gaps[565] == 825 and gaps[825] == 1062
    with conn:
        conn.execute("UPDATE jobs SET state = 'done'")
    assert sets.requeue_new_finds(conn) == [] and reads == [1]                     # once


def test_missing_lines_only_from_the_same_comment():
    meta = info("o7ZOoZx-xg4")
    _, lines, details = sets.choose(meta)
    have = [ln.start_s for ln in lines if ln.start_s != 825]
    assert [ln.raw for ln in sets.missing_lines(have, "comment", details, meta)] == ["13:45 - unreleased- The Trip"]
    assert sets.missing_lines(have, "comment", {**details, "author": "@else"}, meta) == []
    assert sets.missing_lines(have, "description", details, meta) == []
