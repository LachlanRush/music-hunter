"""My own sets (§20.15): order, beat grids with my fix, automatic and saved transitions, the editor's data."""

import json
import subprocess

import numpy as np
import pytest

import music_hunter.config as config
from music_hunter import analysis, db, library, mix


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    return tmp_path, db.connect()


def song(conn, name, bpm=128.0, first=0.5, dur=300.0, drop=None, grid=True):
    g = {"v": analysis.GRID_VERSION, "bpm": bpm, "first_beat": first, "drop": drop if drop is not None else first,
         "phrase_bars": 8, "agreement": 0.5} if grid else None
    with conn:
        return conn.execute("INSERT INTO tracks (artist, title, duration_s, bpm, file_path, origin, grid)"
                            " VALUES ('A', ?, ?, ?, ?, 'library', ?)",
                            (name, dur, bpm, f"library/{name}.webm", json.dumps(g) if g else None)).lastrowid


def test_order_and_add(scratch):
    _, conn = scratch
    pid = library.create_mix(conn, "Friday")
    a, b, c = song(conn, "a"), song(conn, "b"), song(conn, "c")
    assert library.add_to_mix(conn, pid, a) and library.add_to_mix(conn, pid, b)
    assert not library.add_to_mix(conn, pid, a)                     # once per set
    library.add_to_mix(conn, pid, c, at=0)
    assert [t["id"] for t in library.playlist_tracks(conn, pid)] == [c, a, b]
    library.order_mix(conn, pid, [b, c])
    assert [t["id"] for t in library.playlist_tracks(conn, pid)] == [b, c, a]
    plain = library.create_playlist(conn, "pool")
    with pytest.raises(ValueError):
        library.add_to_mix(conn, plain, a)
    # Sets' folders are on the Sets tab: a set can't go in a playlist folder, nor a playlist in a sets folder.
    sf, pf = library.create_folder(conn, "warm-ups", "sets"), library.create_folder(conn, "styles")
    library.move_to_folder(conn, pid, sf)
    with pytest.raises(ValueError):
        library.move_to_folder(conn, pid, pf)
    with pytest.raises(ValueError):
        library.move_to_folder(conn, plain, sf)
    # Add to playlist… doesn't offer my sets
    assert pid not in [p["id"] for p in library.track_playlists(conn, a)]


def test_grid_and_fix(scratch):
    _, conn = scratch
    t = song(conn, "a", bpm=120, first=0.25, dur=100, drop=16.25)    # bar = 2 s; drop at bar 8
    row = mix._track(conn, t)
    g = mix.grid_of(row)
    assert g["source"] == "ours" and g["bars"][:3] == [0.25, 2.25, 4.25] and g["anchor"] == 0
    mix.set_fix(conn, t, 1, 0)                                      # bar 1 a beat later: 0.75; a bar before it
    g = mix.grid_of(mix._track(conn, t))
    assert g["bars"][:2] == [0.75, 2.75]
    mix.set_fix(conn, t, -1, 0)                                     # a beat earlier: -0.25 → the bar at 1.75 first
    g = mix.grid_of(mix._track(conn, t))
    assert g["bars"][0] == 0.0 or abs(g["bars"][0] - 1.75) < 1e-6
    mix.set_fix(conn, t, 0, 20)
    assert abs(mix.grid_of(mix._track(conn, t))["bars"][0] - 0.27) < 1e-6
    # A tap on a phrase's first beat: the nearest bar moves there and starts a phrase (here 0.9 s late, bar 9 → anchor 1)
    mix.set_fix(conn, t, 0, 0, tap=19.15)
    g = mix.grid_of(mix._track(conn, t))
    assert g["fix"]["tap"] == 19.15 and abs(g["bars"][0] - 1.15) < 1e-6 and abs(g["bars"][9] - 19.15) < 1e-6
    assert g["anchor"] == 1
    mix.set_fix(conn, t, 0, 0, tap=19.15, bpm=125)                  # and a tapped tempo: even bars through the tap
    g = mix.grid_of(mix._track(conn, t))
    assert g["bpm"] == 125 and g["fix"]["bpm"] == 125
    assert any(abs(b - 19.15) < 1e-6 for b in g["bars"]) and abs(g["bars"][1] - g["bars"][0] - 1.92) < 1e-6
    assert mix.song_grid(conn, t)["grid"]["bpm"] == 125
    mix.set_fix(conn, t, 0, 0)                                      # back to the grid as worked out
    assert mix.grid_of(mix._track(conn, t))["bars"][:2] == [0.25, 2.25]
    assert song(conn, "none", grid=False) and mix.grid_of(mix._track(conn, conn.execute(
        "SELECT max(id) FROM tracks").fetchone()[0])) is None


