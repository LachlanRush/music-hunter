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
    # Add to… offers my sets too (thread #143), saying which are locked
    library.set_locked(conn, pid, True)
    assert {p["id"]: (p["kind"], p["has"], bool(p["locked"])) for p in library.track_playlists(conn, a)}[pid] \
        == ("mix", True, True)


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


def test_rekordbox_bars_counted_once_across_a_marker():
    """2026-12-20: a marker on a bar line (Rekordbox rounds Inizio to the ms) gave that bar twice, so every later bar
    was numbered one too high (Feel The Pressure, 69.392 s)."""
    from music_hunter.grid import rekordbox_downbeats
    p = 60 / 141.86
    bars = rekordbox_downbeats([[0.027, 141.86, 1], [round(0.027 + 164 * p, 3), 141.86, 1]], 100)
    assert np.allclose(np.diff(bars), 4 * p, atol=0.002)


def test_lead_in_from_the_m4a(tmp_path):
    """Rekordbox's times are the file's edit-list lead-in + 12 ms later than ours (2026-12-20)."""
    from music_hunter import rekordbox
    f = tmp_path / "x.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-ar", "44100", "-c:a", "aac", str(f)], check=True)
    assert rekordbox.lead_in(f) == pytest.approx(1024 / 44100 + 0.012, abs=1e-4)
    (tmp_path / "y.m4a").write_bytes(b"not an mp4")
    assert rekordbox.lead_in(tmp_path / "y.m4a") is None


def test_rekordbox_export_of_a_sped_up_copy(scratch, monkeypatch):
    """2026-12-20: the Untitled set's laptop copies are sped up to 142; the export's grid and cues are put back into
    the original's time, my cues give the 8-bar spacing, the song's tempo becomes the grid's, and rekordbox.xml writes
    the grid and the 8-bar marks back in the copy's time. An export of a copy made exactly for 142 but read at
    another tempo is of the copy before it, and is left."""
    from music_hunter import rekordbox
    root, conn = scratch
    sid = song(conn, "orig", bpm=135.07, grid=False)
    rate = 1.05185
    share = root / "share"
    (share / "Set").mkdir(parents=True)
    (share / "Set" / "x.m4a").write_bytes(b"x" * 100)
    monkeypatch.setitem(config.CONFIG["sync"], "folder", str(share))
    (root / "data" / "sync").mkdir(parents=True)
    state = {"v": 2, "folder": "Set", "tracks": {str(sid): {"file": "x.m4a", "source": "library/orig.webm", "rate": rate,
                                                           "bpm": 142.0, "size": 100, "exact": True}}}
    (root / "data" / "sync" / "1.json").write_text(json.dumps(state))
    monkeypatch.setattr(rekordbox, "lead_in", lambda f: 0.0352 if "share" in str(f) else 0.0483)
    loc = "file://localhost/C:/Users/lachl/Music/Songs/Playlists/Set/x.m4a"
    b = 60 / 142.0
    hot = [0.0352 + (16 + 8 * k) * 4 * b for k in range(4)]             # E–H on bars 17, 25, 33, 41 of the copy
    xml = (f'<DJ_PLAYLISTS><COLLECTION><TRACK Size="1" TotalTime="290" Location="{loc}">'
           '<TEMPO Inizio="0.035" Bpm="{}" Metro="4/4" Battito="1"/>'
           + "".join(f'<POSITION_MARK Name="" Type="0" Start="{t:.3f}" Num="{4 + k}"/>' for k, t in enumerate(hot))
           + '</TRACK></COLLECTION></DJ_PLAYLISTS>')
    f = root / "e.xml"
    f.write_text(xml.format("141.88"))
    assert rekordbox.import_file(conn, f)["stale"] == 1                  # Rekordbox's grid for the copy before
    f.write_text(xml.format("142.00"))
    assert rekordbox.import_file(conn, f) == {"songs": 1, "new_grids": 1, "stale": 0}
    rb = json.loads(conn.execute("SELECT rb_grid FROM tracks WHERE id = ?", (sid,)).fetchone()[0])
    assert rb["markers"] == [[pytest.approx(0.0483 - 0.0002 * rate, abs=1e-3), 135.0, 1]]   # 142 / 1.05185
    assert rb["shift"] == 0.0483 and rb["duration"] == pytest.approx(290 * rate)
    assert rb["phrase"] == pytest.approx(rb["markers"][0][0], abs=1e-3)  # bars 17, 25 … : phrases from bar 1
    t = mix._track(conn, sid)
    assert t["bpm"] == 135.0                                             # the song's tempo is its grid's
    g = mix.grid_of(t)
    assert g["source"] == "rekordbox" and g["anchor"] == 0 and g["bpm"] == 135.0
    out = rekordbox.marks(rb, g, 300.0, rate, 0.0352)
    assert '<TEMPO Inizio="0.035" Bpm="142.00"' in out and 'Num="4"' not in out
    import re
    starts = [float(x) for x in re.findall(r'Start="([\d.]+)"', out)]
    assert starts[:3] == pytest.approx([0.035 + 64 * b * k for k in (1, 2, 3)], abs=0.002)  # every 16 bars, the copy's time


def test_rekordbox_marks_from_both_ends():
    """Memory cues every 16 bars, 5 from the first phrase line and 5 back from the last before the music ends, neither
    of those marked (2026-12-20, my choice: Rekordbox keeps 10)."""
    from music_hunter import rekordbox
    g = {"bpm": 120.0, "bars": [1.0 + 2.0 * i for i in range(300)], "anchor": 3}   # phrases on bars 3, 11 …
    # 200 whole bars (to 401 s): the last phrase line before the end is bar 195
    assert rekordbox.ends(g, 402.0) == [19, 35, 51, 67, 83, 115, 131, 147, 163, 179]
    # 120 bars: those counted back that fall on or before the start's last (83) are left out
    assert rekordbox.ends(g, 242.0) == [19, 35, 51, 67, 83, 99]
    # a song shorter than 16 bars gets none
    assert rekordbox.ends({**g, "anchor": 0}, 30.0) == []


