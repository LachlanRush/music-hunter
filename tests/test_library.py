"""v5 playlists and library (SPEC.md §18.1), on an empty temporary project — no network."""

import json

import pytest

import music_hunter.config as config
from music_hunter import db, library


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    conn = db.connect()

    def track(title, artist="Someone"):
        rel = f"library/{artist} - {title}.webm"
        (tmp_path / rel).write_bytes(b"audio")
        with conn:
            return conn.execute("INSERT INTO tracks (artist, title, file_path, duration_s, origin) VALUES (?, ?, ?, 200,"
                                " 'library')", (artist, title, rel)).lastrowid
    return conn, track, tmp_path


def test_order_by_stars_with_added_on_top(lib):
    conn, track, _ = lib
    pid = library.create_playlist(conn, "pump")
    a, b, c, d, e = (track(t) for t in "ABCDE")
    for t in (a, b, c, d):
        library.add_to_playlist(conn, pid, t)
    library.add_to_playlist(conn, pid, e, status="added")          # Added in Find music, waiting for stars
    library.set_stars(conn, pid, b, 5)
    library.set_stars(conn, pid, d, 2)
    order = [t["id"] for t in library.playlist_tracks(conn, pid)]
    assert order == [e, b, d, c, a]                                  # Added first, then 5 → 2, unstarred last
    import time
    time.sleep(0.01)
    library.set_stars(conn, pid, a, 2)                               # same stars as d, starred later: above it
    assert [t["id"] for t in library.playlist_tracks(conn, pid)][:4] == [e, b, a, d]
    library.set_stars(conn, pid, a, None)
    library.set_stars(conn, pid, e, 4)                              # starring an Added track moves it into the list
    rows = {t["id"]: t for t in library.playlist_tracks(conn, pid)}
    assert rows[e]["status"] == "member" and [t["id"] for t in library.playlist_tracks(conn, pid)][:2] == [b, e]
    library.set_stars(conn, pid, b, None)                           # clearing stars: no longer a seed
    assert rows[b]["stars"] == 5 and library.playlist_tracks(conn, pid)[-1]["stars"] is None
    with pytest.raises(ValueError):
        library.set_stars(conn, pid, a, 6)


def test_remove_drops_audio_only_when_in_no_playlist(lib):
    conn, track, root = lib
    p1, p2 = library.create_playlist(conn, "one"), library.create_playlist(conn, "two")
    t = track("Shared")
    library.add_to_playlist(conn, p1, t)
    assert library.add_to_playlist(conn, p2, t) and not library.add_to_playlist(conn, p2, t)   # no duplicates
    library.remove_from_playlist(conn, p1, t)
    path = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (t,)).fetchone()[0]
    assert path and (root / path).exists()                           # still in "two"
    library.remove_from_playlist(conn, p2, t)                         # in Recently deleted: audio kept
    assert (root / path).exists() and [d["id"] for d in library.deleted_tracks(conn, p2)] == [t]
    library.delete_forever(conn, p2, t)
    library.delete_forever(conn, p1, t)
    assert conn.execute("SELECT file_path FROM tracks WHERE id = ?", (t,)).fetchone()[0] is None
    assert not (root / path).exists()
    assert conn.execute("SELECT count(*) FROM tracks WHERE id = ?", (t,)).fetchone()[0] == 1   # kept for learning


def test_list_and_delete(lib):
    conn, track, _ = lib
    pid = library.create_playlist(conn, "  ")
    t1, t2 = track("X"), track("Y")
    library.add_to_playlist(conn, pid, t1)
    library.add_to_playlist(conn, pid, t2, status="added")
    library.set_stars(conn, pid, t1, 3)
    [p] = library.list_playlists(conn)
    assert p["name"] == "Untitled playlist" and (p["tracks"], p["seeds"], p["waiting"]) == (2, 1, 1)
    library.rename_playlist(conn, pid, "Renamed")
    assert library.list_playlists(conn)[0]["name"] == "Renamed"
    library.delete_playlist(conn, pid)
    assert library.list_playlists(conn) == []
    assert conn.execute("SELECT count(file_path) FROM tracks").fetchone()[0] == 0    # orphaned audio removed


def test_playlist_api(lib, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, track, _ = lib
    monkeypatch.setattr(web.worker, "start_if_needed", lambda: None)
    t = track("Song")
    with TestClient(web.app) as client:
        pid = client.post("/api/playlists", json={"name": "Mine"}).json()["playlist_id"]
        other = client.post("/api/playlists", json={"name": "Other"}).json()["playlist_id"]
        assert client.post(f"/api/playlists/{pid}/tracks", json={"track_id": t}).json()["added"]
        assert client.put(f"/api/playlists/{pid}/tracks/{t}", json={"stars": 4}).status_code == 200
        assert client.put(f"/api/playlists/{pid}/tracks/{t}", json={"stars": 9}).status_code == 400
        d = client.get(f"/api/playlists/{pid}").json()
        assert d["back_restart_s"] == config.CONFIG["ui"]["back_restart_s"]
        assert d["tracks"][0]["stars"] == 4 and d["tracks"][0]["audio"] == f"/audio/{t}?v=5"
        assert d["others"] == [{"id": other, "name": "Other"}]
        assert client.post(f"/api/playlists/{other}/tracks", json={"track_id": t}).json()["added"]
        assert client.get("/").status_code == 200 and client.get(f"/playlist/{pid}").status_code == 200
        assert client.delete(f"/api/playlists/{pid}/tracks/{t}").status_code == 200
        assert client.get(f"/api/playlists/{pid}").json()["tracks"] == []
        assert client.get(f"/api/playlists/{other}").json()["tracks"][0]["id"] == t
        assert client.post("/api/playlists", json={"spotify_url": "not a link"}).status_code == 400


def test_same_bpm_render(lib):
    """Same BPM: a playlist's copies are rendered on the server at its target; one target at a time."""
    import subprocess
    import time

    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, track, root = lib
    t = track("Tone")
    f = root / "library" / "Someone - Tone.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-c:a", "libopus", str(f)], check=True)
    with conn:
        conn.execute("UPDATE tracks SET bpm = 93.6 WHERE id = ?", (t,))          # a 2:3 reading of ~140
    pid = library.create_playlist(conn, "p")
    library.add_to_playlist(conn, pid, t)
    client = TestClient(web.app)
    d = client.get(f"/api/playlists/{pid}").json()
    assert d["tempo"]["on"] is False and d["tracks"][0]["rate"] == 1 and d["tracks"][0]["bpm_shown"] == 94
    assert client.put(f"/api/playlists/{pid}/tempo", json={"on": True, "bpm": 145}).json()["target"] == 145
    tr = client.get(f"/api/playlists/{pid}").json()["tracks"][0]
    assert tr["rate"] == round(145 / 140.4, 5) and tr["tempo_note"] == "Set to 145 BPM"

    def wait(rate):
        for _ in range(100):
            st = client.get(f"/tempo/{t}", params={"rate": rate, "pl": pid}).json()
            if st["state"] != "rendering":
                return st
            time.sleep(0.1)
    st = wait(tr["rate"])
    assert st["state"] == "ready" and len(client.get(st["url"]).content) > 1000
    folder = root / "cache" / "tempo"
    assert len(list(folder.glob("*.webm"))) == 1
    client.put(f"/api/playlists/{pid}/tempo", json={"on": True, "bpm": 138})       # new target: old copy gone
    rate2 = client.get(f"/api/playlists/{pid}").json()["tracks"][0]["rate"]
    assert wait(rate2)["state"] == "ready"
    assert [p.name for p in folder.glob("*.webm")] == [f"pl{pid}-{t}-{rate2:.5f}.webm"]
    off = client.put(f"/api/playlists/{pid}/tempo", json={"on": False}).json()      # off: the copy stays ready
    assert off["bpm"] == 138 and client.get(f"/api/playlists/{pid}").json()["tracks"][0]["rate"] == 1
    assert [p.name for p in folder.glob("*.webm")] == [f"pl{pid}-{t}-{rate2:.5f}.webm"]
    assert client.get(f"/tempo/{t}", params={"rate": 1.05}).status_code == 400      # which playlist?
    from music_hunter import tempo
    for _ in range(100):                                                            # nothing left rendering
        if not tempo.RENDERER.queue and tempo.RENDERER.current is None:
            break
        time.sleep(0.05)


