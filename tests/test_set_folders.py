"""Set folders (§21, thread #111): made with an empty set, Liked songs and Liked sets; sets lock; Liked songs' Find
music takes its seeds from Liked songs and the folder's sets; DJ sets around the folder are a wide net (thread #120);
old DJ sets move in."""

import json

import pytest

import music_hunter.config as config
import importlib

from music_hunter import db, find, library, sets
from music_hunter.sources import Item

pull = importlib.import_module("music_hunter.pull")   # (the package also has a pull() function)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    return db.connect()


def track(conn, artist, title, vid=None, file=None):
    with conn:
        return conn.execute("INSERT INTO tracks (artist, title, duration_s, video_id, file_path, origin)"
                            " VALUES (?, ?, 300, ?, ?, 'library')",
                            (artist, title, vid, file or f"library/{title}.webm")).lastrowid


def parts(conn, folder):
    return {r["kind"]: r["id"] for r in conn.execute("SELECT id, kind FROM playlists WHERE folder_id = ?", (folder,))}


def test_a_set_folder_comes_with_a_set_liked_songs_and_liked_sets(conn):
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    assert set(p) == {"mix", "liked", "likedsets"}
    f2 = library.create_folder(conn, "sunrise", "sets")
    assert set(parts(conn, f2)) == {"mix", "liked", "likedsets"}
    # no playlists in set folders; Liked songs and Liked sets stay put and keep their names
    pl = library.create_playlist(conn, "pump")
    with pytest.raises(ValueError):
        library.move_to_folder(conn, pl, f)
    with pytest.raises(ValueError):
        library.move_to_folder(conn, p["liked"], None)
    with pytest.raises(ValueError):
        library.rename_playlist(conn, p["liked"], "mine")
    library.create_mix(conn, "Second", f)
    # deleting the folder: Liked songs and Liked sets go; my sets stay, in no folder
    gone = library.delete_folder(conn, f)
    assert sorted(gone) == sorted([p["liked"], p["likedsets"]])
    assert conn.execute("SELECT count(*) FROM playlists WHERE folder_id IS NULL AND kind = 'mix'").fetchone()[0] == 2


def test_folders_made_before_get_their_parts(conn):
    with conn:
        f = conn.execute("INSERT INTO folders (name, tab) VALUES ('old', 'sets')").lastrowid
    assert library.ensure_set_folders(conn) == 2
    assert set(parts(conn, f)) == {"liked", "likedsets"}
    assert library.ensure_set_folders(conn) == 0


def test_locked_set(conn):
    f = library.create_folder(conn, "warehouse", "sets")
    s = parts(conn, f)["mix"]
    a, b, c = track(conn, "A", "a"), track(conn, "B", "b"), track(conn, "C", "c")
    library.add_to_mix(conn, s, a)
    library.add_to_mix(conn, s, b)
    library.set_locked(conn, s, True)
    for act in (lambda: library.add_to_mix(conn, s, c), lambda: library.order_mix(conn, s, [b, a]),
                lambda: library.remove_from_playlist(conn, s, a)):
        with pytest.raises(ValueError):
            act()
    library.set_stars(conn, s, a, 4)                                   # stars still change
    library.set_locked(conn, s, False)
    library.order_mix(conn, s, [b, a])
    assert [t["id"] for t in library.playlist_tracks(conn, s)] == [b, a]


def test_liked_songs_seeds_are_liked_songs_and_the_sets(conn):
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    assert find.seed_count(conn, p["liked"]) == (0, 0)
    a, b, c, d = (track(conn, x, x) for x in "abcd")
    library.add_to_mix(conn, p["mix"], a)
    library.set_stars(conn, p["mix"], a, 5)
    library.add_to_mix(conn, p["mix"], b)
    library.add_to_playlist(conn, p["liked"], b)
    library.set_stars(conn, p["liked"], b, 4)
    library.add_to_playlist(conn, p["liked"], c, "added")              # To rate, unstarred: not yet a seed
    library.add_to_playlist(conn, p["liked"], d)
    rows = {r["id"]: r["playlist_stars"] for r in find.seed_rows(conn, p["liked"])}
    assert rows == {a: 5, b: 4, d: 3}                                  # b: the higher of 3 (in the set) and 4
    assert find.seed_members(conn, p["liked"]) == {a, b, c, d}
    other = library.create_mix(conn, "elsewhere")                      # a set outside the folder doesn't count
    library.add_to_mix(conn, other, c)
    library.add_to_playlist(conn, p["liked"], c)
    library.set_stars(conn, p["liked"], c, 2)
    assert {r["id"] for r in find.seed_rows(conn, p["liked"])} == {a, b, c, d}


