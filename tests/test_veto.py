"""v4 veto and rotating pool (SPEC.md §17.2–17.4), on a temporary copy of a real pool."""

import json

import numpy as np

import music_hunter.config as config
from music_hunter import names, pool, ratings, veto


def test_robust_z_ignores_a_long_tail():
    x = np.array([0.80, 0.81, 0.82, 0.83, 0.84, 0.85, 0.30, 0.20])     # two tracks far out of the area
    z = veto.robust_z(x)
    assert z[-1] < -10 and abs(np.median(z)) < 1e-9                  # the tail doesn't stretch the scale


def test_veto_rotates_the_pool(conn):
    counts = veto.update(conn)
    assert counts["active"] and counts["analysed"] * 0.5 < counts["vetoed"] < counts["analysed"]   # gate at +1 SD
    assert counts["playable"] > 0
    rows = conn.execute("SELECT id, file_path, veto_state, veto FROM tracks WHERE origin = 'pool'").fetchall()
    vetoed = [r for r in rows if r["veto_state"] == "vetoed"]
    assert all(r["file_path"] is None for r in vetoed)                  # audio dropped…
    assert all(conn.execute("SELECT count(*) FROM track_embeddings WHERE track_id = ?", (r["id"],)).fetchone()[0]
               for r in vetoed)                                        # …fingerprint kept
    for r in vetoed:
        v = json.loads(r["veto"])
        assert v["z"] < -config.CONFIG["veto"]["cut_sd"] or v["rules"]["backstop"] or v["rules"]["tempo_band"]
    assert set(ratings.playable_ids(conn)).isdisjoint({r["id"] for r in vetoed})
    assert counts["playable"] == pool.unrated_pool_size(conn)


def test_two_lines_and_return(conn, monkeypatch):
    veto.update(conn)
    tid = next(r[0] for r in conn.execute("SELECT id, veto FROM tracks WHERE veto_state = 'vetoed'")
               if not json.loads(r[1])["rules"]["tempo_band"])                # not held by the tempo band
    z = json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (tid,)).fetchone()[0])["z"]
    # Between the lines a vetoed track stays vetoed (no flip-flopping)…
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -z - 0.01)       # return line just above the track
    monkeypatch.setitem(config.CONFIG["veto"], "backstop_sd", 99)
    veto.update(conn)
    assert conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (tid,)).fetchone()[0] == "vetoed"
    # …above the return line it becomes playable again, and needs its audio back.
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -z + 0.01)       # return line just below it
    counts = veto.update(conn)
    assert counts["returned"] >= 1
    assert conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (tid,)).fetchone()[0] == "playable"
    assert tid in pool.missing_audio(conn) and tid not in ratings.playable_ids(conn)


def test_statistics_are_anchored_to_everything_analysed(conn):
    """Playing the best tracks must not lower the line: played tracks stay in the statistics."""
    veto.update(conn)
    before = {r[0]: json.loads(r[1])["z"] for r in conn.execute("SELECT id, veto FROM tracks WHERE veto IS NOT NULL")}
    best = sorted(before, key=before.get, reverse=True)[:30]
    for tid in best:                                                   # play out the 30 best-scored tracks
        p = ratings.show(conn, track_id=tid)
        ratings.skip(conn, p)
    veto.update(conn)
    after = {r[0]: json.loads(r[1])["z"] for r in conn.execute("SELECT id, veto FROM tracks WHERE veto IS NOT NULL")}
    rest = [t for t in before if t not in best]
    assert max(abs(after[t] - before[t]) for t in rest) < 1e-9          # nothing moved


def test_settings_version_is_stable(conn, monkeypatch):
    a = veto.settings_version(conn)
    assert veto.settings_version(conn) == a
    monkeypatch.setitem(config.CONFIG["veto"], "cut_sd", 1.5)
    assert veto.settings_version(conn) != a


