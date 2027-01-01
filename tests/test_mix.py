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


def song(conn, name, bpm=128.0, first=0.5, dur=300.0, line=None, grid=True, **more):
    g = {"v": analysis.GRID_VERSION, "by": "rekordbox", "bpm": bpm, "markers": [[first, bpm, 1]],
         "line_s": line if line is not None else first, "agreement": 0.9, **more} if grid else None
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


def test_grid_and_my_marks(scratch):
    _, conn = scratch
    t = song(conn, "a", bpm=120, first=0.25, dur=100, line=2.25)     # bar = 2 s; the PC found bar 1 (of 0 …) starts an 8
    g = mix.grid_of(mix._track(conn, t))
    assert g["source"] == "rekordbox" and g["bars"][:3] == [0.25, 2.25, 4.25] and g["eights"] == [1, 9, 17, 25, 33, 41, 49]
    # One mark, a little late: the nearest bar starts an 8, all through the song; the bars themselves don't move.
    got = mix.set_marks(conn, t, [18.6])
    assert got["grid"]["marks"] == [9] and got["grid"]["eights"][:3] == [1, 9, 17] and got["auto"][:2] == [1, 9]
    got = mix.set_marks(conn, t, [20.4])["grid"]
    assert got["marks"] == [10] and got["eights"] == [2, 10, 18, 26, 34, 42] and got["bars"][:2] == [0.25, 2.25]
    # Another later, off that count (bars added mid-song): it counts from there on; one on the count changes nothing.
    got = mix.set_marks(conn, t, [20.4, 72.3])["grid"]
    assert got["marks"] == [10, 36] and got["eights"] == [2, 10, 18, 26, 34, 36, 44]
    assert mix.set_marks(conn, t, [20.4, 68.3])["grid"]["eights"] == [2, 10, 18, 26, 34, 42]
    got = mix.set_marks(conn, t, [])                                 # none: back to those found
    assert got["grid"]["marks"] == [] and got["grid"]["eights"] == got["auto"]
    # A song that doesn't start on a bar's first beat: the bar before it counts if its start is in the song.
    late = song(conn, "late", bpm=120, dur=60, markers=[[0.2, 120, 3]])     # beat 3 at 0.2: bars at 1.2, 3.2 …
    assert mix.grid_of(mix._track(conn, late))["bars"][:2] == [1.2, 3.2]
    assert song(conn, "none", grid=False) and mix.grid_of(mix._track(conn, conn.execute(
        "SELECT max(id) FROM tracks").fetchone()[0])) is None
    with pytest.raises(ValueError):
        mix.set_marks(conn, 999, [1.0])
    # A grid from before 2026-12-31 is used until the PC has done it again.
    with conn:
        conn.execute("UPDATE tracks SET grid = ? WHERE id = ?",
                     (json.dumps({"v": 8, "bpm": 120, "first_beat": 0.5, "drop": 16.5}), t))
    g = mix.grid_of(mix._track(conn, t))
    assert g["source"] == "ours" and g["bars"][0] == 0.5 and g["eights"][:2] == [0, 8]