def dj_set(conn, folder, key, songs):
    """A DJ set saved in the folder's Liked sets, its tracklist all found: songs = [(artist, title)]."""
    dj = sets.create(conn, f"https://www.youtube.com/watch?v={key}")
    library.move_to_folder(conn, dj, folder)
    with conn:
        for i, (artist, title) in enumerate(songs):
            tid = track(conn, artist, title, f"{key[:4]}{i:07d}", f"library/{key}-{i}.webm")
            conn.execute("INSERT INTO set_lines (playlist_id, position, raw, artist, title, status, track_id)"
                         " VALUES (?, ?, ?, ?, ?, 'found', ?)", (dj, i, f"{artist} - {title}", artist, title, tid))
    return dj


def suggested(conn, vid, rows, found, state="read"):
    """A suggested set read and checked: rows = [(artist, title)]; found = the indexes found on YouTube Music."""
    ls = [{"start_s": 60.0 * i, "raw": f"{a} - {t}", "artist": a, "title": t, "is_id": a == "ID"}
          for i, (a, t) in enumerate(rows)]
    checked = [{"v": f"{vid[:4]}{i:07d}", "a": a, "t": t} if i in found else None for i, (a, t) in enumerate(rows)]
    with conn:
        conn.execute("INSERT INTO set_candidates (video_id, title, state, lines, checked, found, checked_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
                     (vid, vid, state, json.dumps(ls), json.dumps(checked), len(found)))


def test_dj_sets_wide_net(conn):
    """Thread #120: every found song of every DJ set around the folder — saved sets even with none of my songs, and
    suggested sets that fit, under the list's floor too — ordered by the sets' scores and spread across the sets."""
    from music_hunter import djsets, set_suggest

    set_suggest.forget()
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    mine = track(conn, "Seedy", "Seed Song", "mine0000001")
    library.add_to_mix(conn, p["mix"], mine)
    library.set_stars(conn, p["mix"], mine, 5)
    dj_set(conn, f, "saved000001", [(f"Stranger {i}", f"Tune {i}") for i in range(4)])     # none of mine
    # fits (plays my 5★ song), but only 3 of 12 on YouTube Music: under the list's floor
    rows = [("Seedy", "Seed Song")] + [(f"Gappy {i}", f"G{i}") for i in range(2)] + [("ID", "ID")] * 9
    suggested(conn, "gappy000002", rows, found={0, 1, 2})
    # fits strongly, and shares a song with the saved set
    rows = [("Seedy", "Seed Song"), ("Stranger 0", "Tune 0")] + [(f"Big {i}", f"B{i}") for i in range(6)]
    suggested(conn, "strong00003", rows, found=set(range(8)))
    suggested(conn, "nofit000004", [(f"Nobody {i}", f"N{i}") for i in range(8)], found=set(range(8)))   # doesn't fit
    suggested(conn, "dismiss0005", [("Seedy", "Seed Song"), ("Gone", "Dismissed")], found={0, 1}, state="dismissed")
    got = djsets.folder_sets(conn, p["liked"])
    assert {s.key for s in got} == {"saved000001", "gappy000002", "strong00003"}
    assert next(s for s in got if s.saved).score == config.CONFIG["djsets"]["saved_bonus"]
    assert djsets.folder_sets(conn, p["mix"]) == []                     # only Liked songs' Find music uses them
    order = djsets.ordered(got)
    titles = [s.item.title for s in order]
    assert len(titles) == len(set(titles))                              # every song once…
    assert {"Tune 3", "G0", "G1", "B5"} <= set(titles)                  # …from every set, no cap per set
    assert set(titles[:2]) == {"Seed Song", "Tune 0"}                    # (each in two sets: the highest scores)
    assert titles.index("Tune 0") < titles.index("Tune 1")              # in two sets: ranks higher
    assert titles.index("Tune 1") < titles.index("B5")                  # spread: the top set doesn't give all first
    assert titles.index("B0") < titles.index("G1")


