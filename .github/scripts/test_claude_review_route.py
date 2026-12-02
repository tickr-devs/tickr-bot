"""Tests of claude_review_route: which changed paths send a review to the critical-path model."""

from __future__ import annotations

import unittest

from claude_review_route import (
    critical_paths,
    decide_from_triage,
    decide_without_triage,
    load_patterns,
)


class LoadPatternsTest(unittest.TestCase):
    def test_skips_comments_and_blank_lines(self) -> None:
        text = "# a comment\n\nsrc/tickr/broker/*\n  config/bot.toml  \n   # indented\n"
        self.assertEqual(load_patterns(text), ["src/tickr/broker/*", "config/bot.toml"])

    def test_empty_file_has_no_patterns(self) -> None:
        self.assertEqual(load_patterns(""), [])


PATTERNS = ["src/tickr/broker/*", "src/tickr/store.py", ".github/claude-review*"]


class CriticalPathsTest(unittest.TestCase):
    def test_folder_pattern_covers_nested_and_new_files(self) -> None:
        paths = ["src/tickr/broker/webull.py", "src/tickr/broker/new/deep.py"]
        self.assertEqual(critical_paths(paths, PATTERNS), paths)

    def test_exact_file(self) -> None:
        self.assertEqual(critical_paths(["src/tickr/store.py"], PATTERNS),
                         ["src/tickr/store.py"])

    def test_other_paths_do_not_match(self) -> None:
        paths = ["src/tickr/brokerage.py", "src/tickr/store.pyc", "docs/store.py", "README.md"]
        self.assertEqual(critical_paths(paths, PATTERNS), [])

    def test_prefix_pattern(self) -> None:
        self.assertEqual(critical_paths([".github/claude-review.md"], PATTERNS),
                         [".github/claude-review.md"])

    def test_case_sensitive(self) -> None:
        self.assertEqual(critical_paths(["SRC/tickr/store.py"], PATTERNS), [])

    def test_no_patterns_no_match(self) -> None:
        self.assertEqual(critical_paths(["src/tickr/store.py"], []), [])


CRITICAL = "critical-model"
DEFAULT = "default-model"


class DecideWithoutTriageTest(unittest.TestCase):
    def test_label_wins_over_everything(self) -> None:
        self.assertEqual(decide_without_triage("true", [], CRITICAL),
                         (CRITICAL, "label claude-review-critical"))

    def test_critical_path(self) -> None:
        self.assertEqual(decide_without_triage("false", ["src/a.py", "src/b.py"], CRITICAL),
                         (CRITICAL, "changes a critical path (src/a.py)"))

    def test_nothing_matched_leaves_it_to_the_triage(self) -> None:
        self.assertIsNone(decide_without_triage("false", [], CRITICAL))

    def test_unknown_label_value_is_refused(self) -> None:
        for value in ("", "yes", "True", "1"):
            with self.assertRaises(ValueError):
                decide_without_triage(value, [], CRITICAL)


class DecideFromTriageTest(unittest.TestCase):
    def test_explicit_false_gives_the_default_model(self) -> None:
        self.assertEqual(decide_from_triage({"critical": False, "reason": "docs"}, CRITICAL,
                                            DEFAULT), (DEFAULT, "triage: docs"))

    def test_true_gives_the_critical_model(self) -> None:
        self.assertEqual(decide_from_triage({"critical": True, "reason": "stops"}, CRITICAL,
                                            DEFAULT), (CRITICAL, "triage: stops"))

    def test_anything_but_false_gives_the_critical_model(self) -> None:
        for answer in ({}, {"critical": None}, {"critical": "false"}, {"critical": 0}):
            self.assertEqual(decide_from_triage(answer, CRITICAL, DEFAULT)[0], CRITICAL)

    def test_failed_triage_gives_the_critical_model(self) -> None:
        self.assertEqual(decide_from_triage(None, CRITICAL, DEFAULT),
                         (CRITICAL, "the triage failed"))


if __name__ == "__main__":
    unittest.main()
