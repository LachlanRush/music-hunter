"""Lining up two versions of one recording (thread #164): where each stretch of the old one sits in the new one, so a
song's beat grid, my grid fix and its saved transitions can be carried over when it's swapped for a longer version.

An extended mix adds an intro and an outro, and often bars in the middle, so one offset isn't enough: the result is a
list of stretches [from, to, offset] (seconds in the old version; the same moment in the new one is at t + offset).

1. The old version is cut into windows; each is searched for in the whole new version by its spectrum (24 mel bands).
   Dance music repeats itself, so a window fits in several places: the path through them that jumps least wins.
2. Each stretch's offset is refined to the sample on the waveforms themselves. The same recording matches there even
   from another encoder; a copy at a slightly different speed doesn't hold one offset, and is given up on.
3. A stretch's ends are moved to where the two versions stop sounding the same.

Runs on the PC (librosa); the Pi does the rest (carry.py).
"""

import numpy as np

SR = 22050
HOP = 512
FPS = SR / HOP
WINDOW_S = 12.0
STEP_S = 3.0
MIN_FIT = 0.80             # a window counts as found from this correlation (the same recording: 0.9 and up)
JUMP = 0.25                # what a jump must gain over staying at the same offset
MIN_STRETCH_S = 8.0


def _bands(y: np.ndarray) -> np.ndarray:
    """Log-mel bands, each less its running mean (so an equaliser or loudness difference doesn't matter)."""
    import librosa
    from scipy.ndimage import uniform_filter1d

    S = librosa.feature.melspectrogram(y=y, sr=SR, n_fft=2048, hop_length=HOP, n_mels=24, fmin=40, fmax=9000)
    x = np.log(S + 1e-6 * float(S.max() or 1.0))
    return (x - uniform_filter1d(x, int(4 * FPS), axis=1)).astype(np.float32)


def _search(win: np.ndarray, new: np.ndarray, energy: np.ndarray) -> np.ndarray:
    """The window's correlation with the new version at every start frame."""
    from scipy.signal import fftconvolve

    n = win.shape[1]
    dot = fftconvolve(new, win[:, ::-1], mode="valid", axes=1).sum(0)
    local = energy[n:] - energy[:-n]
    return dot / (np.sqrt(np.maximum(local, 1e-9)) * (np.linalg.norm(win) + 1e-9))


def _refine(old: np.ndarray, new: np.ndarray, t: float, off: float, reach: float = 0.05, length: float = 3.0):
    """(exact offset, waveform correlation) of `length` s of the old version from t, near the rough offset."""
    from scipy.signal import fftconvolve

    n, r = int(length * SR), int(reach * SR)
    a = int(t * SR)
    b = int(round((t + off) * SR)) - r
    if a < 0 or b < 0 or a + n > len(old) or b + n + 2 * r > len(new):
        return None
    x, y = old[a:a + n], new[b:b + n + 2 * r]
    c = fftconvolve(y, x[::-1], mode="valid")
    e = np.cumsum(np.r_[0.0, y.astype(np.float64) ** 2])
    c = c / (np.sqrt(np.maximum(e[n:] - e[:-n], 1e-9)) * (np.linalg.norm(x) + 1e-9))
    i = int(np.argmax(c))
    return (b + i - a) / SR, float(c[i])


