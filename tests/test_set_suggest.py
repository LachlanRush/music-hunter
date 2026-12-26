"""Suggested DJ sets (SPEC.md §20.13, per set folder §21): searches planned from a set folder's sets and Liked songs, results filtered, tracklists scored
against my songs and artists, and the list, Add and Dismiss through the app and the worker API — no network."""

import json
import sqlite3

import pytest

import music_hunter.config as config
from music_hunter import db, library, set_suggest
from music_hunter.config import CONFIG


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    conn = db.connect_library()
    set_suggest.forget()
    yield conn
    set_suggest.forget()


def song(conn, pid, artist, title, stars=None):
    with conn:
        tid = conn.execute("INSERT INTO tracks (artist, title, origin) VALUES (?, ?, 'library')",
                           (artist, title)).lastrowid
    if conn.execute("SELECT kind FROM playlists WHERE id = ?", (pid,)).fetchone()[0] == "mix":
        library.add_to_mix(conn, pid, tid)
    else:
        library.add_to_playlist(conn, pid, tid)
    if stars:
        library.set_stars(conn, pid, tid, stars)
    return tid


FOLDER = {}


def setup_mine(conn, started=True):
    """A set folder with a set "No More" (songs) and its Liked songs (one); returns its Liked songs' playlist id."""
    folder = library.create_folder(conn, "style set", "sets")
    FOLDER["id"] = folder
    mine = library.folder_part(conn, folder, "liked")
    the_set = conn.execute("SELECT id FROM playlists WHERE folder_id = ? AND kind = 'mix'", (folder,)).fetchone()[0]
    library.rename_playlist(conn, the_set, "No More")
    song(conn, the_set, "X CLUB.", "At Night (Extended Mix)", 5)
    song(conn, the_set, "Clouds", "Cyan", 4)
    song(conn, mine, "Sam Alfred & Luuk Van Dijk", "Feel It", 3)
    other = library.create_folder(conn, "soul folder")                   # a playlist folder: not mine for sets
    loose = library.create_playlist(conn, "Soul")
    library.move_to_folder(conn, loose, other)
    song(conn, loose, "Aretha Franklin", "Respect", 5)
    if started:
        db.set_setting(conn, f"findsets:{folder}", True)
    return mine


def lines(*rows):
    return [{"start_s": 60.0 * i, "raw": f"{a} - {t}", "artist": a, "title": t, "is_id": a == "ID"}
            for i, (a, t) in enumerate(rows)]


def find_all(monkeypatch, missing=()):
    """YouTube Music stand-in for the availability check: every named song is there except titles in `missing`."""
    from music_hunter import sets
    from music_hunter.sources import Item

    def find(yt, artist, title, catalogue=None):
        if title in missing:
            return None, "not on YouTube Music under this artist and title"
        return Item(artist, title, None, f"v-{artist}-{title}"[:40]), None
    monkeypatch.setattr(sets, "find_song", find)


def check_all(lib):
    n = 0
    while set_suggest.check_one(lib, yt=None):
        n += 1
    return n


def test_queries_come_from_folder_playlists(lib):
    setup_mine(lib, started=False)
    assert set_suggest.queries(lib) == []                                # nothing until Find sets starts
    db.set_setting(lib, f"findsets:{FOLDER['id']}", True)
    qs = set_suggest.queries(lib)
    texts = [q["text"] for q in qs]
    assert texts[0] == "X CLUB. dj set"                                   # the most-starred artist first
    assert "Clouds boiler room" in texts and "Sam Alfred dj set" in texts and "Luuk Van Dijk dj set" in texts
    assert "X CLUB. At Night set" in texts and "Clouds Cyan set" in texts  # 4–5★ songs, without version labels
    assert not any("Aretha" in t for t in texts)                         # a playlist folder doesn't count
    assert set_suggest.dj_names("Benwal b2b Sam Alfred at Intercell x Glitch Festival") == ["Benwal", "Sam Alfred"]
    assert set_suggest.dj_names("X CLUB. | Boiler Room: Sydney") == ["X CLUB"]
    assert set_suggest.dj_names("Clouds - Live at Lost Sundays Block Party") == ["Clouds"]


