"""Suggested sets downloaded for a preview (thread #100): the ones shown (and a couple more) are downloaded before I
listen, so they play in the app; Add keeps the file as the set's audio and its M4A follows; a dismissed or pushed-out
set loses its file; the sets deleted by #116 go back into the suggestions — no network."""

import json

import numpy as np
import pytest

import music_hunter.config as config
from music_hunter import analysis, db, library, set_suggest, sets
from music_hunter.config import CONFIG, resolve

from test_set_suggest import FOLDER, check_all, find_all, lines, setup_mine


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    (tmp_path / "cache").mkdir()
    conn = db.connect_library()
    set_suggest.forget()
    set_suggest._PREVIEWS.update(thread=None, current=None, again=False)
    yield conn
    set_suggest.forget()


class FakeBackend:
    """Downloads every set as a small file (and counts them)."""

    def __init__(self, root):
        self.root, self.done = root, []

    def analyse(self, video_id, bpm_prior=None, status=None):
        f = self.root / "cache" / f"{sets.file_key(video_id)}.webm"
        f.write_bytes(b"audio " + video_id.encode())
        self.done.append(video_id)
        emb = analysis.Embedding(np.ones(4, np.float32), np.ones((2, 4), np.float32), [(0, 30), (30, 60)])
        return analysis.Result(f, 3600.0, -9.0, -1.0, -5.0, emb, "test-model", bpm=128.0)


def suggest(lib, n, monkeypatch):
    """n suggestions that fit, checked and shown, best first (more of my songs first)."""
    find_all(monkeypatch)
    for i in range(n):
        vid = f"{i:02d}" + "p" * 9
        mine = lines(("X CLUB.", "At Night"), ("Clouds", "Cyan"))[: 2 if i == 0 else 1]
        with lib:
            lib.execute("INSERT INTO set_candidates (video_id, title, state) VALUES (?, ?, 'claimed')", (vid, vid))
        set_suggest.receive_read(lib, vid, {"title": f"Set {i}", "channel": "Ch", "duration": 3600, "source": "comment",
                                            "details": {}, "lines": mine + lines(*[(f"N{j}", f"T{j}") for j in range(8)])})
    check_all(lib)
    return [f"{i:02d}" + "p" * 9 for i in range(n)]


def test_shown_sets_are_downloaded_then_kept_on_add(lib, tmp_path, monkeypatch):
    setup_mine(lib)
    vids = suggest(lib, 8, monkeypatch)
    fake = FakeBackend(tmp_path)
    monkeypatch.setattr(analysis, "backend", lambda: fake)
    cfg = CONFIG["set_suggest"]
    wanted = set_suggest.wanted_previews(lib)
    assert wanted == vids[: cfg["shown"] + cfg["preview_extra"]]
    item = set_suggest.suggestions(lib, FOLDER["id"])["items"][0]
    assert item["preview"] == {"state": "waiting"}
    assert item["tl"][0] == {"s": 0.0, "a": "X CLUB.", "t": "At Night"}      # names the song playing in the bar
    while set_suggest.preview_one(lib):
        pass
    assert fake.done == wanted                                              # one each, in list order
    item = set_suggest.suggestions(lib, FOLDER["id"])["items"][0]
    pv = item["preview"]
    assert pv["state"] == "ready" and pv["duration_s"] == 3600.0 and pv["gain_db"] == -5.0
    t = lib.execute("SELECT * FROM tracks WHERE id = ?", (pv["track_id"],)).fetchone()
    assert t["origin"] == "set" and t["file_path"].startswith("library/sets/preview-") and t["bpm"] is None
    assert resolve(t["file_path"]).exists()

    # Add: the preview becomes the set's own audio; the set's job won't download it again; its M4A comes next
    pid = set_suggest.add(lib, vids[0], FOLDER["id"])
    s = lib.execute("SELECT track_id FROM sets WHERE playlist_id = ?", (pid,)).fetchone()
    assert s["track_id"] == pv["track_id"]
    t = lib.execute("SELECT file_path FROM tracks WHERE id = ?", (pv["track_id"],)).fetchone()
    assert t["file_path"] == f"library/sets/set-{pid}-{vids[0]}.webm" and resolve(t["file_path"]).exists()
    assert lib.execute("SELECT name FROM playlists WHERE id = ?", (pid,)).fetchone()[0] == "Set 0"
    assert lib.execute("SELECT preview_track_id FROM set_candidates WHERE video_id = ?", (vids[0],)).fetchone()[0] is None
    assert analysis.quality_claim(lib) == {"track_id": pv["track_id"], "video_id": vids[0]}
    assert analysis.quality_claim(lib) is None                              # once per sign-in, not every day
    analysis.quality_retry(lib)                                             # a new sign-in: tried again
    assert analysis.quality_claim(lib)["track_id"] == pv["track_id"]

    # the set's job: the audio is there, so only the songs are found and downloaded
    monkeypatch.setattr(sets, "read_info", lambda *a, **k: {"title": "Set 0", "channel": "Ch", "duration": 3600,
                                                            "thumbnail": None, "comments": [], "chapters": []})
    monkeypatch.setattr(sets, "sound_check", lambda conn, pid: None)
    fake.done.clear()
    sets.run(lib, pid)
    assert vids[0] not in fake.done and len(fake.done) == 10                 # the tracklist's songs (stand-in finds)
    assert lib.execute("SELECT track_id FROM sets WHERE playlist_id = ?", (pid,)).fetchone()[0] == pv["track_id"]

    # its M4A (streamed to a file) replaces the file
    m4a = tmp_path / "cache" / "q.part"
    m4a.write_bytes(b"m4a")
    assert analysis.quality_receive(lib, pv["track_id"], m4a, ".m4a", 1, -9.0, -1.0, -5.0, "format not offered")
    t = lib.execute("SELECT file_path, quality FROM tracks WHERE id = ?", (pv["track_id"],)).fetchone()
    assert t["file_path"] == f"library/sets/set-{pid}-{vids[0]}.m4a" and t["quality"] == 1
    assert not m4a.exists() and resolve(t["file_path"]).read_bytes() == b"m4a"


