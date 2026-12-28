"""SoundCloud (SPEC.md §20.19): links, matching on real search results saved on 2026-12-26, and the set's job — no
network."""

import json
from pathlib import Path

import pytest

import music_hunter.config as config
from music_hunter import analysis, db, extended, find, library, sets, soundcloud

from test_sets import FakeBackend, FakeYT, Item, vec

FOUND = json.loads((Path(__file__).parent / "data" / "soundcloud_search.json").read_text())
KYLE = "soundcloud:kyle_starkey43/works-your-body-down"


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    return tmp_path, db.connect()


@pytest.fixture
def saved(monkeypatch):
    """The searches saved from SoundCloud; every upload can be downloaded at 160 unless it's in `locked`."""
    locked = set()

    def details(key):
        if key in locked:
            raise RuntimeError("This video is DRM protected")
        return {"kbps": 160}
    monkeypatch.setattr(soundcloud, "search", lambda q: FOUND.get(q, []))
    monkeypatch.setattr(soundcloud, "details", details)
    return locked


def test_links(monkeypatch):
    assert soundcloud.parse("https://soundcloud.com/Kyle_Starkey43/works-your-body-down?si=abc&utm_source=x") == KYLE
    assert soundcloud.parse("m.soundcloud.com/a/b") == "soundcloud:a/b"
    assert soundcloud.parse("https://soundcloud.com/a/b/s-AbC123") == "soundcloud:a/b/s-AbC123"
    for no in ("https://soundcloud.com/a", "https://soundcloud.com/a/sets/b", "https://soundcloud.com/discover/x",
               "https://soundcloud.com.evil.com/a/b", "https://www.youtube.com/watch?v=pRnr9hRooAM", "soundcloud:a/b"):
        assert soundcloud.parse(no) is None
    monkeypatch.setattr(soundcloud, "_follow", lambda url: "https://soundcloud.com/a/b?ref=clipboard")
    assert soundcloud.parse("https://on.soundcloud.com/xYz12") == "soundcloud:a/b"
    assert sets.parse_link("https://soundcloud.com/soendafestival/a-set") == (
        "soundcloud", "soundcloud:soendafestival/a-set", "https://soundcloud.com/soendafestival/a-set")
    assert sets.download_url(KYLE) == "https://soundcloud.com/kyle_starkey43/works-your-body-down"
    assert "/" not in sets.file_key(KYLE)


def test_share_links_stay_on_soundcloud(monkeypatch):
    class R:
        def __init__(self, to):
            self.headers = {"Location": to} if to else {}

        def close(self):
            pass
    import requests
    asked = []
    answers = {"https://on.soundcloud.com/ok": "https://soundcloud.com/a/b", "https://on.soundcloud.com/bad": "http://10.0.0.1/x"}
    monkeypatch.setattr(requests, "get", lambda url, **k: asked.append(url) or R(answers.get(url)))
    assert soundcloud.parse("https://on.soundcloud.com/ok") == "soundcloud:a/b"
    with pytest.raises(ValueError):
        soundcloud.parse("https://on.soundcloud.com/bad")
    assert asked == ["https://on.soundcloud.com/ok", "https://on.soundcloud.com/bad"]        # 10.0.0.1 never asked


def test_matching_on_real_searches(saved):
    def best(artist, title):
        hits = soundcloud.find(artist, title)
        return (hits[0].key.split("/")[-1], hits[0].rank) if hits else None

    loose, same = soundcloud.LOOSE, soundcloud.SAME
    assert best("The floorfillers", "Work your body down (Kyle Starkey)") == ("works-your-body-down", loose)
    assert best("N-Joi", "Anthem (Liam Dunning Remix)") == ("njoi-anthem-liam-dunning-remix", loose)   # "NJOI"
    assert best("southstar", "Candle Flame") == ("candle-flame-southstar-remix", loose)       # not Jungle's own
    assert best("southstar", "falling") == ("southstar-falling-unreleased", same)
    assert best("Higher", "Sam Alfred x Interpol") == ("sam-alfred-higher", same)             # "Title - Artist"
    assert best("Kyle Starkey", "Do you love")[1] == same
    assert {h.key for h in soundcloud.find("Josi Devil", "No More")} == {
        "soundcloud:nervoushorizon/nomore", "soundcloud:josidevil-sc/no-more"}                # no "No More x Charger"
    # somebody else's remix, or another song by a similar name
    for line in (("Waterboys", "The Whole Of The Moon (Chicane Remix)"), ("Pianoman", "Cast a spell (southstar remix)"),
                 ("Kate Bush", "Running Up That Hill (A Deal With God) (Kryder Private Edit)"), ("Space Bear", "Sam Alfred"),
                 ("JPW", "Blindside"), ("Rave", "MARTEN HØRGER")):
        assert best(*line) is None, line
    hit = soundcloud.find("The floorfillers", "Work your body down (Kyle Starkey)")[0]
    assert (hit.artist, hit.title) == ("The Floorfillers", "Works Your Body Down (Kyle Starkey Rework)")
    saved.add(KYLE)                                                                         # copy-protected: left alone
    assert soundcloud.find("The floorfillers", "Work your body down (Kyle Starkey)") == []


