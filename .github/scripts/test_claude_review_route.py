"""Tests of claude_review_route: which changed paths send a review to the critical-path model."""

from __future__ import annotations

import unittest

from claude_review_route import critical_paths, load_patterns


class LoadPatternsTest(unittest.TestCase):
    def test_skips_comments_and_blank_lines(self) -> None:
        text = "# a comment\n\nsrc/tickr/broker/*\n  config/bot.toml  \n   # indented\n"
        self.assertEqual(load_patterns(text), ["src/tickr/broker/*", "config/bot.toml"])

    def test_empty_file_has_no_patterns(self) -> None:
        self.assertEqual(load_patterns(""), [])


class CriticalPathsTest(unittest.TestCase):
    PATTERNS = ["src/tickr/broker/*", "src/tickr/store.py", ".github/claude-review*"]

    def test_folder_pattern_covers_nested_and_new_files(self) -> None:
        paths = ["src/tickr/broker/webull.py", "src/tickr/broker/new/deep.py"]
        self.assertEqual(critical_paths(paths, self.PATTERNS), paths)

    def test_exact_file(self) -> None:
        self.assertEqual(critical_paths(["src/tickr/store.py"], self.PATTERNS),
                         ["src/tickr/store.py"])

    def test_other_paths_do_not_match(self) -> None:
        paths = ["src/tickr/brokerage.py", "src/tickr/store.pyc", "docs/store.py", "README.md"]
        self.assertEqual(critical_paths(paths, self.PATTERNS), [])

    def test_prefix_pattern(self) -> None:
        self.assertEqual(critical_paths([".github/claude-review.md"], self.PATTERNS),
                         [".github/claude-review.md"])

    def test_case_sensitive(self) -> None:
        self.assertEqual(critical_paths(["SRC/tickr/store.py"], self.PATTERNS), [])

    def test_no_patterns_no_match(self) -> None:
        self.assertEqual(critical_paths(["src/tickr/store.py"], []), [])


if __name__ == "__main__":
    unittest.main()