def test_round_is_daily_and_skips_recent_searches(lib, monkeypatch):
    setup_mine(lib)
    monkeypatch.setitem(CONFIG["set_suggest"], "searches_per_round", 3)
    assert set_suggest.plan_round(lib) == 3
    assert set_suggest.plan_round(lib) == 0                              # once a day
    item = set_suggest.claim(lib)
    assert item == {"kind": "search", "query": "X CLUB. dj set", "results": CONFIG["set_suggest"]["results_per_search"]}
    set_suggest.receive(lib, item, {"entries": []})
    assert set_suggest.plan_round(lib, force=True) == 1                 # two still queued, the one run is skipped
    assert lib.execute("SELECT count(*) FROM set_searches WHERE state = 'queued'").fetchone()[0] == 3
    assert "X CLUB. dj set" not in [r[0] for r in lib.execute("SELECT query FROM set_searches WHERE state = 'queued'")]


def test_search_results_filtered_then_read_first(lib):
    setup_mine(lib)
    set_suggest.plan_round(lib)
    item = set_suggest.claim(lib)
    assert item["query"] == "X CLUB. dj set"
    set_suggest.receive(lib, item, {"entries": [
        {"id": "full00000001", "title": "X CLUB. | FULL SET | DGTL", "channel": "DGTL", "duration": 5214},
        {"id": "short0000002", "title": "X CLUB. - At Night", "channel": "X CLUB.", "duration": 240},   # a song
        {"id": "other0000003", "title": "Some Other DJ | Boiler Room", "channel": "Boiler Room", "duration": 3600},
        {"id": "wool00000004", "title": "Three hours", "channel": "X CLUB. and Untitled Group", "duration": 10929},
    ]})
    assert [r[0] for r in lib.execute("SELECT video_id FROM set_candidates ORDER BY video_id")] == \
        ["full00000001", "wool00000004"]
    nxt = set_suggest.claim(lib)                                          # reads before more searches
    assert nxt["kind"] == "read" and nxt["video_id"] == "full00000001"


def test_score_and_list(lib, monkeypatch):
    pid = setup_mine(lib)
    find_all(monkeypatch)
    k = set_suggest.known(lib)
    mine = lines(("X CLUB.", "At Night"), ("Cyan", "Clouds"), ("ID", "ID"), ("Luuk Van Dijk", "Other Song"),
                 ("Nobody", "Unknown"))
    parts = set_suggest.score(k, mine)
    assert parts["songs"] == 2 + 1.5                                      # 5★ and 4★ ("Title - Artist" too)
    assert parts["artist_lines"] == 1 and parts["fits"] == "No More"
    assert [m["kind"] for m in parts["matched"]] == ["song", "song", "artist"]

    # three found sets: one with my songs, one with only artists I know, one with neither
    for vid, ls in (("a" * 11, mine + lines(*[(f"N{i}", f"T{i}") for i in range(6)])),
                    ("b" * 11, lines(*[("Sam Alfred", f"Track {i}") for i in range(4)],
                                     *[(f"N{i}", f"T{i}") for i in range(5)])),
                    ("c" * 11, lines(*[(f"N{i}", f"T{i}") for i in range(9)])),
                    ("d" * 11, lines(("X CLUB.", "At Night"), ("A", "B")))):         # too short a tracklist
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": f"Set {vid[0]}", "channel": "Ch", "duration": 3600,
                                            "source": "comment", "details": {"likes": 3}, "lines": ls})
    states = dict(lib.execute("SELECT video_id, state FROM set_candidates"))
    assert states["d" * 11] == "no_tracklist" and states["a" * 11] == "read"
    assert set_suggest.suggestions(lib, FOLDER['id'])["items"] == []                   # not until its songs are looked for (#91)
    assert check_all(lib) == 2                                             # only the ones that would be shown
    out = set_suggest.suggestions(lib, FOLDER['id'])
    assert out["items"][0]["found"] == 9 and out["items"][0]["lines"] == 11  # the ID lines count as missing
    assert [x["video_id"] for x in out["items"]] == ["a" * 11, "b" * 11]
    assert out["items"][0]["songs"] == 3.5 and out["items"][1]["artist_lines"] == 4
    assert out["show"] == CONFIG["set_suggest"]["shown"]

    # at most `shown` at a time, with `spare` more sent so a dismissed one is replaced at once (thread #87)
    for i in range(12):
        vid = f"{i:02d}" + "e" * 9
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": vid, "channel": "Ch", "duration": 3600, "source": "comment",
                                            "details": {}, "lines": mine + lines(*[(f"N{j}", f"T{j}") for j in range(6)])})
    check_all(lib)
    cfg = CONFIG["set_suggest"]
    assert len(set_suggest.suggestions(lib, FOLDER['id'])["items"]) == cfg["shown"] + cfg["spare"]
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'dismissed' WHERE video_id LIKE '%e'")

    # Find music: Offs on an artist turn their songs against a set
    db.session_path(pid).parent.mkdir(parents=True, exist_ok=True)
    sess = sqlite3.connect(db.session_path(pid))
    sess.executescript("CREATE TABLE tracks (id INTEGER PRIMARY KEY, artist TEXT, title TEXT);"
                       "CREATE TABLE plays (id INTEGER PRIMARY KEY, track_id INTEGER, rating INTEGER);")
    for i in range(6):
        sess.execute("INSERT INTO tracks VALUES (?, 'Nobody', ?)", (i + 1, f"Bad {i}"))
        sess.execute("INSERT INTO plays (track_id, rating) VALUES (?, 1)", (i + 1,))
    sess.execute("INSERT INTO tracks VALUES (10, 'Fresh', 'Found')")
    sess.execute("INSERT INTO plays (track_id, rating) VALUES (10, 3)")
    sess.commit()
    sess.close()
    set_suggest.forget()
    parts = set_suggest.score(set_suggest.known(lib), mine + lines(("Fresh", "Found")))
    assert parts["disliked"] == 1 and parts["finds"] == 0.5
    assert {m["kind"] for m in parts["matched"]} == {"song", "artist", "add"}