def test_tempo_band(conn):
    """A track more than tempo_margin_bpm outside the seeds' tempo range is vetoed whatever its score; a half / double /
    2:3 reading of a tempo inside it isn't; distance from the range is part of the score."""
    veto.update(conn)
    rows = {r["id"]: json.loads(r["veto"]) for r in conn.execute("SELECT id, veto FROM tracks WHERE veto IS NOT NULL")}
    t = next(iter(rows.values()))["tempo"]
    assert t["lo"] <= t["center"] <= t["hi"] and 120 < t["center"] < 160
    assert abs(veto.nearest_reading(t["center"] * 2 / 3, t["center"]) - t["center"]) < 1e-9
    margin = config.CONFIG["veto"]["tempo_margin_bpm"]
    tid = max(rows, key=lambda k: rows[k]["z"])                                      # the best-scored track…
    with conn:
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (t["lo"] - margin - 2, tid))   # …made too slow
    veto.update(conn)
    v = json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (tid,)).fetchone()[0])
    assert v["rules"]["tempo_band"] and v["tempo"]["outside_bpm"] == margin + 2
    played = tid in {r[0] for r in conn.execute("SELECT track_id FROM plays")}
    assert played or conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (tid,)).fetchone()[0] == "vetoed"
    with conn:
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (t["lo"] - margin + 2, tid))   # inside: scored down
    v = veto.compute(conn)[tid]
    assert not v["rules"]["tempo_band"] and v["raw"]["tempo"] == -(margin - 2)
    with conn:
        conn.execute("UPDATE tracks SET bpm = ? WHERE id = ?", (t["center"] / 2, tid))   # a half-tempo misread: fine
    assert veto.compute(conn)[tid]["raw"]["tempo"] == 0.0


def test_playlist_tempo_from_four_and_five_stars(tmp_path, monkeypatch):
    from music_hunter import db, library, tempo

    monkeypatch.setattr(config, "ROOT", tmp_path)
    lib = db.connect()
    pid = library.create_playlist(lib, "p")

    def add(bpm, stars):
        with lib:
            tid = lib.execute("INSERT INTO tracks (artist, title, duration_s, origin, bpm) VALUES ('a', 't', 200,"
                              " 'library', ?)", (bpm,)).lastrowid
        library.add_to_playlist(lib, pid, tid)
        library.set_stars(lib, pid, tid, stars)
        return tid
    for b in (138, 141, 142, 145):
        add(b, 5)
    add(120, 2)                                      # a 2-star track doesn't widen the range
    add(70.5, 4)                                     # a half-tempo reading of 141 counts as 141
    assert tempo.playlist_tempo(lib, pid) == {"center": 141.0, "lo": 138.0, "hi": 145.0}
    add(146.5, 4)                                    # the top end moves 1.5 BPM: kept steady
    assert tempo.playlist_tempo(lib, pid)["hi"] == 145.0
    add(148, 4)                                      # 3 BPM: updated
    assert tempo.playlist_tempo(lib, pid)["hi"] == 148.0


def test_grace_and_redownload_limit(conn, monkeypatch):
    """A playable track that falls below the gate keeps its audio for grace_ratings ratings, then loses it; a track
    whose audio was downloaded again max_redownloads times isn't brought back (unless it reaches the top band)."""
    veto.update(conn)
    tid = conn.execute("SELECT id FROM tracks WHERE veto_state = 'playable' AND file_path IS NOT NULL"
                       " AND id NOT IN (SELECT track_id FROM plays) LIMIT 1").fetchone()[0]
    z = json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (tid,)).fetchone()[0])["z"]
    monkeypatch.setitem(config.CONFIG["veto"], "cut_sd", -z - 0.01)            # gate just above it: it falls below
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -z - 0.5)
    veto.update(conn)
    row = lambda: conn.execute("SELECT veto_state, file_path, gate_since FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row()[0] == "vetoed" and row()[1] is not None                         # in grace: audio kept
    monkeypatch.setitem(config.CONFIG["veto"], "grace_ratings", 0)
    veto.update(conn)
    assert row()[1] is None                                                      # grace over: audio gone
    with conn:
        conn.execute("UPDATE tracks SET redownloads = 2 WHERE id = ?", (tid,))
    monkeypatch.setitem(config.CONFIG["veto"], "cut_sd", -z + 0.5)             # it's well above the gate again…
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -z + 0.4)
    monkeypatch.setitem(config.CONFIG["veto"], "redownload_exempt_sd", 99)
    veto.update(conn)
    assert row()[0] == "vetoed"                                                  # …but downloaded twice already
    monkeypatch.setitem(config.CONFIG["veto"], "redownload_exempt_sd", -99)    # top band: comes back regardless
    veto.update(conn)
    assert row()[0] == "playable" and tid in pool.missing_audio(conn)


