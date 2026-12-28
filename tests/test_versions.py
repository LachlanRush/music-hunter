"""The longest version of every song (extended.py, align.py, carry.py; thread #164) — no network."""

import json

import numpy as np
import pytest

import music_hunter.config as config
from music_hunter import align, analysis, carry, db, extended, library, mix, soundcloud
from music_hunter.extended import Version

from test_sets import FakeBackend, vec

V = lambda key, s, kbps=256, kind="official": Version(key, s, kbps, kind)


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(extended, "_SHIPPED", {})
    (tmp_path / "library").mkdir()
    return tmp_path, db.connect()


def keys(*a, **k):
    return [v.key for v in extended.choose(*a, **k)]


def test_the_rule():
    # more than 10 % and more than 30 s, down to 128, even over 256
    assert keys(200, 256, [V("a", 234, 128, "upload")]) == ["a"]
    assert keys(200, 256, [V("a", 229, 128, "upload")]) == []                 # +15 %, +29 s
    assert keys(400, 256, [V("a", 435, 128, "upload")]) == []                 # +35 s, +9 %
    assert keys(200, 256, [V("a", 224)]) == ["a"]                             # +24 s that costs nothing
    assert keys(200, 128, [V("a", 224, 128, "upload")]) == ["a"]
    assert keys(200, 256, [V("a", 300, 96, "soundcloud")]) == []              # under the floor
    # the same length: a better rate only
    assert keys(200, 128, [V("a", 201, 160, "soundcloud"), V("b", 200, 128, "upload")]) == ["a"]
    assert keys(200, 160, [V("a", 201)]) == ["a"] and keys(200, 256, [V("a", 201)]) == []
    # never a shorter one for its rate
    assert keys(309, 128, [V("a", 262)]) == [] and keys(202, 128, [V("a", 176)]) == []
    assert keys(309, 128, [V("a", 300)]) == ["a"]
    # the longest first; about as long as each other, the best rate, then an official one
    assert keys(200, 128, [V("a", 201), V("b", 330, 128, "upload"), V("c", 325, 160, "soundcloud"), V("d", 260)]) == ["c", "b", "d", "a"]
    # an upload far longer is a loop; an official one isn't
    assert keys(100, 128, [V("a", 370, 160, "soundcloud"), V("b", 370)]) == ["b"]
    # its rate not settled yet (its 256 kbps file is on its way): only longer ones
    assert keys(200, 0, [V("a", 201), V("b", 200, 160, "soundcloud"), V("c", 300, 128, "upload")]) == ["c"]
    # had before or refused, and already an extended mix by name
    assert keys(200, 256, [V("a", 300)], skip={"a"}) == []
    assert keys(300, 128, [V("a", 600), V("b", 301)], extended=True) == ["b"]


def test_the_search(monkeypatch):
    from music_hunter.sources import Item
    item = lambda a, t, s, v, kind="ATV": Item(a, t, s, v, kind=kind)

    class YT:
        search_songs = staticmethod(lambda q: [item("Alpha", "One", 200, "same"), item("Alpha", "One (Beta Remix)", 400, "remix"),
                                               item("Gamma", "One", 400, "cover")])
        search_videos = staticmethod(lambda q: [item("Alpha", "One", 390, "omv", "OMV"), item("Alpha", "One (Extended Mix)", 395, "ugc", "UGC"),
                                                item("Alpha", "One (Short Edit)", 150, "short", "UGC")])
    up = lambda key, title, s, by="Alpha": {"key": "soundcloud:" + key, "title": title, "uploader": by, "artists": [],
                                            "duration_s": s, "plays": 1}
    monkeypatch.setattr(soundcloud, "search", lambda q: [
        up("alpha/one", "One", 392), up("fan/one", "Alpha - One", 391, "fan"), up("fan/low", "Alpha - One", 393, "fan"),
        up("fan/drm", "Alpha - One", 394, "fan"), up("fan/mash", "Alpha - One x Two (Mashup)", 392, "fan"),
        up("fan/short", "Alpha - One", 30, "fan")])

    def details(key):
        if key.endswith("drm"):
            raise RuntimeError("DRM")
        return {"kbps": 96 if key.endswith("low") else 160}
    monkeypatch.setattr(soundcloud, "details", details)
    found = {v.key: v for v in extended.versions(YT, "Alpha", "One", 200)}
    assert {k: (v.kbps, v.kind, v.own) for k, v in found.items()} == {
        "same": (256, "official", False), "omv": (256, "official", False), "ugc": (128, "upload", False),
        "soundcloud:alpha/one": (160, "soundcloud", True), "soundcloud:fan/one": (160, "soundcloud", False)}