def test_song_eq_is_rendered_into_its_copies(lib):
    """2026-12-10: a song's EQ, saved once, is rendered into the copies of the playlist it's in: a copy at its own
    tempo while Set to BPM is off, and the stretched one; the Pi says which EQ a copy has. Flat again: the original."""
    import subprocess
    import time

    from fastapi.testclient import TestClient
    from music_hunter import tempo, web

    conn, track, root = lib
    t = track("Tone")
    f = root / "library" / "Someone - Tone.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=80:duration=4",
                    "-c:a", "libopus", str(f)], check=True)
    pid = library.create_playlist(conn, "p")
    library.add_to_playlist(conn, pid, t)
    client = TestClient(web.app)
    assert client.get(f"/tempo/{t}", params={"rate": 1, "pl": pid}).json() == {"state": "ready", "url": None,
                                                                               "rate": 1.0, "eq": ""}
    r = client.put(f"/api/tracks/{t}/eq", json={"low": 6.2, "mid": 0, "high": -30}).json()
    assert r == {"eq": {"low": 6.0, "mid": 0.0, "high": -12.0}, "tag": "6_0_-12"}        # stepped and clamped
    assert client.get(f"/api/playlists/{pid}").json()["tracks"][0]["eq"] == r["eq"]

    def wait():
        for _ in range(100):
            st = client.get(f"/tempo/{t}", params={"rate": 1, "pl": pid}).json()
            if st["state"] != "rendering":
                return st
            time.sleep(0.1)
    st = wait()
    assert st["state"] == "ready" and st["eq"] == "6_0_-12" and "eq=6_0_-12" in st["url"]
    copy = client.get(st["url"]).content
    level = lambda b: float(subprocess.run(["ffmpeg", "-hide_banner", "-i", "pipe:", "-af", "volumedetect", "-f", "null", "-"],
                                           input=b, capture_output=True).stderr.decode().split("mean_volume: ")[1].split(" dB")[0])
    # 80 Hz under a +6 dB shelf at 100 Hz, rendered 6 dB down (its headroom): about where it was.
    assert abs(level(copy) - level(f.read_bytes())) < 2.5
    for _ in range(50):                                                             # the background sync settles
        if [p.name for p in (root / "cache" / "tempo").glob("*.webm")] == [f"pl{pid}-{t}-1.000-e6_0_-12.webm"]:
            break
        time.sleep(0.1)
    assert [p.name for p in (root / "cache" / "tempo").glob("*.webm")] == [f"pl{pid}-{t}-1.00000-e6_0_-12.webm"]
    client.put(f"/api/tracks/{t}/eq", json={})                                      # flat: the original again
    assert client.get(f"/tempo/{t}", params={"rate": 1, "pl": pid}).json()["url"] is None
    for _ in range(50):
        if not list((root / "cache" / "tempo").glob("*.webm")):
            break
        time.sleep(0.1)
    assert not list((root / "cache" / "tempo").glob("*.webm"))
    assert client.get(f"/tempo/{t}/audio", params={"rate": 1, "pl": pid, "eq": "../x"}).status_code == 400
    for _ in range(100):
        if not tempo.RENDERER.queue and tempo.RENDERER.current is None:
            break
        time.sleep(0.05)


def test_ready_copy_in_playlist_and_remade_after_a_swap(lib, monkeypatch):
    """2026-12-13 (#153): the playlist says which songs' copies are already made, so the player starts on them without
    waiting for the Pi; a song whose audio is replaced (256 kbps, extended mix) gets its copies made again from the new
    file; and a copy that failed is tried again after a while instead of never."""
    import time

    from fastapi.testclient import TestClient
    from music_hunter import tempo, web

    conn, track, root = lib
    rendered = []

    def fake_render(src, dest, rate, background=False, eqt=""):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())
        rendered.append((src.name, dest.name))
    monkeypatch.setattr(tempo, "_render", fake_render)
    t = track("Tone")
    with conn:
        conn.execute("UPDATE tracks SET bpm = 140 WHERE id = ?", (t,))
    pid = library.create_playlist(conn, "p")
    library.add_to_playlist(conn, pid, t)
    client = TestClient(web.app)

    def settle():
        for _ in range(100):
            if not tempo.RENDERER.pending:
                return
            time.sleep(0.02)
    client.put(f"/api/playlists/{pid}/tempo", json={"on": True, "bpm": 147})
    settle()
    tr = client.get(f"/api/playlists/{pid}").json()["tracks"][0]
    assert tr["rate"] == 1.05 and tr["copy"] == {"url": f"/tempo/{t}/audio?rate=1.05&pl={pid}&v=5", "rate": 1.05, "eq": ""}
    assert client.get(tr["copy"]["url"]).content == b"audio"
    # The audio is replaced: the copy made from the old file goes, and is made again from the new one.
    (root / "library" / "new.m4a").write_bytes(b"better")
    with conn:
        conn.execute("UPDATE tracks SET file_path = 'library/new.m4a' WHERE id = ?", (t,))
    tempo.refresh_track(conn, t)
    settle()
    assert rendered[-1] == ("new.m4a", f"pl{pid}-{t}-1.05000.webm")
    assert client.get(tr["copy"]["url"]).status_code == 410       # (that address was the old copy's, thread #127)
    tr = client.get(f"/api/playlists/{pid}").json()["tracks"][0]
    assert tr["copy"]["url"].endswith("&v=6") and client.get(tr["copy"]["url"]).content == b"better"
    # A failed copy: failed for now, tried again once FAILED_RETRY_S has passed.
    dest = tempo.target("pl999", t, 1.2)
    with tempo.RENDERER.cv:
        tempo.RENDERER.failed[dest] = (time.monotonic(), "boom")
    assert tempo.status("pl999", t, "library/new.m4a", 1.2, urgent=False) == "failed"
    with tempo.RENDERER.cv:
        tempo.RENDERER.failed[dest] = (time.monotonic() - tempo.FAILED_RETRY_S - 1, "boom")
    assert tempo.status("pl999", t, "library/new.m4a", 1.2, urgent=False) in ("rendering", "ready")
    settle()
    assert dest.exists()
    # The player's events for songs that wouldn't play are accepted.
    for kind in ("audio_error", "autoplay_stuck", "skipped"):
        assert client.post("/api/player-event", json={"kind": kind, "data": {"track_id": t}}).status_code == 200