def test_no_checks(conn):
    """2026-11-24: the 1-in-8 checks below the gate are off (the lanes are the other half of the picks), whatever
    rate a run drew earlier."""
    from music_hunter import db

    db.set_setting(conn, "control_rate", 0.5, log=False)
    assert not any(ratings.next_is_control(conn) for _ in range(500))


def test_closeness_follows_seed_stars(conn, monkeypatch):
    """Being close to a low-star seed counts less than being as close to a 5-star one."""
    veto.update(conn)
    seeds = [r[0] for r in conn.execute("SELECT id FROM tracks WHERE origin = 'original_reference'")]
    monkeypatch.setitem(config.CONFIG["veto"], "star_handicap_sd", 1.0)
    with conn:
        conn.execute(f"UPDATE tracks SET stars = 5 WHERE id IN ({','.join('?' * len(seeds))})", seeds)
    before = {t: v["raw"]["seed_closeness"] for t, v in veto.compute(conn).items()}
    with conn:
        conn.execute("UPDATE tracks SET stars = 1 WHERE id = ?", (seeds[0],))         # one seed drops to 1 star
    after = {t: v["raw"]["seed_closeness"] for t, v in veto.compute(conn).items()}
    assert all(after[t] <= before[t] + 1e-12 for t in before)                       # nobody gains…
    assert sum(after[t] < before[t] - 1e-9 for t in before) > 0                      # …tracks near it lose


def test_fill_draws_on_every_pull(conn):
    """A pull for one new seed mustn't leave the other seeds' shares to be filled from that seed's lists alone."""
    with conn:
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
        gen = conn.execute("INSERT INTO generations (stats) VALUES ('{}')").lastrowid
    seeds = {s for s, _ in pool.buckets(conn, gen)}
    assert len(seeds) > 1                                   # earlier pulls' leftovers, though this pull is empty


def test_surplus_over_a_seed_share_is_parked(conn, monkeypatch):
    monkeypatch.setitem(config.CONFIG["veto"], "cut_sd", 0.0)            # (a bigger pool: the gate at the median)
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -0.2)
    veto.update(conn)
    playable = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {veto.PLAYABLE}")]
    flood = conn.execute("SELECT min(seed_track_id) FROM suggestions").fetchone()[0]
    with conn:                                              # one seed's share holds most of the pool
        conn.executemany("UPDATE candidates SET pool_seed = ? WHERE track_id = ?",
                         [(flood, t) for t in playable[:len(playable) * 2 // 3]])
    owned = playable[:len(playable) * 2 // 3]
    parked = pool.park_surplus(conn)
    assert parked > 0
    rows = {r["id"]: r for r in conn.execute(
        f"SELECT id, veto_state, file_path, veto FROM tracks WHERE id IN ({','.join('?' * len(owned))})", owned)}
    kept = [t for t in owned if rows[t]["veto_state"] == "playable"]
    gone = [t for t in owned if rows[t]["veto_state"] == "surplus"]
    assert gone and len(gone) <= parked and all(rows[t]["file_path"] is None for t in gone)
    assert len(kept) < len(owned) / 3                                 # back near its share
    z = lambda t: json.loads(rows[t]["veto"])["z"]
    assert min(z(t) for t in kept) >= max(z(t) for t in gone)        # the best-scoring stay
    veto.update(conn)                                                 # the veto leaves them parked
    assert all(conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0] == "surplus"
               for t in gone)
    assert set(gone).isdisjoint(ratings.playable_ids(conn))
    assert pool.park_surplus(conn) == 0                               # nothing more to park


def test_full_pool_makes_room_for_a_short_seed(conn, monkeypatch):
    """A seed short of its share gets places from seeds over theirs when the pool is full (#67)."""
    monkeypatch.setitem(config.CONFIG["veto"], "cut_sd", 0.0)            # (a bigger pool: the gate at the median)
    monkeypatch.setitem(config.CONFIG["veto"], "return_sd", -0.2)
    veto.update(conn)
    playable = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {veto.PLAYABLE}")]
    seeds = [r[0] for r in conn.execute("SELECT DISTINCT seed_track_id FROM suggestions ORDER BY 1")]
    flood, short = seeds[0], seeds[-1]
    with conn:                                              # every playable track belongs to one seed
        conn.execute("UPDATE candidates SET pool_seed = ? WHERE track_id IS NOT NULL", (flood,))
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
    left = conn.execute("SELECT count(DISTINCT c.id) FROM candidates c JOIN suggestions g ON g.candidate_id = c.id"
                        " WHERE c.status = 'candidate' AND g.seed_track_id = ?", (short,)).fetchone()[0]
    assert left > 0
    monkeypatch.setitem(config.CONFIG["pool"], "target_size", len(playable))      # the pool is full
    monkeypatch.setitem(config.CONFIG["pool"], "surplus_factor", 100.0)           # (no ordinary surplus)
    targets = pool.seed_targets(conn, sorted(set(seeds)))
    parked = pool.park_surplus(conn)
    assert parked == config.CONFIG["pool"]["make_room_max"]          # every other seed is short: as many as allowed
    assert len(playable) - parked >= targets[flood]                   # never below its own share
    gone = [t for t in playable if conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0] == "surplus"]
    kept = [t for t in playable if t not in gone]
    z = lambda t: json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (t,)).fetchone()[0])["z"]
    assert min(z(t) for t in kept) >= max(z(t) for t in gone)        # the lowest-scoring make room