def song(root, conn, video, seconds=200, quality=2, artist="Alpha", title="One", sound=1):
    f = root / "library" / f"{video}.m4a"
    f.write_bytes(b"0" * 1000)
    res = FakeBackend(root, {video: [vec(sound)] * 3}).analyse(video)
    res.duration_s = seconds
    tid = library.store(conn, res, f, artist, title, "library", video_id=video, quality=quality)
    with conn:
        conn.execute("UPDATE tracks SET quality_tried_at = datetime('now') WHERE id = ?", (tid,))
    return tid


class Backend:
    """Downloads as the PC would: {key: (seconds, sound)}; anything else fails."""
    def __init__(self, root, has):
        self.root, self.has, self.calls = root, has, []

    def analyse(self, key, **kw):
        self.calls.append(key)
        if key not in self.has:
            raise analysis.DownloadFailed("gone")
        s, sound = self.has[key]
        r = FakeBackend(self.root, {key: [vec(sound)] * 3}).analyse(key)
        if key.startswith("soundcloud:"):
            m = r.file.with_suffix(".m4a")
            r.file.rename(m)
            m.write_bytes(b"0" * int(160 * 125 * s))
            r.file = m
        r.duration_s = s
        return r


def places(conn):
    """A set folder (Liked songs, a set of mine, a saved DJ set) and a playlist."""
    fid = library.create_folder(conn, "House", "sets")
    liked = library.folder_part(conn, fid, "liked")
    own = library.create_playlist(conn, "Peak")
    dj = library.create_playlist(conn, "DJ")
    with conn:
        conn.execute("UPDATE playlists SET kind = 'mix', folder_id = ?, locked = 1 WHERE id = ?", (fid, own))
        conn.execute("UPDATE playlists SET kind = 'set', folder_id = ? WHERE id = ?", (fid, dj))
    return liked, own, dj, library.create_playlist(conn, "mine")