def test_auto_and_saved_transition(scratch):
    _, conn = scratch
    a = song(conn, "a", bpm=120, first=0.0, dur=200.5)     # 100 bars of 2 s
    b = song(conn, "b", bpm=125, first=0.3, dur=240)
    t = mix.transition(conn, a, b)
    # the overlap ends on A's last phrase line (bar 96: its music ends at 200 s), 16 bars long
    assert t["ok"] and not t["saved"] and t["bars"] == 16 and t["a_out_bar"] == 80 and t["b_in_bar"] == 0
    assert t["a_out_s"] == 160.0 and t["a_end_s"] == 192.0 and t["b_in_s"] == 0.3
    assert abs(t["b_end_s"] - (0.3 + 16 * 240 / 125)) < 1e-3
    saved = mix.save(conn, a, b, 70, 8, 24)
    assert saved["saved"] and (saved["a_out_bar"], saved["b_in_bar"], saved["bars"]) == (70, 8, 24)
    assert mix.save(conn, a, b, 95, 8, 16)["a_out_bar"] == 84       # can't run past A's end
    with pytest.raises(ValueError):
        mix.save(conn, a, b, 10, 0, 12)                            # 8, 16, 24 or 32
    mix.forget(conn, a, b)
    assert not mix.transition(conn, a, b)["saved"]
    nogrid = song(conn, "c", grid=False)
    assert mix.transition(conn, a, nogrid) == {"a": a, "b": nogrid, "ok": False, "reason": "grid"}


def test_api(scratch, monkeypatch):
    from fastapi.testclient import TestClient

    from music_hunter import web
    root, conn = scratch
    client = TestClient(web.app)
    pid = client.post("/api/mixes", json={"name": "Warm-up"}).json()["playlist_id"]
    a, b = song(conn, "a", bpm=120, first=0.0, dur=200.5), song(conn, "b", bpm=124, dur=220)
    assert client.post(f"/api/playlists/{pid}/mix-songs", json={"track_id": a}).json() == {"added": True}
    client.post(f"/api/playlists/{pid}/mix-songs", json={"track_id": b})
    p = client.get(f"/api/playlists/{pid}").json()
    assert p["kind"] == "mix" and [t["id"] for t in p["tracks"]] == [a, b]
    assert [(x["a"], x["b"], x["ok"]) for x in p["mix"]["transitions"]] == [(a, b, True)]
    assert client.post(f"/api/playlists/{pid}/find").status_code == 400          # no Find music for sets
    e = client.get(f"/api/mix/transition?a={a}&b={b}").json()
    assert e["a"]["grid"]["source"] == "ours" and e["transition"]["bars"] == 16
    r = client.put("/api/mix/transition", json={"a": a, "b": b, "a_out_bar": 60, "b_in_bar": 4, "bars": 8}).json()
    assert r["saved"] and r["a_out_bar"] == 60
    assert client.get(f"/api/playlists/{pid}").json()["mix"]["transitions"][0]["a_out_bar"] == 60
    assert not client.delete(f"/api/mix/transition?a={a}&b={b}").json()["saved"]
    assert client.put(f"/api/tracks/{a}/grid-fix", json={"beats": 9, "ms": 5}).json() == {"beats": 3, "ms": 5.0, "tap": None, "bpm": None}
    assert client.get(f"/api/tracks/{a}/grid").json()["grid"]["fix"]["beats"] == 3
    client.put(f"/api/playlists/{pid}/track-order", json={"ids": [b, a]})
    assert [t["id"] for t in client.get(f"/api/playlists/{pid}").json()["tracks"]] == [b, a]
    # set folders sit on Home beside playlist folders (#116: one list, the built-in Playlists only)
    fid = client.post("/api/folders", json={"name": "Mine", "tab": "sets"}).json()["folder_id"]
    folders = {f["id"]: f for f in client.get("/api/folders").json()}
    assert folders[fid]["tab"] == "sets" and folders[0]["builtin"] and -1 not in folders
    assert client.put(f"/api/playlists/{pid}/folder", json={"folder_id": fid}).status_code == 200
    assert client.put(f"/api/playlists/{pid}/folder", json={"folder_id": 0}).status_code == 200   # out to Playlists
    assert conn.execute("SELECT folder_id FROM playlists WHERE id = ?", (pid,)).fetchone()[0] is None
    client.put("/api/home-order", json={"items": [{"kind": "loose"}, {"kind": "folder", "id": fid}]})
    assert db.get_setting(conn, "home_loose_position") == 0


def test_peaks(scratch):
    root, conn = scratch
    f = root / "library" / "tone.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=3", "-af", "volume=0.5",
                    "-c:a", "libopus", str(f)], check=True)
    with conn:
        tid = conn.execute("INSERT INTO tracks (artist, title, file_path, origin) VALUES ('T', 'tone', 'library/tone.webm',"
                           " 'library')").lastrowid
    out = mix.peaks(tid)
    import base64
    p = np.frombuffer(base64.b64decode(out["peaks"]), dtype=np.uint8)
    assert out["per_s"] == 50 and 145 <= len(p) <= 152 and p[20:-20].min() > 200
    assert mix.peaks(tid) == out                                    # cached


def test_grid_claim_for_mix_songs(scratch):
    _, conn = scratch
    pid = library.create_mix(conn, "set")
    a = song(conn, "a", grid=False)
    other = song(conn, "b", grid=False)
    library.add_to_playlist(conn, library.create_playlist(conn, "pool"), other)
    library.add_to_mix(conn, pid, a)
    assert analysis.grids_waiting(conn)
    item = analysis.grid_claim(conn)
    assert item["track_id"] == a and "downbeats" not in item
    assert analysis.grid_claim(conn) is None          # (a plain playlist's songs: not with the phrase marks off)
    assert not analysis.grids_waiting(conn)