def test_auto_and_saved_transition(scratch):
    _, conn = scratch
    a = song(conn, "a", bpm=120, first=0.0, dur=200.5)     # 100 bars of 2 s
    b = song(conn, "b", bpm=125, first=0.3, dur=240)
    t = mix.transition(conn, a, b)
    # the overlap ends on A's last phrase line (bar 96: its music ends at 200 s), 16 bars long
    assert t["ok"] and not t["saved"] and t["bars"] == 16 and t["a_out_bar"] == 80 and t["b_in_bar"] == 0
    assert t["a_out_s"] == 160.0 and t["a_end_s"] == 192.0 and t["b_in_s"] == 0.3
    assert abs(t["b_end_s"] - (0.3 + 16 * 240 / 125)) < 1e-3
    saved = mix.save(conn, a, b, 20, 8, 64)
    assert saved["saved"] and (saved["a_out_bar"], saved["b_in_bar"], saved["bars"]) == (20, 8, 64)
    assert saved["a_end_s"] - saved["a_out_s"] == 128.0
    old = mix.save(conn, a, b, 70, 8, 24)                          # no longer offered, but one saved before plays as saved
    assert (old["a_out_bar"], old["bars"]) == (70, 24) and mix.editor(conn, a, b)["lengths"] == [16, 32, 64]
    assert mix.save(conn, a, b, 95, 8, 16)["a_out_bar"] == 84       # can't run past A's end
    with pytest.raises(ValueError):
        mix.save(conn, a, b, 10, 0, 12)                            # 16, 32 or 64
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
    assert p["mix"]["preview_bars"] == 4 and p["mix"]["swap"] == {"in_level": 0.5, "bass_hz": 110, "bass_cut_db": -32,
                                                                       "out_from": 0.75, "sweep_from_hz": 30, "sweep_to_hz": 1500,
                                                                       "sweep_q": 2.5}
    assert client.post(f"/api/playlists/{pid}/find").status_code == 400          # no Find music for sets
    e = client.get(f"/api/mix/transition?a={a}&b={b}").json()
    assert e["a"]["grid"]["source"] == "rekordbox" and e["transition"]["bars"] == 16
    r = client.put("/api/mix/transition", json={"a": a, "b": b, "a_out_bar": 60, "b_in_bar": 4, "bars": 8}).json()
    assert r["saved"] and r["a_out_bar"] == 60
    assert client.get(f"/api/playlists/{pid}").json()["mix"]["transitions"][0]["a_out_bar"] == 60
    assert not client.delete(f"/api/mix/transition?a={a}&b={b}").json()["saved"]
    assert client.put(f"/api/tracks/{a}/eights", json={"at": [6.2]}).json()["grid"]["eights"][:2] == [3, 11]
    assert client.get(f"/api/tracks/{a}/grid").json()["grid"]["marks"] == [3]
    assert client.get(f"/api/mix/transition?a={b}&b={a}").json()["transition"]["b_in_bar"] == 3     # comes in on my mark
    assert client.put("/api/tracks/999/eights", json={"at": [1]}).status_code == 404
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


def test_grid_claim(scratch):
    """Every playlist song gets its beat grid, songs in my own sets first; ours, standing in, is tried again next day."""
    _, conn = scratch
    a = song(conn, "a", grid=False)
    other = song(conn, "b", grid=False)
    song(conn, "in no playlist", grid=False)
    library.add_to_playlist(conn, library.create_playlist(conn, "pool"), a)
    pid = library.create_mix(conn, "set")
    library.add_to_mix(conn, pid, other)
    assert analysis.grids_waiting(conn)
    assert analysis.grid_claim(conn)["track_id"] == other
    assert not analysis.grids_waiting(conn)
    assert analysis.grid_claim(conn)["track_id"] == a and analysis.grid_claim(conn) is None
    new = {"v": analysis.GRID_VERSION, "bpm": 141.0, "markers": [[0.1, 141.0, 1]], "line_s": 0.1}
    analysis.grid_receive(conn, a, {**new, "by": "rekordbox"})
    analysis.grid_receive(conn, other, {**new, "by": "ours", "why": "no beats"})
    assert conn.execute("SELECT bpm FROM tracks WHERE id = ?", (a,)).fetchone()[0] == 141.0      # its tempo too
    assert analysis.grid_claim(conn) is None
    with conn:
        conn.execute("UPDATE tracks SET grid_checked_at = datetime('now', '-25 hours')")
    assert analysis.grid_claim(conn)["track_id"] == other and analysis.grid_claim(conn) is None
    with conn:                                                       # an older version's: done again
        conn.execute("UPDATE tracks SET grid = json_set(grid, '$.v', 8) WHERE id = ?", (a,))
    assert analysis.grid_claim(conn)["track_id"] == a


def test_clean_slate_once(scratch):
    """2026-12-31: my old fixes, saved transitions and the grids from Rekordbox's exports go, once."""
    _, conn = scratch
    pid = library.create_mix(conn, "set")
    a, b = song(conn, "a"), song(conn, "b")
    for t in (a, b):
        library.add_to_mix(conn, pid, t)
    mix.save(conn, a, b, 20, 0, 16)
    with conn:
        conn.execute("UPDATE tracks SET grid = json_set(grid, '$.v', 8), grid_fix = '{\"tap\": 3.0}', rb_grid = '{}',"
                     " grid_checked_at = datetime('now')")
    mix.clean_slate(conn)
    assert conn.execute("SELECT count(*) FROM transitions").fetchone()[0] == 0
    assert [tuple(r) for r in conn.execute("SELECT DISTINCT grid_fix, rb_grid, grid_checked_at FROM tracks")] == [(None, None, None)]
    assert mix.transition(conn, a, b)["ok"]                          # (still mixes, on the grid it has)
    mix.set_marks(conn, a, [4.5])
    mix.save(conn, a, b, 20, 0, 16)
    mix.clean_slate(conn)
    assert mix.transition(conn, a, b)["saved"] and mix.song_grid(conn, a)["grid"]["marks"]