def test_titles_cleaned():
    assert soundcloud.clean("Pump Fiction Remix *** FREE DL***") == "Pump Fiction Remix"
    assert soundcloud.clean("FREE DOWNLOAD: Kate Bush - Hill [Gus F Remix]") == "Kate Bush - Hill [Gus F Remix]"
    assert soundcloud.clean("Inafekt - Lust [Agrio Tracks]") == "Inafekt - Lust"
    assert soundcloud.clean("Slew - FITNESS FIRST (DIZZE BOOTLEG) [1k FREE DL]") == "Slew - FITNESS FIRST (DIZZE BOOTLEG)"
    assert soundcloud.clean("Free") == "Free" and soundcloud.clean("(unreleased)") == "(unreleased)"


def test_names_the_right_way_round():
    up = lambda title, uploader="fan", artists=(): {"title": title, "uploader": uploader, "artists": list(artists)}
    name = soundcloud.naming
    assert name(up("Love euphoria - Kyle Starkey [EXTENDED MIX]"), ("Kyle Starkey", "Love euphoria")) == (
        "Kyle Starkey", "Love euphoria [EXTENDED MIX]")
    assert name(up("through the heart - Kyle Starkey Remix"), ("FKA", "through the heart (Kyle Starkey remix)")) == (
        "FKA", "through the heart (Kyle Starkey Remix)")
    assert name(up("Teenage Fever (unreleased) - Southstar"), ("southstar", "Teenage Fever")) == ("Southstar", "Teenage Fever")
    assert name(up("Higher - Sam Alfred", "Sam Alfred")) == ("Sam Alfred", "Higher")          # the uploader says so
    assert name(up("Sam Alfred x Interpol - Higher"), ("Sam Alfred", "Higher")) == ("Sam Alfred x Interpol", "Higher")
    assert name(up("No More", "Josi Devil")) == ("Josi Devil", "No More")


def make_set(root, conn, monkeypatch, comment, prints, catalogue=()):
    meta = {"title": "Set", "channel": "Ch", "duration": 600, "thumbnail": None, "chapters": [], "description": "",
            "comments": [{"text": comment, "like_count": 1}]}
    monkeypatch.setattr(sets, "read_info", lambda source, url, comments=True: meta)
    backend = FakeBackend(root, prints)
    monkeypatch.setattr(analysis, "backend", lambda: backend)
    yt = FakeYT(list(catalogue))
    monkeypatch.setattr("music_hunter.sources.YouTubeMusic", lambda *a, **k: yt)
    return sets.create(conn, "https://www.youtube.com/watch?v=vidSET00000"), backend


COMMENT = ("0:00 Alpha - One\n2:00 The floorfillers - Work your body down (Kyle Starkey)\n4:00 southstar - falling\n"
           "6:00 southstar - Candle Flame\n8:00 Nobody - Nothing")
SET = [vec(0)] * 4 + [vec(1)] * 4 + [vec(2)] * 4 + [vec(3)] * 4 + [vec(4)] * 4
FALLING, CANDLE = "soundcloud:hodgylufc/southstar-falling-unreleased", "soundcloud:user-894394120-615016070/candle-flame-southstar-remix"


def test_set_songs_from_soundcloud(scratch, saved, monkeypatch):
    """YouTube Music first; then SoundCloud: a song by its name, one whose names only roughly match by its sound."""
    root, conn = scratch
    pid, backend = make_set(root, conn, monkeypatch, COMMENT, {
        "vidSET00000": SET, "alpha000001": [vec(0)] * 6, KYLE: [vec(6), vec(1)], FALLING: [vec(7)] * 6,
        CANDLE: [vec(6)] * 6}, [Item("Alpha", "One", "alpha000001")])       # (Candle Flame: some other song)
    sets.run(conn, pid)
    v = sets.view(conn, pid)["lines"]
    assert [ln["status"] for ln in v] == ["found", "found", "found", "not_found", "not_found"]
    assert backend.calls == ["vidSET00000", "alpha000001", KYLE, FALLING, CANDLE]
    assert v[1]["heard"] and not v[2]["heard"]                             # (a same-name find is kept, without its tick)
    assert v[3]["reason"].startswith(sets.NOT_ON_EITHER) and v[4]["reason"].startswith(sets.NOT_ON_EITHER)
    assert not (root / "cache" / f"{sets.file_key(CANDLE)}.webm").exists()   # the one that didn't fit is gone
    t = conn.execute("SELECT * FROM tracks WHERE video_id = ?", (KYLE,)).fetchone()
    assert (t["artist"], t["title"]) == ("The Floorfillers", "Works Your Body Down (Kyle Starkey Rework)")
    assert t["title"] in [x["title"] for x in library.playlist_tracks(conn, pid)]

    sets.run(conn, pid)                                                      # asked once
    assert len(backend.calls) == 5
    monkeypatch.setattr(soundcloud, "search", lambda q: (_ for _ in ()).throw(OSError("down")))
    sets.run(conn, pid, again=True)                                          # its search failing: asked again next run
    assert sets.view(conn, pid)["lines"][4]["reason"] == "not on YouTube Music under this artist and title"
    monkeypatch.setattr(soundcloud, "search", lambda q: [])
    sets.run(conn, pid)
    assert sets.view(conn, pid)["lines"][4]["reason"].startswith(sets.NOT_ON_EITHER)


