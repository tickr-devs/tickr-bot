"""The model bundle: verified before use, refused with one cause, scored in the manifest's order."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import sys
from pathlib import Path

import lightgbm as lgb
import model_bars
import numpy as np
import pandas as pd
import pytest

from tickr import config, settings_version
from tickr.model import bundle as B
from tickr.model import features
from tickr.model.errors import ModelRefused
from tickr.model.features import full, held

ROOT = Path(__file__).resolve().parents[2]
NAME, VERSION = "l1", "2026-12-01a"
FEATURES = ["m", "sess", "c", "chg", "ret5", "rise30", "inl", "spy_chg", "r_rv", "vu"]


@pytest.fixture(scope="module")
def rows():
    days = model_bars.market(7)
    today, bars = days[-1]
    state = features.history(days[:-1], {}, today, None)
    minute = 400
    return features.minute_rows(model_bars.cut(bars, today, minute), today, minute, state, None)


def train(rows: pd.DataFrame, names: list[str], seed: int) -> lgb.Booster:
    rs = np.random.RandomState(seed)
    x = np.tile(rows[names].to_numpy(np.float32), (20, 1))
    y = rs.normal(size=len(x))
    params = {"objective": "huber", "num_leaves": 4, "min_data_in_leaf": 5, "verbose": -1,
              "seed": seed}
    return lgb.train(params, lgb.Dataset(x, y, feature_name=names), num_boost_round=6)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_bundle(base: Path, rows: pd.DataFrame, names=FEATURES, version=VERSION,
                 **changes) -> Path:
    folder = base / f"{NAME}-{version}"
    folder.mkdir(parents=True)
    heads = {}
    for k, head in enumerate(("h30e", "t10e")):
        booster = train(rows, names, k)
        path = folder / f"{head}.txt"
        booster.save_model(str(path))
        heads[head] = {"file": path.name, "sha256": sha256(path), "trees": booster.num_trees()}
    manifest = {"schema": 1, "name": NAME, "version": version, "lightgbm": lgb.__version__,
                "feature_code": dict(features.PINS), "features": list(names),
                "feature_list_md5": B.feature_list_md5(names), "heads": heads,
                "training": {"labels": "l1/v14", "train_cutoff": "2026-11-18"}}
    manifest.update(changes)
    (folder / B.MANIFEST).write_text(json.dumps(manifest))
    return folder


def rewrite(folder: Path, **changes) -> None:
    path = folder / B.MANIFEST
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


def refused(folder: Path) -> str:
    with pytest.raises(ModelRefused) as exc:
        B.Scorer(B.open_bundle(folder))
    return exc.value.cause


def test_a_good_bundle_scores_rows_as_its_boosters_do(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    scorer = B.Scorer(B.open_bundle(folder))
    assert scorer.bundle.identity == f"{NAME}-{VERSION}"
    assert scorer.bundle.training["labels"] == "l1/v14"
    shuffled = rows[list(reversed(rows.columns))]  # the column order of the rows does not matter
    got = scorer.score(shuffled)
    x = rows[FEATURES].to_numpy(np.float32)
    for head in ("h30e", "t10e"):
        want = lgb.Booster(model_file=str(folder / f"{head}.txt")).predict(x)
        assert np.array_equal(got[head], want)
        assert len(got[head]) == len(rows)


def test_a_changed_model_file_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    with (folder / "h30e.txt").open("a") as f:
        f.write("\n")
    assert refused(folder) == "bundle_file_sha256"


def test_a_missing_or_stray_file_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    (folder / "notes.txt").write_text("x")
    assert refused(folder) == "bundle_file_unlisted"
    (folder / "notes.txt").unlink()
    (folder / "t10e.txt").unlink()
    assert refused(folder) == "bundle_file_missing"


def test_a_head_file_outside_the_folder_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    shutil.copy(folder / "h30e.txt", tmp_path / "h30e.txt")
    data = json.loads((folder / B.MANIFEST).read_text())
    data["heads"]["h30e"]["file"] = "../h30e.txt"
    rewrite(folder, heads=data["heads"])
    assert refused(folder) == "bundle_file_outside"


def test_other_feature_code_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    rewrite(folder, feature_code={**features.PINS, "wm.py": "0" * 32})
    assert refused(folder) == "feature_code_differs"


def test_a_feature_the_bot_cannot_compute_live_is_refused(tmp_path, rows):
    rows = rows.assign(sic2=0.0)  # a company feature: no feed fills the reference folder
    folder = write_bundle(tmp_path, rows, names=[*FEATURES, "sic2"])
    assert refused(folder) == "feature_not_live"


@pytest.mark.parametrize("name", ["k_fl5", "k2_open"])
def test_a_tick_feature_needs_the_tick_code_s_digests_too(tmp_path, rows, name):
    names = [*FEATURES, name]
    folder = write_bundle(tmp_path, rows.assign(**{name: 0.0}), names=names)
    assert refused(folder) == "feature_code_differs"  # the table code's digests alone
    rewrite(folder, feature_code={**features.PINS, **full.tick_digests()})
    assert B.open_bundle(folder).features == tuple(names)


DISCLOSED = "live availability may differ from training: shares grid and sealed-window history"


@pytest.mark.parametrize("given", [
    None,  # no disclosure
    {},  # empty
    {"er_next": DISCLOSED},  # not every feature of the bundle that needs it
    {"er_next": DISCLOSED, "so_log": " "},  # an empty statement
    {"er_next": DISCLOSED, "so_log": DISCLOSED, "mcap": DISCLOSED},  # one the bundle lacks
])
def test_an_availability_feature_without_its_disclosure_is_refused(tmp_path, rows, given):
    rows = rows.assign(er_next=0.0, so_log=0.0)
    extra = {} if given is None else {B.AVAILABILITY_KEY: given}
    folder = write_bundle(tmp_path, rows, names=[*FEATURES, "er_next", "so_log"], **extra)
    assert refused(folder) == "live_availability_undisclosed"


def test_a_disclosed_availability_feature_passes_to_the_live_check(tmp_path, rows):
    rows = rows.assign(er_next=0.0, so_log=0.0)
    folder = write_bundle(tmp_path, rows, names=[*FEATURES, "er_next", "so_log"],
                          live_availability={"er_next": DISCLOSED, "so_log": DISCLOSED})
    assert refused(folder) == "feature_not_live"  # disclosed; the groups are not live yet


def test_a_bundle_of_live_features_needs_no_disclosure(tmp_path, rows):
    assert B.open_bundle(write_bundle(tmp_path, rows)).live_availability == {}
    folder = write_bundle(tmp_path / "x", rows, live_availability={"er_next": DISCLOSED})
    assert refused(folder) == "live_availability_undisclosed"


def test_a_feature_list_digest_that_does_not_match_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    rewrite(folder, feature_list_md5="0" * 32)
    assert refused(folder) == "feature_list"


def test_a_manifest_list_that_differs_from_the_model_file_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    names = [*FEATURES[1:], FEATURES[0]]
    rewrite(folder, features=names, feature_list_md5=B.feature_list_md5(names))
    assert refused(folder) == "head_features"


def test_a_tree_count_that_differs_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows)
    data = json.loads((folder / B.MANIFEST).read_text())
    data["heads"]["h30e"]["trees"] += 1
    rewrite(folder, heads=data["heads"])
    assert refused(folder) == "head_trees"


def test_another_lightgbm_version_is_refused(tmp_path, rows):
    folder = write_bundle(tmp_path, rows, lightgbm="4.6.0")
    assert refused(folder) == "lightgbm_version"


@pytest.mark.parametrize("change,cause", [
    ({"schema": 2}, "manifest_schema"),
    ({"extra": 1}, "manifest_keys"),
    ({"version": "2026-12-02"}, "bundle_identity"),
])
def test_manifest_refusals(tmp_path, rows, change, cause):
    folder = write_bundle(tmp_path, rows)
    rewrite(folder, **change)
    assert refused(folder) == cause


def test_the_session_policy_is_the_bundle_s_and_defaults_to_full_days(tmp_path, rows):
    assert B.open_bundle(write_bundle(tmp_path, rows)).session_policy == full.FULL_DAYS
    folder = write_bundle(tmp_path / "half", rows, session_policy=full.HALF_DAYS_UNTIL_CLOSE)
    assert B.open_bundle(folder).session_policy == full.HALF_DAYS_UNTIL_CLOSE
    for bad in ("half_days", None, 1):
        rewrite(folder, session_policy=bad)
        assert refused(folder) == "manifest_session_policy"


def test_no_manifest_is_refused(tmp_path):
    (tmp_path / f"{NAME}-{VERSION}").mkdir()
    assert refused(tmp_path / f"{NAME}-{VERSION}") == "manifest_missing"


def test_a_missing_row_feature_is_refused_not_filled(tmp_path, rows):
    scorer = B.Scorer(B.open_bundle(write_bundle(tmp_path, rows)))
    with pytest.raises(ModelRefused) as exc:
        scorer.score(rows.drop(columns=["vu"]))
    assert exc.value.cause == "row_feature_missing"


def test_the_shipped_config_keeps_the_model_off_and_names_no_bundle():
    cfg = config.load(ROOT / "config" / "bot.toml")
    assert cfg.model.enabled is False and cfg.model.bundle == ""
    with pytest.raises(ModelRefused) as exc:
        B.load_configured(cfg)
    assert exc.value.cause == "bundle_not_configured"


def test_the_configured_bundle_is_found_under_the_data_folder(tmp_path, rows):
    text = (ROOT / "config" / "bot.toml").read_text()
    text = text.replace('bundle = ""', f'bundle = "{NAME}-{VERSION}"')
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "bot.toml").write_text(text)
    cfg = config.load(tmp_path / "config" / "bot.toml", root=tmp_path)
    write_bundle(tmp_path / cfg.run.data_dir / cfg.model.bundles_dir, rows)
    assert B.load_configured(cfg).bundle.identity == f"{NAME}-{VERSION}"


@pytest.mark.parametrize("key,value", [
    ("bundles_dir", "/tmp/models"), ("bundles_dir", "../models"), ("bundle", "../l1-x"),
    ("bundle", "a/l1-x")])
def test_bundle_paths_stay_under_the_data_folder(key, value):
    cfg = config.load(ROOT / "config" / "bot.toml")
    model = dataclasses.replace(cfg.model, **{"bundle": "l1-x", key: value})
    with pytest.raises(ModelRefused) as exc:
        B.bundle_folder(dataclasses.replace(cfg, model=model))
    assert exc.value.cause == "bundle_path_outside"


def test_switching_the_model_on_is_refused_until_it_is_wired(tmp_path):
    text = (ROOT / "config" / "bot.toml").read_text().replace(
        "[model]\n", "[model]\n", 1)
    text = text.replace("enabled = false\n# Folder of model bundles",
                        "enabled = true\n# Folder of model bundles")
    path = tmp_path / "bot.toml"
    path.write_text(text)
    with pytest.raises(config.ConfigError, match=r"\[model\] enabled"):
        config.load(path, root=ROOT)


def test_the_manifest_hash_names_the_verified_bundle_in_the_settings_version(tmp_path, rows):
    from tickr.observers.loader import read_values

    cfg = config.load(ROOT / "config" / "bot.toml")
    folder = write_bundle(tmp_path / cfg.run.data_dir / cfg.model.bundles_dir, rows)
    assert B.open_bundle(folder).manifest_sha256 == sha256(folder / B.MANIFEST)
    model = dataclasses.replace(cfg.model, enabled=True, bundle=folder.name,
                                exit_bundle=folder.name)
    on = dataclasses.replace(cfg, model=model, root=tmp_path)
    values = read_values(ROOT, cfg.strategy.active)
    first = settings_version.for_active(on, values)
    assert sha256(folder / B.MANIFEST) in first.contents
    # The model decides, so the strategy's values do not count; another manifest does.
    assert settings_version.for_active(on, {**values, "extra": {"x": 1}}) == first
    level = dataclasses.replace(on, model=dataclasses.replace(model, exit_level="0.5"))
    assert settings_version.for_active(level, values).value != first.value
    rewrite(folder, training={"labels": "l1/v15"})
    assert settings_version.for_active(on, values).value != first.value
    (folder / "h30e.txt").write_text("changed")
    with pytest.raises(settings_version.SettingsVersionRefused) as exc:
        settings_version.for_active(on, values)
    assert exc.value.cause == "model_bundle" and "bundle_file_sha256" in exc.value.detail


@pytest.fixture
def two_bundles(tmp_path, rows):
    """The model on with its own entry and exit bundle, and the two folders."""
    cfg = config.load(ROOT / "config" / "bot.toml")
    base = tmp_path / cfg.run.data_dir / cfg.model.bundles_dir
    entry, exits = (write_bundle(base, rows, version=v) for v in ("2026-12-01a", "2026-12-01b"))
    model = dataclasses.replace(cfg.model, enabled=True, bundle=entry.name,
                                exit_bundle=exits.name)
    return dataclasses.replace(cfg, model=model, root=tmp_path), entry, exits


def with_model(cfg, **changes):
    return dataclasses.replace(cfg, model=dataclasses.replace(cfg.model, **changes))


def version_of(cfg) -> str:
    return settings_version.for_active(cfg, {}).value


def version_refusal(cfg) -> str:
    with pytest.raises(settings_version.SettingsVersionRefused) as exc:
        version_of(cfg)
    assert exc.value.cause == "model_bundle"
    return exc.value.detail


def test_the_exit_bundle_has_its_own_part_in_the_settings_version(two_bundles, rows):
    cfg, entry, exits = two_bundles
    first = version_of(cfg)
    assert "exit_bundle is empty" in version_refusal(with_model(cfg, exit_bundle=""))
    assert "manifest_missing" in version_refusal(with_model(cfg, exit_bundle="l1-x"))
    other = write_bundle(exits.parent, rows, version="2026-12-01c")
    assert len({first, version_of(with_model(cfg, exit_bundle=other.name)),
                version_of(with_model(cfg, exit_bundle=entry.name))}) == 3
    rewrite(exits, training={"labels": "l1/v15"})
    assert version_of(cfg) != first


@pytest.mark.parametrize("key", ["entry_level", "exit_level", "entry_stop_fraction"])
def test_a_level_counts_as_its_number_in_the_settings_version(two_bundles, key):
    cfg, *_ = two_bundles
    versions = [version_of(with_model(cfg, **{key: text})) for text in ("0.5", "0.50", "5e-1")]
    assert len(set(versions)) == 1
    others = {version_of(with_model(cfg, **{key: text})) for text in ("", "0.51")}
    assert len(others | set(versions)) == 3


@pytest.mark.parametrize("bad", [None, "x", 1, [["wm.py", "0" * 32]], {"wm.py": 1}])
def test_feature_code_that_is_not_an_object_of_texts_is_refused(two_bundles, bad):
    cfg, entry, _ = two_bundles
    rewrite(entry, feature_code=bad)
    with pytest.raises(ModelRefused, match="feature_code") as exc:
        B.read_bundle(entry)
    assert exc.value.cause == "manifest_keys"
    assert "feature_code" in version_refusal(cfg)


def test_a_bundle_is_read_without_the_model_libraries_and_opened_only_with_them(tmp_path, rows,
                                                                                monkeypatch):
    folder = write_bundle(tmp_path, rows)
    monkeypatch.setattr(full, "_LIVE", {})
    monkeypatch.setitem(sys.modules, "numba", None)  # as where the model extra is not installed
    assert B.read_bundle(folder).features == tuple(FEATURES)
    assert refused(folder) == "model_libraries_missing"


def test_a_configured_bundle_with_a_tick_feature_needs_the_marker(tmp_path, rows):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    folder = write_bundle(tmp_path / cfg.run.data_dir / cfg.model.bundles_dir,
                          rows.assign(k_fl5=0.0), names=[*FEATURES, "k_fl5"])
    rewrite(folder, feature_code={**features.PINS, **full.tick_digests()})

    def named(key, marker):
        model = dataclasses.replace(cfg.model, live_marker_quote=marker, **{key: folder.name})
        return dataclasses.replace(cfg, model=model)

    for key in (B.ENTRY_BUNDLE, B.EXIT_BUNDLE):
        with pytest.raises(ModelRefused) as exc:
            B.open_configured(named(key, False), key)
        assert exc.value.cause == "live_marker_quote_off"
        assert B.open_configured(named(key, True), key).identity == folder.name
    with pytest.raises(ModelRefused, match="exit_bundle"):
        B.open_configured(named(B.ENTRY_BUNDLE, True), B.EXIT_BUNDLE)


def test_a_held_row_feature_needs_the_code_that_makes_the_held_rows(tmp_path, rows):
    """An age of the held rows is only in the training's tables with held rows; that code also
    serves a bundle that reads none of them (the entry of the same training)."""
    names = [*FEATURES, *held.HELD_FEATURES]
    folder = write_bundle(tmp_path, rows.assign(**dict.fromkeys(held.HELD_FEATURES, 0.0)),
                          names=names)
    rewrite(folder, feature_code={**features.PINS, **full.tick_digests()})
    assert refused(folder) == "feature_code_differs"
    rewrite(folder, feature_code={**full.tick_digests(), **held.held_digests()})
    assert B.open_bundle(folder).features == tuple(names)
    assert B.open_bundle(folder).held_rows

    entry = write_bundle(tmp_path / "entry", rows.assign(k_fl5=0.0), names=[*FEATURES, "k_fl5"])
    rewrite(entry, feature_code={**full.tick_digests(), **held.held_digests()})
    assert B.open_bundle(entry).features == (*FEATURES, "k_fl5")
    plain = write_bundle(tmp_path / "plain", rows)
    assert not B.open_bundle(plain).held_rows
    without = {k: v for k, v in held.held_digests().items() if k != "wm2tk_l1.py"}
    rewrite(plain, feature_code=without)
    assert B.open_bundle(plain).features == tuple(FEATURES)
