"""Add to… for a Find music pick (thread #155): into another playlist, without a − or + in the one it's found for."""

import pytest

import music_hunter.config as config
from music_hunter import db, find, library


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "vid1.webm").write_bytes(b"the audio")
    from fastapi.testclient import TestClient
    from music_hunter import web

    monkeypatch.setattr(web.Worker, "start_if_needed", lambda self: None)
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    lib = db.connect()
    here, other = library.create_playlist(lib, "here"), library.create_playlist(lib, "other")
    sess = db.connect(here)
    with sess:
        tid = sess.execute("INSERT INTO tracks (artist, title, file_path, duration_s, origin, video_id, bpm)"
                           " VALUES ('New', 'Find', 'cache/vid1.webm', 200, 'pool', 'vid1', 128)").lastrowid
        play = sess.execute("INSERT INTO plays (track_id, generation, play_number, is_control, components, score, rank,"
                            " pool_size, provenance, shown_at) VALUES (?, 1, 1, 0, '{}', 0, 1, 1, '[]',"
                            " datetime('now'))", (tid,)).lastrowid
    return TestClient(web.app), lib, sess, here, other, tid, play


def add(client, here, other, tid):
    lid = client.post(f"/find/{here}/api/keep/{tid}").json()["track_id"]
    assert client.post(f"/api/playlists/{other}/tracks", json={"track_id": lid}).json() == {"added": True}
    return lid


def ticked(client, here, tid):
    return {p["name"] for p in client.get(f"/find/{here}/api/where/{tid}").json() if p["has"]}


def test_added_elsewhere_only(setup):
    client, lib, sess, here, other, tid, play = setup
    assert ticked(client, here, tid) == set()
    lid = add(client, here, other, tid)
    assert ticked(client, here, tid) == {"other"}
    t = library.playlist_tracks(lib, other)[0]
    assert (t["id"], t["title"], t["bpm"], t["status"]) == (lid, "Find", 128, "added")          # To rate there
    assert not library.playlist_tracks(lib, here)
    assert sess.execute("SELECT rating FROM plays WHERE id = ?", (play,)).fetchone()[0] is None
    assert client.post(f"/find/{here}/api/keep/{tid}").json()["track_id"] == lid                 # once
    # − here: the other playlist keeps its song and audio
    client.post(f"/find/{here}/api/rate", json={"play_id": play, "rating": 1})
    t = library.playlist_tracks(lib, other)[0]
    assert config.resolve(t["file_path"]).read_bytes() == b"the audio"
    # changed to + : the same library song joins this one too; taken back, it leaves only this one
    client.post(f"/find/{here}/api/change", json={"play_id": play, "rating": 3})
    assert [x["id"] for x in library.playlist_tracks(lib, here)] == [lid]
    client.post(f"/find/{here}/api/change", json={"play_id": play, "rating": 2, "heard": True})
    assert not library.playlist_tracks(lib, here)
    t = library.playlist_tracks(lib, other)[0]
    assert t["id"] == lid and config.resolve(t["file_path"]).exists()


def test_after_a_vote(setup):
    client, lib, sess, here, other, tid, play = setup
    client.post(f"/find/{here}/api/rate", json={"play_id": play, "rating": 1})      # − first: its audio is held for back
    lid = add(client, here, other, tid)
    assert config.resolve(library.playlist_tracks(lib, other)[0]["file_path"]).read_bytes() == b"the audio"
    client.post(f"/find/{here}/api/change", json={"play_id": play, "rating": 3})
    assert ticked(client, here, tid) == {"here", "other"}
    assert find.library_track(lib, sess, tid) == lid


def test_song_already_in_a_playlist_is_reused(setup):
    client, lib, sess, here, other, tid, play = setup
    (config.ROOT / "library" / "x.m4a").write_bytes(b"mine")
    with lib:
        mine = lib.execute("INSERT INTO tracks (artist, title, duration_s, file_path, origin, video_id) VALUES"
                           " ('New', 'Find (Extended Mix)', 300, 'library/x.m4a', 'library', 'vid2')").lastrowid
    third = library.create_playlist(lib, "third")
    library.add_to_playlist(lib, third, mine)
    assert ticked(client, here, tid) == {"third"}
    assert add(client, here, other, tid) == mine
    assert len(lib.execute("SELECT id FROM tracks").fetchall()) == 1


def test_audio_gone(setup):
    client, lib, sess, here, other, tid, play = setup
    (config.ROOT / "cache" / "vid1.webm").unlink()
    assert client.post(f"/find/{here}/api/keep/{tid}").status_code == 409
    assert client.get(f"/find/{here}/api/where/999").status_code == 404
    assert not lib.execute("SELECT 1 FROM tracks").fetchone()
