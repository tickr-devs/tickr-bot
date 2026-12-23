"""Every third-party module the bot's code imports, at the top of a module or inside a function,
is installed in the server image: the base dependencies plus the extras the Dockerfile
installs, with what they require in turn. The tests run with every extra installed, so a
module only an extra the image leaves out brings in passes here and fails on the server (the
Massive stream's `websockets` lived in the model extra and stopped the bot at its start)."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]

# (module file relative to src/tickr, imported top-level name): imports the bot process never
# reaches, each with why. A new entry needs a reason as plain as these.
ALLOWED = {
    # Flat-file reads for the training data; the bot only reads the key name from this module.
    ("model/massive.py", "pandas"),
    # Tick tables for the training and replay; the bot reads only the stream's message types.
    ("model/ticks.py", "pandas"),
    # The feed-arrival report, run off the server; the bot only writes captures (`Capture`).
    ("model/arrival.py", "numpy"), ("model/arrival.py", "pandas"),
    # The trained model's scoring and feature code: imported inside the functions that score,
    # which `tickr run` does not call while no model trades (the image has no model extra).
    ("model/bundle.py", "lightgbm"), ("model/bundle.py", "numpy"),
    ("model/features/__init__.py", "numpy"), ("model/features/__init__.py", "pandas"),
    ("model/features/__init__.py", "wm2_l1f"),  # a feature file loaded by path after its md5
    ("model/features/full.py", "duckdb"), ("model/features/full.py", "numpy"),
    ("model/features/full.py", "pandas"),
}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _image_distributions() -> set[str]:
    """Base dependencies and the Dockerfile's extras, closed over their own requirements."""
    project = (ROOT / "pyproject.toml").read_text("utf-8")
    import tomllib

    table = tomllib.loads(project)["project"]
    extras = re.findall(r'pip install -e "\.\[([^\]]*)\]"', (ROOT / "Dockerfile").read_text())
    assert extras, "the Dockerfile's pip install line was not found"
    wanted = [Requirement(r) for r in table["dependencies"]]
    for extra in extras[0].split(","):
        wanted += [Requirement(r) for r in table["optional-dependencies"][extra.strip()]]
    found: set[str] = set()
    while wanted:
        req = wanted.pop()
        name = _norm(req.name)
        if name in found:
            continue
        found.add(name)
        try:
            dist = metadata.distribution(req.name)
        except metadata.PackageNotFoundError:
            continue
        for sub in dist.requires or ():
            sub_req = Requirement(sub)
            if sub_req.marker is None or sub_req.marker.evaluate({"extra": ""}):
                wanted.append(sub_req)
    return found


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


# Lists the files of the tickr modules that importing the entry point loads. It runs in a fresh
# interpreter: this test process has already imported whatever the other tests imported.
LOADED = (
    "import json, sys, tickr.cli; "
    "print(json.dumps(sorted(m.__file__ for n, m in list(sys.modules.items()) "
    "if n.split('.')[0] == 'tickr' and getattr(m, '__file__', None))))"
)


def _loaded_by_entry_point() -> list[str]:
    """Files of the tickr modules `import tickr.cli` (the bot's `tickr run`) loads."""
    done = subprocess.run([sys.executable, "-c", LOADED], capture_output=True, text=True,
                          check=True, cwd=ROOT)
    return json.loads(done.stdout)


def test_every_module_the_bot_imports_is_installed_in_the_server_image():
    image = _image_distributions()
    owners = metadata.packages_distributions()
    src = ROOT / "src" / "tickr"
    missing = []
    for path in _loaded_by_entry_point():
        relative = Path(path).resolve().relative_to(src.resolve()).as_posix()
        for top in sorted(_imports(Path(path))):
            if top == "tickr" or top in sys.stdlib_module_names or (relative, top) in ALLOWED:
                continue
            dists = {_norm(d) for d in owners.get(top, ())}
            if not dists & image:
                missing.append(f"{relative}: {top} ({', '.join(sorted(dists)) or 'unknown'})")
    assert not missing, "not installed in the server image:\n" + "\n".join(missing)