def test_no_room_for_a_seed_whose_finds_fail_the_veto(conn, monkeypatch):
    """A short seed whose analysed finds were nearly all vetoed doesn't get places (they'd only churn downloads)."""
    veto.update(conn)
    playable = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {veto.PLAYABLE}")]
    seeds = [r[0] for r in conn.execute("SELECT DISTINCT seed_track_id FROM suggestions ORDER BY 1")]
    with conn:
        conn.execute("UPDATE candidates SET pool_seed = ? WHERE track_id IS NOT NULL", (seeds[0],))
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
        for s in seeds[1:]:                                 # every other seed: 10 finds, all vetoed
            for i in range(10):
                tid = conn.execute("INSERT INTO tracks (origin, artist, title, video_id, veto_state)"
                                   " VALUES ('pool', 'x', ?, ?, 'vetoed')", (f"t{s}-{i}", f"v{s}-{i}")).lastrowid
                conn.execute("INSERT INTO candidates (generation, artist, title, song_title, song_artists,"
                             " is_extended, status, track_id, pool_seed) VALUES (1, 'x', 't', 't', '[]', 0, 'pool', ?, ?)",
                             (tid, s))
    monkeypatch.setitem(config.CONFIG["pool"], "target_size", len(playable))
    monkeypatch.setitem(config.CONFIG["pool"], "surplus_factor", 100.0)
    assert pool.park_surplus(conn) == 0


def test_set_bpm_ticked_stays_and_range_around_it(tmp_path, monkeypatch):
    """#136 (2026-11-25): ticked, Set to BPM keeps its number while stars change; unticked, a number I didn't type
    follows the playlist again. A set number's range takes in the 4–5 star songs near it, not those far off."""
    from fastapi.testclient import TestClient
    from music_hunter import db, library, tempo, web

    monkeypatch.setattr(config, "ROOT", tmp_path)
    lib = db.connect()
    pid = library.create_playlist(lib, "p")

    def add(bpm, stars):
        with lib:
            tid = lib.execute("INSERT INTO tracks (artist, title, duration_s, origin, bpm) VALUES ('a', 't', 200,"
                              " 'library', ?)", (bpm,)).lastrowid
        library.add_to_playlist(lib, pid, tid)
        library.set_stars(lib, pid, tid, stars)
    for b in (140, 141, 142):
        add(b, 5)
    client = TestClient(web.app)
    put = lambda body: client.put(f"/api/playlists/{pid}/tempo", json=body).json()   # noqa: E731
    assert put({"on": True})["target"] == 141                    # ticked: the playlist's tempo, locked
    for b in (128, 129, 130, 131):                                # slower songs starred: the median moves …
        add(b, 5)
    assert tempo.auto_tempo(lib, pid)["center"] < 135
    assert client.get(f"/api/playlists/{pid}").json()["tempo"]["target"] == 141      # … but not while ticked
    assert put({"on": False})["target"] < 135                    # unticked: follows the playlist again
    assert put({"bpm": 141.5})["target"] == 141.5                # typed: kept, ticked or not
    assert put({"on": True})["target"] == 141.5 and put({"on": False})["target"] == 141.5
    core = tempo.playlist_tempo(lib, pid)                         # 140–142 near it; 128–131 are over 6% off
    assert (core["lo"], core["hi"]) == (140.0, 142.0)