def test_add_and_dismiss_through_the_app(lib, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    setup_mine(lib)
    find_all(monkeypatch)
    monkeypatch.setattr(set_suggest, "run_checks", lambda: None)        # checked by hand below, no thread
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    monkeypatch.setenv("WORKER_TOKEN", "secret")
    client = TestClient(web.app)
    set_suggest.plan_round(lib)
    auth = {"Authorization": "Bearer secret"}
    assert client.post("/api/worker/setfind/claim").status_code == 401
    item = client.post("/api/worker/setfind/claim", headers=auth).json()
    assert item["kind"] == "search"
    entries = [{"id": "set00000001", "title": "X CLUB. Boiler Room", "channel": "BR", "duration": 3600},
               {"id": "set00000002", "title": "X CLUB. at Pitch", "channel": "Pitch", "duration": 7200}]
    assert client.post("/api/worker/setfind/done", headers=auth, json={"item": item, "result": {"entries": entries}}).status_code == 200
    ls = lines(("X CLUB.", "At Night"), *[(f"N{i}", f"T{i}") for i in range(8)])
    for _ in range(2):
        item = client.post("/api/worker/setfind/claim", headers=auth).json()
        assert item["kind"] == "read"
        client.post("/api/worker/setfind/done", headers=auth, json={"item": item, "result": {
            "title": "X CLUB. Boiler Room", "channel": "BR", "duration": 3600, "source": "comment",
            "details": {}, "lines": ls}})
    check_all(lib)
    got = client.get(f"/api/folders/{FOLDER['id']}/suggested-sets").json()
    assert [x["video_id"] for x in got["items"]] == ["set00000001", "set00000002"] and got["searching"]
    assert got["items"][0]["image"].endswith("/set00000001/mqdefault.jpg")

    assert client.post("/api/sets/suggested/set00000002/dismiss").json() == {"ok": True}
    r = client.post(f"/api/folders/{FOLDER['id']}/suggested-sets/set00000001/add").json()
    pid = r["playlist_id"]
    assert lib.execute("SELECT folder_id FROM playlists WHERE id = ?", (pid,)).fetchone()[0] == FOLDER["id"]  # Liked sets
    assert lib.execute("SELECT kind FROM jobs WHERE id = ?", (r["job_id"],)).fetchone()[0] == "set"
    s = lib.execute("SELECT key, tracklist, title FROM sets WHERE playlist_id = ?", (pid,)).fetchone()
    assert tuple(s) == ("set00000001", "comment", None)                  # the tracklist kept; the set's job reads the rest
    assert lib.execute("SELECT count(*) FROM set_lines WHERE playlist_id = ?", (pid,)).fetchone()[0] == 9
    hint = lib.execute("SELECT hint FROM set_lines WHERE playlist_id = ? AND position = 0", (pid,)).fetchone()[0]
    assert json.loads(hint) == {"v": "v-X CLUB.-At Night", "a": "X CLUB.", "t": "At Night"}   # not searched again
    assert client.get(f"/api/folders/{FOLDER['id']}/suggested-sets").json()["items"] == []
    assert client.post(f"/api/folders/{FOLDER['id']}/suggested-sets/nope/add").status_code == 404
    # a found set that's already one of mine isn't read again
    set_suggest.receive_search(lib, "X CLUB. dj set", [{"id": "set00000001", "title": "X CLUB.", "duration": 3600}])
    assert lib.execute("SELECT state FROM set_candidates WHERE video_id = 'set00000001'").fetchone()[0] == "added"
    ev = [json.loads(r[0]) for r in lib.execute("SELECT data FROM events WHERE kind = 'set_suggested'")]
    assert ev and ev[0]["songs"] == 2.0


def test_worker_loop_does_one_item(lib, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import analysis, web

    setup_mine(lib)
    monkeypatch.setenv("WORKER_TOKEN", "secret")
    client = TestClient(web.app)
    client.headers["Authorization"] = "Bearer secret"

    class Http:
        def post(self, url, timeout=None, **kw):
            return client.post(url, **kw)
    monkeypatch.setattr(set_suggest, "search", lambda q, n, proxy=None: [
        {"id": "set00000009", "title": "X CLUB. dj set", "channel": "c", "duration": 4000}])
    monkeypatch.setitem(CONFIG["worker"], "lane_interval_seconds", 0)
    monkeypatch.setitem(CONFIG["worker"], "lane_gap_seconds", 0)
    assert analysis._setfind_one(Http(), "/api/worker", analysis.HOME) == 300       # nothing queued yet
    set_suggest.plan_round(lib)
    assert analysis._setfind_one(Http(), "/api/worker", analysis.HOME) == 0
    assert lib.execute("SELECT state FROM set_candidates WHERE video_id = 'set00000009'").fetchone()[0] == "unread"
    monkeypatch.setattr(set_suggest, "read", lambda url, proxy=None: (_ for _ in ()).throw(
        RuntimeError("Sign in to confirm you're not a bot")))
    pause = analysis._setfind_one(Http(), "/api/worker", analysis.HOME)
    assert pause == CONFIG["worker"]["blocked_pause_minutes"][0] * 60          # refused: read again later
    assert lib.execute("SELECT state FROM set_candidates WHERE video_id = 'set00000009'").fetchone()[0] == "unread"


def test_sets_with_too_many_missing_songs_are_not_suggested(lib, monkeypatch):
    """Thread #91: Paradise City Festival had 13 of 20 songs on YouTube Music (3 IDs, 4 unreleased). Songs marked
    unreleased with a title are looked for all the same (thread #107: many come out later)."""
    setup_mine(lib)
    monkeypatch.setitem(CONFIG["set_suggest"], "min_found", 0.8)
    named = [("X CLUB.", "At Night")] + [(f"N{i}", f"T{i}") for i in range(9)]
    unreleased = [{"start_s": 0.0, "raw": f"Someone - Song {i} [unreleased]", "artist": "Someone",
                   "title": f"Song {i}", "is_id": False} for i in range(4)]
    cases = {
        "gappy000001": lines(*named) + lines(*[("ID", "ID")] * 6),       # 10 of 16: searched all the same (#120)
        "search00002": lines(*named),                                     # 10 named, 3 not on YouTube Music
        "good0000003": lines(("X CLUB.", "At Night"), *[(f"G{i}", f"S{i}") for i in range(9)], ("Late", "One")),
                                                                           # 11 named, 1 not on YouTube Music
        "unrel000004": lines(("X CLUB.", "At Night"), *[(f"U{i}", f"S{i}") for i in range(9)]) + unreleased[:2],
                                                                           # unreleased: Song 0 out now, Song 1 not
    }
    for vid, ls in cases.items():
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": vid, "channel": "Ch", "duration": 3600, "source": "comment",
                                            "details": {}, "lines": ls})
    calls = []
    find_all(monkeypatch, missing={"T0", "T1", "T2"} | {"One", "Song 1"})
    from music_hunter import sets
    real = sets.find_song
    monkeypatch.setattr(sets, "find_song", lambda *a, **k: calls.append(a[1:3]) or real(*a, **k))
    monkeypatch.setitem(CONFIG["set_suggest"], "min_found", 0.8)
    check_all(lib)
    found = dict(lib.execute("SELECT video_id, found FROM set_candidates"))
    assert found == {"gappy000001": 7, "search00002": 7, "good0000003": 10, "unrel000004": 11}
    assert {t for _, t in calls if t.startswith("Song ")} == {"Song 0", "Song 1"}    # unreleased ones searched too
    shown_ = {x["video_id"] for x in set_suggest.suggestions(lib, FOLDER['id'])["items"]}
    assert shown_ == {"good0000003", "unrel000004"}


