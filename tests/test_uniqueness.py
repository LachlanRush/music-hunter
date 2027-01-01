"""How unique my sets are within their set folder (thread #112): songs in more than 2 of the folder's sets are
marked, a set 20%+ the same as another (once over 20 songs) is flagged, and the set's page shows how unique it is."""

import pytest

import music_hunter.config as config
from music_hunter import db, library


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    from fastapi.testclient import TestClient
    from music_hunter import web

    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    return TestClient(web.app)


def track(conn, artist, title):
    with conn:
        return conn.execute("INSERT INTO tracks (artist, title, duration_s, file_path, origin)"
                            " VALUES (?, ?, 300, ?, 'library')", (artist, title, f"library/{artist}-{title}.webm")).lastrowid


def parts(conn, folder):
    return {r["kind"]: r["id"] for r in conn.execute("SELECT id, kind FROM playlists WHERE folder_id = ?", (folder,))}


def test_songs_in_three_sets_are_marked(client):
    conn = db.connect()
    f = library.create_folder(conn, "warehouse", "sets")
    p = parts(conn, f)
    s1, s2, s3 = p["mix"], library.create_mix(conn, "Second", f), library.create_mix(conn, "Third", f)
    a, b, c = track(conn, "A", "Shared"), track(conn, "B", "Twice"), track(conn, "C", "Once")
    a_ext = track(conn, "A", "Shared (Extended Mix)")           # the same song in another version
    for s, ids in ((s1, [a, b, c]), (s2, [a_ext, b]), (s3, [a])):
        for t in ids:
            library.add_to_mix(conn, s, t)
    view = client.get(f"/api/playlists/{s1}").json()
    marks = {t["id"]: t.get("in_sets") for t in view["tracks"]}
    assert marks[a] == {"count": 3, "names": ["Second", "Third"]}
    assert marks[b] is None and marks[c] is None                 # two sets is within the limit
    # how unique: only C is in no other set; too few songs for the overlap flag
    assert view["uniqueness"] == {"songs": 3, "unique_pct": 33, "overlaps": []}

    # candidates: a Liked song already in 2 sets would make 3 if added
    library.add_to_playlist(conn, p["liked"], b, status="added")      # Liked songs' To rate
    library.add_to_playlist(conn, p["liked"], a)
    d = track(conn, "D", "New")
    library.add_to_playlist(conn, p["liked"], d)
    library.add_to_playlist(conn, p["liked"], c)
    rows = client.get(f"/api/playlists/{s3}").json()["liked_pool"]
    pool = {t["id"]: t.get("in_sets") for t in rows}
    assert pool[b]["count"] == 2 and pool[b]["names"][1:] == ["Second"] and pool[b]["over"]
    # thread #222: how many other sets have each song, nothing for none; fewest first
    assert pool[c]["count"] == 1 and not pool[c]["over"] and pool[d] is None
    assert [t["id"] for t in rows] == [d, c, b]
    liked = {t["id"]: t.get("in_sets") for t in client.get(f"/api/playlists/{p['liked']}").json()["tracks"]}
    assert liked[b]["count"] == 2                                 # To rate: would make 3
    assert liked[a]["count"] == 3 and liked[d] is None            # in the list: more than 2
    assert "uniqueness" not in client.get(f"/api/playlists/{p['liked']}").json()


def test_overlapping_sets_are_flagged_once_over_20_songs(client):
    conn = db.connect()
    f = library.create_folder(conn, "warehouse", "sets")
    s1, s2 = parts(conn, f)["mix"], library.create_mix(conn, "Other", f)
    songs = [track(conn, f"Artist {i}", f"Song {i}") for i in range(30)]
    for t in songs[:21]:
        library.add_to_mix(conn, s1, t)
    for t in songs[17:30]:                                        # 4 shared: 19% of 21
        library.add_to_mix(conn, s2, t)
    assert client.get(f"/api/playlists/{s1}").json()["uniqueness"]["overlaps"] == []
    library.add_to_mix(conn, s2, songs[16])                       # 5 shared: 24% of 21
    u = client.get(f"/api/playlists/{s1}").json()["uniqueness"]
    assert u["unique_pct"] == 76
    assert [(o["name"], o["shared"], o["pct"]) for o in u["overlaps"]] == [("Other", 5, 24)]
    assert sorted(u["overlaps"][0]["tracks"]) == sorted(songs[16:21])
    # the other set: 5 of 14 shared, but only 14 songs, so no flag yet
    assert client.get(f"/api/playlists/{s2}").json()["uniqueness"]["overlaps"] == []


def test_not_for_playlists_or_sets_outside_a_set_folder(client):
    conn = db.connect()
    pl, loose = library.create_playlist(conn, "pump"), library.create_mix(conn, "Loose")
    t = track(conn, "A", "a")
    library.add_to_playlist(conn, pl, t)
    library.add_to_mix(conn, loose, t)
    for pid in (pl, loose):
        v = client.get(f"/api/playlists/{pid}").json()
        assert "uniqueness" not in v and "in_sets" not in v["tracks"][0]