def test_replaced_audio_has_a_new_address(lib):
    """Thread #127: a set's M4A replaced its file while it played, and the phone put pieces of both together."""
    from fastapi.testclient import TestClient
    from music_hunter import analysis, web

    conn, track, _ = lib
    client = TestClient(web.app)
    t = track("Set")
    pid = library.create_playlist(conn, "p")
    library.add_to_playlist(conn, pid, t)
    old = client.get(f"/api/playlists/{pid}").json()["tracks"][0]["audio"]
    assert client.get(old, headers={"Range": "bytes=2-"}).content == b"dio"
    assert analysis.quality_receive(conn, t, b"a better file", ".m4a", 1, -9, -1, 0)
    assert client.get(old, headers={"Range": "bytes=2-"}).status_code == 410     # refused at once, not mixed in
    new = client.get(f"/api/playlists/{pid}").json()["tracks"][0]["audio"]
    assert new != old and client.get(new).content == b"a better file"
    for plain in (f"/audio/{t}", f"/audio/{t}?again=x1"):                        # what the player asks for next
        assert client.get(plain).content == b"a better file"


def test_playback_log(lib, monkeypatch):
    """The playback log (thread #109): each song change, play, pause, seek and set line, one line each."""
    import json

    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, _, _ = lib
    client = TestClient(web.app)
    r = client.post("/api/player-event", json={"kind": "set_line", "data": {
        "src": "set", "pid": 701, "playlist": "Paradise City", "track_id": 5, "set_pos": 1002.4, "line": 9,
        "line_title": "x" * 500, "nested": {"no": 1}, "client": "app", "at": "2026-12-17T11:33:06Z"}})
    assert r.status_code == 200
    kind, data = conn.execute("SELECT kind, data FROM events ORDER BY id DESC LIMIT 1").fetchone()
    data = json.loads(data)
    assert kind == "playback_set_line" and data["set_pos"] == 1002.4 and data["line"] == 9
    assert len(data["line_title"]) == 200 and "nested" not in data
    for kind in ("song", "play", "pause", "seek", "end", "stop"):
        assert client.post("/api/player-event", json={"kind": kind, "data": {"pos": 1}}).status_code == 200
    assert client.post("/api/player-event", json={"kind": "tick", "data": {}}).status_code == 400