def test_which_songs_and_swaps(scratch, monkeypatch):
    root, conn = scratch
    liked, own, dj, mine = places(conn)
    plain = song(root, conn, "plain", title="Plain")
    like = song(root, conn, "like", title="Like")
    in_set = song(root, conn, "inset", quality=None, title="In a DJ set")
    away = song(root, conn, "away", title="Away")
    for pid, tid in ((mine, plain), (liked, like), (dj, in_set), (own, away)):
        library.add_to_playlist(conn, pid, tid, "member")
    assert extended.due(conn) == [like, in_set, away, plain]                  # the set folders first, starred or not

    found = {like: [V("fake", 330, 128, "upload"), V("long", 320, 128, "upload")],
             in_set: [V("better", 201), V("soundcloud:x/y", 202, 160, "soundcloud")], away: [V("gone", 300)]}
    asked = []

    def versions(yt, artist, title, s):
        tid = conn.execute("SELECT id FROM tracks WHERE title = ?", (title,)).fetchone()[0]
        asked.append(tid)
        return found.get(tid, [])
    monkeypatch.setattr(extended, "versions", versions)
    monkeypatch.setitem(extended.CFG, "pause_seconds", 0)
    b = Backend(root, {"fake": (330, 5), "long": (320, 1)})
    monkeypatch.setattr(analysis, "backend", lambda: b)
    extended.run()
    t = lambda i: conn.execute("SELECT * FROM tracks WHERE id = ?", (i,)).fetchone()
    assert t(like)["video_id"] == "long" and t(like)["duration_s"] == 320     # the other recording refused by its sound
    assert json.loads(t(like)["versions_seen"]) == ["fake", "like"]
    assert t(in_set)["video_id"] == "inset"                                   # not starred: no better rate for it
    assert b.calls == ["fake", "long", "gone"]
    log = json.loads(conn.execute("SELECT data FROM events WHERE kind = 'versions_checked'").fetchone()[0])
    assert log == {"songs": 4, "longer": 1, "none": 2, "failed": 1, "sources": {"youtube upload": 1}}
    # asked once; the failed download again; a DJ set's song again once I star it and its rate is settled at 128
    with conn:
        conn.execute("UPDATE tracks SET quality = 1, quality_tried_at = datetime('now') WHERE id IN (?, ?)", (like, in_set))
    assert extended.due(conn) == [away]
    library.set_stars(conn, dj, in_set, 4)
    assert extended.due(conn) == [in_set, away]
    db.set_setting(conn, "youtube_signin", {"state": "signed_out"}, log=False)
    assert extended.due(conn) == [away]                                       # (256 may be there: my sign-in is out)
    extended.run(), extended.run()
    assert extended.due(conn) == []                                           # given up after 3 tries
    db.set_setting(conn, "youtube_signin", {"state": "ok"}, log=False)
    b.has.update({"soundcloud:x/y": (202, 1), "better": (201, 1)})
    extended.run()
    assert t(in_set)["video_id"] == "better" and t(in_set)["quality"] is None  # (the official one; its 256 file is next)


def test_what_the_script_found_is_used_once(scratch, monkeypatch):
    root, conn = scratch
    _, _, _, mine = places(conn)
    a, b = song(root, conn, "a", title="A"), song(root, conn, "b", title="B")
    for tid in (a, b):
        library.add_to_playlist(conn, mine, tid, "member")
    f = [{"key": "aa", "duration_s": 300, "kbps": 128, "kind": "upload", "own": False}]
    monkeypatch.setattr(extended, "_SHIPPED", {str(a): {"d": 200.4, "found": f}, str(b): {"d": 250, "found": f}})
    asked = []
    monkeypatch.setattr(extended, "versions", lambda yt, artist, title, s: asked.append(title) or [])
    monkeypatch.setattr(analysis, "backend", lambda: Backend(root, {"aa": (300, 1)}))
    assert extended.check(conn, a, lambda: None) == {"result": "longer", "source": "youtube upload", "asked": True} and asked == []
    assert extended.check(conn, b, lambda: None)["result"] == "none" and asked == ["B"]     # (another version since)
    extended.check(conn, a, lambda: None)
    assert asked == ["B", "A"]


# --- the beat grid and transitions ----------------------------------------------------------------------------------------

SR = align.SR
BPM = 120.0
BAR = 2.0


