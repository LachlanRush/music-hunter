"""Artist/title normalisation for duplicate and version detection (SPEC.md §4.1 step 4).

A "song" is identified by its normalised title plus its set of normalised artists.
Length/edit labels (Extended Mix, Radio Edit, Original Mix …) are stripped, so
versions of one song share a key; named remixes/edits ("X Remix", "Y Edit") are kept
in the title, so they stay separate tracks.
"""

import re
import unicodedata
from dataclasses import dataclass

from .config import CONFIG

VERSION_LABELS = {l.lower() for l in CONFIG["versions"]["labels"]}

_BRACKETS = re.compile(r"\s*[\(\[]([^\(\)\[\]]*)[\)\]]")
_FEAT = re.compile(r"\b(feat\.?|ft\.?|featuring)\s.*$", re.I)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|(?<=\s)x(?=\s)|\bvs\.?|\bfeat\.?|\bft\.?|\bfeaturing\b|\band\b)\s*", re.I)
_CATALOGUE = re.compile(r"^[A-Z]{1,12}\s?-?\d{2,5}[A-Z]?$")  # e.g. AF001, CATERINCA05


@dataclass(frozen=True)
class Song:
    title: str                  # normalised, version labels removed
    artists: frozenset[str]     # normalised
    is_extended: bool           # carried an "extended" version label

    def same_song(self, other: "Song") -> bool:
        return self.title == other.title and bool(self.artists & other.artists)

    def near_song(self, other: "Song") -> bool:
        """The same song allowing for a hand-written tracklist's slips (thread #102: "Backward Step" for "Backwards
        Step"): a shared artist, and titles equal once plural s and spaces are ignored, or (8+ letters) one letter
        apart, not a digit (so "Spaceman 1" isn't "Spaceman 2")."""
        if not (self.artists & other.artists) or not self.title or not other.title:
            return False
        a, b = _loose(self.title), _loose(other.title)
        return a == b or (min(len(a), len(b)) >= 8 and _one_letter_apart(a, b))


def fold(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['’`]", "", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _loose(folded: str) -> str:
    return "".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in folded.split())


def _one_letter_apart(a: str, b: str) -> bool:
    """One letter changed, added or dropped (not a digit)."""
    if abs(len(a) - len(b)) > 1 or a == b:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        rest_same, changed = a[i + 1:] == b[i + 1:], a[i] + b[i]
    elif len(a) > len(b):
        rest_same, changed = a[i + 1:] == b[i:], a[i]
    else:
        rest_same, changed = a[i:] == b[i + 1:], b[i]
    return rest_same and not any(c.isdigit() for c in changed)


def _is_label(part: str) -> bool:
    return fold(part) in VERSION_LABELS


# "The Trip Extended Remix" is the extended version of "The Trip Remix" (feedback #131: Pasion's extended remix wasn't
# recognised as the same song, so the extended mix was never found for the playlist).
_EXTENDED_IN = re.compile(r"\bextended\s+(?=(?:remix|mix|edit|version|dub|rework|club mix)\b)", re.I)


def _unextend(part: str) -> tuple[str, bool]:
    out = _EXTENDED_IN.sub("", part)
    return out, out != part


def strip_versions(title: str) -> tuple[str, bool]:
    """Remove length/edit labels and featured artists from a title.

    Returns (title without labels, whether an 'extended' label was present).
    Handles "(Extended Mix)", "[Extended mix]", "- Extended Mix", "(Radio-Edit)",
    and mixed brackets like "(Tommy Mc Remix - Edit)" -> "(Tommy Mc Remix)".
    """
    extended = False

    def bracket(m: re.Match) -> str:
        nonlocal extended
        content = m.group(1)
        if _FEAT.match(content.strip()) or _CATALOGUE.match(content.strip()):
            return ""
        parts = [p for p in re.split(r"\s+-\s+", content)]
        kept = []
        for p in parts:
            if _is_label(p):
                extended |= "extended" in fold(p)
            else:
                p, ext = _unextend(p)
                extended |= ext
                kept.append(p)
        return f" ({' - '.join(kept)})" if kept else ""

    out = _BRACKETS.sub(bracket, title)
    # Dash-suffix labels: "234 - Extended Mix", "Trapped - Radio-Edit"
    parts = re.split(r"\s+-\s+", out)
    while len(parts) > 1 and _is_label(parts[-1]):
        extended |= "extended" in fold(parts.pop())
    if len(parts) > 1:                                 # "Pasion - The Trip Extended Remix"
        parts[-1], ext = _unextend(parts[-1])
        extended |= ext
    out = " - ".join(parts)
    out = _FEAT.sub("", out)
    return out.strip(), extended


def split_artists(artist: str) -> frozenset[str]:
    artist = _BRACKETS.sub("", artist)            # "Capron (NL)" -> "Capron"
    return frozenset(a for a in (fold(p) for p in _ARTIST_SPLIT.split(artist)) if a)


def song(artists: list[str] | str, title: str) -> Song:
    if isinstance(artists, str):
        artists = [artists]
    clean, extended = strip_versions(title)
    names = frozenset().union(*(split_artists(a) for a in artists)) if artists else frozenset()
    return Song(fold(clean), names, extended)


def parse_upload(channel: str, title: str) -> tuple[str, str]:
    """User uploads put the channel in the artist field and 'Artist - Title' in the title.

    Returns (artist, title) parsed from the title when it has that form,
    otherwise the channel and title unchanged (often the artist's own channel).
    """
    if " - " in title:
        artist, rest = title.split(" - ", 1)
        rest = _BRACKETS.sub(lambda m: "" if _CATALOGUE.match(m.group(1).strip()) else m.group(0), rest)
        return artist.strip(), rest.strip()
    return channel, title
