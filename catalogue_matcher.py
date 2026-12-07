"""Match a query against metadata supplied by an offline caller."""

import argparse
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
from typing import Literal
import unicodedata


_AUDIO_SUFFIXES = frozenset({
    "aac", "aif", "aiff", "alac", "flac", "m4a", "m4b", "mp3", "mp4",
    "oga", "ogg", "opus", "wav", "webm", "wma",
})
_TRACK_PREFIX = re.compile(r"^\d{1,3}\s*[-_.]\s+|^\d{1,3}_+")
_MIN_FUZZY_SCORE = 86
_AMBIGUITY_MARGIN = 6


@dataclass(frozen=True, slots=True)
class Track:
    id: str
    filename: str
    title: str | None = None
    artist: str | None = None
    album: str | None = None

    def __post_init__(self) -> None:
        for name in ("id", "filename"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonblank string")
        for name in ("title", "artist", "album"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or null")


@dataclass(frozen=True, slots=True)
class Candidate:
    id: str
    score: int
    kind: Literal["exact", "fuzzy"]


@dataclass(frozen=True, slots=True)
class MatchResult:
    status: Literal["match", "ambiguous", "no_match"]
    candidates: tuple[Candidate, ...] = ()


def _normalize(value: str | None) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join("".join(
        char if unicodedata.category(char)[0] in "LNM" else " "
        for char in value
    ).split())


def _strip_audio_suffix(value: str) -> str:
    stem, _, suffix = value.rpartition(".")
    return stem if stem and suffix.lower() in _AUDIO_SUFFIXES else value


def _aliases(track: Track) -> set[str]:
    basename = track.filename.replace("\\", "/").rsplit("/", 1)[-1]
    stem = _strip_audio_suffix(basename)
    bare_stem = _normalize(_TRACK_PREFIX.sub("", stem))
    title = _normalize(track.title) or bare_stem
    artist = _normalize(track.artist)
    album = _normalize(track.album)
    aliases = {_normalize(stem), bare_stem, title}
    if title and artist:
        aliases.update((f"{artist} {title}", f"{title} {artist}"))
    if title and album:
        aliases.add(f"{title} {album}")
    if title and artist and album:
        aliases.update((f"{artist} {title} {album}", f"{title} {artist} {album}"))
    return aliases - {""}


def match_catalogue(query: str, tracks: Iterable[Track]) -> MatchResult:
    """Return one match, ranked ambiguous candidates, or no match."""
    normalized_query = _normalize(query)
    queries = {normalized_query, _normalize(_strip_audio_suffix(query.strip()))} - {""}
    exact = []
    fuzzy = []
    seen_ids = set()
    for track in tracks:
        if track.id in seen_ids:
            raise ValueError("track IDs must be unique")
        seen_ids.add(track.id)
        aliases = _aliases(track)
        if queries & aliases:
            exact.append(Candidate(track.id, 100, "exact"))
            continue
        if len(normalized_query.replace(" ", "")) < 6:
            continue
        score = max((
            round(100 * SequenceMatcher(None, normalized_query, alias, autojunk=False).ratio())
            for alias in aliases
            if alias.count(" ") == normalized_query.count(" ")
        ), default=0)
        if score >= _MIN_FUZZY_SCORE - _AMBIGUITY_MARGIN:
            fuzzy.append(Candidate(track.id, min(score, 99), "fuzzy"))

    if exact:
        finalists = tuple(sorted(exact, key=lambda candidate: candidate.id))
    elif fuzzy:
        fuzzy.sort(key=lambda candidate: (-candidate.score, candidate.id))
        best = fuzzy[0].score
        if best < _MIN_FUZZY_SCORE:
            return MatchResult("no_match")
        finalists = tuple(candidate for candidate in fuzzy
                          if best - candidate.score <= _AMBIGUITY_MARGIN)
    else:
        return MatchResult("no_match")
    return MatchResult("match" if len(finalists) == 1 else "ambiguous", finalists)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalogue", type=Path, help="local UTF-8 JSON array of track metadata")
    parser.add_argument("query", help="track query")
    args = parser.parse_args()
    try:
        rows = json.loads(args.catalogue.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("catalogue must be an array of track objects")
        result = match_catalogue(args.query, (Track(**row) for row in rows))
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(result)))


if __name__ == "__main__":
    main()