def test_saved_sets_asked_once_at_start_up(scratch, saved, monkeypatch):
    root, conn = scratch
    pid, backend = make_set(root, conn, monkeypatch, COMMENT, {"vidSET00000": SET, KYLE: [vec(1)] * 3})
    sets.save_lines(conn, pid, sets.parse(COMMENT)[:2], "comment", {"reader": sets.READER})
    with conn:
        conn.execute("UPDATE set_lines SET status = 'not_found', reason = 'not on YouTube Music'")
        conn.execute("UPDATE sets SET title = 'Set'")
    db.set_setting(conn, "set_near_names_requeued", True, log=False)
    assert sets.requeue_new_finds(conn) == [pid] and sets.requeue_new_finds(conn) == []
    asked = []
    monkeypatch.setattr(sets, "find_song", lambda *a: asked.append(a))
    sets.run(conn, pid)
    assert asked == []                                                       # not searched on YouTube Music again
    assert [ln["status"] for ln in sets.view(conn, pid)["lines"]] == ["not_found", "found"]
    # turned off: nothing asked
    monkeypatch.setitem(soundcloud.CFG, "enabled", False)
    with conn:
        conn.execute("UPDATE set_lines SET status = 'not_found', reason = 'not on YouTube Music', hint = NULL")
    sets.run(conn, pid)
    assert {ln["status"] for ln in sets.view(conn, pid)["lines"]} == {"not_found"}


def test_nothing_under_128(scratch, saved, monkeypatch):
    """Thread #164: a gap SoundCloud only has at 96 stays a gap, and says so."""
    root, conn = scratch
    monkeypatch.setattr(soundcloud, "details", lambda key: {"kbps": 96})
    assert soundcloud.find("southstar", "falling") == []
    pid, backend = make_set(root, conn, monkeypatch, COMMENT, {"vidSET00000": SET})
    sets.run(conn, pid)
    assert backend.calls == ["vidSET00000"]
    assert sets.view(conn, pid)["lines"][2]["reason"] == f"{sets.NOT_ON_EITHER} (only at 96k on SoundCloud)"


def test_kept_out_of_youtube_only_work(scratch, monkeypatch):
    """A SoundCloud song never goes to the 256 kbps fetch or Find music's YouTube lists; an official version is looked
    for monthly."""
    root, conn = scratch
    f = root / "library" / "x.m4a"
    f.write_bytes(b"0" * 160 * 125 * 200)                                   # 200 s at 160 kbps
    backend = FakeBackend(root, {KYLE: [vec(1)] * 3})
    res = backend.analyse(KYLE)
    res.duration_s = 200
    tid = library.store(conn, res, f, "The Floorfillers", "Works", "library", video_id=KYLE)
    pid = library.create_playlist(conn, "mine")
    library.add_to_playlist(conn, pid, tid, "member")
    library.set_stars(conn, pid, tid, 5)
    assert library.playlist_tracks(conn, pid)[0]["kbps"] == 160
    assert analysis.quality_claim(conn) is None and not analysis.quality_waiting(conn) and analysis.quality_retry(conn) == 0
    assert library.fix_quality_marks(conn) == 0
    assert extended.due(conn) == [tid]
    with conn:
        conn.execute("UPDATE tracks SET versions_checked_at = datetime('now', '-3 days'), versions_rate = 160")
    assert extended.due(conn) == []
    with conn:
        conn.execute("UPDATE tracks SET versions_checked_at = datetime('now', '-31 days')")
    assert extended.due(conn) == [tid]
    sess = db.connect(pid)
    find.sync_seeds(conn, sess, pid)
    from music_hunter.pull import seeds
    assert [(s.title, s.video_id) for s in seeds(sess)] == [("Works", None)]