def align(old: np.ndarray, new: np.ndarray) -> list[list[float]]:
    """[[from, to, offset], …] in seconds, in order; [] when the two can't be lined up. Audio at SR."""
    A, B = _bands(old), _bands(new)
    n, step = int(WINDOW_S * FPS), int(STEP_S * FPS)
    if A.shape[1] < n or B.shape[1] < n:
        return []
    energy = np.r_[0.0, np.cumsum((B.astype(np.float64) ** 2).sum(0))]
    starts = list(range(0, A.shape[1] - n + 1, step))
    places: list[list[tuple[int, float]]] = []          # per window: (offset in frames, fit)
    for s in starts:
        c = _search(A[:, s:s + n], B, energy)
        found = []
        for _ in range(12):
            i = int(np.argmax(c))
            if c[i] < MIN_FIT:
                break
            found.append((i - s, float(c[i])))
            c[max(0, i - 10):i + 11] = -1
        places.append(found)

    # The best path: each window at one of its places (or nowhere, for nothing), never going back in the new version.
    paths: list[tuple[float, int | None, int, tuple | None]] = [(0.0, None, -1, None)]   # score, offset, new frame, before
    for s, found in zip(starts, places):
        more = []
        for off, fit in found:
            best = None
            for p in paths:
                if p[2] >= s + off:                     # (would go back)
                    continue
                stay = p[1] is None or abs(p[1] - off) <= 1
                score = p[0] + (fit - 0.6) - (0.0 if stay else JUMP)
                if best is None or score > best[0]:
                    best = (score, off, s + off, (p, s))
            if best:
                more.append(best)
        paths = sorted(paths + more, key=lambda p: -p[0])[:400]
    p, steps = paths[0], []
    while p[3] is not None:
        steps.append((p[3][1], p[1]))
        p = p[3][0]
    steps.reverse()

    runs: list[list[int]] = []                          # [first window's start, last window's start, offset]
    for s, off in steps:
        if runs and abs(runs[-1][2] - off) <= 1:
            runs[-1][1] = s
        else:
            runs.append([s, s, off])

    out: list[list[float]] = []
    for a, b, off in runs:
        t0, t1 = a / FPS, b / FPS + WINDOW_S
        fine = [r for t in np.linspace(t0 + 0.5, t1 - 4.0, 9) if (r := _refine(old, new, float(t), off / FPS)) and r[1] >= 0.5]
        if len(fine) < 3:
            continue
        offs = np.array([r[0] for r in fine])
        mid = float(np.median(offs))
        if np.mean(np.abs(offs - mid) <= 0.004) < 0.6:  # (the offset drifts: another speed)
            continue
        t0, t1 = _edges(A, B, t0, t1, mid)
        if out and abs(out[-1][2] - mid) <= 0.004:
            out[-1][1] = max(out[-1][1], t1)
        else:
            if out:
                t0 = max(t0, out[-1][1])                # (never overlapping)
            if t1 - t0 >= MIN_STRETCH_S:
                out.append([t0, t1, mid])
    return [[round(a, 3), round(b, 3), round(o, 4)] for a, b, o in out]


def _edges(A: np.ndarray, B: np.ndarray, t0: float, t1: float, off: float) -> tuple[float, float]:
    """The stretch moved out (or in) to where the two versions sound the same at this offset, second by second."""
    k = int(round(off * FPS))
    lo, hi = max(0, -k), min(A.shape[1], B.shape[1] - k)
    if hi - lo < 2 * FPS:
        return t0, t1
    x, y = A[:, lo:hi], B[:, lo + k:hi + k]
    w = np.ones(int(FPS))
    s = lambda v: np.convolve(v, w, mode="same")
    same = s((x * y).sum(0)) / (np.sqrt(s((x * x).sum(0)) * s((y * y).sum(0))) + 1e-9) >= 0.6
    mid = int(np.clip((t0 + t1) / 2 * FPS - lo, 0, len(same) - 1))
    good = np.flatnonzero(same)
    if not len(good):
        return t0, t1
    mid = int(good[np.argmin(np.abs(good - mid))])
    gap = int(1.0 * FPS)                                # (a second that differs — a tag, a crackle — isn't an end)
    a = b = mid
    while (g := good[(good < a) & (good >= a - gap)]).size:
        a = int(g[0])
    while (g := good[(good > b) & (good <= b + gap)]).size:
        b = int(g[-1])
    return (lo + a) / FPS, (lo + b + 1) / FPS
