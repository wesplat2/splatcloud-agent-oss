import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from catalogue_matcher import Candidate, MatchResult, Track, main, match_catalogue


SYNTHETIC_CATALOGUE = (
    Track("studio", "01 - Paper Lantern.opus", "Paper Lantern", "Juniper Unit", "Tin Skies"),
    Track("other", "paper_lantern.flac", "Paper Lantern", "Cedar Array", "Cloud Hours"),
    Track("bare", r"example\07 - Amber Signal.OGG", artist="Marble Circuit"),
    Track("unicode", "entry-17.wav", "Ｃafé Étoile", "Prism Unit"),
    Track("live", "paper_lantern_live.m4a", "Paper Lantern (Live)", "Juniper Unit"),
)


class CatalogueMatcherTests(unittest.TestCase):
    def test_exact_metadata_and_filename(self):
        queries = {
            "Juniper Unit — Paper Lantern": "studio",
            "paper lantern cedar array": "other",
            "Paper Lantern Tin Skies": "studio",
            "Paper Lantern Juniper Unit Tin Skies": "studio",
            "07 - Amber Signal.ogg": "bare",
            "marble circuit amber signal": "bare",
            "cafe\u0301 e\u0301toile": "unicode",
            "paper lantern (live)": "live",
        }
        for query, expected in queries.items():
            with self.subTest(query=query):
                self.assertEqual(match_catalogue(query, iter(SYNTHETIC_CATALOGUE)),
                                 MatchResult("match", (Candidate(expected, 100, "exact"),)))

    def test_exact_tie_and_order_independence(self):
        expected = MatchResult("ambiguous", (
            Candidate("other", 100, "exact"), Candidate("studio", 100, "exact"),
        ))
        self.assertEqual(match_catalogue("paper lantern", SYNTHETIC_CATALOGUE), expected)
        self.assertEqual(match_catalogue("paper lantern", reversed(SYNTHETIC_CATALOGUE)), expected)

    def test_distinct_fuzzy_winner(self):
        result = match_catalogue("ambar signal", SYNTHETIC_CATALOGUE)
        self.assertEqual(result.status, "match")
        self.assertEqual(result.candidates, (Candidate("bare", 92, "fuzzy"),))

    def test_fuzzy_tie_with_runner_up_below_acceptance_threshold(self):
        rows = (Track("b", "Paper Lantaar.wav"), Track("a", "Paper Lantar.wav"))
        result = match_catalogue("Paper Lantern", rows)
        self.assertEqual(result, MatchResult("ambiguous", (
            Candidate("a", 88, "fuzzy"), Candidate("b", 85, "fuzzy"),
        )))
        self.assertEqual(match_catalogue("Paper Lantern", rows[:1]), MatchResult("no_match"))

    def test_no_match_for_weak_or_incomplete_queries(self):
        for query in ("", "!? ", "Signal", "Juniper Unit", "Tin Skies", "Amber Signal Remix",
                      "Quartz Parade", "ambi"):
            with self.subTest(query=query):
                self.assertEqual(match_catalogue(query, SYNTHETIC_CATALOGUE),
                                 MatchResult("no_match"))
        self.assertEqual(match_catalogue("Amber Signal", ()), MatchResult("no_match"))

    def test_duplicate_ids_are_invalid(self):
        with self.assertRaisesRegex(ValueError, "track IDs must be unique"):
            match_catalogue("amber signal", [SYNTHETIC_CATALOGUE[2]] * 2)


class CatalogueCommandTests(unittest.TestCase):
    def run_command(self, rows, query):
        with tempfile.TemporaryDirectory() as directory:
            catalogue = Path(directory) / "catalogue.json"
            catalogue.write_text(json.dumps(rows), encoding="utf-8")
            stdout, stderr = io.StringIO(), io.StringIO()
            returncode = 0
            with (
                patch.object(sys, "argv", ["catalogue_matcher.py", str(catalogue), query]),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                try:
                    main()
                except SystemExit as error:
                    returncode = error.code
            return SimpleNamespace(returncode=returncode, stdout=stdout.getvalue(), stderr=stderr.getvalue())

    def test_command_output_for_each_outcome(self):
        rows = [
            {"id": "t1", "filename": "Amber Signal.opus", "artist": "Marble Circuit"},
            {"id": "t2", "filename": "amber_signal.wav", "album": None},
        ]
        cases = (
            ("Marble Circuit Amber Signal", "match", ["t1"]),
            ("Amber Signal", "ambiguous", ["t1", "t2"]),
            ("Quartz Parade", "no_match", []),
        )
        for query, status, ids in cases:
            with self.subTest(query=query):
                result = self.run_command(rows, query)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["status"], status)
                self.assertEqual([candidate["id"] for candidate in payload["candidates"]], ids)
                self.assertEqual(result.stderr, "")

    def test_command_reports_fuzzy_score(self):
        result = self.run_command([{"id": "t1", "filename": "Amber Signal.opus"}], "Ambar Signal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "match", "candidates": [{"id": "t1", "score": 92, "kind": "fuzzy"}],
        })

    def test_command_rejects_invalid_metadata(self):
        for rows in ({"id": "t1"}, [{"id": "t1", "filename": ""}],
                     [{"id": "t1", "filename": "sample.opus", "title": 42}]):
            with self.subTest(rows=rows):
                result = self.run_command(rows, "Quartz Parade")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("error:", result.stderr)