def music(bars: int, seed: int) -> np.ndarray:
    """Bars that all sound different: a kick on each beat, and notes and noise drawn per bar."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(bars * BAR * SR), dtype=np.float32)
    n = int(0.5 * SR)
    t = np.arange(n) / SR
    kick = np.sin(2 * np.pi * 55 * t) * np.exp(-t * 12)
    for i in range(bars * 4):
        x = 0.8 * kick
        for f in rng.uniform(150, 5000, 4):
            x = x + 0.12 * np.sin(2 * np.pi * f * t) * np.exp(-t * rng.uniform(1, 6))
        out[i * n:(i + 1) * n] = x + 0.02 * rng.normal(size=n) * np.exp(-t * 20)
    return out


def test_lining_up():
    body, intro, extra = music(40, 1), music(16, 2), music(8, 3)
    cut = int(20 * BAR * SR)
    new = np.concatenate([intro, body[:cut], extra, body[cut:], music(8, 4)])
    got = align.align(body, new * 0.6)
    assert len(got) == 2
    (a0, a1, o1), (b0, b1, o2) = got
    assert abs(o1 - 32) < 0.001 and abs(o2 - 48) < 0.001 and a0 < 1.1 and abs(a1 - 40) < 1.1 and abs(b0 - 40) < 1.1 and b1 > 78
    assert align.align(body, music(60, 9)) == []                              # another song
    from scipy.signal import resample_poly
    assert align.align(body, resample_poly(new, 100, 101).astype(np.float32)) == []     # 1 % faster: no single offset


def rb_grid(source, first=0.05, bpm=BPM, beat=1, phrase=None):
    return {"source": source, "duration": 80, "markers": [[first, bpm, beat]], "cues": [
        {"Type": "0", "Num": "0", "Start": "16.050"}], "shift": 0.05, "phrase": phrase}


def swapped(root, conn, monkeypatch, **cols):
    """A in a locked set between two others, with saved transitions both sides, swapped for its longer version."""
    _, own, _, _ = places(conn)
    x, a, y = (song(root, conn, v, 80, title=v.upper()) for v in ("x", "a", "y"))
    for tid in (x, a, y):
        with conn:
            conn.execute("INSERT INTO playlist_tracks (playlist_id, track_id, status) VALUES (?, ?, 'member')", (own, tid))
            conn.execute("UPDATE tracks SET grid = ?, grid_checked_at = datetime('now') WHERE id = ?",
                         (json.dumps({"v": analysis.GRID_VERSION, "bpm": BPM, "first_beat": 0.0, "drop": 16.0}), tid))
    with conn:
        for k, v in cols.items():
            conn.execute(f"UPDATE tracks SET {k} = ? WHERE id = ?", (json.dumps(v), a))
    mix.save(conn, x, a, 20, 4, 16)
    mix.save(conn, a, y, 22, 0, 16)
    old = conn.execute("SELECT file_path FROM tracks WHERE id = ?", (a,)).fetchone()[0]
    monkeypatch.setattr(extended, "versions", lambda *k: [V("soundcloud:l/ong", 144, 160, "soundcloud")])
    monkeypatch.setattr(analysis, "backend", lambda: Backend(root, {"soundcloud:l/ong": (144, 1)}))
    assert extended.check(conn, a, lambda: None)["result"] == "longer"
    return x, a, y, own, root / old


def trans(conn, a, b):
    r = conn.execute("SELECT a_out_bar, b_in_bar, bars FROM transitions WHERE a_track = ? AND b_track = ?", (a, b)).fetchone()
    return tuple(r) if r else None


NEW_GRID = {"v": analysis.GRID_VERSION, "bpm": BPM, "first_beat": 1.0, "drop": 33.0}     # (bar 1 two beats out)
MOVED = [[0.0, 40.0, 32.0], [40.0, 80.0, 48.0]]                                          # 16 bars of intro, 8 in the middle


def test_rekordbox_grid_and_transitions_carried(scratch, monkeypatch):
    root, conn = scratch
    x, a, y, own, old = swapped(root, conn, monkeypatch, rb_grid=rb_grid("library/a.m4a", phrase=16.05))
    assert old.exists() and extended.due(conn) == [x, y]                       # held; not looked for meanwhile
    assert mix.transition(conn, x, a)["reason"] == "grid"
    item = analysis.grid_claim(conn)
    assert item["track_id"] == a and item["old_audio"] == f"/api/worker/carry/{a}" and carry.old_file(conn, a) == old
    analysis.grid_receive(conn, a, NEW_GRID, MOVED)
    t = conn.execute("SELECT * FROM tracks WHERE id = ?", (a,)).fetchone()
    rb = json.loads(t["rb_grid"])
    assert rb["carried"] and rb["source"] == t["file_path"] and t["carry"] is None and not old.exists()
    g = mix.grid_of(t)
    assert g["source"] == "rekordbox" and np.allclose(np.diff(g["bars"]), BAR) and abs(g["bars"][0]) < 0.001
    assert g["anchor"] == 0 and g["phrase"] == "cues" and rb["cues"][0]["Start"] == f"{48 + rb['shift']:.3f}"
    # A came in at its 8 s, now at 40 s; it went out at 44 s, now 92 s
    assert trans(conn, x, a) == (20, 20, 16) and trans(conn, a, y) == (46, 0, 16)
    assert mix.transition(conn, a, y)["saved"] and mix.transition(conn, a, y)["a_out_s"] == pytest.approx(92, abs=0.01)
    assert analysis.grid_claim(conn) is None                                  # (done)
    # a later file of the same recording keeps it
    from music_hunter import rekordbox
    assert json.loads(rekordbox.for_new_file(conn, a, "library/other.m4a"))["source"] == "library/other.m4a"


def test_without_rekordbox(scratch, monkeypatch):
    """The bars I've heard the mix on, not the new file's own reading; a part it doesn't have goes back to automatic."""
    root, conn = scratch
    x, a, y, *_ = swapped(root, conn, monkeypatch)
    analysis.grid_receive(conn, a, NEW_GRID, [[0.0, 50.0, 32.0]])             # (its last 30 s aren't in the new one)
    g = mix.grid_of(conn.execute("SELECT * FROM tracks WHERE id = ?", (a,)).fetchone())
    assert g["source"] == "ours" and g["bars"][0] == 0 and g["bars"][16] == 32
    assert trans(conn, x, a) == (20, 20, 16) and trans(conn, a, y) is None
    assert not mix.transition(conn, a, y)["saved"]