def _as_dj_songs(conn, track_ids):
    """Mark pool tracks as DJ set songs (thread #120), in this order."""
    seed = conn.execute("SELECT min(seed_track_id) FROM suggestions").fetchone()[0]
    gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
    cids = []
    with conn:
        for i, t in enumerate(track_ids, 1):
            cid = conn.execute("SELECT candidate_id FROM tracks WHERE id = ?", (t,)).fetchone()[0]
            conn.execute("INSERT INTO suggestions (generation, seed_track_id, source, rank, artist, title, video_id,"
                         " outcome, candidate_id) SELECT ?, ?, 'djsets', ?, artist, title, video_id, 'merged', ?"
                         " FROM tracks WHERE id = ?", (gen, seed, i, cid, t))
            cids.append(cid)
    from music_hunter import db
    db.set_setting(conn, "djsets_order", cids, log=False)
    return cids


def test_dj_set_songs_skip_the_cut_off(conn, monkeypatch):
    """Thread #120: DJ set songs skip the score cut-off, as many as their share of the places, in the sets' order;
    only the tempo band, the backstop and the loose sound floor drop them."""
    from music_hunter import djsets

    monkeypatch.setattr(djsets, "enabled", lambda conn=None: True)
    monkeypatch.setitem(config.CONFIG["djsets"], "share", 3 / config.CONFIG["pool"]["target_size"])   # 3 places
    monkeypatch.setattr(veto, "DJ_FLOOR", -1.0)                       # (every song passes the sound floor)
    veto.update(conn)
    low = [r[0] for r in conn.execute("SELECT id, veto FROM tracks WHERE veto_state = 'vetoed'"
                                      " AND id NOT IN (SELECT track_id FROM plays) ORDER BY id")
           if (lambda v: v["z"] < -config.CONFIG["veto"]["cut_sd"] and not (v["rules"]["backstop"]
                                                                           or v["rules"]["tempo_band"]))(json.loads(r[1]))][:6]
    assert len(low) == 6                                              # (below the gate's line, not held by a hard rule)
    _as_dj_songs(conn, low)
    veto.update(conn)
    state = lambda t: conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0]   # noqa: E731
    flag = lambda t: json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (t,)).fetchone()[0]).get("djsets")  # noqa
    # the first three, below the gate; the rest go through it as any song (a DJ set is one more source for them)
    assert [state(t) for t in low[:3]] == ["playable"] * 3 and [flag(t) for t in low] == [True] * 3 + [None] * 3
    assert all(t in pool.missing_audio(conn) for t in low[:3])
    after = [state(t) for t in low]
    veto.update(conn)
    assert [state(t) for t in low] == after                                  # stable
    monkeypatch.setattr(veto, "DJ_FLOOR", 2.0)                        # now none is close enough to a seed
    veto.update(conn)
    assert [state(t) for t in low[:3]] == ["vetoed"] * 3 or all(
        json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (t,)).fetchone()[0])["z"]
        > -config.CONFIG["veto"]["return_sd"] for t in low[:3] if state(t) == "playable")
    assert [flag(t) for t in low] == [None] * 6                              # no longer exempt
    assert all(json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (t,)).fetchone()[0])["rules"]
               ["sound_floor"] for t in low)