def test_checked_suggestion_turned_round(lib, monkeypatch):
    """Thread #104: a suggestion whose tracklist writes "Title - Artist" is stored the right way round once checked."""
    from music_hunter import sets
    from music_hunter.sources import Item

    setup_mine(lib)
    monkeypatch.setitem(CONFIG["set_suggest"], "min_found", 0.5)
    rows = [("At Night", "X CLUB."), ("Cyan", "Clouds")] + [(f"T{i}", f"N{i}") for i in range(8)]
    ls = [{"start_s": 60.0 * i, "raw": f"{t} - {a}", "artist": t, "title": a, "is_id": False}
          for i, (t, a) in enumerate(rows)]
    with lib:
        lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES ('turned00001', 'S', 'claimed')")
    set_suggest.receive_read(lib, "turned00001", {"title": "S", "channel": "Ch", "duration": 3600, "source": "comment",
                                                  "details": {}, "lines": ls})
    # YouTube Music has them the usual way round (artist, title)
    monkeypatch.setattr(sets, "find_song", lambda yt, a, t, c=None: (Item(t, a, None, f"v{t}"[:11]), None))
    check_all(lib)
    stored = json.loads(lib.execute("SELECT lines FROM set_candidates").fetchone()[0])
    assert [(ln["artist"], ln["title"]) for ln in stored][:2] == [("X CLUB.", "At Night"), ("Clouds", "Cyan")]