def test_a_version_asked_for_by_hand(scratch, monkeypatch):
    """#158: I Want You's extended version is only on SoundCloud. The song keeps its place and stars; its length, file,
    rate and bars are the new version's (its bars wait to be carried over, test_versions.py); done once, tried again after
    a failed download, another song refused."""
    root, conn = scratch
    f = root / "library" / "short.m4a"
    f.write_bytes(b"0" * 1000)
    key = "soundcloud:fan/i-want-you"
    backend = FakeBackend(root, {"Du0MnEDI0MQ": [vec(1)] * 3})
    res = backend.analyse("Du0MnEDI0MQ")
    tid = library.store(conn, res, f, "Bryson Hill", "I Want You", "library", video_id="Du0MnEDI0MQ", quality=2)
    pid = library.create_playlist(conn, "mine")
    library.add_to_playlist(conn, pid, tid, "member")
    library.set_stars(conn, pid, tid, 5)
    with conn:
        conn.execute("UPDATE tracks SET grid = '{\"v\": 8}', grid_checked_at = datetime('now'), grid_fix = '{\"beats\": 1}'")
        conn.execute("INSERT INTO transitions (a_track, b_track, a_out_bar, b_in_bar, bars) VALUES (?, ?, 64, 0, 16)", (tid, tid))
    monkeypatch.setitem(extended.CFG, "wanted", {"Du0MnEDI0MQ": key, "notmine0000": "soundcloud:x/y"})
    video = lambda: conn.execute("SELECT video_id FROM tracks WHERE id = ?", (tid,)).fetchone()[0]

    def failing(vid, **kw):
        raise analysis.DownloadFailed("SoundCloud is away")
    fake = type("B", (), {"analyse": staticmethod(failing)})()
    monkeypatch.setattr(analysis, "backend", lambda: fake)
    assert extended.swap_wanted(conn) == 0 and video() == "Du0MnEDI0MQ" and f.exists()

    def longer(vid, **kw):
        assert vid == key
        r = FakeBackend(root, {key: [vec(1)] * 3}).analyse(vid)
        m4a = r.file.with_suffix(".m4a")
        r.file.rename(m4a)
        m4a.write_bytes(b"0" * 96 * 125 * 305)
        r.file, r.duration_s = m4a, 305
        return r
    fake.analyse = longer
    assert extended.swap_wanted(conn) == 1
    t = conn.execute("SELECT * FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert (t["video_id"], t["duration_s"], t["quality"], t["kbps"]) == (key, 305, 1, 96)
    assert "Extended" in t["file_path"] and (root / t["file_path"]).exists() and not f.exists()
    assert t["grid"] is None and t["grid_checked_at"] is None and t["grid_fix"] is None
    row = library.playlist_tracks(conn, pid)[0]
    assert row["id"] == tid and row["stars"] == 5
    assert not analysis.quality_waiting(conn)
    assert extended.swap_wanted(conn) == 0                                  # nothing left to do


def test_links_in_the_app(scratch, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import jobs, web

    root, conn = scratch
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    client = TestClient(web.app)
    pid = library.create_playlist(conn, "mine")
    url = "https://soundcloud.com/kyle_starkey43/works-your-body-down"
    assert client.post(f"/api/playlists/{pid}/add", json={"link": "https://soundcloud.com/a"}).status_code == 400
    assert client.post(f"/api/playlists/{pid}/add", json={"link": url + "?si=1"}).status_code == 200
    info = {"title": "The Floorfillers - Works Your Body Down (Kyle Starkey Rework)", "uploader": "Kyle Starkey",
            "artists": [], "duration_s": 492, "plays": 1, "kbps": 160}
    monkeypatch.setattr(soundcloud, "details", lambda key: info)
    monkeypatch.setattr(analysis, "backend", lambda: FakeBackend(root, {KYLE: [vec(1)] * 3}))
    job = jobs._row(conn.execute("SELECT * FROM jobs").fetchone())
    jobs.run_job(conn, job)
    t = library.playlist_tracks(conn, pid)[0]
    assert (t["artist"], t["title"], t["status"]) == ("The Floorfillers", "Works Your Body Down (Kyle Starkey Rework)", "added")
    # a mix, or only a preview
    info["duration_s"] = 5400
    out = library.add_song(conn, "https://soundcloud.com/a/mix", pid)
    assert "DJ set" in out["failures"][0]["reason"]
    info.update(duration_s=30, kbps=None)
    assert "preview" in library.add_song(conn, "https://soundcloud.com/a/clip", pid)["failures"][0]["reason"]
    # a mix as a DJ set
    r = client.post("/api/sets", json={"link": "https://soundcloud.com/soendafestival/a-set"}).json()
    assert client.get(f"/api/playlists/{r['playlist_id']}").json()["set"]["source"] == "soundcloud"