def test_dj_set_songs_get_their_share_of_a_full_pool(conn, monkeypatch):
    """Thread #120: while DJ set songs wait to be downloaded, the seeds share only the other places, and a full pool
    makes room for them (lowest-scoring first)."""
    from music_hunter import djsets

    monkeypatch.setattr(djsets, "enabled", lambda conn=None: True)
    veto.update(conn)
    playable = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {veto.PLAYABLE}")]
    monkeypatch.setitem(config.CONFIG["pool"], "target_size", len(playable))      # the pool is full
    monkeypatch.setitem(config.CONFIG["pool"], "surplus_factor", 100.0)           # (no ordinary surplus)
    monkeypatch.setitem(config.CONFIG["djsets"], "share", 0.25)
    seeds = sorted({r[0] for r in conn.execute("SELECT DISTINCT seed_track_id FROM suggestions")})
    before = sum(pool.seed_targets(conn, seeds).values())
    with conn:
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
    waiting = [r[0] for r in conn.execute("SELECT id FROM candidates WHERE status = 'candidate' AND track_id IS NULL"
                                          " ORDER BY id LIMIT 30")]
    assert len(waiting) == 30
    gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
    seed = seeds[0]
    with conn:
        for i, cid in enumerate(waiting, 1):
            conn.execute("INSERT INTO suggestions (generation, seed_track_id, source, rank, artist, title, outcome,"
                         " candidate_id) VALUES (?, ?, 'djsets', ?, 'a', 't', 'merged', ?)", (gen, seed, i, cid))
    from music_hunter import db
    db.set_setting(conn, "djsets_order", waiting, log=False)
    places = djsets.places(conn)
    assert djsets.short(conn) and djsets.untried(conn) == waiting
    assert sum(pool.seed_targets(conn, seeds).values()) == before - places
    parked = pool.park_surplus(conn)
    assert parked >= min(config.CONFIG["pool"]["make_room_max"], places)
    gone = [t for t in playable if conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0] == "surplus"]
    assert len(gone) == parked
    with conn:                                                        # once they're in, no more room is made
        conn.execute("UPDATE candidates SET status = 'download_failed' WHERE id IN"
                     f" ({','.join('?' * len(waiting))})", waiting)
    assert not djsets.short(conn) and pool.dj_room(conn) == 0
    assert sum(pool.seed_targets(conn, seeds).values()) == before                   # the seeds take them back


def test_fill_takes_dj_set_songs_first_in_their_order(conn, monkeypatch):
    """Thread #120: a top-up downloads DJ set songs for their places first, in the sets' order, then the seeds'."""
    from music_hunter import db, djsets

    monkeypatch.setattr(djsets, "enabled", lambda conn=None: True)
    monkeypatch.setitem(config.CONFIG["djsets"], "share", 0.5)
    with conn:
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
    waiting = [r[0] for r in conn.execute("SELECT id FROM candidates WHERE status = 'candidate' AND track_id IS NULL"
                                          " ORDER BY id DESC LIMIT 5")]
    gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
    seed = conn.execute("SELECT min(seed_track_id) FROM suggestions").fetchone()[0]
    with conn:
        for i, cid in enumerate(waiting, 1):
            conn.execute("INSERT INTO suggestions (generation, seed_track_id, source, rank, artist, title, outcome,"
                         " candidate_id) VALUES (?, ?, 'djsets', ?, 'a', 't', 'merged', ?)", (gen, seed, i, cid))
    db.set_setting(conn, "djsets_order", waiting, log=False)
    tried = []

    class Stub:                                       # (no downloads: every one fails)
        ready = 0
        failed: list = []

        def __init__(self, *a):
            pass

        def process(self, cid, seed=None):
            tried.append((cid, seed))
            with conn:
                conn.execute("UPDATE candidates SET status = 'download_failed' WHERE id = ?", (cid,))
            return False
    monkeypatch.setattr(pool, "Filler", Stub)
    pool._fill_pass(conn, gen, ready_limit=10)
    assert tried[:5] == [(c, seed) for c in waiting]  # the DJ set songs first, in order, credited to their seed
    assert djsets.untried(conn) == [] and not djsets.short(conn)


def _name(conn, tid, artist, title="Tune"):
    """Name a pool track (and its candidate) for the per-artist rule."""
    with conn:
        conn.execute("UPDATE tracks SET artist = ?, title = ? WHERE id = ?", (artist, title, tid))
        conn.execute("UPDATE candidates SET artist = ?, title = ?, song_artists = ? WHERE id ="
                     " (SELECT candidate_id FROM tracks WHERE id = ?)",
                     (artist, title, json.dumps(sorted(names.split_artists(artist))), tid))