def test_share_found_is_a_weight_above_the_floor(lib, monkeypatch):
    """Thread #101: below `min_found` a set is hidden; above it, the share found scales its place in the list, so a
    set with many of my songs and some gaps can beat a fuller one with few. Thread #120: every set that fits is
    searched whatever its share (its songs feed Liked songs' Find music); those judged on their text alone before are
    searched once."""
    setup_mine(lib)
    monkeypatch.setitem(CONFIG["set_suggest"], "min_found", 0.5)
    mine = [("X CLUB.", "At Night"), ("Cyan", "Clouds")]                   # 5★ + 4★: 3.5 points
    cases = {
        "gappymine01": lines(*mine, *[(f"N{i}", f"T{i}") for i in range(7)]) + lines(*[("ID", "ID")] * 3),  # 9 of 12
        "fullfew0002": lines(("X CLUB.", "At Night"), *[(f"M{i}", f"S{i}") for i in range(9)]),             # 10 of 10
        "toogappy003": lines(*mine, *[(f"P{i}", f"R{i}") for i in range(6)]) + lines(*[("ID", "ID")] * 10), # 8 of 18
    }
    for vid, ls in cases.items():
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": vid, "channel": "Ch", "duration": 3600, "source": "comment",
                                            "details": {}, "lines": ls})
    find_all(monkeypatch)
    check_all(lib)
    out = set_suggest.suggestions(lib, FOLDER["id"])["items"]
    assert [x["video_id"] for x in out] == ["gappymine01", "fullfew0002"]  # 3.5 × 0.75 beats 2 × 1; 8 of 18 hidden
    assert out[0]["found"] == 9 and out[0]["value"] == round(3.5 * 9 / 12, 3)
    gappy = lib.execute("SELECT checked, found FROM set_candidates WHERE video_id = 'toogappy003'").fetchone()
    assert gappy["found"] == 8 and sum(1 for h in json.loads(gappy["checked"]) if h) == 8   # searched, not listed

    # a set judged on its text alone before (checked_at set, nothing searched) is searched once
    with lib:
        lib.execute("UPDATE set_candidates SET checked = NULL, found = 0 WHERE video_id = 'toogappy003'")
    assert set_suggest.search_text_skipped(lib) == 1
    assert set_suggest.search_text_skipped(lib) == 0                      # once
    check_all(lib)
    assert lib.execute("SELECT found FROM set_candidates WHERE video_id = 'toogappy003'").fetchone()[0] == 8


