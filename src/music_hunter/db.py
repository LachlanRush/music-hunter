"""SQLite storage. Embeddings are stored as float32 BLOBs alongside the model that produced them."""

import json
import logging
import re
import sqlite3
from contextvars import ContextVar
from pathlib import Path

import numpy as np

from .config import resolve, path

log = logging.getLogger("music_hunter")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id          INTEGER PRIMARY KEY,
    artist      TEXT NOT NULL,
    title       TEXT NOT NULL,
    file_path   TEXT,               -- NULL once audio is deleted (ratings 1-2)
    duration_s  REAL,
    origin      TEXT NOT NULL,      -- 'original_reference' | 'pool' (downloaded candidate)
    rating      INTEGER,            -- 1-5; originals are treated as 5
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    -- pool tracks only:
    candidate_id  INTEGER REFERENCES candidates(id),
    generation    INTEGER REFERENCES generations(id),
    video_id      TEXT,
    loudness_lufs REAL,             -- integrated loudness (EBU R128)
    true_peak_db  REAL,             -- dBTP
    gain_db       REAL,             -- playback gain to reach [loudness] target_lufs
    -- seeds from Spotify links (v2):
    spotify_id    TEXT,
    release_date  TEXT,
    art_path      TEXT,             -- cover art (pool tracks), shown only after rating
    bpm           REAL              -- measured from the audio (v2), folded into [bpm] min–max
);
CREATE UNIQUE INDEX IF NOT EXISTS tracks_file_path ON tracks(file_path);

CREATE TABLE IF NOT EXISTS track_embeddings (
    track_id    INTEGER PRIMARY KEY REFERENCES tracks(id),
    model       TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    n_chunks    INTEGER NOT NULL,
    embedding   BLOB NOT NULL       -- mean of chunk embeddings, L2-normalised
);

CREATE TABLE IF NOT EXISTS chunk_embeddings (
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    chunk_index INTEGER NOT NULL,
    start_s     REAL NOT NULL,
    end_s       REAL NOT NULL,      -- end of real audio (before padding)
    embedding   BLOB NOT NULL,      -- L2-normalised
    PRIMARY KEY (track_id, chunk_index)
);

