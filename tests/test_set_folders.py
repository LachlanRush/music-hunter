"""Set folders (§21, thread #111): made with an empty set, Liked songs and Liked sets; sets lock; Liked songs' Find
music takes its seeds from Liked songs and the folder's sets; DJ sets in the folder are a source; old DJ sets move in."""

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


def track(conn, artist, title, vid=None):
    with conn:
        return conn.execute("INSERT INTO tracks (artist, title, duration_s, video_id, file_path, origin)"
                            " VALUES (?, ?, 300, ?, ?, 'library')",
                            (artist, title, vid, f"library/{title}.webm")).lastrowid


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


def test_dj_sets_as_a_source(conn, monkeypatch):
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    dj = sets.create(conn, "https://www.youtube.com/watch?v=ccccccccccc")
    library.move_to_folder(conn, dj, f)
    names = ["Opener", "Seed Song", "Next One", "Far Away", "Other By Seed"]
    with conn:
        for i, title in enumerate(names):
            artist = "Seedy" if title in ("Seed Song", "Other By Seed") else f"Artist {i}"
            tid = track(conn, artist, title, f"vid{i:08d}")
            conn.execute("INSERT INTO set_lines (playlist_id, position, raw, artist, title, status, track_id)"
                         " VALUES (?, ?, ?, ?, ?, 'found', ?)", (dj, i, f"{artist} - {title}", artist, title, tid))
    lists = pull.folder_tracklists(conn, p["liked"])
    assert len(lists) == 1 and len(lists[0]) == 5
    assert pull.folder_tracklists(conn, p["mix"]) == []                 # only Liked songs' Find music uses them
    seed = pull.Seed(1, "Seedy", "Seed Song (Extended Mix)", 300)
    got = [i.title for i in pull.from_tracklists(lists, seed)]
    assert got[0] in ("Opener", "Next One") and set(got) == {"Opener", "Next One", "Far Away", "Other By Seed"}
    # the seed's artist alone also finds a set
    seed2 = pull.Seed(2, "Seedy", "Unplayed Track", 300)
    assert pull.from_tracklists(lists, seed2)
    assert pull.from_tracklists([[Item("X", "Y", None, "v1")]], seed2) == []
    # a saved DJ set's songs are still offered (unlike the folder's other playlists' songs)
    vids, _ = find.playlist_songs(conn, p["liked"])
    assert "vid00000000" not in vids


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