def test_feedback(lib, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, _, _ = lib
    monkeypatch.setenv("WORKER_TOKEN", "secret")
    client = TestClient(web.app)
    assert client.post("/api/feedback", json={"text": "  "}).status_code == 400
    r = client.post("/api/feedback", json={"text": "Stars too small", "page": "/find/1",
                                           "context": {"playlist_id": 1, "play_id": 7}})
    assert r.status_code == 200
    row = conn.execute("SELECT page, context, text, status FROM feedback").fetchone()
    assert tuple(row) == ("/find/1", '{"playlist_id": 1, "play_id": 7}', "Stars too small", "new")
    assert client.get("/api/admin/feedback").status_code == 401
    got = client.get("/api/admin/feedback", headers={"Authorization": "Bearer secret"}).json()
    assert got[0]["context"]["play_id"] == 7
    # The one-page app at the top; the old pages (with their feedback box) only for the phone app before 0.5.0.
    assert "/static/app/" in client.get("/").text
    old = {"User-Agent": "Mozilla/5.0 (Linux; Android 17) MusicHunterApp/0.4.5"}
    assert "feedback.js" in client.get("/", headers=old).text
    assert "/static/app/" in client.get("/", headers={"User-Agent": "x MusicHunterApp/0.5.0"}).text


def test_no_tempo_copies_until_first_engaged(lib):
    from music_hunter import tempo

    conn, track, _ = lib
    pid = library.create_playlist(conn, "p")
    s = tempo.playlist_settings(conn, pid)
    assert tempo.rate_for(130.0, s, ignore_off=True)[0] == 1                 # never turned on: no copy
    tempo.save(conn, tempo.playlist_key(pid), False, 140)
    assert tempo.rate_for(130.0, tempo.playlist_settings(conn, pid), ignore_off=True)[0] == 1
    tempo.save(conn, tempo.playlist_key(pid), True, 140)
    tempo.save(conn, tempo.playlist_key(pid), False, 140)                   # off again: copies kept ready
    assert tempo.rate_for(130.0, tempo.playlist_settings(conn, pid), ignore_off=True)[0] == round(140 / 130, tempo.RATE_DP)


def test_track_bpm_override(lib):
    """A track's own "Play at … BPM" in a playlist: used instead of Set to BPM while it's on, kept once set, its copy
    made alongside the Set to copy (at most those two), and replaced by a new value."""
    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, track, root = lib
    t = track("Tone")
    with conn:
        conn.execute("UPDATE tracks SET bpm = 140 WHERE id = ?", (t,))
    pid = library.create_playlist(conn, "p")
    library.add_to_playlist(conn, pid, t)
    client = TestClient(web.app)
    url = f"/api/playlists/{pid}/tracks/{t}/bpm"
    assert client.put(url, json={"bpm": 200}).status_code == 400                    # too far from its own tempo
    assert client.put(url, json={"bpm": 145}).json()["bpm_override"] == 145
    client.put(f"/api/playlists/{pid}/tempo", json={"on": True, "bpm": 142})
    tr = client.get(f"/api/playlists/{pid}").json()["tracks"][0]
    assert tr["rate"] == round(145 / 140, 5) and tr["tempo_note"] == "Set to 145 BPM" and tr["bpm_override"] == 145
    client.put(f"/api/playlists/{pid}/tempo", json={"on": False})                   # off: plays at its own tempo
    assert client.get(f"/api/playlists/{pid}").json()["tracks"][0]["rate"] == 1
    client.put(url, json={"bpm": 150})                                              # a new value replaces it
    assert conn.execute("SELECT bpm_override FROM playlist_tracks").fetchone()[0] == 150
    assert client.put(url, json={"bpm": None}).json()["bpm_override"] is None       # Reset BPM: cleared
    client.put(f"/api/playlists/{pid}/tempo", json={"on": True, "bpm": 142})
    tr = client.get(f"/api/playlists/{pid}").json()["tracks"][0]
    assert tr["rate"] == round(142 / 140, 5) and tr["bpm_override"] is None         # the playlist's Set to BPM again


def test_recently_deleted(lib, monkeypatch):
    """Removing a track moves it to Recently deleted with its stars; Restore puts it back starred; Delete forever and
    the 30-day limit remove it for good, and a Spotify refresh leaves removed tracks out."""
    conn, track, root = lib
    pid = library.create_playlist(conn, "p")
    a, b = track("A"), track("B")
    for t in (a, b):
        library.add_to_playlist(conn, pid, t)
    library.set_stars(conn, pid, a, 4)
    with conn:
        conn.execute("UPDATE tracks SET spotify_id = 'spA' WHERE id = ?", (a,))
    library.remove_from_playlist(conn, pid, a)
    assert [t["id"] for t in library.playlist_tracks(conn, pid)] == [b]
    assert [(d["id"], d["stars"]) for d in library.deleted_tracks(conn, pid)] == [(a, 4)]
    library.restore_track(conn, pid, a)
    assert {t["id"]: t["stars"] for t in library.playlist_tracks(conn, pid)} == {a: 4, b: None}
    library.remove_from_playlist(conn, pid, a)
    with conn:
        conn.execute("UPDATE deleted_tracks SET deleted_at = datetime('now', '-31 days')")
    monkeypatch.setitem(config.CONFIG["library"], "deleted_days", 30)        # (kept for good by default now)
    assert library.purge_deleted(conn) == 1 and library.deleted_tracks(conn, pid) == []
    assert conn.execute("SELECT spotify_id FROM removed_spotify WHERE playlist_id = ?", (pid,)).fetchone()[0] == "spA"
    from music_hunter import spotify
    calls = []
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(spotify, "expand", lambda links: ["spA"])
    mp.setattr(spotify, "track", lambda sid: calls.append(sid))
    out = library.import_spotify(conn, "https://open.spotify.com/playlist/x", pid)
    mp.undo()
    assert out["skipped"] == 1 and calls == []                       # removed for good: not brought back


def test_youtube_links():
    assert library.youtube_video_id("https://music.youtube.com/watch?v=1ORA5_EFQHo&si=abc") == "1ORA5_EFQHo"
    assert library.youtube_video_id("https://youtu.be/1ORA5_EFQHo") == "1ORA5_EFQHo"
    assert library.youtube_video_id("https://open.spotify.com/track/2zGn6hwGCnANDoSsAxlnRx") is None


def test_add_song_and_restore_api(lib, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    conn, track, _ = lib
    monkeypatch.setattr(web.job_runner, "kick", lambda: None)
    pid = library.create_playlist(conn, "p")
    t = track("A")
    library.add_to_playlist(conn, pid, t)
    client = TestClient(web.app)
    assert client.post(f"/api/playlists/{pid}/add", json={"link": "not a link"}).status_code == 400
    assert client.post(f"/api/playlists/{pid}/add", json={"link": "https://open.spotify.com/playlist/abc"}).status_code == 400
    job = client.post(f"/api/playlists/{pid}/add", json={"link": "https://music.youtube.com/watch?v=1ORA5_EFQHo"}).json()
    assert conn.execute("SELECT kind FROM jobs WHERE id = ?", (job["job_id"],)).fetchone()[0] == "add"
    assert client.delete(f"/api/playlists/{pid}/tracks/{t}").status_code == 200
    d = client.get(f"/api/playlists/{pid}").json()
    assert d["tracks"] == [] and d["deleted"][0]["id"] == t
    assert client.post(f"/api/playlists/{pid}/deleted/{t}/restore").status_code == 200
    assert client.get(f"/api/playlists/{pid}").json()["tracks"][0]["id"] == t


def test_star_changes_are_logged_for_replays(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    conn = db.connect(None)
    with conn:
        pid = conn.execute("INSERT INTO playlists (name) VALUES ('p')").lastrowid
        tid = conn.execute("INSERT INTO tracks (artist, title, origin) VALUES ('A', 'T', 'library')").lastrowid
    library.add_to_playlist(conn, pid, tid)
    library.set_stars(conn, pid, tid, 4)
    library.set_stars(conn, pid, tid, None)
    rows = [json.loads(r[0])["stars"] for r in conn.execute("SELECT data FROM events WHERE kind = 'stars_changed' ORDER BY id")]
    assert rows == [4, None]


def test_app_updates_are_published_and_offered(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import analysis, web
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(analysis, "worker_token", lambda: "secret")
    with TestClient(web.app) as client:
        assert client.get("/app/latest.json").status_code == 404
        auth = {"Authorization": "Bearer secret"}
        assert client.post("/api/admin/app?version_code=2&version_name=0.2.0", content=b"not an apk",
                           headers=auth).status_code == 400
        assert client.post("/api/admin/app?version_code=2&version_name=0.2.0", content=b"PK fake").status_code == 401
        r = client.post("/api/admin/app?version_code=2&version_name=0.2.0", content=b"PK fake", headers=auth)
        assert r.status_code == 200
        r = client.get("/app/latest.json")
        latest = r.json()
        assert r.headers["cache-control"] == "no-store"
        assert latest["version_code"] == 2 and latest["size"] == 7
        assert latest["url"] == f"/app/music-hunter.apk?v=2-{latest['sha256'][:12]}"
        r = client.get(latest["url"])
        assert r.content == b"PK fake" and r.headers["cache-control"] == "no-store"
        # A new build gets a new address, so a copy of the old one cached on the way can't be served for it
        client.post("/api/admin/app?version_code=3&version_name=0.3.0", content=b"PK newer", headers=auth)
        assert client.get("/app/latest.json").json()["url"] != latest["url"]


def _sync_setup(tmp_path, monkeypatch):
    import subprocess

    from music_hunter import sync
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setitem(sync.CFG, "folder", str(tmp_path / "share"))
    (tmp_path / "library").mkdir()
    def m4a(name):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                        "-c:a", "aac", str(tmp_path / "library" / name)], check=True)
    conn = db.connect(None)
    with conn:
        pid = conn.execute("INSERT INTO playlists (name) VALUES ('pump: 140')").lastrowid
    def track(artist, title, status="member", stars=None, file=None):
        with conn:
            tid = conn.execute("INSERT INTO tracks (artist, title, origin, file_path, duration_s, bpm) VALUES"
                               " (?, ?, 'library', ?, 1.0, 140.0)", (artist, title, file)).lastrowid
            conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, status, stars) VALUES (?, ?, ?, ?)",
                         (pid, tid, status, stars))
        return tid
    return sync, conn, pid, track, m4a