def test_sets_fitting_a_folder_searched_before_find_sets_starts(lib, monkeypatch):
    """Thread #120: a set that fits a set folder is searched even if the folder's Find sets hasn't been started (its
    songs feed Liked songs' Find music), but isn't listed until it is."""
    from music_hunter import djsets

    liked = setup_mine(lib, started=False)
    ls = lines(("X CLUB.", "At Night"), *[(f"N{i}", f"T{i}") for i in range(8)], *[("ID", "ID")] * 6)   # 9 of 15
    with lib:
        lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES ('notstart001', 'S', 'claimed')")
    set_suggest.receive_read(lib, "notstart001", {"title": "S", "channel": "Ch", "duration": 3600,
                                                  "source": "comment", "details": {}, "lines": ls})
    find_all(monkeypatch)
    assert check_all(lib) == 1
    assert lib.execute("SELECT found FROM set_candidates").fetchone()[0] == 9
    assert set_suggest.suggestions(lib, FOLDER["id"])["items"] == []          # not listed: Find sets not started
    got = djsets.folder_sets(lib, liked)
    assert [s.key for s in got] == ["notstart001"] and len(got[0].songs) == 9


def test_old_tracklists_read_again_for_missing_lines(lib):
    """Thread #132: a suggestion read by the older parser gets the lines it was missing; what was found stays."""
    setup_mine(lib)
    ls = lines(("X CLUB.", "At Night"), ("A1", "T1"), ("B1", "T2"), ("C1", "T3"), ("D1", "T4"), ("E1", "T5"),
               ("F1", "T6"), ("G1", "T7"), ("H1", "T8"))
    for vid in ("oldread0001", "newread0001"):
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": vid, "duration": 900, "source": "comment",
                                            "details": {"author": "@a"}, "lines": ls})
        with lib:
            lib.execute("UPDATE set_candidates SET checked = ?, found = 9, checked_at = datetime('now') WHERE video_id = ?",
                        (json.dumps([{"v": f"v{i}", "a": x["artist"], "t": x["title"]} for i, x in enumerate(ls)]), vid))
    with lib:
        lib.execute("UPDATE set_candidates SET read_at = '2026-12-16 02:00:00' WHERE video_id = 'oldread0001'")
    assert set_suggest.reread_old(lib) == 1 and set_suggest.reread_old(lib) == 0
    assert set_suggest.waiting(lib)
    item = set_suggest.claim(lib)
    assert item["again"] and item["video_id"] == "oldread0001"
    row = lambda: lib.execute("SELECT * FROM set_candidates WHERE video_id = 'oldread0001'").fetchone()   # noqa: E731
    set_suggest.receive(lib, item, {"error": "not a bot", "retry": True})                  # refused: later
    assert row()["reread"] == 1 and row()["state"] == "read"
    item = set_suggest.claim(lib)
    extra = {"start_s": 90.0, "raw": "1:30 - unreleased- The Trip", "artist": "The Trip", "title": "", "is_id": True}
    song_ = {"start_s": 150.0, "raw": "2:30 New- Song", "artist": "New", "title": "Song", "is_id": False}
    set_suggest.receive(lib, item, {"source": "comment", "details": {"author": "@a", "reader": 2},
                                    "lines": [ls[0], ls[1], extra, ls[2], song_, *ls[3:]]})
    r = row()
    got, hits = json.loads(r["lines"]), json.loads(r["checked"])
    assert [x["start_s"] for x in got][:5] == [0, 60, 90, 120, 150] and len(got) == len(hits) == 11
    assert hits[2] is None and hits[4] is None and hits[3]["t"] == "T2"
    assert r["checked_at"] is None and r["reread"] is None and r["found"] == 9            # the new song is looked for
    assert set_suggest.claim(lib) is None or not set_suggest.claim(lib).get("again")
