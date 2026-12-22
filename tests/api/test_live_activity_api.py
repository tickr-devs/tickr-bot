"""GET /live-activity: the Live Activity the watchdog last pushed, read from its state file."""

from __future__ import annotations

import json
import threading
from dataclasses import replace

from tickr.api import contract
from tickr.api.server import make_server

from .samples import T0
from .schema_check import errors
from .test_server import Clock, api, doc, request, schema, settings  # noqa: F401

CONTENT = {"state": "alarm", "day_pnl_cents": -120,
           "positions": [{"symbol": "SMMT", "last": "12.34", "stop": "11.90", "target": None,
                          "unrealized_cents": -50, "stop_verified": False}],
           "stops_confirmed_at": None, "reason_code": "bot_silent", "alarm_symbol": None,
           "status_at": 1764604801}


# GET /live-activity while none is live.
NONE = {"active": False, "content": None, "channels": {}, "api_version": 1}


def _state(settings, **fields) -> None:  # noqa: F811
    """The watchdog's state file, laid out as runtime.live_activity writes it."""
    document = {"version": contract.LIVE_ACTIVITY_STATE_VERSION, "active": True, "events": {},
                "content": CONTENT, "sent_at": 1764604900, "started_at": 1764604000, **fields}
    settings.live_activity_path.parent.mkdir(parents=True, exist_ok=True)
    settings.live_activity_path.write_text(json.dumps(document), "utf-8")


def _get(server):
    resp, payload = request(server, "GET", "/live-activity")
    return resp.status, doc(payload)


def test_a_live_activity_is_served_as_last_pushed(api, settings):  # noqa: F811
    _state(settings)
    status, answer = _get(api[0])
    assert status == 200
    assert errors(schema("live-activity-v1"), answer) == []
    # A state file written before `stop_watched`, `silent_stops`, `pushed_at` and `refresh_at`
    # reads them as their defaults.
    served = {**CONTENT, "silent_stops": None, "pushed_at": None, "refresh_at": None,
              "positions": [{**CONTENT["positions"][0], "stop_watched": False}]}
    assert answer == {"active": True, "content": served, "channels": {}, "api_version": 1}


def test_the_live_activitys_channels_are_served(api, settings):  # noqa: F811
    _state(settings, channels={"development": "dHN0LXNyY2gtY2hubA=="})
    status, answer = _get(api[0])
    assert status == 200 and errors(schema("live-activity-v1"), answer) == []
    assert answer["channels"] == {"development": "dHN0LXNyY2gtY2hubA=="}
    _state(settings, active=False, channels={"development": "dHN0LXNyY2gtY2hubA=="})
    assert _get(api[0])[1]["channels"] == {}  # an ended card's channel is never handed out


def test_no_state_file_or_an_ended_activity_serves_none(api, settings):  # noqa: F811
    assert _get(api[0]) == (200, NONE)
    _state(settings, active=False)
    assert _get(api[0]) == (200, NONE)


def test_an_unknown_layout_is_unavailable_never_a_guess(api, settings):  # noqa: F811
    for fields in ({"version": contract.LIVE_ACTIVITY_STATE_VERSION + 1},
                   {"content": {**CONTENT, "state": "dancing"}},
                   {"active": "yes"},
                   {"channels": []}, {"channels": 0}, {"channels": {"development": None}}):
        _state(settings, **fields)
        status, answer = _get(api[0])
        assert (status, answer["error"]) == (503, "unavailable")
        assert "live activity state file is invalid" in answer["cause"]


def test_none_is_served_while_the_feature_is_off(settings):  # noqa: F811
    """No publisher runs while `[live_activity] enabled` is off: a file left live is never
    updated or ended, so none is served and the file is not read."""
    _state(settings)
    server = make_server(replace(settings, live_activity_on=False), Clock(T0))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        assert _get(server) == (200, NONE)
    finally:
        server.shutdown()
