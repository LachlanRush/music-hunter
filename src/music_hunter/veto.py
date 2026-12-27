"""The veto — SPEC.md §17.2–17.4 (v4).

Every analysed pool track (played, playable or vetoed) is scored on three components, each a robust z-score
against all tracks analysed this run (median and MAD, so a long low tail doesn't stretch the scale):
  seed closeness — mean cosine to the k nearest seeds (original seeds and learning Adds), MAEST;
  like closeness — weighted mean cosine to the k nearest liked plays (Close / Add weights), once there are likes;
  sources        — number of distinct sources that suggested the track;
  artist         — (v5, §18.29) average of earlier ratings of the track's artists (Add +1, Close 0, Off −1), from
                   artist_min_ratings ratings; artist_share of the score, the parts above share the rest;
  tempo          — distance from the playlist's tempo range (its 4–5 star tracks, tempo.playlist_tempo; v5), plus
                   a band: a track more than tempo_margin_bpm outside the range is vetoed whatever its score.
The veto score is their weighted mean, standardised the same way. An unplayed track is vetoed when its score
falls more than cut_sd below the median (or its seed closeness is more than backstop_sd below — clearly out of
the area), and becomes playable again only above return_sd (two lines, so it doesn't flip-flop).

Statistics are anchored to everything analysed this run, so the line doesn't drop as the best tracks are
played out of the pool. Vetoed tracks lose their audio but keep their fingerprint (pool.py brings audio back
if one returns). Every alternative rule's verdict is stored with the track, and logged with each play.
"""

import json
import sqlite3

import numpy as np

from . import db
from .config import CONFIG, resolve

CFG = CONFIG["veto"]
COMPONENTS = ("seed_closeness", "like_closeness", "sources", "tempo")
DJ_FLOOR = CONFIG.get("djsets", {}).get("min_similarity", 0.80)   # DJ set songs: the nearest seed at least this close
FOLDS = (1, 2, 0.5, 1.5, 2 / 3)           # a measured BPM can be a half, double or 2:3 reading of the real tempo


def nearest_reading(bpm: float, target: float) -> float:
    from .tempo import nearest                   # the same reading the playlist shows (folding costs a little)
    return nearest(bpm, target)


def robust_z(x: np.ndarray) -> np.ndarray:
    med = np.median(x)
    mad = 1.4826 * np.median(np.abs(x - med))
    scale = mad if mad > 1e-9 else x.std()
    return (x - med) / scale if scale > 1e-9 else np.zeros_like(x)


def _topk_mean(sims: np.ndarray, weights: np.ndarray, k: int) -> np.ndarray:
    """Weighted mean of each row's k largest similarities (sims: tracks × references)."""
    k = min(k, sims.shape[1])
    top = np.argsort(-sims, axis=1)[:, :k]
    s, w = np.take_along_axis(sims, top, 1), weights[top]
    return (s * w).sum(1) / w.sum(1)


def analysed_tracks(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT t.id, t.candidate_id, t.file_path, t.veto_state, t.bpm, t.artist, t.title, e.embedding,"
        " t.id IN (SELECT track_id FROM plays) AS played"
        " FROM tracks t JOIN track_embeddings e ON e.track_id = t.id WHERE t.origin = 'pool' ORDER BY t.id").fetchall()