def test_dismissed_and_pushed_out_previews_go(lib, tmp_path, monkeypatch):
    setup_mine(lib)
    vids = suggest(lib, 8, monkeypatch)
    fake = FakeBackend(tmp_path)
    monkeypatch.setattr(analysis, "backend", lambda: fake)
    monkeypatch.setattr(set_suggest, "run_previews", lambda: None)
    while set_suggest.preview_one(lib):
        pass
    n = CONFIG["set_suggest"]["shown"] + CONFIG["set_suggest"]["preview_extra"]
    files = {v: lib.execute("SELECT t.file_path, t.id FROM set_candidates c JOIN tracks t ON t.id = c.preview_track_id"
                            " WHERE c.video_id = ?", (v,)).fetchone() for v in vids[:n]}
    set_suggest.dismiss(lib, vids[1])
    assert not resolve(files[vids[1]]["file_path"]).exists()
    assert lib.execute("SELECT 1 FROM tracks WHERE id = ?", (files[vids[1]]["id"],)).fetchone() is None
    assert lib.execute("SELECT count(*) FROM chunk_embeddings WHERE track_id = ?", (files[vids[1]]["id"],)).fetchone()[0] == 0
    assert set_suggest.preview_one(lib) and fake.done[-1] == vids[n]       # the next in line takes its place
    # one pushed out of the list (a better set arrived) loses its file at the next pass
    with lib:
        lib.execute("UPDATE set_candidates SET state = 'dismissed' WHERE video_id = ?", (vids[0],))
    db.set_setting(lib, f"findsets:{FOLDER['id']}", False)                  # (no folder started: nothing wanted)
    assert not set_suggest.preview_one(lib)
    assert lib.execute("SELECT count(*) FROM set_candidates WHERE preview_track_id IS NOT NULL").fetchone()[0] == 0
    assert not list((tmp_path / "library" / "sets").glob("preview-*"))


def test_failed_download_waits_then_retries(lib, tmp_path, monkeypatch):
    setup_mine(lib)
    vids = suggest(lib, 1, monkeypatch)

    class Failing:
        def analyse(self, video_id, **kw):
            raise analysis.DownloadFailed("Video unavailable")
    monkeypatch.setattr(analysis, "backend", lambda: Failing())
    assert set_suggest.preview_one(lib)
    pv = set_suggest.suggestions(lib, FOLDER["id"])["items"][0]["preview"]
    assert pv["state"] == "failed" and "unavailable" in pv["error"]
    assert not set_suggest.preview_one(lib)                                 # not again straight away
    with lib:
        lib.execute("UPDATE set_candidates SET preview_tried_at = datetime('now', '-2 days')")
    fake = FakeBackend(tmp_path)
    monkeypatch.setattr(analysis, "backend", lambda: fake)
    assert set_suggest.preview_one(lib) and fake.done == vids
    assert set_suggest.suggestions(lib, FOLDER["id"])["items"][0]["preview"]["state"] == "ready"


def test_removed_sets_go_back_into_the_suggestions(lib, monkeypatch):
    setup_mine(lib)
    vids = suggest(lib, 2, monkeypatch)
    monkeypatch.setattr(set_suggest, "run_previews", lambda: None)
    a = set_suggest.add(lib, vids[0])                                       # saved before set folders (no folder)
    b = set_suggest.add(lib, vids[1], FOLDER["id"])
    assert set_suggest.suggestions(lib, FOLDER["id"])["items"] == []
    with lib:                                                               # #116's removal (before this change)
        lib.execute("UPDATE set_candidates SET state = 'added'")
        lib.execute("DELETE FROM set_lines WHERE playlist_id = ?", (a,))
        lib.execute("DELETE FROM sets WHERE playlist_id = ?", (a,))
        lib.execute("DELETE FROM playlists WHERE id = ?", (a,))
    assert set_suggest.reenter_removed(lib) == 1
    assert [x["video_id"] for x in set_suggest.suggestions(lib, FOLDER["id"])["items"]] == [vids[0]]
    assert set_suggest.reenter_removed(lib) == 0                            # once
    sets.delete(lib, b)                                                     # deleting a saved set from now on: not back
    assert lib.execute("SELECT state FROM set_candidates WHERE video_id = ?", (vids[1],)).fetchone()[0] == "dismissed"
    ev = [json.loads(r[0]) for r in lib.execute("SELECT data FROM events WHERE kind = 'djsets_reentered'")]
    assert ev == [{"sets": 1}]