def test_rekordbox_markers_from_its_beats():
    """One marker for a steady song (Rekordbox's beats are whole ms, up to 1 off the line), another where they leave it."""
    from music_hunter import rbgrid
    p = 60000 / 141
    beats = [[35.487 + k * p, k % 4 + 1, 14100] for k in range(700)]
    assert rbgrid.markers(beats) == [[35, 141.0, 1]]
    moved = beats[:101] + [[ms + 30, n, b] for ms, n, b in beats[101:]]
    got = rbgrid.markers(moved)
    assert len(got) == 2 and got[1][1:] == [141.0, 102 % 4]          # the 102nd beat: 2nd of its bar
    skipped = beats[:100] + [[ms, n % 4 + 1, b] for ms, n, b in beats[100:]]
    assert [m[2] for m in rbgrid.markers(skipped)] == [1, 2]


def test_the_eights_from_rekordboxs_phrases():
    from music_hunter import rbgrid
    bars = [0.1 + 2 * i for i in range(200)]
    at = lambda *i: [bars[k] for k in i]
    assert rbgrid.eight_line(bars, at(3, 11, 27, 43, 47, 59)) == (3, pytest.approx(5 / 6))
    # bars added mid-song move the later ones: only those before count
    assert rbgrid.eight_line(bars, at(0, 8, 24, 42, 50, 58, 66, 74), before=bars[34])[0] == 0
    assert rbgrid.eight_line(bars, at(0, 8)) is None and rbgrid.eight_line(bars, [1.1, 3.1, 5.1]) is None


def test_ours_stands_in(scratch, monkeypatch):
    """No tool, or a song it can't read: our own grid, with the reason."""
    from music_hunter import grid, rbgrid
    root, _ = scratch
    y = _club(96, {b for b in range(7, 96, 8)})
    monkeypatch.setattr(rbgrid, "HOME", root / "nothing")
    g = analysis.work_out_grid(root / "x.audio", y, 120.0)
    assert g["by"] == "ours" and "built" in g["why"] and g["bpm"] == pytest.approx(120, abs=0.05) and g["v"] == analysis.GRID_VERSION
    monkeypatch.setattr(rbgrid, "available", lambda: True)
    monkeypatch.setattr(rbgrid, "run", lambda f: {"bpm": 120.0, "markers": [[0.0, 120.0, 1]],
                                                 "phrases": [2.0 * b for b in (4, 12, 28, 44)]})
    g = analysis.work_out_grid(root / "x.audio", y, None)
    assert g["by"] == "rekordbox" and "why" not in g and g["line_s"] == 8.0
    G = mix.grid_of({"grid": json.dumps(g), "grid_fix": None, "duration_s": len(y) / grid.SR})
    assert G["eights"][:3] == [4, 12, 20]


def test_rekordbox_tool_on_real_audio(tmp_path):
    """The tool itself, where it's built (the PC): a made-up track at 120 BPM, as M4A and as the .webm YouTube gives, is
    put on the same beats in the player's time (an M4A's lead-in taken off)."""
    from music_hunter import rbgrid
    if not rbgrid.available():
        pytest.skip("rbgrid isn't built here")
    import soundfile
    soundfile.write(tmp_path / "x.wav", _club(48, {b for b in range(7, 48, 8)}, sr=44100), 44100)
    starts = []
    for name, codec in (("a.m4a", "aac"), ("b.webm", "libopus")):
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "x.wav"), "-c:a", codec, "-b:a", "160k",
                        str(tmp_path / name)], check=True)
        f = (tmp_path / name).rename(tmp_path / f"grid-{name[0]}.audio")      # (as the worker names it)
        got = rbgrid.run(f)
        assert got["bpm"] == pytest.approx(120, abs=0.02) and len(got["markers"]) == 1
        starts.append(got["markers"][0])
    assert starts[0][2] == starts[1][2] and starts[0][0] == pytest.approx(starts[1][0], abs=0.004)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["grid-a.audio", "grid-b.audio", "x.wav"]