def test_sync_keeps_a_tagged_m4a_folder_and_a_rekordbox_file(tmp_path, monkeypatch):
    import json as js
    import subprocess

    sync, conn, pid, track, m4a = _sync_setup(tmp_path, monkeypatch)
    m4a("a.m4a"); m4a("b.m4a"); m4a("rate.m4a")
    a = track("Art & Co", "One", stars=5, file="library/a.m4a")
    b = track("Art", "Two", file="library/b.m4a")
    track("Art", "Opus yet", file="library/o.webm")               # no M4A yet: waits
    track("Art", "To rate", status="added", file="library/rate.m4a")   # not reviewed: not synced
    sync.run_once(conn)                                           # off: nothing happens
    assert not (tmp_path / "share").exists()
    db.set_setting(conn, sync.setting(pid), True)
    sync.run_once(conn)
    folder = tmp_path / "share" / "pump_ 140"
    assert sorted(f.name for f in folder.iterdir()) == ["Art & Co - One.m4a", "Art - Two.m4a"]
    tags = js.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json",
                                    str(folder / "Art & Co - One.m4a")], capture_output=True, text=True).stdout)
    assert tags["format"]["tags"]["title"] == "One" and "album" not in tags["format"]["tags"]   # no album (2026-11-12)
    assert sync.state(conn, pid) == {"on": True, "tracks": 3, "ready": 2, "laptop": None}
    xml = (tmp_path / "share" / "rekordbox.xml").read_text()
    assert 'Rating="255"' in xml and 'Name="pump: 140"' in xml and "Art &amp; Co" in xml
    assert 'file://localhost/C:/Users/lachl/Music/Songs/Playlists/pump_%20140/Art%20%26%20Co%20-%20One.m4a' in xml
    import xml.dom.minidom as md
    md.parseString(xml)                                           # well formed
    # A track leaving the playlist leaves the folder; files that aren't ours stay.
    (folder / "mine.txt").write_text("keep")
    library.remove_from_playlist(conn, pid, b)
    sync.run_once(conn)
    assert sorted(f.name for f in folder.iterdir()) == ["Art & Co - One.m4a", "mine.txt"]
    # Renaming moves the folder; switching off leaves the files.
    library.rename_playlist(conn, pid, "pumped")
    sync.run_once(conn)
    assert (tmp_path / "share" / "pumped" / "Art & Co - One.m4a").exists() and not folder.exists()
    db.set_setting(conn, sync.setting(pid), False)
    library.remove_from_playlist(conn, pid, a)
    sync.run_once(conn)
    assert (tmp_path / "share" / "pumped" / "Art & Co - One.m4a").exists()


def test_rekordbox_export_brings_its_grid_back_for_phrase_marks(tmp_path, monkeypatch):
    """2026-11-14 (#54): Rekordbox's collection export dropped in the Songs share is read for each synced song's grid
    and my cues, then deleted; the PC finds the phrases on those bars, and rekordbox.xml writes the grid and my cues
    back as they were, plus memory cues every 16 bars from my hot cue A (else from the PC's drop).
    2026-12-20: the memory cues are every 8 bars, unnamed, on my cues' 8-bar spacing, and my hot cues aren't written."""
    import os
    import re
    import time as tm

    from music_hunter import analysis, rekordbox
    from music_hunter.config import CONFIG
    sync, conn, pid, track, m4a = _sync_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(rekordbox, "lead_in", lambda f: 0.048)     # (the usual songs' lead-in; read: test_mix)
    monkeypatch.setitem(CONFIG["sync"], "rekordbox_inbox", str(tmp_path / "Rekordbox export"))
    monkeypatch.setitem(CONFIG["grid"], "enabled", True)       # (dropped 2026-11-27, #147; kept working if turned on)
    monkeypatch.setitem(CONFIG["grid"], "write_xml", True)
    m4a("a.m4a"); m4a("b.m4a")
    a = track("Art", "One", stars=5, file="library/a.m4a")
    b = track("Art", "Two", stars=4, file="library/b.m4a")
    with conn:
        conn.execute("UPDATE tracks SET duration_s = 200")
    db.set_setting(conn, sync.setting(pid), True)
    sync.run_once(conn)
    assert "POSITION_MARK" not in (tmp_path / "share" / "rekordbox.xml").read_text()   # our own grid isn't written
    loc = "file://localhost/C:/Users/lachl/Music/Songs/Playlists/pump_%20140/Art%20-%20{}.m4a"
    export = f"""<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0"><COLLECTION Entries="3">
  <TRACK TrackID="1" Name="One" TotalTime="200" Location="{loc.format('One')}">
    <TEMPO Inizio="0.048" Bpm="120.00" Metro="4/4" Battito="2"/>
    <POSITION_MARK Name="" Type="0" Start="97.548" Num="0" Red="255" Green="55" Blue="111"/>
    <POSITION_MARK Name="+16" Type="0" Start="1.548" Num="-1"/>
  </TRACK>
  <TRACK TrackID="2" Name="Two" TotalTime="200" Location="{loc.format('Two')}">
    <TEMPO Inizio="0.048" Bpm="120.00" Metro="4/4" Battito="1"/>
    <TEMPO Inizio="100.548" Bpm="120.00" Metro="4/4" Battito="3"/>
  </TRACK>
  <TRACK TrackID="3" Name="Elsewhere" Location="file://localhost/C:/Music/x.mp3"><TEMPO Inizio="0" Bpm="128" Battito="1"/></TRACK>
</COLLECTION></DJ_PLAYLISTS>"""
    rekordbox.check()                                             # the folder is made where the share is
    box = tmp_path / "Rekordbox export"
    assert box.is_dir()
    f = box / "rekordbox.xml"
    f.write_text(export)
    rekordbox.check()
    assert f.exists()                                             # still being written (changed in the last 15 s)
    os.utime(f, (tm.time() - 60, tm.time() - 60))
    rekordbox.check()
    assert not f.exists()                                         # read, then deleted
    rb = js_load(conn, a)
    assert rb["markers"] == [[0.048, 120.0, 2]] and [c["Num"] for c in rb["cues"]] == ["0"]   # our old cue dropped
    # The PC is given Rekordbox's bars (without its 48 ms lead-in) and finds the drop's bar on them.
    items = {}
    while (item := analysis.grid_claim(conn)) is not None:
        items[item["track_id"]] = item
    assert items[a]["downbeats"][:2] == [1.5, 3.5]                 # beat 2 at 0.048: the bar starts 3 beats later
    db2 = items[b]["downbeats"]
    assert db2[:2] == [0.0, 2.0] and 100.0 in db2 and 101.5 in db2 and 102.0 not in db2   # the second marker shifts the bars
    analysis.grid_receive(conn, a, {"rb": items[a]["rb"], "anchor_bar": 3, "phrase_bars": 8, "agreement": 0.5})
    analysis.grid_receive(conn, b, {"rb": items[b]["rb"], "anchor_bar": 8, "phrase_bars": 8, "agreement": 0.5})
    sync.wait()
    sync.run_once(conn)
    xml = (tmp_path / "share" / "rekordbox.xml").read_text()
    assert 'Name="Marks from rekordbox: 2 of 2 songs"' in xml               # the export I dropped in, back
    one = xml[xml.index('Name="One"'):xml.index('Name="Two"')]
    assert '<TEMPO Inizio="0.048" Bpm="120.00" Metro="4/4" Battito="2"/>' in one
    assert 'Num="0"' not in one                                             # my hot cues aren't written
    mem = re.findall(r'Name="([^"]*)" Type="0" Start="([\d.]+)" Num="-1"', one)
    # On my hot cue A's 8-bar spacing (bar 48 at 97.548: phrases on bars 0, 8 …), not the PC's bar 3: every 16 bars
    # = 32 s at 120 BPM, unnamed; the song's 99 bars leave no room for any counted back from its end (bar 96).
    assert mem == [("", f"{1.548 + 32 * k:.3f}") for k in range(1, 6)]
    two = xml[xml.index('Name="Two"'):]
    assert two.count("<TEMPO") == 2
    mem = re.findall(r'Name="([^"]*)" Type="0" Start="([\d.]+)" Num="-1"', two)
    # the PC's bar 8 (phrases on bars 0, 8 …); bars 16, 32, 48 before the shift at 100.548, 64 and 80 counted across it
    assert [t for _, t in mem] == ["32.048", "64.048", "96.048", "127.548", "159.548"]
    # A song swapped for another version: Rekordbox's grid no longer fits, so no marks until it's analysed again.
    m4a("c.m4a")
    with conn:
        conn.execute("UPDATE tracks SET file_path = 'library/c.m4a' WHERE id = ?", (a,))
    sync.run_once(conn)
    xml = (tmp_path / "share" / "rekordbox.xml").read_text()
    assert "<TEMPO" not in xml[xml.index('Name="One"'):xml.index('Name="Two"')]
    import xml.dom.minidom as md
    md.parseString(xml)