def compute(conn: sqlite3.Connection) -> dict[int, dict]:
    """Veto details for every analysed pool track: {track_id: {...}} (nothing written)."""
    from .ratings import ADD, POSITIVE_WEIGHTS

    rows = analysed_tracks(conn)
    if not rows:
        return {}
    ids = np.array([r["id"] for r in rows])
    P = np.stack([db.from_blob(r["embedding"]) for r in rows]).astype(np.float64)

    from .pull import seeds as current_seeds

    seed_set = {s.track_id for s in current_seeds(conn)} | \
        {r[0] for r in conn.execute(f"SELECT track_id FROM plays WHERE is_control = 0 AND rating = {ADD}")}
    seeds = conn.execute(
        "SELECT t.id, t.stars, e.embedding FROM tracks t JOIN track_embeddings e ON e.track_id = t.id"
        f" WHERE t.id IN ({','.join('?' * len(seed_set))})", sorted(seed_set)).fetchall() if seed_set else []
    if not seeds:
        return {}
    S = np.stack([db.from_blob(r["embedding"]) for r in seeds]).astype(np.float64)
    seed_ids = np.array([r["id"] for r in seeds])
    sims = P @ S.T
    sims[ids[:, None] == seed_ids[None, :]] = -np.inf          # an Added track isn't its own seed
    # Stars (v5): closeness to a seed counts less the fewer stars it has — as if the track were star_handicap_sd ×
    # (5 − stars) / 4 robust SDs further from it (1 star: the full handicap; 5 stars: none). Adds not starred yet count
    # as [find] add_seed_stars; seeds of older runs without stars count as 5.
    plain = _topk_mean(sims, np.ones(len(seed_ids)), CFG["seed_top_k"])
    spread = 1.4826 * np.median(np.abs(plain - np.median(plain))) or plain.std() or 1.0
    default = CONFIG["find"]["add_seed_stars"] if any(r["stars"] is not None for r in seeds) else 5
    stars = np.array([r["stars"] if r["stars"] is not None else default for r in seeds], float)
    handicap = CFG["star_handicap_sd"] * spread * (5 - np.clip(stars, 1, 5)) / 4
    seed_close = _topk_mean(sims - handicap[None, :], np.ones(len(seed_ids)), CFG["seed_top_k"])
    seed_max = sims.max(axis=1)                    # the nearest seed: DJ set songs' loose sound floor (thread #120)

    likes = conn.execute(
        "SELECT p.track_id, p.rating, e.embedding FROM plays p JOIN track_embeddings e ON e.track_id = p.track_id"
        f" WHERE p.rating IN ({','.join(str(int(k)) for k in POSITIVE_WEIGHTS)})").fetchall()
    # (heard — skipped or no − / + — counts as Close, a mild like, as unrated plays always did: 2026-11-11)
    like_close = None
    if likes:
        L = np.stack([db.from_blob(r["embedding"]) for r in likes]).astype(np.float64)
        lw = np.array([POSITIVE_WEIGHTS[r["rating"]] for r in likes])
        ls = P @ L.T
        ls[ids[:, None] == np.array([r["track_id"] for r in likes])[None, :]] = -np.inf   # not itself
        k = CFG["like_top_k"] if len(likes) >= CONFIG["scoring"]["audio_match_min_refs"] else 1
        with np.errstate(invalid="ignore"):
            like_close = _topk_mean(ls, lw, k)
        like_close[~np.isfinite(like_close)] = np.nan                # a liked track with no other likes yet
        like_close = np.where(np.isnan(like_close), np.nanmedian(like_close), like_close)

    marks = ",".join("?" * len(rows))
    n_src = {}
    for cid, src in conn.execute(f"SELECT DISTINCT candidate_id, source FROM suggestions WHERE candidate_id IN ({marks})"
                                 " AND source != 'artist_top'",       # (a lane's artist search isn't a source, §20.7)
                                 [r["candidate_id"] for r in rows]):
        n_src[cid] = n_src.get(cid, 0) + 1
    sources = np.array([n_src.get(r["candidate_id"], 0) for r in rows], float)

    # Tempo: the playlist's range (its 4–5 star tracks; in an older single-session database, the seeds), each track
    # read at its tempo nearest the typical tempo; BPM outside the range is the distance; no BPM counts as inside.
    from . import tempo as tempo_mod

    if db.SESSION.get() is not None:
        core = tempo_mod.playlist_tempo(db.connect_library(), db.SESSION.get())
        core = tempo_mod.shift_to(core, db.get_setting(conn, "same_bpm", {}).get("bpm"))   # Find music's own BPM
    else:
        core = tempo_mod.core_from(conn.execute(
            f"SELECT bpm, coalesce(stars, 5) FROM tracks WHERE id IN ({','.join('?' * len(seed_ids))})",
            [int(x) for x in seed_ids]).fetchall())
    if core:
        read = np.array([nearest_reading(r["bpm"], core["center"]) if r["bpm"] else core["center"] for r in rows])
        outside = np.maximum(0.0, np.maximum(core["lo"] - read, read - core["hi"]))
        out_of_band = outside > CFG["tempo_margin_bpm"]
    else:
        read, outside, out_of_band = np.zeros(len(rows)), np.zeros(len(rows)), np.zeros(len(rows), bool)

    raw = {"seed_closeness": seed_close, "sources": sources}
    if core:
        raw["tempo"] = -outside
    if like_close is not None:
        raw["like_closeness"] = like_close
    z = {c: robust_z(v) for c, v in raw.items()}
    w = {c: CFG["weights"].get(c, 0.0) for c in z}
    score = sum(w[c] * z[c] for c in z) / (sum(w.values()) or 1.0)
    # Artist (v5, §18.29): artist_share of the score, the rest shared by the parts above. The value is read against a
    # fixed reference, not other artists: 0 (all Close) is neutral, above pushes up, below pushes down, by value ÷
    # artist_scale. Tracks whose artists have fewer than artist_min_ratings ratings get no push.
    from . import artist

    art, art_n = (artist.values(conn, [(r["artist"], r["title"]) for r in rows]) if CFG["artist_share"] > 0
                  else (np.full(len(rows), np.nan), np.zeros(len(rows), int)))
    known = ~np.isnan(art)
    art_z = np.zeros(len(rows))
    if known.any():
        art_z = np.where(known, art / CFG["artist_scale"], 0.0)
        score = (1 - CFG["artist_share"]) * robust_z(score) + CFG["artist_share"] * art_z
    zs = robust_z(score)
    pct = np.argsort(np.argsort(score)) / max(1, len(score) - 1)
    out = {}
    for i, r in enumerate(rows):
        out[int(r["id"])] = {
            "score": float(score[i]), "z": float(zs[i]), "percentile": float(pct[i]),
            "raw": {c: float(v[i]) for c, v in raw.items()}, "z_components": {c: float(v[i]) for c, v in z.items()},
            "rules": {"fixed_10pct": bool(pct[i] < 0.10), "fixed_20pct": bool(pct[i] < 0.20),
                      "sd_1.0": bool(zs[i] < -1.0), "sd_1.25": bool(zs[i] < -1.25), "sd_1.5": bool(zs[i] < -1.5),
                      "seed_closeness_below_0.75": bool(seed_close[i] < 0.75),
                      "backstop": bool(z["seed_closeness"][i] < -CFG["backstop_sd"]),
                      "tempo_band": bool(out_of_band[i]),
                      "sound_floor": bool(seed_max[i] < DJ_FLOOR)},
            "seed_max": round(float(seed_max[i]), 4),
            "tempo": {**core, "read": round(float(read[i]), 1), "outside_bpm": round(float(outside[i]), 1)}
                     if core else None,
            "artist": {"value": None if np.isnan(art[i]) else round(float(art[i]), 3), "ratings": int(art_n[i]),
                       "z": round(float(art_z[i]), 3)},
            "analysed": len(rows),
        }
    return out


