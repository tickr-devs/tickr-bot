"""tickr-auth's image (ops/auth/Dockerfile) is an allowlist: it must hold every module of ours
that the service imports, or the service does not start."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
SRC = ROOT / "src"


def shared_modules() -> set[str]:
    """Files outside tickr/auth that its modules import, and what those import in turn."""
    found: set[str] = set()
    todo = list((SRC / "tickr" / "auth").glob("*.py"))
    while todo:
        for node in ast.walk(ast.parse(todo.pop().read_text("utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            for name in names:
                path = SRC / (name.replace(".", "/") + ".py")
                rel = path.relative_to(ROOT).as_posix()
                if name.startswith("tickr.") and not name.startswith("tickr.auth") \
                        and path.is_file() and rel not in found:
                    found.add(rel)
                    todo.append(path)
    return found


def test_the_image_holds_every_shared_module_the_service_imports():
    needed = shared_modules()
    assert needed == {"src/tickr/api/authlimit.py", "src/tickr/api/useragent.py",
                      "src/tickr/localsocket.py"}
    copied = {word for line in (ROOT / "ops/auth/Dockerfile").read_text("utf-8").splitlines()
              if line.startswith("COPY ") for word in line.split()[1:-1]}
    allowed = (ROOT / "ops/auth/Dockerfile.dockerignore").read_text("utf-8").splitlines()
    assert needed <= copied
    assert {f"!{path}" for path in needed} <= set(allowed)


def test_the_mail_relay_stands_in_for_the_configured_ses_endpoint(cfg):
    compose = (ROOT / "ops/auth/compose.yaml").read_text("utf-8")
    hosts = re.findall(r'^ +- "([^":]+):(127\.[0-9.]+)"$', compose, re.MULTILINE)
    assert hosts == [(f"email.{cfg.email.ses_region}.amazonaws.com", "127.0.0.2")]