def js_load(conn, tid):
    import json as js
    return js.loads(conn.execute("SELECT rb_grid FROM tracks WHERE id = ?", (tid,)).fetchone()[0])


def test_sync_switch_through_the_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from music_hunter import web

    sync, conn, pid, track, m4a = _sync_setup(tmp_path, monkeypatch)
    m4a("a.m4a")
    track("A", "T", file="library/a.m4a")
    with TestClient(web.app) as client:
        assert client.get(f"/api/playlists/{pid}").json()["sync"] == {"on": False, "tracks": 1, "ready": 0, "laptop": None}
        assert client.put(f"/api/playlists/{pid}/sync", json={"on": True}).json()["on"] is True
        sync.wait()
        assert client.get(f"/api/playlists/{pid}").json()["sync"] == {"on": True, "tracks": 1, "ready": 1, "laptop": None}


def test_results_lines_stop_where_the_plays_run_out():
    from music_hunter import overview

    zs = [0.1 * i for i in range(30)] + [5.0]                 # a lone play far above the rest
    d = overview._curve(zs, [1, 2, 3] * 10 + [2])
    assert d["max"] == 5.0 and 5.0 in d["rug"]                # it still shows as a tick
    assert d["curve"][-1]["x"] < 4 and min(p["n"] for p in d["curve"]) >= 8
    assert overview._curve([0.1, 0.2], [1, 2])["curve"]       # too few everywhere: the whole line rather than none


def _picture(tmp_path, name, *args):
    import subprocess

    f = tmp_path / name
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=red:s=800x400",
                    "-frames:v", "1", *args, "-update", "1", str(f)], check=True)
    return f.read_bytes()


def test_a_playlist_takes_a_picture_of_my_own(lib, tmp_path):
    from fastapi.testclient import TestClient

    from music_hunter import web

    client = TestClient(web.app)
    pid = client.post("/api/playlists", json={"name": "Mine"}).json()["playlist_id"]
    assert client.get(f"/api/playlists/{pid}").json()["image"] is None

    first = client.post(f"/api/playlists/{pid}/cover", content=_picture(tmp_path, "a.png"))
    assert first.status_code == 200
    url = first.json()["image"]
    assert url.startswith(f"/cover/{pid}?v=")
    shown = client.get(url)
    assert shown.status_code == 200 and shown.content[:3] == b"\xff\xd8\xff"
    import subprocess
    import time

    size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", "-"],
                          input=shown.content, capture_output=True, check=True).stdout.decode().strip()
    assert size == "600,600"
    assert client.get("/api/playlists").json()[0]["image"] == url

    time.sleep(0.01)
    second = client.post(f"/api/playlists/{pid}/cover", content=_picture(tmp_path, "b.jpg")).json()["image"]
    assert second != url                                   # a new address, so nothing keeps showing the old picture

    assert client.post(f"/api/playlists/{pid}/cover", content=b"not a picture at all").status_code == 400
    assert client.post(f"/api/playlists/{pid}/cover", content=b"\xff\xd8\xff broken").status_code == 400
    assert client.get(f"/api/playlists/{pid}").json()["image"] == second



def test_similar_playlist(lib, monkeypatch):
    """Find similar (feedback #39): the track at 5 stars, the closest tracks of my playlists in To rate, closest on
    top, whatever their stars; other versions of the same song and fingerprint-less tracks left out."""
    import numpy as np

    conn, track, _ = lib
    monkeypatch.setitem(config.CONFIG["library"], "similar_count", 3)
    pid = library.create_playlist(conn, "pump")

    def fp(t, angle):
        v = np.zeros(8, np.float32)
        v[0], v[1] = np.cos(angle), np.sin(angle)
        conn.execute("INSERT INTO track_embeddings (track_id, model, dim, n_chunks, embedding) VALUES (?, 'm', 8, 1, ?)",
                     (t, db.to_blob(v)))

    me = track("Seed")
    near, near_low, mid, far = track("Near"), track("Near too"), track("Mid"), track("Far")
    version, bare = track("Seed (Extended Mix)"), track("No fingerprint")
    for t, a in [(me, 0), (near, .10), (near_low, .09), (mid, .5), (far, 1.4), (version, 0)]:
        fp(t, a)
    for t in (me, near, near_low, mid, far, version, bare):
        library.add_to_playlist(conn, pid, t)
    library.set_stars(conn, pid, near, 5)
    library.set_stars(conn, pid, near_low, 1)

    new = library.similar_playlist(conn, me)
    rows = library.playlist_tracks(conn, new)
    assert [(r["id"], r["status"]) for r in rows] == [(near_low, "added"), (near, "added"), (mid, "added"),
                                                       (me, "member")]
    assert rows[-1]["stars"] == 5
    assert library.list_playlists(conn)[-1]["name"] == "Seed"            # new playlists go last (#69: dragged order)