def test_my_fix_carried_and_not_lined_up(scratch, monkeypatch):
    root, conn = scratch
    x, a, y, *_ = swapped(root, conn, monkeypatch, grid_fix={"beats": 1, "ms": 0})
    before = json.loads(conn.execute("SELECT carry FROM tracks WHERE id = ?", (a,)).fetchone()[0])["grid"]
    analysis.grid_receive(conn, a, NEW_GRID, MOVED)
    t = conn.execute("SELECT * FROM tracks WHERE id = ?", (a,)).fetchone()
    g = mix.grid_of(t)
    assert json.loads(t["grid_fix"])["bpm"] == BPM and g["bars"][0] == pytest.approx(before["bars"][0] % BAR, abs=0.002)


def test_not_lined_up(scratch, monkeypatch):
    root, conn = scratch
    x, a, y, _, old = swapped(root, conn, monkeypatch, rb_grid=rb_grid("library/a.m4a"))
    for _ in range(carry.TRIES):                                              # the PC never answers: asked again, then let go
        assert "old_audio" in analysis.grid_claim(conn)
        assert analysis.grid_claim(conn) is None
        with conn:
            conn.execute("UPDATE tracks SET grid_checked_at = datetime('now', '-20 minutes') WHERE id = ?", (a,))
    item = analysis.grid_claim(conn)
    assert item["track_id"] == a and "old_audio" not in item and not old.exists()
    analysis.grid_receive(conn, a, NEW_GRID)
    assert trans(conn, x, a) is None and mix.grid_of(mix._track(conn, a))["source"] == "ours"


def test_out_of_step():
    bar = 2.0
    assert carry.in_step([[0, 40, 32.0], [40, 80, 48.01]], bar) == [[0, 40, 32.0], [40, 80, 48.01]]
    assert carry.in_step([[0, 40, 32.0], [40, 80, 48.5]], bar) == []          # a beat added: the bars don't carry on
    assert carry.in_step([[0, 5, 31.0], [5, 80, 32.0]], bar) == [[5, 80, 32.0]]