-- Seed -> YouTube Music match (SPEC.md §4.1 step 1). video_id NULL if matching failed.
CREATE TABLE IF NOT EXISTS seed_matches (
    track_id      INTEGER PRIMARY KEY REFERENCES tracks(id),
    video_id      TEXT,
    yt_artist     TEXT,
    yt_title      TEXT,
    yt_duration_s REAL,
    reason        TEXT,             -- why matching failed
    matched_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS generations (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    stats       TEXT                -- JSON: raw counts per seed/source, removals per reason, …
);

-- One row per distinct song that survived the filters.
CREATE TABLE IF NOT EXISTS candidates (
    id            INTEGER PRIMARY KEY,
    generation    INTEGER NOT NULL REFERENCES generations(id),
    video_id      TEXT,             -- chosen version (Extended preferred); NULL until matched (v3)
    artist        TEXT NOT NULL,
    title         TEXT NOT NULL,
    duration_s    REAL,
    song_title    TEXT NOT NULL,    -- normalised, version labels removed
    song_artists  TEXT NOT NULL,    -- JSON list, normalised
    is_extended   INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'candidate',  -- candidate | pool | download_failed | match_failed
                                                      -- | merged | not_selected
    fail_reason   TEXT,
    track_id      INTEGER REFERENCES tracks(id),      -- set once downloaded and analysed
    isrc          TEXT,                               -- from Deezer or TIDAL, when known
    release_date  TEXT,                               -- from Deezer, when known
    matched       INTEGER NOT NULL DEFAULT 1,         -- v3: 0 = still to be found on YouTube Music
    deezer_id     INTEGER,                            -- v3: for fetching ISRC and release date when selected
    pool_seed     INTEGER REFERENCES tracks(id)       -- v3: the seed whose share of the pool it fills
);

-- Every raw suggestion from every (seed, source), with what happened to it.
-- Provenance of a candidate = its rows here with candidate_id set.
CREATE TABLE IF NOT EXISTS suggestions (
    id            INTEGER PRIMARY KEY,
    generation    INTEGER NOT NULL REFERENCES generations(id),
    seed_track_id INTEGER NOT NULL REFERENCES tracks(id),
    source        TEXT NOT NULL,    -- 'lastfm' | 'ytmusic' | 'ytrelated' | 'deezer' | 'tidal'
    rank          INTEGER NOT NULL, -- position in the source's list (1-based)
    artist        TEXT NOT NULL,
    title         TEXT NOT NULL,
    via           TEXT,             -- Last.fm: similar artist it came through
    duration_s    REAL,             -- as given by the source (Last.fm: from track.getInfo)
    video_id      TEXT,             -- chosen YouTube Music ID after matching
    outcome       TEXT NOT NULL,    -- 'new' | 'merged' | 'dropped'
    reason        TEXT,             -- filter reason for merged/dropped; 'name_only_match' notes on new
    candidate_id  INTEGER REFERENCES candidates(id)
);
CREATE INDEX IF NOT EXISTS suggestions_candidate ON suggestions(candidate_id);

-- Every track shown (SPEC.md §10), with its scores as they were at that moment.
CREATE TABLE IF NOT EXISTS plays (
    id             INTEGER PRIMARY KEY,
    track_id       INTEGER NOT NULL REFERENCES tracks(id),
    generation     INTEGER,         -- latest generation when shown (drives decay)
    play_number    INTEGER NOT NULL,
    is_control     INTEGER NOT NULL,
    shown_at       TEXT NOT NULL DEFAULT (datetime('now')),
    weight_set_id  INTEGER REFERENCES weight_sets(id),
    components     TEXT NOT NULL,   -- JSON {component: {"raw": x, "norm": y}}
    score          REAL NOT NULL,
    rank           INTEGER NOT NULL,
    pool_size      INTEGER NOT NULL,
    provenance     TEXT NOT NULL,   -- JSON [[seed, source], …]
    rating         INTEGER,
    rated_at       TEXT,
    played_seconds REAL,            -- how long it played before rating (or skipping)
    skipped_at     TEXT,            -- skipped without a rating (shown, never re-shown; no learning effect)
    undo_path      TEXT             -- audio of a 1–2 rating, held until the next rating (mis-tap correction)
);

-- Every re-weighting (SPEC.md §9–10). eval_* filled once eval_window more learning ratings exist.
CREATE TABLE IF NOT EXISTS reweightings (
    id                   INTEGER PRIMARY KEY,
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    at_ratings           INTEGER NOT NULL UNIQUE,  -- learning ratings used
    old_weight_set_id    INTEGER NOT NULL REFERENCES weight_sets(id),
    new_weight_set_id    INTEGER NOT NULL REFERENCES weight_sets(id),
    pairs                INTEGER NOT NULL,
    old_concordance      REAL,                     -- on the data used (decay-weighted)
    new_concordance      REAL,
    eval_n               INTEGER,
    eval_pairs           INTEGER,
    eval_old_concordance REAL,                     -- on the next eval_window learning ratings
    eval_new_concordance REAL,
    evaluated_at         TEXT,
    target               TEXT,                     -- v2: what the update moved towards ('current', 'search', 'set N')
    candidates           TEXT                      -- v2: JSON {target: {full, step}} objective scores
);

-- Operational log: timings, background jobs, errors, rating changes, player-side events.
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY,
    at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    kind     TEXT NOT NULL,
    play_id  INTEGER,
    data     TEXT                       -- JSON
);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, at);

