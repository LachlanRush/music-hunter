"""Set songs stay at YouTube's free ~130 kbps file until they matter (thread #91): starred in the set, added to a
real playlist, or the set synced to the laptop (which needs M4A). Then the PC fetches 256 kbps, and the extended-mix
check looks at them."""

import pytest

import music_hunter.config as config
from music_hunter import analysis, db, library


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / "library").mkdir()
    return db.connect_library()


def test_set_songs_wait_until_they_matter(lib):
    with lib:
        tid = lib.execute("INSERT INTO tracks (artist, title, origin, video_id, file_path)"
                          " VALUES ('A', 'B', 'library', 'vid00000001', 'library/A - B.webm')").lastrowid
    s = library.create_playlist(lib, "A set")
    with lib:
        lib.execute("UPDATE playlists SET kind = 'set' WHERE id = ?", (s,))
    library.add_to_playlist(lib, s, tid)
    assert analysis.quality_claim(lib) is None                       # only in a set: listened to in the set
    assert tid not in [r[0] for r in lib.execute("SELECT t.id FROM tracks t WHERE t.id IN " + db.KEEPERS)]

    library.set_stars(lib, s, tid, 4)                                 # rated in the set
    assert analysis.quality_claim(lib)["track_id"] == tid
    library.set_stars(lib, s, tid, None)
    with lib:
        lib.execute("UPDATE tracks SET quality_tried_at = NULL")
    assert analysis.quality_claim(lib) is None

    db.set_setting(lib, f"sync:{s}", True)                           # synced: the laptop needs the M4A
    assert analysis.quality_claim(lib)["track_id"] == tid
    db.set_setting(lib, f"sync:{s}", False)
    with lib:
        lib.execute("UPDATE tracks SET quality_tried_at = NULL")
    assert analysis.quality_claim(lib) is None

    mine = library.create_playlist(lib, "Mine")                       # added to a real playlist
    library.add_to_playlist(lib, mine, tid)
    assert analysis.quality_claim(lib)["track_id"] == tid