def test_an_artists_own_set_doesnt_come_out_on_top(conn):
    """Thread #157: an artist I know counts once per set, so Kolter's own set of Kolter songs ranks under one that plays
    two of my songs, and level with a set playing one of his."""
    from music_hunter import djsets, set_suggest

    set_suggest.forget()
    f = library.create_folder(conn, "hard house", "sets")
    p = parts(conn, f)
    for i, (a, t) in enumerate([("Kolter", "Trapped"), ("The Trip", "Pasion"), ("Us Two", "Bamako")]):
        library.add_to_playlist(conn, p["liked"], track(conn, a, t, f"mine000000{i}"))
    own = [("Kolter", f"K{i}") for i in range(15)]
    suggested(conn, "kolterset01", own, found=set(range(15)))
    suggested(conn, "goodset0002", [("The Trip", "Pasion"), ("Us Two", "Bamako"), ("Else", "E1"), ("Other", "O1")],
              found={0, 1, 2, 3})
    got = {s.key: s for s in djsets.folder_sets(conn, p["liked"])}
    rest = config.CONFIG["set_suggest"]["rest_weight"]
    assert got["kolterset01"].score == rest and len(got["kolterset01"].songs) == 15      # every song still listed
    assert got["goodset0002"].score == 2.0


def test_order_has_no_limit_per_set_or_per_song():
    """Thread #120: no limit on songs from one set (djsets_max is gone), and a song in many sets only ranks higher."""
    from music_hunter import djsets

    many = [djsets.DjSet(f"s{n}", False, 1.0, [Item("Everyone", "Anthem", None, f"a{n}")]
                         + [Item(f"A{n}", f"T{n}-{i}", None, f"v{n}-{i}") for i in range(n * 3)]) for n in range(1, 9)]
    big = djsets.DjSet("big", False, 5.0, [Item("Big", f"S{i}", None, f"b{i}") for i in range(150)])
    out = djsets.ordered(many + [big])
    assert len(out) == 1 + sum(n * 3 for n in range(1, 9)) + 150
    assert out[0].item.title == "Anthem" and out[0].score == 8.0
    assert [s.rank for s in out] == list(range(1, len(out) + 1))


def test_dj_set_songs_listed_in_liked_songs_find_music(conn, monkeypatch):
    """Through the pull's filters: songs already in the folder's sets or Liked songs aren't offered; every other found
    song becomes a 'djsets' suggestion, in the sets' order, re-listed only when the sets change."""
    from music_hunter import djsets, set_suggest

    set_suggest.forget()
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    mine = track(conn, "Seedy", "Seed Song", "mine0000001")
    library.add_to_mix(conn, p["mix"], mine)
    library.set_stars(conn, p["mix"], mine, 5)
    liked = track(conn, "Liked", "Already", "liked000001")
    library.add_to_playlist(conn, p["liked"], liked)
    dj_set(conn, f, "saved000001", [("Seedy", "Seed Song"), ("Liked", "Already")]
           + [(f"Stranger {i}", f"Tune {i}") for i in range(120)])
    sess = db.connect(p["liked"])
    token = db.SESSION.set(p["liked"])
    try:
        find.sync_seeds(conn, sess, p["liked"])
        with sess:
            sess.execute("INSERT INTO generations DEFAULT VALUES")
        assert djsets.enabled(sess) and djsets.stale(sess)
        out = djsets.refresh(sess)
        assert out["songs"] == 122 and out["candidates"] == 120             # mine and Liked songs' not offered
        assert not djsets.stale(sess) and djsets.refresh(sess) == {}
        assert len(djsets.untried(sess)) == 120                             # no limit of 100 per seed
        titles = [sess.execute("SELECT title FROM candidates WHERE id = ?", (c,)).fetchone()[0]
                  for c in djsets.untried(sess)]
        assert titles[:3] == ["Tune 0", "Tune 1", "Tune 2"]
        # each song credited to the seed played nearest it in the set (Liked songs' Already sits next to Tune 0)
        seed_of = {r[0]: r[1] for r in sess.execute("SELECT title, seed_track_id FROM suggestions WHERE source = 'djsets'")}
        lib_of = lambda tid: sess.execute("SELECT id FROM tracks WHERE library_id = ?", (tid,)).fetchone()[0]   # noqa
        assert {s for t, s in seed_of.items() if t.startswith("Tune ")} == {lib_of(liked)}
        assert djsets.short(sess) and djsets.reserved(sess) == djsets.places(sess)
        from music_hunter import pool
        assert pool.seed_places(sess) == config.CONFIG["pool"]["target_size"] - djsets.places(sess)
        assert pool.buckets(sess, 1) == {}                                  # not a seed's list: their own places
    finally:
        db.SESSION.reset(token)