-- Listener settings that affect ranking or playback (v2: target BPM), with history in events.
-- v5: playlists (SPEC.md §18.1). A track can be in several playlists; stars (1–5) make it a seed of that playlist.
CREATE TABLE IF NOT EXISTS playlists (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    spotify_id  TEXT,                   -- imported from this Spotify playlist, if any
    description TEXT,
    image_path  TEXT,                   -- cover image (from Spotify), relative to the project
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 2026-11-11: folders group playlists on the home page (one level, no nesting).
CREATE TABLE IF NOT EXISTS folders (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    stars       INTEGER,                -- 1–5; NULL = not a seed
    status      TEXT NOT NULL DEFAULT 'member',   -- 'member' | 'added' (Added in Find music, waiting for stars)
    added_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    PRIMARY KEY (playlist_id, track_id)
);

-- v5: tracks removed from a playlist, kept for [library] deleted_days (with their stars) so they can be restored.
CREATE TABLE IF NOT EXISTS deleted_tracks (
    playlist_id  INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id     INTEGER NOT NULL REFERENCES tracks(id),
    stars        INTEGER,
    status       TEXT NOT NULL DEFAULT 'member',
    added_at     TEXT,
    starred_at   TEXT,
    bpm_override REAL,
    deleted_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    PRIMARY KEY (playlist_id, track_id)
);

-- v5: tracks removed from a playlist for good — Find music doesn't offer them to that playlist again.
CREATE TABLE IF NOT EXISTS removed_tracks (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    PRIMARY KEY (playlist_id, track_id)
);

-- v5: Spotify tracks removed from a playlist for good — a refresh from Spotify doesn't bring them back.
CREATE TABLE IF NOT EXISTS removed_spotify (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    spotify_id  TEXT NOT NULL,
    PRIMARY KEY (playlist_id, spotify_id)
);

-- v5: background jobs (imports now; Find music, refills and top-ups later), run here or by the PC worker (§18.4).
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,          -- 'import', …
    playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE,
    payload     TEXT NOT NULL DEFAULT '{}',
    state       TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed
    progress    TEXT NOT NULL DEFAULT '{}',       -- {done, total, message, failures: […]}
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- §20.11 (2026-12-14): DJ sets. A set is a playlist (kind 'set') whose found songs are its members in tracklist
-- order; its one long audio file is a track of origin 'set' (in no playlist), its lines here.
CREATE TABLE IF NOT EXISTS sets (
    playlist_id  INTEGER PRIMARY KEY REFERENCES playlists(id) ON DELETE CASCADE,
    source       TEXT NOT NULL,          -- 'youtube' | 'mixcloud' | 'soundcloud'
    key          TEXT NOT NULL,          -- YouTube video ID, or 'mixcloud:<user>/<show>', 'soundcloud:<user>/<mix>'
    url          TEXT NOT NULL,
    title        TEXT,
    channel      TEXT,
    duration_s   REAL,
    track_id     INTEGER REFERENCES tracks(id),   -- the set's audio (origin 'set')
    tracklist    TEXT,                   -- where the lines came from: pasted | chapters | description | comment
    info         TEXT NOT NULL DEFAULT '{}',      -- JSON: comment author / likes, counts
    added_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Where I was last in each DJ set (thread #128), saved or only previewed, by its key (sets.key; a suggestion's video):
-- playing it again carries on from there, on any device.
CREATE TABLE IF NOT EXISTS set_places (
    key         TEXT PRIMARY KEY,
    t           REAL NOT NULL,           -- seconds into the set
    d           REAL NOT NULL DEFAULT 0, -- its length
    at          REAL NOT NULL            -- when (ms since 1970, the device's clock)
);

CREATE TABLE IF NOT EXISTS set_lines (
    playlist_id  INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    start_s      REAL,                   -- as given; NULL if untimed
    estimated    INTEGER NOT NULL DEFAULT 0,      -- 1: start_s placed by the sound check
    raw          TEXT NOT NULL,
    artist       TEXT,
    title        TEXT,
    status       TEXT NOT NULL,          -- 'pending' | 'found' | 'id' | 'not_found'
    reason       TEXT,
    track_id     INTEGER REFERENCES tracks(id),
    similarity   REAL,                   -- sound check: best match of the song against the set around its time
    suggestion   TEXT,                   -- JSON {artist, title, similarity}: an analysed song that sounds like this part
    PRIMARY KEY (playlist_id, position)
);

-- §20.15 (2026-12-18, thread #105): my own sets (playlists of kind 'mix'): songs in my order, each mixing into the
-- next. A transition belongs to the pair of songs (wherever they're next to each other), counted in each song's own
-- bars (its beat grid), so it holds at any tempo: B comes in at its bar b_in_bar when A reaches its bar a_out_bar, and
-- they overlap for `bars` bars (B fades in over the first half, A out over the second).
CREATE TABLE IF NOT EXISTS transitions (
    a_track     INTEGER NOT NULL REFERENCES tracks(id),
    b_track     INTEGER NOT NULL REFERENCES tracks(id),
    a_out_bar   INTEGER NOT NULL,
    b_in_bar    INTEGER NOT NULL,
    bars        INTEGER NOT NULL,
    saved_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (a_track, b_track)
);

-- §20.13 (2026-12-15): suggested DJ sets. The day's YouTube searches, and the sets they found (read for a tracklist,
-- scored against my folder playlists, then shown in the Sets tab until added or dismissed).
CREATE TABLE IF NOT EXISTS set_searches (
    query       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,          -- 'artist' | 'boiler' | 'song' | 'dj'
    about       TEXT,                   -- the artist or DJ it's for
    priority    REAL NOT NULL DEFAULT 0,
    state       TEXT NOT NULL,          -- queued | claimed | done
    queued_at   TEXT,
    claimed_at  TEXT,
    ran_at      TEXT,
    results     INTEGER                 -- new sets it found
);

CREATE TABLE IF NOT EXISTS set_candidates (
    video_id    TEXT PRIMARY KEY,
    title       TEXT,
    channel     TEXT,
    duration_s  REAL,
    query       TEXT,                   -- the search that found it
    state       TEXT NOT NULL,          -- unread | claimed | read | no_tracklist | failed | added | dismissed
    found_at    TEXT NOT NULL DEFAULT (datetime('now')),
    claimed_at  TEXT,
    read_at     TEXT,
    tracklist   TEXT,                   -- where its tracklist came from (as sets.tracklist)
    details     TEXT,                   -- JSON: comment author / likes
    lines       TEXT,                   -- JSON: [{start_s, raw, artist, title, is_id, together}]
    error       TEXT,
    playlist_id INTEGER                 -- the set made from it (Add)
);

-- §20.17 (2026-12-22, thread #106): Shazam for the gaps in DJ sets (saved and suggested), one row per gap, keyed by the
-- set (its YouTube / Mixcloud key) and the line's time, so a suggestion's results carry over when it is added.
CREATE TABLE IF NOT EXISTS shazam_gaps (
    key        TEXT NOT NULL,
    at         INTEGER NOT NULL,        -- the line's time in the set (s)
    end_s      REAL,                    -- the end of its stretch (the next line's time)
    raw        TEXT,                    -- the line as written
    near       TEXT,                    -- JSON [[artist, title]]: the songs either side (a mix running in isn't a match)
    text       TEXT,                    -- JSON [artist, title] the line names, if any
    rank       INTEGER,                 -- the set's place in the order sets are listened to
    state      TEXT NOT NULL,           -- new (no clips yet) | ready | claimed | matched | unmatched
    clips      TEXT,                    -- JSON [{start, file}]: kept while unmatched, for the monthly check
    matches    TEXT,                    -- JSON: every answer so far [{start, at, k, a, t, isrc, offset, skew}]
    result     TEXT,                    -- JSON {k, a, t, isrc, n}: the song, once matched
    tries      INTEGER NOT NULL DEFAULT 0,
    claimed_at TEXT,
    tried_at   TEXT,
    next_at    TEXT,                    -- unmatched: when it's heard again
    yt         TEXT,                    -- JSON {v, a, t, by}: the match on YouTube Music ({} = not there)
    yt_at      TEXT,                    -- … looked for when
    PRIMARY KEY (key, at)
);

-- … and the sets whose audio isn't on the Pi (hidden suggestions): downloaded by the PC for their clips, then deleted.
CREATE TABLE IF NOT EXISTS shazam_sets (
    key        TEXT PRIMARY KEY,
    rank       INTEGER,
    state      TEXT NOT NULL,           -- queued | claimed | done | failed
    claimed_at TEXT,
    tried_at   TEXT,
    error      TEXT
);

-- v5: notes sent from the feedback box at the bottom of every page, for later review.
CREATE TABLE IF NOT EXISTS feedback (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL DEFAULT (datetime('now')),
    page    TEXT,
    context TEXT NOT NULL DEFAULT '{}',   -- JSON: playlist, track / play on air, position
    text    TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT 'new'   -- new | seen
);

-- v5 (SPEC.md §18.29): ratings from archived runs (v1–v3), for the artist part of the veto score. Live ratings are read
-- from the playlists' Find music sessions; these add the history from before them. value: Add +1, Close 0, Off −1.
CREATE TABLE IF NOT EXISTS artist_history (
    id       INTEGER PRIMARY KEY,
    source   TEXT NOT NULL,           -- e.g. 'v1'
    artist   TEXT NOT NULL,           -- as credited
    title    TEXT NOT NULL,
    value    INTEGER NOT NULL,
    rated_at TEXT
);

-- v5 (SPEC.md §18.4): tracks waiting to be downloaded and analysed by the PC worker ([worker] mode = remote).
CREATE TABLE IF NOT EXISTS work (
    id             INTEGER PRIMARY KEY,
    video_id       TEXT NOT NULL,
    bpm_prior      REAL,
    state          TEXT NOT NULL DEFAULT 'queued',  -- queued | claimed | done | failed | collected | cancelled
    claimed_at     TEXT,
    file_path      TEXT,                            -- uploaded audio, art and fingerprint (npz)
    art_path       TEXT,
    embedding_path TEXT,
    result         TEXT,                            -- JSON measurements (or failure stage and timings)
    error          TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- v4: each distinct set of run settings (veto, controls, pool), so plays can be split by what they ran under.
CREATE TABLE IF NOT EXISTS settings_versions (
    id          INTEGER PRIMARY KEY,
    hash        TEXT NOT NULL UNIQUE,
    settings    TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT,                -- JSON
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- v6 (§20.7): lanes — songs following my stars (lanes.py). One lane per starred song and per credited artist.
CREATE TABLE IF NOT EXISTS lanes (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,       -- 'song' (key: the library track) | 'artist' (key: the folded name)
    key         TEXT NOT NULL,
    label       TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'active',   -- 'active' | 'quiet' (its last batch netted < refill_min_net)
    batch       INTEGER NOT NULL DEFAULT 1,
    due         INTEGER NOT NULL DEFAULT 0,       -- songs still owed to the current batch (none found yet)
    wake        TEXT,                -- JSON, while quiet: what was starred then {stars, songs}
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (kind, key)
);

CREATE TABLE IF NOT EXISTS lane_songs (
    lane_id     INTEGER NOT NULL REFERENCES lanes(id),
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    batch       INTEGER NOT NULL,
    added_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (lane_id, track_id)
);

CREATE TABLE IF NOT EXISTS lane_fetches (    -- downloads made for a lane (its budget per batch)
    lane_id      INTEGER NOT NULL REFERENCES lanes(id),
    candidate_id INTEGER NOT NULL REFERENCES candidates(id),
    batch        INTEGER NOT NULL,
    at           TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (lane_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS weight_sets (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    reason      TEXT NOT NULL,      -- 'initial' | 're-weighting'
    weights     TEXT NOT NULL       -- JSON {component: weight}
);
"""


# Columns added after a table was first created: (table, column, definition).
MIGRATIONS = [
    ("plays", "picked_by", "TEXT"),            # §20.9: 'groups' for a group pick (lanes: lane_id; random: neither)
    ("plays", "groups", "TEXT"),               # §20.9: the song's group score when shown (JSON)
    ("tracks", "quality", "INTEGER"),          # §19 playlist tracks: 2 = M4A ~256 kbps, 1 = free M4A ~130 kbps
    ("tracks", "quality_tried_at", "TEXT"),
    ("tracks", "kbps", "INTEGER"),             # §20.19 a song from SoundCloud: the stream it got (160 or 96)
    ("tracks", "candidate_id", "INTEGER REFERENCES candidates(id)"),
    ("tracks", "generation", "INTEGER REFERENCES generations(id)"),
    ("tracks", "video_id", "TEXT"),
    ("tracks", "loudness_lufs", "REAL"),
    ("tracks", "true_peak_db", "REAL"),
    ("tracks", "gain_db", "REAL"),
    ("candidates", "fail_reason", "TEXT"),
    ("candidates", "track_id", "INTEGER REFERENCES tracks(id)"),
    ("plays", "skipped_at", "TEXT"),
    ("tracks", "spotify_id", "TEXT"),
    ("tracks", "release_date", "TEXT"),
    ("candidates", "isrc", "TEXT"),
    ("candidates", "release_date", "TEXT"),
    ("tracks", "art_path", "TEXT"),
    ("tracks", "bpm", "REAL"),
    ("plays", "target_bpm", "REAL"),
    ("plays", "played_bpm", "REAL"),
    ("plays", "playback_rate", "REAL"),
    ("reweightings", "target", "TEXT"),
    ("reweightings", "candidates", "TEXT"),
    ("candidates", "matched", "INTEGER NOT NULL DEFAULT 1"),
    ("candidates", "deezer_id", "INTEGER"),
    ("candidates", "pool_seed", "INTEGER REFERENCES tracks(id)"),
    ("plays", "scored_for_seed", "INTEGER"),          # v3: the seed pool whose view of the track scored best
    ("plays", "auto_rated", "INTEGER NOT NULL DEFAULT 0"),   # 1: skipped / ended unrated, counted as [ratings] unrated_counts_as
    ("tracks", "stars", "INTEGER"),                    # v5 session: a seed's stars (synced from its playlist)
    ("tracks", "library_id", "INTEGER"),               # v5 session: the library track this is a copy of / was saved as
    ("plays", "demoted", "INTEGER"),                  # v5: an Add whose track I later removed from the playlist: counts as Close
    ("tracks", "gate_since", "INTEGER"),
    ("tracks", "gate_since_at", "TEXT"),              # v5: …and when (the grace also ends after grace_days)              # v5: rating count when a playable track fell below the gate
    ("tracks", "redownloads", "INTEGER"),             # v5: times its audio was downloaded again after being dropped
    ("plays", "lane_id", "INTEGER"),
    ("lanes", "searched_at", "TEXT"),              # an artist lane's last search for the artist's top tracks                 # v6 (§20.7): the lane the pick came from; NULL: random or a check
    ("playlist_tracks", "starred_at", "TEXT"),
    ("playlists", "folder_id", "INTEGER REFERENCES folders(id) ON DELETE SET NULL"),   # its folder on the home page
    ("playlists", "position", "INTEGER"),            # its place on the home page (dragged); NULL: after, oldest first
    ("playlists", "kind", "TEXT NOT NULL DEFAULT 'playlist'"),   # §20.11: 'playlist' | 'set'; §20.15: 'mix' (my own set);
                                                     # §21: 'liked' (a set folder's Liked songs), 'likedsets' (its Liked sets)
    ("folders", "position", "INTEGER"),
    ("playlists", "played_at", "TEXT"),
    ("tracks", "grid", "TEXT"),                      # beat grid and phrase marks for Rekordbox (grid.py, JSON; 2026-11-13)
    ("tracks", "grid_checked_at", "TEXT"),
    ("tracks", "rb_grid", "TEXT"),                   # Rekordbox's own grid and my cues, from its export (rekordbox.py)
    ("tracks", "rb_grid_at", "TEXT"),                # …when that grid last changed (the PC finds the phrases again)
    ("tracks", "upgrade_checked_at", "TEXT"),        # looked for an official 256 kbps version of this upload (2026-11-12)
    ("tracks", "merged_into", "INTEGER"),            # the same recording as this library track (merged, 2026-11-12)
    ("tracks", "eq", "TEXT"),                        # the song's EQ: {"low", "mid", "high"} in dB (JSON; eq.py, 2026-12-10)
    ("tracks", "extended_checked_at", "TEXT"),       # looked for an extended mix of this playlist song (extended.py)              # last time a song of it (or its Find music) started playing              # its place on the home page, among the playlists (dragged)
    ("playlist_tracks", "position", "INTEGER"),          # my own order within the same stars (dragged); NULL: on top
    ("playlist_tracks", "bpm_override", "REAL"),        # v5: this track's own "Play at … BPM" in this playlist         # v5: when its stars were last set (order within the same stars)
    ("tracks", "veto_state", "TEXT"),                  # v4: NULL/'playable' or 'vetoed' (audio dropped, fingerprint kept);
                                                       # v5: 'dropped' — every seed that suggested it left the playlist
    ("tracks", "veto", "TEXT"),                        # v4: latest veto score, z-scores and every rule's verdict (JSON)
    ("plays", "veto", "TEXT"),                         # v4: the track's veto details at the moment it was shown
    ("plays", "settings_version", "INTEGER"),          # v4: which settings the play ran under (settings_versions)
    ("plays", "tags", "TEXT"),                         # v4: optional reason tags (JSON list)
    # §20.13 (thread #91): a suggested set is shown only if most of its tracklist is on YouTube Music
    ("set_candidates", "checked", "TEXT"),             # JSON per line: {"v", "a", "t"} found, or null
    ("set_candidates", "found", "INTEGER"),            # lines found on YouTube Music (an upper bound if not searched)
    ("set_candidates", "checked_at", "TEXT"),
    ("set_candidates", "reread", "INTEGER"),           # 1: its tracklist is to be read again (thread #132), 2: claimed
    ("set_lines", "hint", "TEXT"),                     # JSON {"v", "a", "t"}: found when the set was suggested
    ("set_lines", "shazam", "TEXT"),                   # JSON {"a", "t", "isrc", "n"}: named by Shazam (§20.17)
    # thread #100: a suggested set's audio, downloaded (~130 kbps) before I listen, so it can be previewed in the app
    ("set_candidates", "preview_track_id", "INTEGER"),  # its track (origin 'set', in library/sets/), once downloaded
    ("set_candidates", "preview_error", "TEXT"),       # why the last download failed
    ("set_candidates", "preview_tried_at", "TEXT"),    # … and when (tried again after preview_retry_hours)
    ("folders", "tab", "TEXT NOT NULL DEFAULT 'playlists'"),   # §20.15: the Home tab it's on: 'playlists' | 'sets'
    ("tracks", "grid_fix", "TEXT"),                    # §20.15: my fix to its beat grid, JSON {"beats": ±1–3, "ms": ±}
    # thread #164: a longer or better version of each song (extended.py, carry.py)
    ("tracks", "versions_checked_at", "TEXT"),         # last looked for
    ("tracks", "versions_rate", "INTEGER"),            # the rate its file had then (0: not settled yet, or a DJ set's song)
    ("tracks", "versions_seen", "TEXT"),               # JSON: the versions it had before, and those refused by sound
    ("tracks", "carry", "TEXT"),                       # JSON: the version just replaced (its file, grid, transitions), until the
                                                       # PC has lined the two up
    ("playlists", "locked", "INTEGER NOT NULL DEFAULT 0"),   # §21: my set is complete (no adding, removing, reordering)
]


def _nullable_video_id(conn: sqlite3.Connection) -> None:
    """v3: candidates.video_id may be NULL (matched on YouTube Music only when selected for the pool).

    SQLite can't drop a NOT NULL constraint, so the table is rebuilt from its current definition.
    """
    col = next(r for r in conn.execute("PRAGMA table_info(candidates)") if r["name"] == "video_id")
    if not col["notnull"]:
        return
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'candidates'").fetchone()[0]
    new_sql = re.sub(r"video_id(\s+)TEXT NOT NULL", r"video_id\1TEXT", sql, count=1)
    cols = ", ".join(r["name"] for r in conn.execute("PRAGMA table_info(candidates)"))
    conn.execute("PRAGMA foreign_keys = OFF")
    with conn:
        conn.execute(re.sub(r'CREATE TABLE\s+(IF NOT EXISTS\s+)?"?candidates"?', "CREATE TABLE candidates_new",
                            new_sql, count=1))
        conn.execute(f"INSERT INTO candidates_new ({cols}) SELECT {cols} FROM candidates")
        conn.execute("DROP TABLE candidates")
        conn.execute("ALTER TABLE candidates_new RENAME TO candidates")
    conn.execute("PRAGMA foreign_keys = ON")


# v5 (SPEC.md §18.2): each playlist's Find music session has its own database, so the v4 machinery (pulls, pool,
# veto, plays) works unchanged inside it. SESSION names the playlist whose session a request or background job
# works on; None = the library database (playlists, library tracks, jobs).
SESSION: ContextVar[int | None] = ContextVar("session", default=None)
_CURRENT = object()


def session_path(playlist_id: int) -> Path:
    return path("data") / "sessions" / f"playlist-{playlist_id}.db"


def audio_in_use(rel: str, skip: sqlite3.Connection | None = None) -> bool:
    """Whether an audio file is still referenced by any database (the library or a playlist's Find music) other
    than `skip`'s. Pool files are named by YouTube video, so two playlists finding the same track share one file:
    it may only be deleted or moved once nobody else points at it."""
    dbs = [path("db")] + sorted((path("data") / "sessions").glob("playlist-*.db"))
    skip_file = None
    if skip is not None:
        skip_file = Path(skip.execute("PRAGMA database_list").fetchone()[2] or "").resolve()
    for f in dbs:
        if not f.exists() or (skip_file and f.resolve() == skip_file):
            continue
        c = sqlite3.connect(f, timeout=30)
        try:
            if c.execute("SELECT 1 FROM tracks WHERE file_path = ? LIMIT 1", (rel,)).fetchone():
                return True
            if c.execute("SELECT name FROM sqlite_master WHERE name = 'plays'").fetchone() and \
                    c.execute("SELECT 1 FROM plays WHERE undo_path = ? LIMIT 1", (rel,)).fetchone():
                return True
        finally:
            c.close()
    return False


def release_audio(conn: sqlite3.Connection, rel: str | None) -> None:
    """Delete a pool / undo audio file this database no longer points at, unless another database still does."""
    if not rel:
        return
    if conn.execute("SELECT 1 FROM tracks WHERE file_path = ? LIMIT 1", (rel,)).fetchone():
        return
    if not audio_in_use(rel, skip=conn):
        resolve(rel).unlink(missing_ok=True)


def connect(session=_CURRENT) -> sqlite3.Connection:
    """The current session's database (see SESSION), a given playlist's session, or (None) the library database."""
    pid = SESSION.get() if session is _CURRENT else session
    target = path("db") if pid is None else session_path(pid)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # downloads write while other commands read
    conn.executescript(SCHEMA)
    for table, column, definition in MIGRATIONS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError as e:      # another connection (a background thread) added it first
                if "duplicate column" not in str(e):
                    raise
    _nullable_video_id(conn)
    return conn


def connect_library() -> sqlite3.Connection:
    return connect(None)


def log_event(conn: sqlite3.Connection, kind: str, play_id: int | None = None, **data) -> None:
    """Record an operational event in the DB and the log file."""
    with conn:
        conn.execute("INSERT INTO events (kind, play_id, data) VALUES (?, ?, ?)",
                     (kind, play_id, json.dumps(data, default=str)))
    log.info("%s%s %s", kind, f" play={play_id}" if play_id else "", json.dumps(data, default=str))


def setup_logging() -> None:
    """Log to data/music-hunter.log (rotated) as well as the terminal."""
    from logging.handlers import RotatingFileHandler

    path("data").mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("music_hunter")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file = RotatingFileHandler(path("data") / "music-hunter.log", maxBytes=5_000_000, backupCount=5)
    file.setFormatter(fmt)
    root.addHandler(file)


# Songs worth their 256 kbps file (and an extended-mix check): in a playlist, or starred in a DJ set, or in a set that
# syncs to the laptop. A set's other songs are for listening along with the set, so ~130 kbps does (thread #91); one I
# star, add to a playlist or + in Find music gets its 256 kbps file then.
KEEPERS = ("(SELECT pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id"
           " WHERE p.kind != 'set' OR coalesce(pt.stars, 0) > 0"
           " OR EXISTS (SELECT 1 FROM settings s WHERE s.key = 'sync:' || p.id AND s.value = 'true'))")

# A DJ set's own audio (thread #100): fetched again as M4A, ~256 kbps where YouTube offers it, once the set is saved.
# Tried once per sign-in (a 1–3 hour file isn't fetched again every day for a format a DJ set rarely has); not for
# Mixcloud sets (no M4A there). Not in KEEPERS: no extended-mix check for a set.
SET_AUDIO = ("(SELECT s.track_id FROM sets s WHERE s.track_id IS NOT NULL AND s.source = 'youtube')")


def get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_setting(conn: sqlite3.Connection, key: str, value, log: bool = True) -> None:
    with conn:
        conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                     (key, json.dumps(value)))
    if log:
        log_event(conn, "setting_changed", key=key, value=value)


def store_embedding(conn: sqlite3.Connection, track_id: int, model: str, emb) -> None:
    """Replace a track's embedding and per-chunk embeddings (emb: embedding.TrackEmbedding)."""
    conn.execute("DELETE FROM chunk_embeddings WHERE track_id=?", (track_id,))
    conn.execute(
        "INSERT OR REPLACE INTO track_embeddings (track_id, model, dim, n_chunks, embedding)"
        " VALUES (?, ?, ?, ?, ?)", (track_id, model, emb.track.size, len(emb.chunks), to_blob(emb.track)))
    conn.executemany(
        "INSERT INTO chunk_embeddings (track_id, chunk_index, start_s, end_s, embedding) VALUES (?, ?, ?, ?, ?)",
        [(track_id, i, s, e, to_blob(c)) for i, (c, (s, e)) in enumerate(zip(emb.chunks, emb.spans))])


def to_blob(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)