def _dj_pool(conn, monkeypatch, n):
    """n unplayed pool songs inside the tempo band, made DJ set songs that pass every limit; all by other artists."""
    from music_hunter import djsets

    monkeypatch.setattr(djsets, "enabled", lambda conn=None: True)
    monkeypatch.setattr(veto, "DJ_FLOOR", -1.0)
    veto.update(conn)
    ids = [r[0] for r in conn.execute("SELECT id, veto FROM tracks WHERE origin = 'pool' AND veto_state IN"
                                      " ('playable', 'vetoed') AND id NOT IN (SELECT track_id FROM plays) ORDER BY id")
           if (lambda v: v["z"] < 0 and not (v["rules"]["backstop"] or v["rules"]["tempo_band"]))(json.loads(r[1]))][:n]
    assert len(ids) == n
    for i, t in enumerate(ids):
        _name(conn, t, f"Someone {i}", f"Tune {i}")
    _as_dj_songs(conn, ids)
    return ids


def test_two_dj_set_songs_per_artist_wait_at_a_time(conn, monkeypatch):
    """Thread #157: Kolter was 14 of a new folder's first 42 songs. At most max_per_artist by one artist wait, a
    remixer named in the title included; the next comes once one has played."""
    from music_hunter import djsets

    ids = _dj_pool(conn, monkeypatch, 6)
    for t, (a, title) in zip(ids, [("Kolter", "One"), ("Stussko, Kolter", "Two"), ("Diana Ross", "Upside (Kolter Edit)"),
                                   ("Kolter", "Four"), ("Trace", "Good Time (Extended Mix)"), ("Mochakk", "Jealous")]):
        _name(conn, t, a, title)
    state = lambda t: conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0]   # noqa: E731
    veto.update(conn)
    assert [state(t) for t in ids] == ["playable", "playable", "vetoed", "vetoed", "playable", "playable"]
    veto.update(conn)
    assert [state(t) for t in ids] == ["playable", "playable", "vetoed", "vetoed", "playable", "playable"]   # stable
    ratings.skip(conn, ratings.show(conn, track_id=ids[0]))
    veto.update(conn)
    assert [state(t) for t in ids[1:4]] == ["playable", "playable", "vetoed"]
    # Songs not downloaded yet: those by an artist with enough waiting aren't fetched, nor keep places for them.
    with conn:
        for t in ids[2:4]:
            conn.execute("UPDATE candidates SET status = 'candidate', track_id = NULL WHERE id ="
                         " (SELECT candidate_id FROM tracks WHERE id = ?)", (t,))
    assert ids[1] and djsets.untried(conn) == []                       # (One's gone, Two and Upside wait)
    assert not djsets.short(conn) and djsets.reserved(conn) == djsets.held(conn)
    ratings.skip(conn, ratings.show(conn, track_id=ids[1]))
    assert len(djsets.untried(conn)) == 2 and djsets.short(conn)


def test_an_artist_i_mostly_rate_off_loses_the_exemption(conn, monkeypatch):
    """Thread #157: my − counts for DJ set songs too."""
    from music_hunter import artist

    ids = _dj_pool(conn, monkeypatch, 3)
    _name(conn, ids[0], "Badly Rated", "X")
    real = artist.values

    def values(c, tracks):
        v, n = real(c, tracks)
        for i, (a, _) in enumerate(tracks):
            if a == "Badly Rated":
                v[i], n[i] = -0.8, 6
        return v, n
    monkeypatch.setattr(artist, "values", values)
    veto.update(conn)
    states = [conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0] for t in ids]
    assert states == ["vetoed", "playable", "playable"]