def test_bars_counted_once_across_a_marker():
    """2026-12-20: a marker on a bar line (Rekordbox rounds Inizio to the ms) gave that bar twice, so every later bar
    was numbered one too high (Feel The Pressure, 69.392 s)."""
    from music_hunter.grid import downbeats
    p = 60 / 141.86
    bars = downbeats([[0.027, 141.86, 1], [round(0.027 + 164 * p, 3), 141.86, 1]], 100)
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


def test_rekordbox_marks_of_a_sped_up_copy():
    """rekordbox.xml writes a song's grid and cues in the time of its copy on the laptop, sped up to its set's tempo."""
    import re

    from music_hunter import rekordbox
    g = {"bpm": 135.0, "markers": [[0.05, 135.0, 1]], "bars": [0.05 + i * 240 / 135 for i in range(160)],
         "eights": list(range(0, 160, 8)), "end": None}
    rate = 142 / 135
    out = rekordbox.marks(g, 285.0, rate, 0.0352)
    assert f'<TEMPO Inizio="{0.05 / rate + 0.0352:.3f}" Bpm="142.00" Metro="4/4" Battito="1"/>' in out
    starts = [float(x) for x in re.findall(r'Start="([\d.]+)" Num="-1"', out)]
    assert starts[:3] == pytest.approx([0.05 / rate + 0.0352 + 64 * 60 / 142 * k for k in (1, 2, 3)], abs=0.002)


def test_rekordbox_cues_from_both_ends():
    """Memory cues every 16 bars, 5 from the first 8-bar line and 5 back from the last before the music ends, neither
    of those marked (2026-12-20, my choice: Rekordbox keeps 10)."""
    from music_hunter import rekordbox
    g = {"bpm": 120.0, "bars": [1.0 + 2.0 * i for i in range(300)], "eights": list(range(3, 300, 8)), "end": None}
    # 200 whole bars (to 401 s): the last 8-bar line before the end is bar 195
    short = lambda n: {**g, "bars": g["bars"][:n], "eights": [i for i in g["eights"] if i < n]}
    assert rekordbox.cues(short(200), 402.0) == [19, 35, 51, 67, 83, 115, 131, 147, 163, 179]
    # 120 bars: those counted back that fall on or before the start's last (83) are left out
    assert rekordbox.cues(short(120), 242.0) == [19, 35, 51, 67, 83, 99]
    # a song shorter than 16 bars gets none
    assert rekordbox.cues({**short(15), "eights": [0, 8]}, 30.0) == []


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


def test_cues_and_transition_follow_the_found_end(scratch):
    """The end found (end_s, split_s) sets the cues counted back from the end and where an automatic transition's overlap
    ends; my own marks win over it where they disagree."""
    from music_hunter import rekordbox
    _, conn = scratch
    # bars 132 and 100 (2 s a bar); 4 added in 96–99
    t = song(conn, "x", bpm=120, first=0.0, dur=300, end_s=264.0, split_s=200.0)
    g = mix.grid_of(mix._track(conn, t))
    assert g["eights"][:13] == [*range(0, 97, 8)] and g["eights"][13:15] == [100, 108] and g["end"] == 132
    assert mix.music_end(g, 300.0) == 132                          # (the start's count would end on bar 144)
    # the start's count up to the added bars (bar 96 is one of them), the end's from 100
    assert rekordbox.cues(g, 300.0) == [16, 32, 48, 64, 80, 100, 116]
    assert mix.auto(g, 300.0, g, 16)["a_out_bar"] == 116
    assert mix.music_end({**g, "end": None}, 300.0) == 148
    got = mix.set_marks(conn, t, [32.0])["grid"]                   # my mark: the same 8s all through
    assert got["eights"][-1] == 144 and got["end"] is None and mix.music_end(got, 300.0) == 144
    got = mix.set_marks(conn, t, [32.0, 216.0])["grid"]            # and from bar 108 as found: the end found holds
    assert got["end"] == 132 and got["eights"][12:16] == [96, 104, 108, 116]


def test_our_grid_out_of_range_is_not_a_tempo(scratch):
    """#164: our own grid took Late Monday's 3:2 (130 -> 195); Rekordbox's tempos (70–180) are taken as they are."""
    _, conn = scratch
    bad = song(conn, "Late Monday", bpm=195.0, by="ours")
    slow = song(conn, "What A Man", bpm=71.2)
    with conn:
        conn.execute("UPDATE tracks SET bpm = 130")
    mix.true_bpms(conn)
    assert dict(conn.execute("SELECT id, bpm FROM tracks").fetchall()) == {bad: 130, slow: 71.2}
