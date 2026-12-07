# Offline catalogue matcher

This standalone tool uses Python 3.12 and the standard library.

## Run it locally

Create a UTF-8 file named `catalogue.json` with a JSON array of track records.
This example names a synthetic track and requires no media file.

```json
[
  {
    "id": "example-1",
    "filename": "01 - Amber Signal.opus",
    "title": "Amber Signal",
    "artist": "Marble Circuit",
    "album": "Tin Skies"
  }
]
```

```sh
python3 catalogue_matcher.py catalogue.json "Marble Circuit Amber Signal"
```

```json
{"status": "match", "candidates": [{"id": "example-1", "score": 100, "kind": "exact"}]}
```

The command returns JSON and exits with status 0 for each valid outcome.
Invalid metadata, unreadable input, and invalid arguments exit with status 2.
An `ambiguous` result lists the competing IDs for a caller to disambiguate.
A `no_match` result has an empty candidate array.

## Reuse the matcher

Call `match_catalogue(query, tracks)` with an iterable of `Track` values.
Each track has a unique, nonblank opaque string `id` and a nonblank `filename`.
The `title`, `artist`, and `album` tags are optional strings. Omitted, null,
blank, or punctuation-only tags contribute no terms. The caller supplies
any available tags and keeps the mapping from returned IDs to its own
catalogue items. The matcher reads no files and makes no network calls.
The JSON example is the standalone command's input contract.

The matcher compares the basename and title, plus title combinations with
artist and album. With a missing title, it uses the filename stem for these
combinations. It ignores case, Unicode compatibility differences, punctuation,
spacing, recognized audio extensions, and common track-number prefixes in
filenames. It keeps title qualifiers such as “Live” and retains diacritics.
Artist and album alone do not generate search aliases.

- One exact match returns `match` with a score of 100. Multiple exact matches
  return `ambiguous`, ordered by ID. Exact results take precedence over fuzzy results.
- Fuzzy matching compares normalized strings with the same word count using
  the rounded Python `SequenceMatcher` ratio on a 0–99 scale. Queries shorter
  than six non-space characters qualify for exact matching only. The best
  fuzzy score must reach 86. Every candidate within six points of that score
  remains eligible, including a runner-up below 86. More than one eligible
  candidate yields `ambiguous`, ordered by score and then ID.
- Short queries, missing metadata, additional words and different spellings can
  reduce recall. Scores are similarity heuristics and have no measured
  precision or recall on a real catalogue.

## Tests

Run `python -m unittest discover -s tests -p test_catalogue_matcher.py -v`.
