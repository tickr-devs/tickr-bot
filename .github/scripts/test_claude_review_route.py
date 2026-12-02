"""Tests of claude_review_route: path matching, every branch of the model decision, and the
repository's own critical-paths file."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path

from claude_review_route import (
    choose,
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



class ChooseTest(unittest.TestCase):
    """The decision with a fake triage: when it runs, and that any failure of it gives the
    critical model."""

    def run_choose(
        self, triage: object, forced: str = "false", changed: tuple[str, ...] = ("README.md",)
    ) -> tuple[tuple[str, str], int, list[str]]:
        calls: list[bool] = []
        logged: list[str] = []

        async def fake() -> object:
            calls.append(True)
            if isinstance(triage, BaseException):
                raise triage
            return triage

        decision = asyncio.run(choose(forced, list(changed), PATTERNS, fake, logged.append,
                                      CRITICAL, DEFAULT))
        return decision, len(calls), logged

    def test_explicit_false_gives_the_default_model(self) -> None:
        decision, calls, logged = self.run_choose({"critical": False, "reason": "docs"})
        self.assertEqual((decision, calls, logged), ((DEFAULT, "triage: docs"), 1, []))

    def test_an_exception_gives_the_critical_model(self) -> None:
        decision, calls, logged = self.run_choose(RuntimeError("network"))
        self.assertEqual((decision, calls), ((CRITICAL, "the triage failed"), 1))
        self.assertIn("RuntimeError: network", logged[0])

    def test_system_exit_gives_the_critical_model(self) -> None:
        decision, calls, logged = self.run_choose(SystemExit("the run ended without a result"))
        self.assertEqual((decision, calls), ((CRITICAL, "the triage failed"), 1))
        self.assertIn("SystemExit", logged[0])

    def test_label_and_path_skip_the_triage(self) -> None:
        decision, calls, _ = self.run_choose({"critical": False}, forced="true")
        self.assertEqual((decision[0], calls), (CRITICAL, 0))
        decision, calls, _ = self.run_choose({"critical": False}, changed=("src/tickr/store.py",))
        self.assertEqual((decision[0], calls), (CRITICAL, 0))

    def test_bad_label_value_is_refused_before_the_triage(self) -> None:
        with self.assertRaises(ValueError):
            self.run_choose({"critical": False}, forced="yes")


# This repository's critical-paths file, read the way the workflow reads it.
CRITICAL_FILE = Path(__file__).resolve().parents[1] / "claude-review-critical.txt"


class CriticalFileTest(unittest.TestCase):
    """Known files of each section match, so a typo in a pattern cannot silently drop one."""

    def test_known_critical_files_match(self) -> None:
        patterns = load_patterns(CRITICAL_FILE.read_text("utf-8"))
        known = [
            "src/tickr/broker/webull.py",
            "src/tickr/store.py",
            "src/tickr/config.py",
            "config/bot.toml",
            "src/tickr/auth/__init__.py",
            "Dockerfile",
            "CLAUDE.md",
            "tests/test_invariants.py",
            "tests/risk/test_new.py",
            "tests/test_store.py",
            "tests/baseline.py",
            "tests/conftest.py",
            ".github/workflows/claude-review.yml",
        ]
        self.assertEqual(critical_paths(known, patterns), known)

    def test_ordinary_files_do_not_match(self) -> None:
        patterns = load_patterns(CRITICAL_FILE.read_text("utf-8"))
        self.assertEqual(critical_paths(["docs/backlog.md", "README.md"], patterns), [])


if __name__ == "__main__":
    unittest.main()
