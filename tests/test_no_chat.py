"""No chat quotes or decision attributions in tracked files (.github/scripts/check_no_chat.py)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "check_no_chat.py"


def load():
    spec = importlib.util.spec_from_file_location("check_no_chat", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


CHECK = load()


def test_finds_each_kind_of_chat_provenance(tmp_path):
    lines = [
        "x = 1  # (owner 2026-11-20: as asked)",
        "# the owner asked for it",
        "// decorative: owner-approved dots",
        "see " + "cmsg" + "_01ab",
        "claude" + "-115 R4",
        "Fab" + "le on #12",
        "«Да»",
        "plain text (on the Mac), owner settings, the owner's Mac",
        "# a native app (owner,",
        "# 2026-11-28).",
    ]
    (tmp_path / "a.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert CHECK.problems(tmp_path) == [
        "a.py:1: owner-dated", "a.py:2: owner-said", "a.py:3: owner-approved",
        "a.py:4: thread-id", "a.py:5: letter", "a.py:6: reviewer", "a.py:7: cyrillic",
        "a.py:9: owner-dated (wrapped)",
    ]


def test_this_repository_has_no_chat_quotes():
    assert CHECK.problems(ROOT) == []