def _club(n_bars: int, fills: set, quiet: set = frozenset(), sr: int = 22050) -> np.ndarray:
    """A made-up club track at 120 BPM (a bar = 2 s): a kick on every beat and hats off the beat; a fill (snare-ish
    noise for the last two beats, no kick) in the bars in `fills`; the bars in `quiet` a soft pad only; then the last
    kick dying away and silence."""
    rng = np.random.default_rng(7)
    beat = sr // 2
    t = np.arange(beat) / sr
    kick = np.sin(2 * np.pi * 55 * t) * np.exp(-t / 0.12)
    hat = np.r_[np.zeros(beat // 2), rng.normal(0, 0.08, beat - beat // 2) * np.exp(-np.arange(beat - beat // 2) / 800)]
    snare = rng.normal(0, 0.4, beat) * np.exp(-t / 0.15)
    pad = 0.05 * np.sin(2 * np.pi * 440 * np.arange(4 * beat) / sr)
    out = []
    for b in range(n_bars):
        if b in quiet:
            out.append(pad)
            continue
        for k in range(4):
            out.append(snare + hat if b in fills and k >= 2 else kick + hat)
    out += [kick, np.zeros(4 * beat * 2)]
    return np.concatenate(out).astype(np.float32)


def test_end_line_on_the_ends_own_phrases():
    """2026-12-20: Can't Wait On You has 4 bars added mid-song, so its later phrases (fills, the end) sit 4 bars off
    those counted from the start: the end is found on its own phrases, and marks count back from there."""
    from music_hunter import grid
    beats = [2.0 * i for i in range(160)]
    # 12 phrases, a 4-bar break (96–99), 6 more phrases ending on bar 148
    fills = {b for b in range(7, 96, 8)} | {b for b in range(107, 148, 8)}
    y = _club(148, fills, quiet=set(range(96, 100)))
    assert grid.end_phrases(y, 22050, beats) == (148, 100)          # its phrases from the break's end
    # the same with 4 more bars after the last phrase (Trentino's tail): the end isn't on the phrases, so not taken
    assert grid.end_phrases(_club(152, fills, quiet=set(range(96, 100))), 22050, beats) is None
    # no bars added: the end found is on the start's phrases, all the way through
    assert grid.end_phrases(_club(144, {b for b in range(7, 144, 8)}), 22050, beats) == (144, None)


def test_marks_and_transition_follow_the_found_end(scratch, monkeypatch):
    """The end found (the grid's end_s and split_s: times, put on Rekordbox's bars) sets the marks counted back from
    the end and where an automatic transition's overlap ends; without one, the start's phrases go on to the end."""
    from music_hunter import rekordbox
    _, conn = scratch
    rb = {"markers": [[0.048, 120.0, 1]], "source": "library/x.webm", "shift": 0.048, "duration": 300.0}
    ours = {"v": analysis.GRID_VERSION, "rb": rekordbox.key(rb), "anchor_bar": 8, "phrase_bars": 8, "agreement": 0.5,
            "end_s": 264.0, "split_s": 200.0}                     # bars 132 and 100 (2 s a bar); 4 added in 96–99
    with conn:
        t = conn.execute("INSERT INTO tracks (artist, title, duration_s, bpm, file_path, origin, grid, rb_grid)"
                         " VALUES ('A', 'x', 300, 120, 'library/x.webm', 'library', ?, ?)",
                         (json.dumps(ours), json.dumps(rb))).lastrowid
    g = mix.grid_of(mix._track(conn, t))
    assert g["source"] == "rekordbox" and g["anchor"] == 0 and g["end"] == 132 and g["split"] == 100
    assert mix.music_end(g, 300.0) == 132                          # (the start's count would end on bar 144)
    # the start's count up to the added bars (bar 96 is one of them), the end's from 100
    assert rekordbox.ends(g, 300.0) == [16, 32, 48, 64, 80, 100, 116]
    assert rekordbox.ends({**g, "split": None}, 300.0) == [16, 32, 48, 64, 80, 84, 100, 116]
    assert mix.auto(g, 300.0, g, 16)["a_out_bar"] == 116
    assert mix.music_end({**g, "end": None}, 300.0) == 144
    assert rekordbox.ends({**g, "end": 144, "split": 8}, 300.0) == [16, 32, 48, 64, 80, 96, 112, 128]   # on the start's


def test_misread_grid_tempo_reset(scratch):
    """#164: our grid took Late Monday's 3:2 (130 -> 195); the song gets 130 back and its grid is worked out again."""
    _, conn = scratch
    bad = song(conn, "Late Monday", bpm=195.0)
    good = song(conn, "Blast", bpm=127.0)
    d_and_b = song(conn, "Roller", bpm=174.0)
    assert mix.true_bpm(conn, bad, resync=False) is None          # never stored from an out-of-range grid
    mix.true_bpms(conn)
    rows = {r["id"]: r for r in conn.execute("SELECT id, bpm, grid, grid_checked_at FROM tracks")}
    assert rows[bad]["bpm"] == pytest.approx(130.0) and rows[bad]["grid"] is None
    assert rows[good]["bpm"] == 127.0 and rows[good]["grid"] is not None
    assert rows[d_and_b]["bpm"] == 174.0 and rows[d_and_b]["grid"] is not None
