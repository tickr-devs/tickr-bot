"""A versioned model bundle: open it, prove it is the bundle that was trained, score rows.

A bundle is one folder `<[run] data_dir>/<[model] bundles_dir>/<name>-<version>/` holding
`manifest.json` and one LightGBM model text file per head (as the trainer saves them with
`Booster.save_model`). The manifest, written by the training side when it hands a model over:

    {
      "schema": 1,
      "name": "l1", "version": "2026-12-01a",
      "lightgbm": "4.7.0",
      "feature_code": {"wm2_l1f.py": "<md5>", ...},
      "features": ["m", "sess", "c", ...],
      "feature_list_md5": "<md5 of the names joined by newlines, as l1train records it>",
      "heads": {"h30e": {"file": "h30e.txt", "sha256": "<hex>", "trees": 812}, ...},
      "training": {...},
      "live_availability": {"er_next": "<statement>", ...},
      "session_policy": "full_days",
      "decision": {"heads": ["enthit", "entup"], "level": "0.25", ...}
    }

`training` is a free record (train cutoff, label version, data digests) kept for the journal and
never interpreted here. Everything else is checked before a single row is scored; each failure
is a ModelRefused with one cause:

- `manifest_*`: missing, not JSON, wrong schema, unknown or missing keys;
- `bundle_identity`: the folder is not `<name>-<version>`;
- `bundle_file_*`: a head file is missing, outside the folder, or its sha256 differs; a file the
  manifest does not name lies in the folder (`bundle_file_unlisted`);
- `lightgbm_version`: the installed LightGBM is not the one that trained the model;
- `feature_code_differs`: the bundle was built by other feature code than the pinned copy the bot
  runs (`tickr.model.features.PINS`, and for a bundle with a tick feature also
  `tickr.model.features.full.tick_digests`), so its features would not mean the same thing live.
  A bundle trained on the tables with held rows names that code instead
  (`tickr.model.features.held`): the same values live, and the only one with HELD_FEATURES;
- `feature_list`: names twice, or a digest that does not match the list;
- `live_availability_undisclosed`: the bundle uses a feature of AVAILABILITY_MAY_DIFFER but its
  manifest does not carry, for exactly those of its features, a statement that the feature's
  availability live may differ from training (`live_availability`, feature -> non-empty text;
  optional for a bundle that uses none of them);
- `manifest_session_policy`: `session_policy` (optional, what the live feature context does on a
  half day, `tickr.model.features.full.SESSION_POLICIES`; absent = `full_days`, which refuses
  half days because the training has none) is not one of them;
- `decision` (optional here, what the bot decides by: its rules and their refusals are
  `tickr.model.rules`; a bundle without it scores, and the bot does not decide with it);
- `feature_not_live`: a feature the bot cannot compute live yet (only the groups of
  `tickr.model.features.full.SERVED_GROUPS` and `held.HELD_FEATURES` are served);
- `head_features` / `head_trees`: a model file disagrees with the manifest.

Scoring takes the feature rows as `tickr.model.features.minute_rows` returns them and builds the
matrix in the manifest's order (float32, as the trainer and scorer read the package); a
missing column refuses (`row_feature_missing`), never fills.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tickr.config import Config
from tickr.model import features
from tickr.model.errors import ModelRefused
from tickr.model.features import full, held

MANIFEST = "manifest.json"
SCHEMA = 1
KEYS = frozenset({"schema", "name", "version", "lightgbm", "feature_code", "features",
                  "feature_list_md5", "heads", "training"})
AVAILABILITY_KEY = "live_availability"
SESSION_POLICY_KEY = "session_policy"
DECISION_KEY = "decision"
OPTIONAL_KEYS = frozenset({AVAILABILITY_KEY, SESSION_POLICY_KEY, DECISION_KEY})
# Features whose availability live may differ from training: every column whose
# missing value depends on the sealed window or on the date boundary in the pinned builder. l1bz:
# the ten news columns (missing when their window touches a sealed date) and er_since, er_surp,
# er_next (missing when a sealed date lies after the report used; er_next stays missing until the
# reports it uses all lie after the window). wm2ref16: so_log, mcap, si_pct, si_chg (a split
# factor across the window is missing; the live shares grid may also be refreshed differently).
# l1feat: the five nw_* columns (missing when the 72-hour window touches a sealed date). l1fl: the
# four fl_* columns (the facts file refuses a fact filed or ending on a sealed date, and leaves
# the share missing when its bar day or split factor touches the window).
AVAILABILITY_MAY_DIFFER = (
    "bz_n60", "bz_n1d", "bz_n3d", "bz_min", "bz_rk", "bz_solo", "bz_c_earn", "bz_c_anl",
    "bz_c_deal", "bz_c_mov", "er_since", "er_surp", "er_next",
    "so_log", "mcap", "si_pct", "si_chg",
    "nw_n", "nw_3d", "nw_min", "nw_any", "nw_rk",
    "fl_share", "fl_logd", "fl_has", "fl_age",
)
HEAD_KEYS = frozenset({"file", "sha256", "trees"})
_NAME = re.compile(r"[a-z0-9][a-z0-9._]*")  # no "-": the folder is <name>-<version>
_VERSION = re.compile(r"[a-z0-9][a-z0-9._-]*")
_HEAD = re.compile(r"[a-z0-9_]+")
_CHUNK = 1 << 20


@dataclass(frozen=True)
class Head:
    name: str
    path: Path
    trees: int


@dataclass(frozen=True)
class Bundle:
    folder: Path
    name: str
    version: str
    lightgbm: str
    features: tuple[str, ...]
    heads: tuple[Head, ...]
    training: dict[str, Any]
    live_availability: dict[str, str]
    session_policy: str
    manifest_sha256: str
    """SHA-256 of the manifest bytes that were verified. The manifest pins every model file's
    sha256, so this names the whole bundle (the model part of the settings version, S3)."""
    feature_code: dict[str, str]
    decision: Any  # as the manifest has it, None without one (tickr.model.rules reads it)

    @property
    def identity(self) -> str:
        return f"{self.name}-{self.version}"

    @property
    def held_rows(self) -> bool:
        """Trained on the tables with rows of minutes a symbol is no candidate of."""
        return held.ROWS_FILE in self.feature_code


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def feature_list_md5(names: list[str] | tuple[str, ...]) -> str:
    """The digest the trainer records for a feature list (l1train: md5 of the names joined by
    newlines)."""
    return hashlib.md5("\n".join(names).encode("utf-8")).hexdigest()


def _manifest(folder: Path) -> tuple[dict[str, Any], str]:
    """The manifest and the sha256 of the very bytes it was parsed from."""
    path = folder / MANIFEST
    if not path.is_file():
        raise ModelRefused("manifest_missing", str(folder))
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelRefused("manifest_unreadable", type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise ModelRefused("manifest_unreadable", "not an object")
    if data.get("schema") != SCHEMA:
        raise ModelRefused("manifest_schema", repr(data.get("schema")))
    if not KEYS <= set(data) <= KEYS | OPTIONAL_KEYS:
        extra = sorted(set(data) - KEYS - OPTIONAL_KEYS)
        missing = sorted(KEYS - set(data))
        raise ModelRefused("manifest_keys", f"unknown {extra}, missing {missing}")
    return data, hashlib.sha256(raw).hexdigest()


def _text(data: dict[str, Any], key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or not value:
        raise ModelRefused("manifest_keys", f"{key} is not a text")
    return value


def read_bundle(folder: Path | str) -> Bundle:
    """The bundle in `folder` with its manifest and every file verified, without the feature code:
    it needs none of the model libraries, so the bot names what decides (the settings version)
    without loading them. What scores opens it with `open_bundle`."""
    folder = Path(folder)
    data, manifest_sha256 = _manifest(folder)
    name, version = _text(data, "name"), _text(data, "version")
    if (not (_NAME.fullmatch(name) and _VERSION.fullmatch(version))
            or folder.name != f"{name}-{version}"):
        raise ModelRefused("bundle_identity", f"folder {folder.name}, manifest {name}-{version}")
    names = data["features"]
    if (not isinstance(names, list) or not names
            or not all(isinstance(n, str) and n for n in names)):
        raise ModelRefused("feature_list", "not a list of names")
    if len(set(names)) != len(names):
        raise ModelRefused("feature_list", "a name twice")
    if data["feature_list_md5"] != feature_list_md5(names):
        raise ModelRefused("feature_list", "digest differs from the list")
    disclosed = _live_availability(data, names)
    policy = data.get(SESSION_POLICY_KEY, full.FULL_DAYS)
    if policy not in full.SESSION_POLICIES:
        raise ModelRefused("manifest_session_policy", repr(policy))
    heads_raw = data["heads"]
    if not isinstance(heads_raw, dict) or not heads_raw:
        raise ModelRefused("manifest_keys", "heads is empty")
    heads = []
    for head, spec in sorted(heads_raw.items()):
        if (not _HEAD.fullmatch(head) or not isinstance(spec, dict) or set(spec) != HEAD_KEYS
                or not isinstance(spec["trees"], int) or spec["trees"] < 1
                or not isinstance(spec["file"], str) or not isinstance(spec["sha256"], str)):
            raise ModelRefused("manifest_keys", f"head {head!r}")
        path = folder / spec["file"]
        if path.parent.resolve() != folder.resolve() or path.name == MANIFEST:
            raise ModelRefused("bundle_file_outside", spec["file"])
        if not path.is_file():
            raise ModelRefused("bundle_file_missing", spec["file"])
        if _sha256(path) != spec["sha256"]:
            raise ModelRefused("bundle_file_sha256", spec["file"])
        heads.append(Head(head, path, spec["trees"]))
    listed = {MANIFEST} | {h.path.name for h in heads}
    unlisted = sorted(p.name for p in folder.iterdir() if p.name not in listed)
    if unlisted:
        raise ModelRefused("bundle_file_unlisted", ", ".join(unlisted))
    training = data["training"]
    if not isinstance(training, dict):
        raise ModelRefused("manifest_keys", "training is not an object")
    feature_code = data["feature_code"]
    if (not isinstance(feature_code, dict)
            or not all(isinstance(v, str) for v in feature_code.values())):
        raise ModelRefused("manifest_keys", "feature_code is not an object of texts")
    return Bundle(folder, name, version, _text(data, "lightgbm"), tuple(names), tuple(heads),
                  training, disclosed, policy, manifest_sha256,
                  dict(feature_code), data.get(DECISION_KEY))


def open_bundle(folder: Path | str) -> Bundle:
    """`read_bundle`, and its features are the ones the bot computes, by the code the bundle was
    trained with; nothing is loaded into LightGBM yet (`Scorer` does that)."""
    bundle = read_bundle(folder)
    given = bundle.feature_code
    ages = not set(held.HELD_FEATURES).isdisjoint(bundle.features)
    pins = dict(features.PINS)
    if reads_ticks(bundle) or "q_age" in bundle.features:
        pins |= full.tick_digests()
    if ages or held.ROWS_FILE in given:
        pins |= {k: v for k, v in held.held_digests().items() if k in pins or k == held.ROWS_FILE}
    if given != pins:
        raise ModelRefused("feature_code_differs", ", ".join(
            sorted(k for k in set(pins) | set(given) if given.get(k) != pins.get(k))))
    live = set(full.scored_features())
    not_live = [n for n in bundle.features if n not in live]
    if not_live:
        raise ModelRefused("feature_not_live", ", ".join(not_live))
    return bundle


def reads_ticks(bundle: Bundle) -> bool:
    """Whether the bundle uses a feature of the tick groups."""
    groups = full.full_groups()
    return not {*groups["tk"], *groups["tk2"]}.isdisjoint(bundle.features)


def _live_availability(data: dict[str, Any], names: list[str]) -> dict[str, str]:
    """The disclosure that live availability may differ, for exactly the bundle's features of
    AVAILABILITY_MAY_DIFFER."""
    need = sorted(n for n in names if n in AVAILABILITY_MAY_DIFFER)
    given = data.get(AVAILABILITY_KEY, {})
    if (not isinstance(given, dict) or sorted(given) != need
            or not all(isinstance(v, str) and v.strip() for v in given.values())):
        raise ModelRefused("live_availability_undisclosed", ", ".join(need) or "none needed")
    return dict(given)


class Scorer:
    """The bundle's heads loaded into LightGBM, after the version check."""

    def __init__(self, bundle: Bundle) -> None:
        try:
            import lightgbm
        except ImportError as exc:
            raise ModelRefused("model_libraries_missing", exc.name or "lightgbm") from exc
        if lightgbm.__version__ != bundle.lightgbm:
            raise ModelRefused("lightgbm_version",
                               f"installed {lightgbm.__version__}, trained {bundle.lightgbm}")
        self.bundle = bundle
        self._boosters = {}
        for head in bundle.heads:
            booster = lightgbm.Booster(model_file=str(head.path))
            if tuple(booster.feature_name()) != bundle.features:
                raise ModelRefused("head_features", head.name)
            if booster.num_trees() != head.trees:
                raise ModelRefused("head_trees", f"{head.name}: {booster.num_trees()}")
            self._boosters[head.name] = booster

    def matrix(self, rows: Any) -> Any:
        import numpy as np

        missing = [n for n in self.bundle.features if n not in rows.columns]
        if missing:
            raise ModelRefused("row_feature_missing", ", ".join(missing))
        return np.ascontiguousarray(rows[list(self.bundle.features)].to_numpy(np.float32))

    def score(self, rows: Any) -> dict[str, Any]:
        """Head name -> one prediction per row, in the rows' order."""
        x = self.matrix(rows)
        return {name: booster.predict(x) for name, booster in self._boosters.items()}


