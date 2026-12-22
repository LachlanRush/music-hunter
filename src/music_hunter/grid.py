"""Beat grid and phrase marks for DJing (2026-11-13, feedback #54): every beat, which beat starts a bar, and phrase
starts every 8 bars, lined up on the drop, so marks in Rekordbox fall where the music changes.

Electronic dance tracks keep one tempo, so the grid is a straight line: the tempo (a whole BPM where it fits) and the
time of one beat, found from the kicks. The bar and phrase starts are anchored on the drop: the beat after which the low end
(kick and bass) comes back hardest after a quieter stretch. Sections in this music change every 8 or 16 bars, so
counting 8-bar phrases from the drop lines up with the other changes too; how well they line up is reported as
`agreement` (the share of the track's clearest changes that land on a phrase start).

Runs on the PC (librosa); the result is a few numbers per track.
"""

from dataclasses import dataclass

import numpy as np

SR = 22050
HOP = 256


@dataclass
class Grid:
    bpm: float              # exact tempo of the grid
    first_beat: float       # seconds: the first beat at or after 0 that starts a bar (Rekordbox's Inizio)
    drop: float             # seconds: the drop (a bar and phrase start)
    phrase_bars: int        # bars per phrase (8)
    agreement: float        # share of the clearest changes that land on a phrase start (0–1)

    def beats(self, duration: float) -> np.ndarray:
        p = 60.0 / self.bpm
        return np.arange(self.first_beat, duration, p)

    def phrase_starts(self, duration: float, bars: int | None = None) -> np.ndarray:
        """Every `bars` bars (default: a phrase) through the track, through the drop."""
        step = 60.0 / self.bpm * 4 * (bars or self.phrase_bars)
        t = self.drop - step * np.floor(self.drop / step)
        return np.arange(t, duration, step)


def _bands(y: np.ndarray, sr: int):
    import librosa

    S = np.abs(librosa.stft(y, n_fft=2048, hop_length=HOP))
    f = librosa.fft_frequencies(sr=sr, n_fft=2048)
    low = S[(f >= 30) & (f < 150)].sum(0)                      # kick and bass
    full = S.sum(0)
    chroma = librosa.feature.chroma_stft(S=S ** 2, sr=sr)      # the notes: chords change on the bar
    return low, full, chroma


def _flux(x: np.ndarray) -> np.ndarray:
    """How sharply the level rises, frame by frame."""
    return np.maximum(0, np.diff(np.log1p(x * 10), prepend=0))


def _mean_at(env: np.ndarray, t0: float, period: float, dur: float) -> float:
    t = np.arange(t0, dur, period)
    fr = np.clip(np.round(t * SR / HOP).astype(int), 0, len(env) - 1)
    return float(env[fr].mean())


def _tempo_phase(kick: np.ndarray, bpm0: float, dur: float) -> tuple[float, float]:
    """The straight grid near bpm0 whose beats sit on the kicks. Tracks are made at a whole tempo, so a whole BPM is
    taken when it fits the kicks about as well (checked against Rekordbox on 32 songs, 2026-11-14: our tempo was off
    by up to 1.3 BPM on 16 of them, a few hundred ms out after four minutes; whole BPMs matched 30)."""
    best = (-1.0, bpm0, 0.0)
    for bpm in np.arange(bpm0 - 0.6, bpm0 + 0.6001, 0.02):
        p = 60.0 / bpm
        for t0 in np.arange(0, p, 0.004):
            s = _mean_at(kick, t0, p, dur)
            if s > best[0]:
                best = (s, float(bpm), float(t0))
    s, bpm, t0 = best
    whole = round(bpm)
    p = 60.0 / whole
    phases = np.arange(0, p, 0.002)
    scores = [_mean_at(kick, x, p, dur) for x in phases]
    if max(scores) >= 0.85 * s:     # (0.97 until 2026-12-20: Rekordbox read two of ours at 131.96 as 132, fitting 0.88–0.95)
        return float(whole), float(phases[int(np.argmax(scores))])
    return bpm, t0


def _fine_phase(env: np.ndarray, t0: float, p: float, dur: float, reach: float | None = None) -> float:
    """The exact beat position: where the whole sound's attacks line up best, within a quarter beat of the kicks'
    (the kick's low end peaks ~35 ms after its attack; searching only near the kicks keeps off-beat hats out)."""
    xs = np.arange(len(env)) * HOP / SR
    best = (-1.0, t0)
    reach = p / 4 if reach is None else reach
    for o in np.arange(-reach, reach, 0.001):
        t = np.arange(t0 + o, dur, p)
        t = t[t >= 0]
        s = float(np.interp(t, xs, env).mean())
        if s > best[0]:
            best = (s, t0 + o)
    return best[1] % p


