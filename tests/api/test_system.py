"""GET /system: the System card, read-only (status, preflight record, training file)."""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config
from tickr.api import contract
from tickr.api.contract import Freshness, LinkState, StreamHealth
from tickr.api.server import make_server, settings_from_config
from tickr.api.system import (
    NO_BROKER_READ,
    NO_HOST,
    NO_PREFLIGHT,
    NO_TRAINING,
    SystemSettings,
    system_document,
)
from tickr.runtime.preflight import Check, CheckName, PreflightCause, PreflightJob, PreflightResult
from tickr.runtime.preflight import record_text as preflight_record

from .samples import T0, status
from .schema_check import errors
from .test_server import Clock, doc, request

ROOT = Path(__file__).resolve().parents[2]

@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # a ~/ training file stays in the test's folder
    shutil.copytree(ROOT / "config" / "calendar", tmp_path / "config" / "calendar")
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def test_shipped_config_reports_no_training(cfg, tmp_path):
    settings = SystemSettings.from_config(cfg)
    assert settings.training_progress == tmp_path / "data" / "training-progress.json"
    document = system_document(settings, _response(None))
    assert document.training is None and document.training_cause == NO_TRAINING


def _response(written: contract.StatusV1 | None, now=T0, cause=None) -> contract.StatusResponseV1:
    return contract.StatusResponseV1(now, written, None, False, cause, "", Decimal("3"))


RUNNING = status()


def _doc(cfg, written=RUNNING) -> contract.SystemV1:
    return system_document(SystemSettings.from_config(cfg), _response(written))


def test_endpoint_answers_its_schema_with_nothing_recorded(cfg):
    settings = replace(settings_from_config(cfg), port=0)
    server = make_server(settings, Clock(T0))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        resp, payload = request(server, "GET", "/system")
        body = doc(payload)
        assert resp.status == 200
        assert errors(contract.json_schema(contract.SystemV1), body) == []
        assert request(server, "POST", "/system", {})[0].status == 405
    finally:
        server.shutdown()
        server.server_close()
    assert body["broker_link"]["state"] == "unknown"
    assert body["morning_check"] is None and body["morning_check_cause"] == NO_PREFLIGHT
    assert body["training"] is None and body["training_cause"] == NO_TRAINING
    assert (body["host"], body["host_cause"]) == (None, NO_HOST)
    assert body["model"] == {"enabled": False, "bundle": None, "state": "off", "cause": None}


@pytest.mark.parametrize(("past", "state"), [("warn", LinkState.FRESH),
                                            ("warn+", LinkState.AGING),
                                            ("max+", LinkState.STALE)])
def test_link_state_follows_the_warning_and_block_ages(cfg, past, state):
    warn, block = cfg.api.broker_read_warn_seconds, cfg.orders.broker_read_max_age_seconds
    age = {"warn": warn, "warn+": warn + 1, "max+": block + 1}[past]
    written = status(freshness=Freshness(T0 - timedelta(seconds=float(age)), None,
                                         StreamHealth.QUIET))
    link = _doc(cfg, written).broker_link
    assert (link.state, link.stream, link.cause) == (state, StreamHealth.QUIET, None)
    assert (link.warn_seconds, link.max_age_seconds) == (warn, block)


def test_link_unknown_without_a_read_or_a_status(cfg):
    written = status(freshness=Freshness(None, None, StreamHealth.OFF))
    assert _doc(cfg, written).broker_link.cause == NO_BROKER_READ
    unwritten = _response(None, cause="the bot has not written a status file")
    link = system_document(SystemSettings.from_config(cfg), unwritten).broker_link
    assert (link.state, link.stream, link.last_read_at) == (LinkState.UNKNOWN, None, None)


def test_morning_check_is_the_preflight_record(cfg):
    result = PreflightResult(
        (Check(CheckName.CONFIG, True, "valid"),
         Check(CheckName.TOKEN, False, "TimeoutError", PreflightCause.TOKEN_UNUSABLE)),
        session_today=True, environment="sandbox", config=cfg, config_path=Path("bot.toml"))
    path = SystemSettings.from_config(cfg).preflight_record
    path.parent.mkdir(parents=True)
    path.write_text(preflight_record(result, PreflightJob.PREFLIGHT, T0,
                                     T0 + timedelta(seconds=40)))
    check = _doc(cfg).morning_check
    assert check is not None
    assert (check.outcome, check.blocks_start, check.cause, check.day) == (
        contract.PreflightOutcome.FAILED, True, "token-unusable", T0.date())
    assert [(c.name, c.passed) for c in check.checks] == [("config", True), ("token", False)]


@pytest.mark.parametrize("text", ["{", "[]", '{"schema_version": 2}',
                                  '{"schema_version": 1, "job": "preflight"}'])
def test_unreadable_preflight_record_is_a_cause_never_a_guess(cfg, text):
    path = SystemSettings.from_config(cfg).preflight_record
    path.parent.mkdir(parents=True)
    path.write_text(text)
    document = _doc(cfg)
    assert document.morning_check is None
    assert document.morning_check_cause.startswith("preflight record unreadable (")


def _training(cfg, **body):
    path = SystemSettings.from_config(cfg).training_progress
    path.parent.mkdir(parents=True, exist_ok=True)
    base = {"schema_version": 1, "job": "wide model", "state": "running", "done": 130,
            "total": 209, "started_at": "2026-11-16T06:00:00+00:00",
            "updated_at": "2026-11-16T14:58:00+00:00", "cause": None}
    path.write_text(json.dumps(base | body))
    return _doc(cfg)


def test_training_progress_file(cfg):
    training = _training(cfg).training
    assert training is not None
    assert (training.job, training.state, training.done, training.total) == (
        "wide model", contract.TrainingState.RUNNING, 130, 209)


def test_training_progress_file_may_live_outside_the_release(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    api = replace(cfg.api, training_progress_file="~/research/progress.json")
    path = SystemSettings.from_config(replace(cfg, api=api)).training_progress
    assert path == tmp_path / "research" / "progress.json"


@pytest.mark.parametrize("body", [{"done": 210}, {"done": -1}, {"total": "209"},
                                  {"state": "paused"}, {"updated_at": "2026-11-16T14:58:00"}])
def test_training_file_out_of_shape_is_refused(cfg, body):
    document = _training(cfg, **body)
    assert document.training is None
    assert document.training_cause.startswith("training progress unreadable (")


def test_model_is_off_with_the_configured_bundle(cfg):
    assert _doc(cfg).model == contract.ModelV1(False, None, contract.ModelState.OFF, None)
    settings = replace(SystemSettings.from_config(cfg), model_bundle="l1-2026-12-01a")
    document = system_document(settings, _response(RUNNING))
    assert document.model == contract.ModelV1(False, "l1-2026-12-01a",
                                              contract.ModelState.OFF, None)


def test_model_state_while_enabled_is_unknown_never_guessed(cfg):
    """Config load refuses `[model] enabled = true` today; were it on, the API process would
    not know whether the bot loaded the bundle: null with its cause (rule 7)."""
    settings = replace(SystemSettings.from_config(cfg), model_enabled=True, model_bundle="")
    document = system_document(settings, _response(RUNNING))
    assert document.model == contract.ModelV1(True, None, None,
                                              contract.MODEL_LOAD_NOT_RECORDED)
    raw = json.loads(contract.dumps(document))
    assert errors(contract.json_schema(contract.SystemV1), raw) == []