ENTRY_BUNDLE, EXIT_BUNDLE = "bundle", "exit_bundle"  # the `[model]` keys that name a bundle


def bundle_folder(cfg: Config, key: str = ENTRY_BUNDLE) -> Path:
    """The folder of the bundle `[model] <key>` names: `<data_dir>/<bundles_dir>/<bundle>`."""
    name = {ENTRY_BUNDLE: cfg.model.bundle, EXIT_BUNDLE: cfg.model.exit_bundle}[key]
    if not name:
        raise ModelRefused("bundle_not_configured", f"[model] {key} is empty")
    for setting, value in (("bundles_dir", cfg.model.bundles_dir), (key, name)):
        path = Path(value)
        if (path.is_absolute() or ".." in path.parts
                or (setting == key and len(path.parts) != 1)):
            raise ModelRefused("bundle_path_outside", f"[model] {setting} must be relative")
    return cfg.root / cfg.run.data_dir / cfg.model.bundles_dir / name


def open_configured(cfg: Config, key: str = ENTRY_BUNDLE) -> Bundle:
    """Open and verify the bundle `[model] <key>` names. One with a tick feature needs `[model]
    live_marker_quote`: without the marker the live tick groups are not the training's."""
    bundle = open_bundle(bundle_folder(cfg, key))
    if not cfg.model.live_marker_quote and reads_ticks(bundle):
        raise ModelRefused("live_marker_quote_off", bundle.identity)
    return bundle


def load_configured(cfg: Config, key: str = ENTRY_BUNDLE) -> Scorer:
    """Open, verify and load the bundle `[model] <key>` names."""
    return Scorer(open_configured(cfg, key))