def test_folders_description_and_keeping_deleted(lib, monkeypatch):
    """Folders group playlists (one level; deleting one keeps its playlists); a description is saved and cleared;
    with deleted_days = 0 Recently deleted is never purged."""
    conn, track, _ = lib
    pid = library.create_playlist(conn, "d&b")
    fid = library.create_folder(conn, " Techno ")
    library.move_to_folder(conn, pid, fid)
    assert library.list_folders(conn) == [{"id": fid, "name": "Techno", "position": None, "tab": "playlists"}]
    assert library.list_playlists(conn)[0]["folder_id"] == fid
    with pytest.raises(ValueError):
        library.move_to_folder(conn, pid, fid + 99)
    library.rename_folder(conn, fid, "Rollers")
    library.delete_folder(conn, fid)
    assert library.list_folders(conn) == [] and library.list_playlists(conn)[0]["folder_id"] is None

    library.set_description(conn, pid, "  Rolling, minimal vocals ")
    assert library.list_playlists(conn)[0]["description"] == "Rolling, minimal vocals"
    library.set_description(conn, pid, "")
    assert library.list_playlists(conn)[0]["description"] is None

    t = track("Old")
    library.add_to_playlist(conn, pid, t)
    library.remove_from_playlist(conn, pid, t)
    conn.execute("UPDATE deleted_tracks SET deleted_at = '2020-01-01 00:00:00'")
    monkeypatch.setitem(config.CONFIG["library"], "deleted_days", 0)
    assert library.purge_deleted(conn) == 0 and library.deleted_tracks(conn, pid)
    monkeypatch.setitem(config.CONFIG["library"], "deleted_days", 30)
    assert library.purge_deleted(conn) == 1


def test_sound_order(lib):
    """Sort by sound: the chosen track first, then the rest by closeness; tracks without a fingerprint last."""
    import numpy as np

    conn, track, _ = lib
    pid = library.create_playlist(conn, "pump")
    ids = [track(t) for t in ("Me", "Far", "Near", "Bare")]
    for t, a in zip(ids[:3], (0, 1.2, 0.2)):
        v = np.zeros(4, np.float32); v[0], v[1] = np.cos(a), np.sin(a)
        conn.execute("INSERT INTO track_embeddings (track_id, model, dim, n_chunks, embedding) VALUES (?, 'm', 4, 1, ?)",
                     (t, db.to_blob(v)))
    for t in ids:
        library.add_to_playlist(conn, pid, t)
    me, far, near, bare = ids
    assert library.sound_order(conn, pid, me) == [me, near, far, bare]


def test_chosen_bpm_moves_the_playlist_tempo(lib):
    """Set to BPM with my own number: the playlist's tempo centres on it; its range takes in the 4–5 star songs near
    it (#136, 2026-11-25; was: the range's width moved to centre on it)."""
    from music_hunter import tempo

    conn, track, _ = lib
    pid = library.create_playlist(conn, "pump")
    for title, bpm in (("A", 140), ("B", 142), ("C", 150)):
        t = track(title)
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (bpm, t))
        library.add_to_playlist(conn, pid, t)
        library.set_stars(conn, pid, t, 5)
    auto = tempo.playlist_tempo(conn, pid)
    assert auto["center"] == 142 and auto["lo"] == 140 and auto["hi"] == 150
    tempo.save(conn, tempo.playlist_key(pid), True, 139)
    moved = tempo.playlist_tempo(conn, pid)
    assert (moved["center"], moved["lo"], moved["hi"]) == (139, 139, 142)         # 150 is over 6% off
    tempo.save(conn, tempo.playlist_key(pid), True, 130)
    moved = tempo.playlist_tempo(conn, pid)
    assert (moved["center"], moved["lo"], moved["hi"]) == (130, 130, 130)         # nothing near it
    assert tempo.playlist_settings(conn, pid)["auto"] == 142
    tempo.save(conn, tempo.playlist_key(pid), True, None)              # Auto: back to the stars' median
    assert tempo.playlist_tempo(conn, pid)["center"] == 142


def test_home_order(lib):
    """Folders and playlists share one order on the home page (a folder can sit below the playlists)."""
    conn, _, _ = lib
    a, b = library.create_playlist(conn, "a"), library.create_playlist(conn, "b")
    fid = library.create_folder(conn, "f")
    library.order_home(conn, [{"kind": "playlist", "id": b}, {"kind": "playlist", "id": a}, {"kind": "folder", "id": fid}])
    assert [p["id"] for p in library.list_playlists(conn)] == [b, a]
    assert library.list_folders(conn)[0]["position"] == 2


def test_similar_playlist_keeps_to_the_tempo(lib):
    """Find similar: only songs within [library] similar_bpm_tolerance of the song's tempo (a 2:3 reading counts as
    the tempo it really is)."""
    import numpy as np

    conn, track, _ = lib
    pid = library.create_playlist(conn, "mixed")
    v = np.zeros(4, np.float32); v[0] = 1
    ids = {}
    for title, bpm in (("Seed", 140), ("Near", 142), ("Fast", 174), ("Misread", 93.6), ("Unknown", None)):
        t = ids[title] = track(title)
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (bpm, t))
        conn.execute("INSERT INTO track_embeddings (track_id, model, dim, n_chunks, embedding) VALUES (?, 'm', 4, 1, ?)",
                     (t, db.to_blob(v)))
        library.add_to_playlist(conn, pid, t)
    new = library.similar_playlist(conn, ids["Seed"])
    got = {r["title"] for r in library.playlist_tracks(conn, new)}
    assert got == {"Seed", "Near", "Misread"}


def test_merge_into(lib):
    """Merging: the source's songs join the target with their stars and To rate status; a song in both keeps the
    higher stars."""
    conn, track, _ = lib
    a, b = library.create_playlist(conn, "a"), library.create_playlist(conn, "b")
    both, only_a, new_a = track("Both"), track("OnlyA"), track("NewA")
    for t in (both, only_a):
        library.add_to_playlist(conn, a, t)
    library.add_to_playlist(conn, a, new_a, status="added")
    library.add_to_playlist(conn, b, both)
    library.set_stars(conn, a, both, 5)
    library.set_stars(conn, b, both, 2)
    library.set_stars(conn, a, only_a, 3)
    assert library.merge_into(conn, a, b) == 2
    rows = {t["title"]: (t["stars"], t["status"]) for t in library.playlist_tracks(conn, b)}
    assert rows == {"Both": (5, "member"), "OnlyA": (3, "member"), "NewA": (None, "added")}
    with pytest.raises(ValueError):
        library.merge_into(conn, a, a)