def _per(x: np.ndarray, times: np.ndarray, fps: float) -> np.ndarray:
    """Mean of each stretch between the given times (1-D or 2-D, along the last axis)."""
    fr = np.clip(np.round(times * fps).astype(int), 0, x.shape[-1] - 1)
    edges = np.append(fr, x.shape[-1])
    return np.stack([x[..., a:b].mean(-1) if b > a else x[..., a] for a, b in zip(edges[:-1], edges[1:])], -1)


def _phrase(lowb: np.ndarray, fullb: np.ndarray, phrase_bars: int) -> tuple[int, float]:
    """Phrases, from each bar's low end and overall level: of the `phrase_bars` possible phrase starts, the one that
    sits on the biggest bar-to-bar changes across the whole track; the drop (the biggest rise of the low end after a
    quieter stretch) counts double, as the strongest single landmark. Returns the drop's bar, moved onto the nearest
    phrase start, and the share of the clearest changes that land on a phrase start.
    Against hand-set drops on 14 songs (2026-11-14): on Rekordbox's bars, the phrase lines passed through 12."""
    n = len(lowb)
    nov = np.r_[0, np.abs(np.diff(np.log(lowb + 1e-9) + np.log(fullb + 1e-9)))]
    rise = np.full(n, -np.inf)                         # the drop: low end over the next 8 bars vs the previous 4
    for i in range(4, n - 8):
        rise[i] = lowb[i:i + 8].mean() / (lowb[i - 4:i].mean() + 1e-9)
    drop_bar = int(np.argmax(rise)) if n > 12 else 0
    weights = nov.copy()
    weights[drop_bar] += nov.max()
    k = int(np.argmax([weights[j::phrase_bars].sum() for j in range(phrase_bars)]))
    drop_bar = k + phrase_bars * int(round((drop_bar - k) / phrase_bars))
    drop_bar = min(max(drop_bar, k), k + phrase_bars * ((n - 1 - k) // phrase_bars))
    top = np.argsort(-nov)[:max(4, n // 16)]
    agree = float(np.mean([(b - k) % phrase_bars == 0 for b in top]))
    return drop_bar, agree


def rekordbox_downbeats(markers: list, duration: float) -> list[float]:
    """Every bar's first beat from Rekordbox's grid: its TEMPO markers [(Inizio, Bpm, Battito)], each holding until
    the next (Rekordbox adds one where the bars shift mid-track); Battito is the beat's place in its bar (1–4).
    Times as Rekordbox gives them. A segment's bars stop half a beat before the next marker: its Inizio is rounded to
    the ms, so a marker on a bar line would otherwise give that bar twice, numbering every later bar one too high
    (2026-12-20: Feel The Pressure's marker at 69.392 s, I Believe's at 15 s)."""
    out = []
    ms = sorted(markers)
    for i, (start, bpm, beat) in enumerate(ms):
        end = ms[i + 1][0] if i + 1 < len(ms) else duration
        p = 60.0 / bpm
        t = start + ((5 - int(beat)) % 4) * p
        while t < end - (p / 2 if i + 1 < len(ms) else 1e-6):
            out.append(round(t, 4))
            t += 4 * p
    return out


def phrases(y: np.ndarray, sr: int, downbeats: list[float], phrase_bars: int = 8) -> tuple[int, float] | None:
    """Phrases on bars someone else found (Rekordbox's): the drop's bar index and the agreement, as in analyse."""
    import librosa

    if sr != SR:
        y = librosa.resample(y, orig_sr=sr, target_sr=SR)
    low, full, _ = _bands(y, SR)
    keep = [i for i, t in enumerate(downbeats) if 0 <= t < len(y) / SR - 1]
    if len(keep) < 2 * phrase_bars:
        return None
    bars, i0, fps = np.asarray([downbeats[i] for i in keep]), keep[0], SR / HOP
    drop_bar, agree = _phrase(_per(low, bars, fps), _per(full, bars, fps), phrase_bars)
    return i0 + drop_bar, agree


def end_phrases(y: np.ndarray, sr: int, downbeats: list[float], phrase_bars: int = 8,
                window: int = 48) -> tuple[int, int | None] | None:
    """Where the music ends, when the end of the track shows its own phrases, and where those phrases begin
    (2026-12-20): a few songs put 2 or 4 extra bars in mid-song (Can't Wait On You's break, 234's), so their later
    phrases sit off those counted from the start, and marks counted back from the end belong on the end's own phrase
    lines, back to the extra bars only.

    The music ends after the last bar still near the track's usual level, less a last hit dying away. Its line counts
    only if the changes over the `window` bars before it (each beat of each bar against the bar before: fills and new
    parts) fall mostly on bars that line up with it, or in the bar before those (the fills ending a phrase): a short
    tail after the last phrase (Trentino's 4 bars) or a fade doesn't. The end's phrases then reach back to the line
    (`split`) before which the changes line up better with other phrases (the start's); None: the whole track's
    changes line up with the end's. Returns (end, split) as bar indices (end can be one past the last bar), or None."""
    import librosa

    if sr != SR:
        y = librosa.resample(y, orig_sr=sr, target_sr=SR)
    dur = len(y) / SR
    idx = [i for i, t in enumerate(downbeats) if 0 <= t < dur]
    if len(idx) < window + 2 * phrase_bars:
        return None
    i0, keep = idx[0], list(downbeats[idx[0]:idx[-1] + 1])
    low, full, _ = _bands(y, SR)
    beat = float(np.median(np.diff(keep))) / 4
    beats = np.concatenate([[b + k * beat for k in range(4)] for b in keep])
    fps = SR / HOP
    lo = np.log(_per(low, beats, fps) + 1e-9).reshape(-1, 4)
    fu = np.log(_per(full, beats, fps) + 1e-9).reshape(-1, 4)
    level = fu.mean(1)
    loud = np.flatnonzero(level > np.median(level) - 2.5)
    if len(loud) == 0:
        return None
    end = int(loud[-1]) + 1
    while end >= 2 and level[end - 1] < level[end - 2] - 1.0:   # (the last hit dying away: not a bar of music)
        end -= 1
    if end - window < phrase_bars:
        return None
    x = np.concatenate([lo, fu], 1)
    change = np.r_[0, np.abs(np.diff(x, axis=0)).sum(1)][:end]
    bar = np.arange(end)
    on = lambda k: ((bar - k) % phrase_bars == 0) | ((bar - k) % phrase_bars == phrase_bars - 1)   # line or its fill
    r = end % phrase_bars
    tail = slice(end - window, end)
    share = np.array([change[tail][on(k)[tail]].sum() for k in range(phrase_bars)]) / (change[tail].sum() or 1.0)
    if share[r] < 0.5 or share[r] < share.max():
        return None
    # the end's phrases reach back to `split`: before it, the changes line up best with some other phrases
    # (a quarter more of the changes on phrases than with the end's all through: on the Untitled set's 21 songs the
    # three with bars added gained 93–150 %, the others at most 1 %, from their first bars)
    best, split = 1.25 * change[on(r)].sum(), None
    for line in range(r + phrase_bars, end - window + 1, phrase_bars):
        before = max(change[:line][on(k)[:line]].sum() for k in range(phrase_bars) if k != r)
        score = before + change[line:][on(r)[line:]].sum()
        if score > best:
            best, split = score, line
    return i0 + end, (i0 + split if split is not None else None)


def analyse(y: np.ndarray, sr: int, bpm_hint: float | None = None, phrase_bars: int = 8) -> Grid | None:
    import librosa

    if sr != SR:
        y = librosa.resample(y, orig_sr=sr, target_sr=SR)
    f = features(y)
    if not bpm_hint:
        onset = librosa.onset.onset_strength(y=y, sr=SR, hop_length=HOP)
        bpm_hint = float(np.atleast_1d(librosa.feature.tempo(onset_envelope=onset, sr=SR, hop_length=HOP))[0])   # (librosa.beat.tempo: gone in 1.0)
    return decide(f, bpm_hint, phrase_bars)


def features(y: np.ndarray) -> dict:
    """What the grid is worked out from (audio at SR), kept apart so it can be measured once and tried many ways."""
    import librosa

    S = np.abs(librosa.stft(y, n_fft=2048, hop_length=HOP))
    f = librosa.fft_frequencies(sr=SR, n_fft=2048)
    band = lambda a, b: S[(f >= a) & (f < b)].sum(0)
    return {"low": band(30, 150), "lowmid": band(150, 400), "mid": band(400, 2000), "full": S.sum(0),
            "chroma": librosa.feature.chroma_stft(S=S ** 2, sr=SR), "dur": len(y) / SR}


def _on_the_beat(f: dict, t0: float, p: float, dur: float) -> float:
    """The beat or the off-beat half a beat on, whichever the kick's body sits on: the level at 150–400 Hz and
    400–2000 Hz, not the low end (2026-12-20). Hard techno's bass hits between the kicks and pulled the grid onto
    it; against Rekordbox's beats on 173 songs this level picked the beat over the off-beat on 151, the low end's
    attacks on 136 (a weighting of 12 such measures fitted to those songs did no better: 150, each judged by a fit
    without it). Grids matching Rekordbox's (tempo, every beat within 25 ms, bar 1): 118 → 121 of 173."""
    if "lowmid" not in f:
        return t0
    def lean(t):                                 # > 0: the kick's body is on t rather than half a beat on
        out = 0.0
        for k in ("lowmid", "mid"):
            env = np.log1p(f[k] * 10)
            on, off = _mean_at(env, t % p, p, dur), _mean_at(env, (t + p / 2) % p, p, dur)
            out += (on - off) / (abs(on) + abs(off) + 1e-9)
        return out
    if lean(t0) >= 0:
        return t0
    return _fine_phase(_flux(f["full"]), t0 + p / 2, p, dur, reach=p / 8)


def tempo_range() -> tuple[float, float]:
    """The tempos a song can have: [bpm] min to max + 2 (a little over for d&b's 174–176)."""
    from .config import CONFIG

    return float(CONFIG["bpm"]["min"]), float(CONFIG["bpm"]["max"]) + 2


def decide(f: dict, bpm_hint: float | None, phrase_bars: int = 8) -> Grid | None:
    """The grid from features(): tempo, beats, bar 1 and phrases."""
    low, full, chroma, dur = f["low"], f["full"], f["chroma"], f["dur"]
    sr = SR
    fps = sr / HOP
    if dur < 30 or not bpm_hint:
        return None
    # The beats (2026-11-14, against Rekordbox's grids on 32 songs): tempo and which beat from the kick, the exact
    # position from the whole sound. Before, onsets of everything picked the beat, and 21 of 32 grids sat half a beat
    # out, on the off-beat hats and bass.
    # The tempo reading can be 2:3 out (a dotted rhythm: Love Again read 93.6, really 140): of the reading and its 3:2
    # and 2:3, the one whose beats sit best on the kicks (2026-12-18, against Rekordbox's grids on 28 songs: the right
    # tempo won on all of them; tempo right on 24 → 27).
    # Only for a clear kick pattern well ahead of the reading's: Benwal – Dive (its tempo drifts: 9 markers in
    # Rekordbox) fits no straight grid, and its weak kicks favoured 2:3 by chance.
    kick = _flux(low)
    bpm, t0 = _tempo_phase(kick, bpm_hint, dur)
    first = _mean_at(kick, t0, 60.0 / bpm, dur)
    best = (first, bpm, t0)
    # Only within the range tempos are measured in ([bpm] min to max + 2, as tempo.core_from): with 200 as the top,
    # Late Monday (Olivier Berge Remix), read 130, took its 3:2 and became 195 (#164, 2026-12-21).
    lo, hi = tempo_range()
    for h in (bpm_hint * 1.5, bpm_hint / 1.5):
        if not lo <= h <= hi:
            continue
        b_, t_ = _tempo_phase(kick, h, dur)
        sc = _mean_at(kick, t_, 60.0 / b_, dur)
        if sc >= 0.15 and sc > 1.25 * first and sc > best[0]:
            best = (sc, b_, t_)
    bpm, t0 = best[1], best[2]
    period = 60.0 / bpm
    t0 = _fine_phase(_flux(full), t0, period, dur)
    t0 = _on_the_beat(f, t0, period, dur)
    per = lambda x, times: _per(x, times, fps)
    # Bar 1: the beat where the notes change most (chords move on the bar) and the low end changes most, beat by
    # beat. Against Rekordbox's bar 1 on 32 songs (2026-11-14): 27 the same, against 21 from bar-level loudness.
    beats_t = np.arange(t0, dur - period, period)
    if len(beats_t) < 64:
        return None
    C = per(chroma, beats_t)
    C = C / (np.linalg.norm(C, axis=0) + 1e-9)
    chord = np.r_[0, 1 - (C[:, 1:] * C[:, :-1]).sum(0)]
    bass = np.r_[0, np.abs(np.diff(np.log(per(low, beats_t) + 1e-9)))]
    z = lambda v: (v - v.mean()) / (v.std() + 1e-9)
    score = z(np.array([chord[i::4].mean() for i in range(4)])) + z(np.array([bass[i::4].mean() for i in range(4)]))
    # Rekordbox starts bar 1 on the first beat the low end comes in on (2026-12-20, against Rekordbox's bars on 44
    # songs: that beat alone was its bar 1 on 40, the notes and bass changes above on 37, both together on 41). It
    # counts unless the changes above disagree strongly. (The beat just before t0 counts if the song starts on it.)
    lead = t0 - period > -0.12
    on = per(low, np.clip(np.r_[t0 - period, beats_t] if lead else beats_t, 0, None))
    first = int(np.argmax(on > 0.1 * np.median(on))) - int(lead)   # (-20 dB under its typical level)
    score[first % 4] += 4
    r = int(np.argmax(score))
    bars_t = np.arange(t0 + r * period, dur - 4 * period, 4 * period)
    if len(bars_t) < 2 * phrase_bars:
        return None
    first_bar = float(bars_t[0])
    drop_bar, agree = _phrase(per(low, bars_t), per(full, bars_t), phrase_bars)
    drop = float(bars_t[drop_bar])
    return Grid(bpm=bpm, first_beat=float(first_bar), drop=drop, phrase_bars=phrase_bars, agreement=agree)