def test_through_the_app(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    client = TestClient(web.app)
    f = client.post("/api/folders", json={"name": "warehouse", "tab": "sets"}).json()["folder_id"]
    p = parts(conn, f)
    assert client.post(f"/api/playlists/{p['liked']}/find").status_code == 400     # nothing to search from yet
    assert client.get(f"/api/playlists/{p['liked']}/find").json()["seeds"] == 0
    assert client.post(f"/api/folders/{f}/find-sets").status_code == 400
    assert client.delete(f"/api/playlists/{p['liked']}").status_code == 400
    a, b = track(conn, "A", "a"), track(conn, "B", "b")
    assert client.post(f"/api/playlists/{p['mix']}/mix-songs", json={"track_id": a}).json() == {"added": True}
    library.add_to_playlist(conn, p["liked"], b)
    assert client.get(f"/api/playlists/{p['liked']}/find").json()["seeds"] == 2
    view = client.get(f"/api/playlists/{p['mix']}").json()
    assert view["locked"] is False and [t["id"] for t in view["liked_pool"]] == [b]
    assert view["set_folder"] == {"id": f, "name": "warehouse", "liked": p["liked"], "likedsets": p["likedsets"]}
    assert client.put(f"/api/playlists/{p['mix']}/lock", json={"locked": True}).json() == {"locked": True}
    view = client.get(f"/api/playlists/{p['mix']}").json()
    assert view["locked"] and "liked_pool" not in view
    assert client.post(f"/api/playlists/{p['mix']}/mix-songs", json={"track_id": b}).status_code == 400
    dj = client.post("/api/sets", json={"link": "https://www.youtube.com/watch?v=ddddddddddd", "folder_id": f}).json()
    ls = client.get(f"/api/playlists/{p['likedsets']}").json()
    assert [d["id"] for d in ls["djsets"]] == [dj["playlist_id"]] and ls["find_sets"] is False
    assert client.get(f"/api/playlists/{dj['playlist_id']}").json()["up"] == p["likedsets"]
    assert client.get(f"/api/folders/{f}/suggested-sets").json()["started"] is False
    monkeypatch.setattr(web.set_suggest, "run_local", lambda: None)
    monkeypatch.setattr(web.set_suggest, "run_checks", lambda: None)
    out = client.post(f"/api/folders/{f}/find-sets").json()
    assert out["started"] is True
    assert conn.execute("SELECT count(*) FROM set_searches WHERE state = 'queued'").fetchone()[0] > 0
    assert client.delete(f"/api/folders/{f}").json() == {"ok": True}
    assert client.get(f"/api/playlists/{p['liked']}").status_code == 404


def test_old_dj_sets_are_removed_once(conn):
    old = sets.create(conn, "https://www.youtube.com/watch?v=abcdefghijk")     # saved before set folders (#116)
    f = library.create_folder(conn, "warehouse", "sets")
    kept = sets.create(conn, "https://www.youtube.com/watch?v=bbbbbbbbbbb")
    library.move_to_folder(conn, kept, f)                                      # in a folder's Liked sets: stays
    assert library.remove_old_djsets(conn) == 1
    assert conn.execute("SELECT 1 FROM playlists WHERE id = ?", (old,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM sets WHERE playlist_id = ?", (old,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM playlists WHERE id = ?", (kept,)).fetchone()
    sets.create(conn, "https://www.youtube.com/watch?v=ccccccccccc")
    assert library.remove_old_djsets(conn) == 0                                # only once


def _djset(conn, folder, name="DJ set"):
    with conn:
        return conn.execute("INSERT INTO playlists (name, kind, folder_id) VALUES (?, 'set', ?)",
                            (name, folder)).lastrowid


def test_stars_in_a_saved_dj_set_land_in_liked_songs(conn):
    """Thread #113: a DJ set saved in a folder's Liked sets shares its stars with the folder's Liked songs."""
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    dj = _djset(conn, f)
    a, b = track(conn, "A", "a"), track(conn, "B", "b")
    for t in (a, b):
        library.add_to_playlist(conn, dj, t)
    stars = lambda pid, t: conn.execute("SELECT stars FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                                        (pid, t)).fetchone()
    assert stars(p["liked"], a) is None                               # not starred: not in Liked songs
    assert library.set_stars(conn, dj, a, 4) == [p["liked"]]
    assert stars(p["liked"], a)[0] == 4
    assert conn.execute("SELECT status FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                        (p["liked"], a)).fetchone()[0] == "member"
    library.set_stars(conn, dj, a, 5)                                 # changed in the DJ set: Liked follows
    assert stars(p["liked"], a)[0] == 5
    library.set_stars(conn, p["liked"], a, 3)                         # changed in Liked songs: the DJ set follows
    assert stars(dj, a)[0] == 3
    library.set_stars(conn, dj, a, None)                              # cleared: still in Liked songs, no stars
    assert stars(p["liked"], a) is not None and stars(p["liked"], a)[0] is None
    library.set_stars(conn, dj, b, None)                              # clearing a song not in Liked: nothing
    assert stars(p["liked"], b) is None

    # my own sets don't share; nor does a DJ set outside a set folder
    library.add_to_mix(conn, p["mix"], b)
    assert library.set_stars(conn, p["mix"], b, 5) == []
    assert stars(p["liked"], b) is None
    loose = _djset(conn, None, "loose")
    library.add_to_playlist(conn, loose, b)
    assert library.set_stars(conn, loose, b, 5) == []
    # Liked songs' stars only reach DJ sets in its own folder
    f2 = library.create_folder(conn, "sunrise", "sets")
    other = _djset(conn, f2)
    library.add_to_playlist(conn, other, a)
    library.set_stars(conn, p["liked"], a, 2)
    assert stars(other, a)[0] is None and stars(dj, a)[0] == 2


def test_dj_set_stars_from_before_are_shared_once(conn):
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    dj = _djset(conn, f)
    a, b, c, d = (track(conn, x, x) for x in "abcd")
    with conn:
        for t, s in ((a, 4), (b, 5), (c, 3), (d, None)):
            conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, stars) VALUES (?, ?, ?)", (dj, t, s))
        conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, stars) VALUES (?, ?, 1)", (p["liked"], b))
        conn.execute("INSERT INTO deleted_tracks (playlist_id, track_id) VALUES (?, ?)", (p["liked"], c))
    assert library.share_djset_stars(conn) == 1
    got = {r[0]: r[1] for r in conn.execute("SELECT track_id, stars FROM playlist_tracks WHERE playlist_id = ?",
                                            (p["liked"],))}
    assert got == {a: 4, b: 1}                     # b keeps its own stars; c was deleted from Liked; d unstarred
    assert library.share_djset_stars(conn) == 0


def test_add_all_songs_of_a_playlist(conn):
    """Thread #143: a whole playlist into a set folder's Liked songs, or into a set in it; the playlist stays."""
    from fastapi.testclient import TestClient
    from music_hunter import web

    client = TestClient(web.app)
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    pl = library.create_playlist(conn, "blend")
    a, b, c, d = (track(conn, x.upper(), x) for x in "abcd")
    for t in (a, b, c):
        library.add_to_playlist(conn, pl, t)
    library.add_to_playlist(conn, pl, d, "added")                       # To rate
    library.set_stars(conn, pl, a, 5)
    library.set_stars(conn, pl, b, 3)
    library.add_to_playlist(conn, p["liked"], b)
    library.set_stars(conn, p["liked"], b, 4)
    dj = library.create_playlist(conn, "a DJ set")                      # a saved DJ set holding a: its stars follow
    with conn:
        conn.execute("UPDATE playlists SET kind = 'set', folder_id = ? WHERE id = ?", (f, dj))
    library.add_to_playlist(conn, dj, a)

    r = client.post(f"/api/playlists/{p['liked']}/all-songs", json={"source": pl})
    assert r.json() == {"added": 3, "had": 1}
    got = {t["id"]: (t["stars"], t["status"]) for t in library.playlist_tracks(conn, p["liked"])}
    assert got == {a: (5, "member"), b: (4, "member"), c: (None, "member"), d: (None, "added")}
    assert library.playlist_tracks(conn, dj)[0]["stars"] == 5
    assert len(library.playlist_tracks(conn, pl)) == 4                  # still there

    library.add_to_mix(conn, p["mix"], c)
    r = client.post(f"/api/playlists/{p['mix']}/all-songs", json={"source": pl})
    assert r.json() == {"added": 3, "had": 1}
    order = [t["id"] for t in library.playlist_tracks(conn, pl)]
    mine = library.playlist_tracks(conn, p["mix"])
    assert [t["id"] for t in mine] == [c] + [t for t in order if t != c] and not any(t["stars"] for t in mine)
    assert client.post(f"/api/playlists/{p['mix']}/all-songs", json={"source": pl}).json() == {"added": 0, "had": 4}

    s2 = library.create_mix(conn, "Second", f)
    assert client.post(f"/api/playlists/{s2}/tracks", json={"track_id": a}).json() == {"added": True}   # one song: same way
    assert [(t["id"], t["status"]) for t in library.playlist_tracks(conn, s2)] == [(a, "member")]
    library.set_locked(conn, s2, True)
    for target in (s2, p["likedsets"], dj, pl):
        assert client.post(f"/api/playlists/{target}/all-songs", json={"source": pl}).status_code == 400
    assert client.post(f"/api/playlists/{s2}/tracks", json={"track_id": b}).status_code == 400
    assert client.post(f"/api/playlists/{pl}/all-songs", json={"source": dj}).status_code == 400


def test_a_spotify_playlist_into_liked_songs(conn, monkeypatch):
    """Thread #145: Liked songs' link box takes a Spotify playlist too; its songs land in To rate (#154)."""
    from fastapi.testclient import TestClient
    from music_hunter import jobs, spotify, web

    liked = parts(conn, library.create_folder(conn, "warehouse", "sets"))["liked"]
    a, b, c = (track(conn, "X", t) for t in ("A", "B", "C"))
    sids = {t: "sp" + t * 20 for t in "ABC"}
    with conn:
        for t, tid in zip("ABC", (a, b, c)):
            conn.execute("UPDATE tracks SET spotify_id = ? WHERE id = ?", (sids[t], tid))
    library.add_to_playlist(conn, liked, a, "added")
    library.set_stars(conn, liked, a, 4)
    library.add_to_playlist(conn, liked, c)
    library.remove_from_playlist(conn, liked, c)
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    client = TestClient(web.app)
    link = "https://open.spotify.com/playlist/" + "p" * 22 + "?si=1"

    monkeypatch.setattr(spotify, "playlist_track_ids", lambda sid: [])
    r = client.post(f"/api/playlists/{liked}/add", json={"link": link})
    assert r.status_code == 400 and "public" in r.json()["detail"]

    monkeypatch.setattr(spotify, "playlist_track_ids", lambda sid: list(sids.values()))
    job = client.post(f"/api/playlists/{liked}/add", json={"link": link}).json()["job_id"]
    jobs.run_job(conn, jobs.get(conn, job))
    done = jobs.get(conn, job)
    assert done["state"] == "done" and done["progress"]["reused"] == 1 and done["progress"]["skipped"] == 1
    rows = {t["id"]: (t["stars"], t["status"]) for t in library.playlist_tracks(conn, liked)}
    assert rows == {a: (4, "member"), b: (None, "added")}          # its stars kept; the one I'd removed stays out


def test_a_liked_song_heard_from_a_set_keeps_its_copy_when_songs_are_added(conn, monkeypatch):
    """Thread #150: From Liked songs plays at the set's tempo; adding a song to the set doesn't delete that copy."""
    from music_hunter import tempo

    monkeypatch.setattr(tempo, "status", lambda *a, **k: "ready")
    p = parts(conn, library.create_folder(conn, "warehouse", "sets"))
    a, b = track(conn, "A", "a"), track(conn, "B", "b")
    with conn:
        conn.execute("UPDATE tracks SET bpm = 130")
    library.add_to_playlist(conn, p["liked"], a)
    library.add_to_playlist(conn, p["liked"], b)
    tempo.save(conn, tempo.playlist_key(p["mix"]), True, 135.0)
    rate = tempo.rate_for(130, tempo.playlist_settings(conn, p["mix"]))[0]
    copy, old = (tempo.target(f"pl{p['mix']}", a, r) for r in (rate, 1.2))
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.touch(), old.touch()
    library.add_to_mix(conn, p["mix"], b)
    tempo.sync_playlist(conn, p["mix"])
    assert copy.exists() and not old.exists()


def test_songs_already_imported_move_to_to_rate_once(conn):
    """Thread #154: what a pasted Spotify playlist had put in the main list goes to To rate, once, unless starred."""
    from music_hunter import jobs

    liked = parts(conn, library.create_folder(conn, "warehouse", "sets"))["liked"]
    before, a, b, after = (track(conn, "X", t) for t in ("Before", "A", "B", "After"))
    playlist, single = "https://open.spotify.com/playlist/" + "p" * 22, "https://open.spotify.com/track/" + "t" * 22
    jobs.enqueue(conn, "add", liked, link="https://youtu.be/1ORA5_EFQHo")
    jobs.enqueue(conn, "add", liked, link=single)
    job = jobs.enqueue(conn, "add", liked, link=playlist)
    for t in (before, a, b, after):
        library.add_to_playlist(conn, liked, t)
    library.set_stars(conn, liked, b, 4)
    with conn:
        conn.execute("UPDATE jobs SET created_at = '2026-12-27 15:18:44', updated_at = '2026-12-27 15:27:59', state = 'done'"
                     " WHERE id = ?", (job,))
        conn.execute("UPDATE jobs SET created_at = '2026-12-27 10:00:00', updated_at = '2026-12-27 20:00:00', state = 'done'"
                     " WHERE id != ?", (job,))
        for t, at in ((before, "15:18:43.900"), (a, "15:27:59.400"), (b, "15:20:00.000"), (after, "15:28:00.100")):
            conn.execute("UPDATE playlist_tracks SET added_at = ? WHERE track_id = ?", (f"2026-12-27 {at}", t))
    assert library.imports_to_rate(conn) == {liked}
    status = lambda: {r["track_id"]: r["status"] for r in conn.execute("SELECT track_id, status FROM playlist_tracks")}
    assert status() == {before: "member", a: "added", b: "member", after: "member"}
    assert {r["id"] for r in find.seed_rows(conn, liked)} == {before, b, after}
    with conn:
        conn.execute("UPDATE playlist_tracks SET status = 'member' WHERE track_id = ?", (a,))
    assert library.imports_to_rate(conn) == set() and status()[a] == "member"