def test_dj_set_songs_are_checked_from_the_first(conn, monkeypatch):
    """Thread #157: nothing was filtered until 40 songs were analysed. The sound floor and the tempo band need no
    statistics, so DJ set songs are held to them at once; other songs wait for the statistics as before."""
    ids = _dj_pool(conn, monkeypatch, 4)
    other = conn.execute("SELECT id FROM tracks WHERE origin = 'pool' AND id NOT IN (SELECT track_id FROM plays)"
                         f" AND id NOT IN ({','.join(map(str, ids))}) AND veto_state = 'vetoed' LIMIT 1").fetchone()[0]
    close = [json.loads(conn.execute("SELECT veto FROM tracks WHERE id = ?", (t,)).fetchone()[0])["seed_max"] for t in ids]
    monkeypatch.setitem(config.CONFIG["veto"], "min_analysed", 10 ** 6)               # (not active yet)
    monkeypatch.setattr(veto, "DJ_FLOOR", (min(close) + max(close)) / 2)
    counts = veto.update(conn)
    assert not counts["active"]
    state = lambda t: conn.execute("SELECT veto_state FROM tracks WHERE id = ?", (t,)).fetchone()[0]   # noqa: E731
    assert [state(t) for t in ids] == ["vetoed" if c < veto.DJ_FLOOR else "playable" for c in close]
    assert state(other) == "playable"


def test_dj_sets_and_seeds_fill_side_by_side(conn, monkeypatch):
    """Thread #157: DJ set songs took whole passes until their places were full, so all of a new folder's first 30
    picks came from them. Each pass now gives them only their share while the seeds are short too."""
    from music_hunter import db, djsets

    monkeypatch.setattr(djsets, "enabled", lambda conn=None: True)
    monkeypatch.setitem(config.CONFIG["djsets"], "share", 0.5)
    monkeypatch.setitem(config.CONFIG["pool"], "target_size", 400)                    # (everything is short)
    with conn:
        conn.execute("UPDATE candidates SET status = 'candidate' WHERE status = 'not_selected'")
    waiting = [r[0] for r in conn.execute("SELECT id FROM candidates WHERE status = 'candidate' AND track_id IS NULL"
                                          " ORDER BY id DESC LIMIT 20")]
    gen = conn.execute("SELECT max(id) FROM generations").fetchone()[0]
    seed = conn.execute("SELECT min(seed_track_id) FROM suggestions").fetchone()[0]
    with conn:
        for i, cid in enumerate(waiting, 1):
            conn.execute("INSERT INTO suggestions (generation, seed_track_id, source, rank, artist, title, outcome,"
                         " candidate_id) VALUES (?, ?, 'djsets', ?, 'a', 't', 'merged', ?)", (gen, seed, i, cid))
            conn.execute("UPDATE candidates SET artist = ?, song_artists = ? WHERE id = ?",
                         (f"Dj {cid}", json.dumps([f"dj {cid}"]), cid))
    db.set_setting(conn, "djsets_order", waiting, log=False)
    got = []

    class Stub:                                       # (every download works, nothing is stored)
        failed: list = []

        def __init__(self, *a):
            self.ready = 0

        def process(self, cid, seed=None):
            got.append(cid)
            self.ready += 1
            with conn:
                conn.execute("UPDATE candidates SET status = 'known' WHERE id = ?", (cid,))
            return True
    monkeypatch.setattr(pool, "Filler", Stub)
    pool._fill_pass(conn, gen, ready_limit=10)
    assert got[:5] == waiting[:5] and len(got) == 10 and not set(got[5:]) & set(waiting[:5])
    # (a seed's list may hold a DJ set song too; what matters is that the seeds' lists got the other half)


def test_a_refusing_lastfm_doesnt_lose_songs(monkeypatch):
    """Thread #157: Last.fm answered 403 to everything; its reason is read, the key stays out of the log, and a song
    whose length it can't give is matched by name alone."""
    import pytest

    from music_hunter import sources

    class Resp:
        status_code = 403

        def json(self):
            return {"error": 26, "message": "Suspended API key"}

        def raise_for_status(self):
            raise AssertionError("the body comes first")
    monkeypatch.setenv("LASTFM_API_KEY", "sekrit")
    monkeypatch.setattr(sources, "_pause", lambda: None)
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: Resp())
    lf = sources.LastFM()
    assert lf.duration("PAWSA", "Roll Play") is None
    with pytest.raises(RuntimeError, match="Suspended API key") as e:
        lf.similar_by_artist("PAWSA")
    assert "sekrit" not in str(e.value)
    monkeypatch.setattr(Resp, "json", lambda self: (_ for _ in ()).throw(ValueError("not JSON")))
    with pytest.raises(RuntimeError, match="HTTP 403"):
        lf.similar_by_artist("PAWSA")