def test_folder_songs_are_not_offered_again(lib):
    """Feedback #50: a song another playlist in the same folder already has isn't offered by this one's Find music;
    the built-in Playlists section (no folder) doesn't count."""
    from music_hunter import find

    conn, track, _ = lib
    a, b = library.create_playlist(conn, "A"), library.create_playlist(conn, "B")
    t = track("Work Tha Floor", "6 SENSE")
    library.add_to_playlist(conn, b, t)
    assert find.folder_offs(conn, a) == (set(), [])                  # neither is in a folder
    fid = library.create_folder(conn, "style set")
    library.move_to_folder(conn, a, fid)
    library.move_to_folder(conn, b, fid)
    vids, songs = find.folder_offs(conn, a)
    assert len(songs) == 1 and find.folder_offs(conn, b) == (set(), [])   # B's own songs come from playlist_songs
    library.remove_from_playlist(conn, b, t)
    assert find.folder_offs(conn, a) == (set(), [])


def test_one_recording_twice_is_merged(lib):
    """2026-11-12: a song swapped for its extended mix became the same video as another library entry, and Find
    similar then picked both. Entries sharing a video are merged into one; playlists keep the higher stars."""
    conn, track, _ = lib
    a, b = track("At Night", "Upper90"), track("At Night (Extended Version)", "Upper90, Baron Von Trax")
    with conn:
        conn.execute("UPDATE tracks SET video_id = 'xpo' WHERE id IN (?, ?)", (a, b))
    p1, p2 = library.create_playlist(conn, "pump"), library.create_playlist(conn, "CAVE")
    library.add_to_playlist(conn, p1, a); library.set_stars(conn, p1, a, 4)
    library.add_to_playlist(conn, p2, a); library.add_to_playlist(conn, p2, b); library.set_stars(conn, p2, b, 2)
    assert library.merge_duplicates(conn) == 1
    rows = conn.execute("SELECT playlist_id, track_id, stars FROM playlist_tracks ORDER BY playlist_id").fetchall()
    assert [tuple(r) for r in rows] == [(p1, b, 4), (p2, b, 2)]          # the extended name kept; one entry per playlist
    assert conn.execute("SELECT merged_into FROM tracks WHERE id = ?", (a,)).fetchone()[0] == b
    assert library.merge_duplicates(conn) == 0


def test_sync_playlist_folder_plays_as_in_the_playlist_and_originals_at_the_top(tmp_path, monkeypatch):
    """2026-12-10: a synced playlist's folder holds each song as it plays there (stretched to Set to BPM while ticked,
    a song's own "Play at … BPM" included, and EQ'd), and Originals/<the same path>/ the originals; rekordbox.xml
    lists the playlist versions only. The old "<target> BPM" subfolder goes."""
    import json as js
    import subprocess

    from music_hunter import eq, tempo
    sync, conn, pid, track, m4a = _sync_setup(tmp_path, monkeypatch)
    m4a("a.m4a"); m4a("b.m4a")
    a = track("Art", "One", stars=5, file="library/a.m4a")
    b = track("Art", "Two", stars=4, file="library/b.m4a")
    with conn:
        conn.execute("UPDATE tracks SET duration_s = 1.0, bpm = 133.0 WHERE id = ?", (b,))
    # A list kept before 2026-12-10, with a Set to BPM subfolder: the subfolder goes, the plain copies stay.
    share = tmp_path / "share"
    folder, orig = share / "pump_ 140", share / "Originals" / "pump_ 140"
    (folder / "140 BPM").mkdir(parents=True)
    (folder / "140 BPM" / "Art - One.m4a").write_bytes(b"x")
    (sync._list_file(pid)).parent.mkdir(parents=True, exist_ok=True)
    sync._list_file(pid).write_text(js.dumps({"folder": "pump_ 140", "tracks": {},
        "bpm": {"name": "140 BPM", "tracks": {str(a): {"file": "Art - One.m4a"}}}}))
    db.set_setting(conn, sync.setting(pid), True)
    sync.run_once(conn)
    assert not (folder / "140 BPM").exists()
    assert sorted(f.name for f in folder.iterdir()) == sorted(f.name for f in orig.iterdir()) == ["Art - One.m4a", "Art - Two.m4a"]
    length = lambda f: float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                             "csv=p=0", str(f)], capture_output=True, text=True).stdout)
    assert abs(length(folder / "Art - Two.m4a") - length(orig / "Art - Two.m4a")) < 0.05    # not ticked: as it is

    tempo.save(conn, tempo.playlist_key(pid), True, 140.0, typed=True)
    writes, write = [], sync._write_xml
    monkeypatch.setattr(sync, "_write_xml", lambda lib, done: (writes.append([dict(t) for _, _, t, _ in done]),
                                                               write(lib, done)))
    sync.run_once(conn)
    # rekordbox.xml follows each copy as it's made, not only at the pass's end: the write after Two's render has it
    assert len(writes) == 3 and writes[1][0][str(b)]["rate"] == round(140 / 133, 5) != writes[0][0][str(b)].get("rate")
    monkeypatch.setattr(sync, "_write_xml", write)
    assert abs(length(folder / "Art - One.m4a") - length(orig / "Art - One.m4a")) < 0.05    # already at 140
    assert length(folder / "Art - Two.m4a") < length(orig / "Art - Two.m4a") * 0.97         # 133 → 140: shorter
    xml = (share / "rekordbox.xml").read_text()
    assert "Originals" not in xml and "BPM)" not in xml
    assert xml.count('AverageBpm="140.00"') == 2                                           # both play at 140
    assert sync.state(conn, pid)["ready"] == 2

    # A song's EQ: its playlist version is rendered again, the original stays as it was.
    before = (orig / "Art - One.m4a").stat().st_mtime_ns
    with conn:
        conn.execute("UPDATE tracks SET eq = ? WHERE id = ?", (eq.dump({"low": 6, "mid": 0, "high": -3}), a))
    assert sync.state(conn, pid)["ready"] == 1
    sync.run_once(conn)
    assert sync.state(conn, pid)["ready"] == 2
    kept = sync._load(pid)["tracks"][str(a)]
    assert kept["eq"] == "6_0_-3" and (orig / "Art - One.m4a").stat().st_mtime_ns == before

    # Unticked: back to plain copies; renamed / moved into a folder: both folders follow.
    tempo.save(conn, tempo.playlist_key(pid), False, None, typed=False)
    with conn:
        conn.execute("UPDATE tracks SET eq = NULL")
    sync.run_once(conn)
    assert abs(length(folder / "Art - Two.m4a") - length(orig / "Art - Two.m4a")) < 0.05
    library.rename_playlist(conn, pid, "pumped")
    sync.run_once(conn)
    assert (share / "pumped" / "Art - One.m4a").exists() and (share / "Originals" / "pumped" / "Art - One.m4a").exists()
    assert not folder.exists() and not orig.exists()
    library.remove_from_playlist(conn, pid, b)
    sync.run_once(conn)
    assert not (share / "Originals" / "pumped" / "Art - Two.m4a").exists()