def update(conn: sqlite3.Connection) -> dict:
    """update_here, in a background process at a lower CPU priority when it can be (background.py, 2026-11-24)."""
    from . import background
    return background.veto_update(conn)


def update_here(conn: sqlite3.Connection) -> dict:
    """Re-score every analysed track, move unplayed tracks across the line, drop vetoed tracks' audio.

    Returns counts: {analysed, playable, vetoed, newly_vetoed, returned, active}.
    """
    from .priority import yield_to_player
    yield_to_player()                                  # (in the background: after the player's request)
    details = compute(conn)
    if not details:
        return {"analysed": 0, "playable": 0, "vetoed": 0, "newly_vetoed": 0, "returned": 0, "active": False}
    active = CFG["enabled"] and len(details) >= CFG["min_analysed"]
    rows = {r["id"]: r for r in analysed_tracks(conn)}
    meta = {r["id"]: r for r in conn.execute(
        "SELECT id, gate_since, redownloads, gate_since_at < datetime('now', ?) AS grace_over_by_time FROM tracks"
        " WHERE origin = 'pool'", (f"-{CFG['grace_days']} days",))}
    n_rated = conn.execute("SELECT count(*) FROM plays WHERE rating IS NOT NULL").fetchone()[0]
    from . import lanes
    from . import groups
    lane_songs = lanes.waiting_ids(conn) | groups.keep_ids(conn)   # (their audio is kept: lanes and group picks
                                                                   # can pick them below the gate)
    from . import djsets
    # DJ set songs (thread #120): no score cut-off for as many as their share of the places, in the sets' order (those
    # already playable first, so they don't churn); the rest go through the gate like any song. Thread #157: at most
    # max_per_artist by one artist wait at a time (more are held back whatever they score), and an artist I mostly rate
    # − gets no exemption.
    dj: set[int] = set()
    dj_back: set[int] = set()                          # held back: their artist has enough waiting
    dj_misfit: set[int] = set()                        # outside the tempo band or under the sound floor
    if djsets.enabled(conn):
        disliked = CONFIG["set_suggest"]["disliked_below"]
        live = {t: (r["veto_state"] or "playable") for t, r in rows.items() if not r["played"]}
        order = [t for t in djsets.track_order(conn) if t in details and live.get(t) in ("playable", "vetoed")]
        passing = []
        for t in order:
            rules, value = details[t]["rules"], details[t]["artist"]["value"]
            if rules["tempo_band"] or rules["sound_floor"]:
                dj_misfit.add(t)
            elif not (active and rules["backstop"]) and (value is None or value > disliked):
                passing.append(t)
        keys = djsets.artist_keys(conn, [(t, rows[t]["artist"], rows[t]["title"]) for t in order])
        passing.sort(key=lambda t: live[t] != "playable")                     # (stable: the sets' order within each)
        counts: dict[str, int] = {}
        taken, back = djsets.pick([(t, keys[t]) for t in passing], counts, djsets.places(conn))
        dj, dj_back = set(taken), set(back)
        # Songs beyond the places, or without the exemption, can still pass the gate: they count for their artist too.

        def through_gate(t: int) -> bool:
            if not active:
                return t not in dj_misfit
            line = CFG["cut_sd"] if live[t] == "playable" else CFG["return_sd"]
            return details[t]["z"] > -line and not (details[t]["rules"]["backstop"] or details[t]["rules"]["tempo_band"])

        others = sorted((t for t in order if t not in dj and t not in dj_back and through_gate(t)),
                        key=lambda t: (live[t] != "playable", -details[t]["z"]))
        dj_back |= set(djsets.pick([(t, keys[t]) for t in others], counts)[1])
    vetoed_now, returned, drop_audio, gone = [], [], [], []
    with conn:
        # Read again now: scoring takes a while, and a song may have started playing meanwhile (2026-11-25, #139: a
        # just-analysed song was picked 0.2 s before this pass vetoed it, and its audio was deleted mid-play). The
        # song drawn to play next (perhaps already fetched to the device) is left alone too.
        started = {t for t, in conn.execute("SELECT track_id FROM plays")}
        draw = db.get_setting(conn, "next_draw") or {}
        started.add(draw.get("track_id"))
        # Each track's state read again too: a restore that found its video taken down marks it 'unavailable' (or a
        # catch-up marks it owned / dropped) while this pass scores, and writing back the state read at the start
        # undid it — Aitor Astiz – True Light was tried again five times in two days (2026-11-27).
        fresh = dict(conn.execute("SELECT id, veto_state FROM tracks WHERE origin = 'pool'").fetchall())
        for tid, d in details.items():
            r = rows[tid]
            if tid in fresh and fresh[tid] != r["veto_state"]:
                r = {**dict(r), "veto_state": fresh[tid]}
            if tid in started and not r["played"]:
                d["state"] = r["veto_state"] or "playable"
                conn.execute("UPDATE tracks SET veto = ? WHERE id = ?", (json.dumps(d), tid))
                continue
            state = r["veto_state"] or "playable"
            if state in ("dropped", "owned", "surplus", "unavailable"):   # (unavailable: taken down on YouTube)  # v5: its seeds left the playlist (find.drop_orphans), it's
                pass                                  # already in the playlist (find.mark_owned), or its seed's share
                                                      # was over-full (pool.park_surplus)
            elif not r["played"] and (active or tid in dj_misfit or tid in dj_back):
                # (a DJ set song is checked from the first one: its limits don't need the run's statistics, #157)
                hard = (active and d["rules"]["backstop"]) or d["rules"].get("tempo_band", False) or tid in dj_back
                if tid in dj:                            # past the tempo band, the backstop and the sound floor above
                    d["djsets"] = True
                    down, up = False, True
                elif not active:
                    down, up = True, False
                else:
                    down = d["z"] < -CFG["cut_sd"] or hard
                    up = d["z"] > -CFG["return_sd"] and not hard
                if state != "vetoed" and down:
                    state = "vetoed"
                    vetoed_now.append(tid)
                    if r["veto_state"] is None and tid not in lane_songs:   # just analysed: its audio goes at once
                        drop_audio.append(tid)
                    else:                                # was playable: audio kept for grace_ratings ratings
                        conn.execute("UPDATE tracks SET gate_since = ?, gate_since_at = datetime('now') WHERE id = ?",
                                     (n_rated, tid))
                elif state == "vetoed" and up:
                    m = meta[tid]
                    if (r["file_path"] or (m["redownloads"] or 0) < CFG["max_redownloads"]
                            or d["z"] > CFG["redownload_exempt_sd"] or tid in dj):
                        state = "playable"               # with its audio (kept, or downloaded again)
                        returned.append(tid)
                        conn.execute("UPDATE tracks SET gate_since = NULL, gate_since_at = NULL WHERE id = ?", (tid,))
                elif state == "vetoed" and r["file_path"] and meta[tid]["gate_since"] is not None and tid not in lane_songs \
                        and (n_rated - meta[tid]["gate_since"] >= CFG["grace_ratings"]
                             or meta[tid]["grace_over_by_time"]):
                    drop_audio.append(tid)               # stayed below too long: audio goes
            elif not active and state == "vetoed" and not r["played"]:
                state = "playable"
                returned.append(tid)
            d["state"] = state
            conn.execute("UPDATE tracks SET veto_state = ?, veto = ? WHERE id = ?", (state, json.dumps(d), tid))
    lanes.sync(conn)                              # (new stars, finished batches, new songs; §20.7) — before audio goes,
    keep = lanes.waiting_ids(conn) | groups.keep_ids(conn)   # so a song a lane has just taken keeps it
    with conn:
        playing = {t for t, in conn.execute("SELECT track_id FROM plays")} | {(db.get_setting(conn, "next_draw") or {}).get("track_id")}
        for tid in drop_audio:                        # the fingerprint stays, the audio goes
            if tid in keep or tid in playing:
                continue
            fp = rows[tid]["file_path"]
            if fp and fp.startswith(CONFIG["paths"]["cache"] + "/"):
                conn.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (tid,))
                gone.append(fp)
        # A playable track whose file has gone (e.g. deleted by another playlist before files were shared safely):
        # mark it missing, so its audio is fetched again.
        for tid, r in rows.items():
            if r["file_path"] and tid not in drop_audio and not resolve(r["file_path"]).exists():
                conn.execute("UPDATE tracks SET file_path = NULL WHERE id = ?", (tid,))
    for fp in gone:
        db.release_audio(conn, fp)                # unless another playlist's Find music shares the file
    counts = {"analysed": len(details), "active": active, "newly_vetoed": len(vetoed_now), "returned": len(returned),
              "playable": playable_count(conn), "vetoed": conn.execute(
                  "SELECT count(*) FROM tracks WHERE origin = 'pool' AND veto_state = 'vetoed'"
                  " AND id NOT IN (SELECT track_id FROM plays)").fetchone()[0]}
    if vetoed_now or returned:
        db.log_event(conn, "veto_update", **counts)
    return counts


PLAYABLE = ("t.origin = 'pool' AND coalesce(t.veto_state, 'playable') = 'playable'"
            " AND t.id NOT IN (SELECT track_id FROM plays)")


def playable_count(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT count(*) FROM tracks t WHERE {PLAYABLE}").fetchone()[0]


def settings_version(conn: sqlite3.Connection) -> int:
    """ID of the current run settings (veto, controls, pool size), creating it on first use."""
    import hashlib

    settings = {"veto": CONFIG["veto"], "controls": CONFIG["controls"], "pool_target": CONFIG["pool"]["target_size"],
                "ratings": CONFIG["ratings"]}
    text = json.dumps(settings, sort_keys=True)
    h = hashlib.sha1(text.encode()).hexdigest()[:16]
    row = conn.execute("SELECT id FROM settings_versions WHERE hash = ?", (h,)).fetchone()
    if row:
        return row[0]
    with conn:
        return conn.execute("INSERT INTO settings_versions (hash, settings) VALUES (?, ?)", (h, text)).lastrowid
