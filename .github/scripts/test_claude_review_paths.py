"""Tests of claude_review_paths: the guard between the reviewing model and the runner's files.

Run with `python3 -m unittest discover -s .github/scripts -p "test_claude_review_*.py"`.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from claude_review_paths import pre_tool_use, refusal

EXTRAS = frozenset({"mcp__x", "StructuredOutput"})


class RefusalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.root = self.base / "review"
        (self.root / "head" / "src").mkdir(parents=True)
        (self.root / "head" / "src" / "a.py").write_text("x = 1\n")
        (self.base / "secret").write_text("token")
        (self.root / "head" / "link").symlink_to(self.base / "secret")

    def allowed(self, name: str, **arguments: object) -> bool:
        return refusal(name, arguments, self.root) is None

    def test_reads_inside_the_root_are_allowed(self) -> None:
        self.assertTrue(self.allowed("Read", file_path="head/src/a.py"))
        self.assertTrue(self.allowed("Read", file_path=str(self.root / "head" / "src" / "a.py")))
        self.assertTrue(self.allowed("Grep", pattern="x"))
        self.assertTrue(self.allowed("Grep", pattern="x", path="head", glob="**/*.py"))
        self.assertTrue(self.allowed("Glob", pattern="head/**/*.py"))

    def test_reads_outside_the_root_are_refused(self) -> None:
        self.assertFalse(self.allowed("Read", file_path="/proc/self/environ"))
        self.assertFalse(self.allowed("Read", file_path="../secret"))
        self.assertFalse(self.allowed("Read", file_path="head/../../secret"))
        self.assertFalse(self.allowed("Read", file_path="head/link"))
        self.assertFalse(self.allowed("Grep", pattern="x", path="/etc"))
        self.assertFalse(self.allowed("Grep", pattern="x", glob="/proc/*"))
        self.assertFalse(self.allowed("Glob", pattern="/proc/*"))
        self.assertFalse(self.allowed("Glob", pattern="../*"))
        self.assertFalse(self.allowed("Read", file_path=7))
        self.assertFalse(self.allowed("Read", file_path="~/.bashrc"))
        self.assertFalse(self.allowed("Read"))
        self.assertFalse(self.allowed("Read", file_path=""))

    def test_unresolvable_paths_are_refused_not_raised(self) -> None:
        self.assertFalse(self.allowed("Read", file_path="head/a\u0000b"))
        self.assertFalse(self.allowed("Read", file_path="head/\ud800/../src/a.py"))
        self.assertFalse(self.allowed("Glob", pattern="head/\ud800/*"))
        self.assertFalse(self.allowed("Grep", pattern="x", glob="a\u0000b"))
        denied = pre_tool_use("Read", {"file_path": "head/a\u0000b"}, self.root, EXTRAS)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_brace_alternatives_must_all_stay_inside(self) -> None:
        self.assertTrue(self.allowed("Glob", pattern="head/**/*.{py,toml}"))
        self.assertTrue(self.allowed("Grep", pattern="x", glob="*.{swift,md}"))
        self.assertFalse(self.allowed("Glob", pattern="{/etc,head}/*"))
        self.assertFalse(self.allowed("Glob", pattern="{../..,x}/*"))
        self.assertFalse(self.allowed("Glob", pattern="head/{a,{b,../../..}}/*"))
        self.assertFalse(self.allowed("Grep", pattern="x", glob="{/proc,x}/*"))
        self.assertFalse(self.allowed("Glob", pattern="{~,x}/*"))

    def test_the_hook_only_denies(self) -> None:
        denied = pre_tool_use("Read", {"file_path": "/proc/self/environ"}, self.root, EXTRAS)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        inside = pre_tool_use("Read", {"file_path": "head/src/a.py"}, self.root, EXTRAS)
        self.assertEqual(inside, {})
        self.assertEqual(pre_tool_use("mcp__x", {"path": "/etc"}, self.root, EXTRAS), {})
        self.assertEqual(pre_tool_use("StructuredOutput", {"verdict": "x"}, self.root, EXTRAS), {})
        bash = pre_tool_use("Bash", {"command": "env"}, self.root, EXTRAS)
        self.assertEqual(bash["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_other_tools_are_refused(self) -> None:
        for name in ("Bash", "Write", "Edit", "WebFetch", "WebSearch", "Task"):
            self.assertFalse(self.allowed(name, command="env"))


if __name__ == "__main__":
    unittest.main()
