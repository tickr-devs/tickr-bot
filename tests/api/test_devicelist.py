"""The account's device list (GET /devices) and signing other devices out (DELETE /devices),
against grants signed offline with a test key (tests/fixtures/signin/)."""

from __future__ import annotations

import json
import re
import socket
from dataclasses import replace
from datetime import timedelta

import pytest
from websockets.sync.client import connect

from tickr.api import devicelist, devices
from tickr.api.server import APP_HEADER_VALUE

from .live_call import WAIT, over_live
from .test_remote import REMOTE, remote
from .test_server import doc
from .test_session import alerts, kinds, serve, settings  # noqa: F401 - pytest fixtures
from .test_signin import GRANTS, ISSUED

PHONE = {"Tickr-Device-Model": "iPhone17,1", "Tickr-Device-OS": "iOS 26.1",
         "Tickr-App": "ios 1.0 (42)"}
MAC = {"Tickr-Device-Model": "Mac16,10", "Tickr-Device-OS": "macOS 26.1",
       "Tickr-App": "macos 1.0 (42)"}


@pytest.fixture
def on(settings):  # noqa: F811
    return replace(settings, devices_enabled=True)


def sign_in(server, case, name, headers):
    resp, payload = remote(server, "POST", "/session", headers=headers,
                           body={"grant": GRANTS["tokens"][case], "name": name})
    assert resp.status == 200
    return doc(payload)["access_token"]


def listed(server, token):
    resp, payload = over_live(server, "GET", "/devices", token)
    assert resp.status == 200, payload
    return doc(payload)["devices"]


def test_the_list_shows_what_each_app_said_with_its_own_device_first(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    rows = listed(server, mac)
    assert [r["model"] for r in rows] == ["Mac16,10", "iPhone17,1"]
    assert [r["this_device"] for r in rows] == [True, False]
    assert rows[1]["os"] == "iOS 26.1" and rows[1]["app"] == "ios 1.0 (42)"
    assert rows[1]["kind"] == "app" and rows[1]["signed_in_at"] is not None
    assert all(re.fullmatch(r"[0-9a-f]{32}", r["id"]) for r in rows)
    # Never a name, a digest or a family: only the fields of devices-v1.
    stored = on.devices_path.read_text("utf-8")
    family = re.search(r'"family": "([0-9a-f]+)"', stored)[1]
    text = str(rows)
    assert "Dana" not in text and family not in text and "sha256" not in text
    assert listed(server, phone)[0]["this_device"] is True


def test_headers_out_of_shape_are_dropped_never_refused(on, serve):  # noqa: F811
    server = serve(on)
    bad = {"Tickr-Device-Model": "arm64", "Tickr-Device-OS": "Android 15",
           "Tickr-App": "ios one"}
    token = sign_in(server, "valid", "Dana iPhone", bad)
    (row,) = listed(server, token)
    assert (row["model"], row["os"], row["app"]) == (None, None, None)
    long_app = "ios " + ".".join(["1"] * 40) + " (1)"
    assert APP_HEADER_VALUE.match(long_app) and len(long_app) > devicelist.MAX_TEXT
    token = sign_in(server, "valid_mac_list_audience", "Dana Mac", {**MAC, "Tickr-App": long_app})
    row = listed(server, token)[0]
    assert row["app"] is None and row["model"] == "Mac16,10"


def test_another_account_never_appears():
    def device(name, family, account):
        session = devices.Session(family, "a" * 64, ISSUED, ISSUED, ISSUED, None, account, "app",
                                  0)
        return devices.Device(name, "b" * 64, ISSUED, None, session)

    paired = (device("Dana iPhone", "1" * 32, "dana"), device("Other", "2" * 32, "other"),
              devices.Device("paired", "c" * 64, ISSUED, None))
    mine = devicelist.of_account(paired, "dana")
    assert [name for name, _ in mine.rows] == ["Dana iPhone"]
    assert devicelist.names(mine, None, "Dana iPhone") == ()


def test_off_is_404_and_still_records_the_device(settings, serve):  # noqa: F811
    settings = replace(settings, devices_enabled=False)
    server = serve(settings)
    token = sign_in(server, "valid", "Dana iPhone", PHONE)
    assert over_live(server, "GET", "/devices", token)[0].status == 404
    assert over_live(server, "GET", "/devices?x=1", token)[0].status == 404
    for query in ("", "?others=0", "?others=1", "?id=nothex"):
        assert remote(server, "DELETE", f"/devices{query}", token=token)[0].status == 404, query
    (device,) = devices.parse(settings.devices_path.read_text("utf-8"))
    assert device.session.about.model == "iPhone17,1"


def test_a_device_signs_another_out_by_its_id(on, serve, alerts):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    target = listed(server, mac)[1]["id"]
    resp, _ = remote(server, "DELETE", f"/devices?id={target}", token=mac)
    assert resp.status == 204
    assert remote(server, "GET", "/live-activity", token=phone)[0].status == 401
    assert [r["model"] for r in listed(server, mac)] == ["Mac16,10"]
    assert "device-session" in kinds(alerts)
    # Gone already: the same id again is 404.
    assert remote(server, "DELETE", f"/devices?id={target}", token=mac)[0].status == 404


def test_others_signs_out_every_device_but_the_caller(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    assert remote(server, "DELETE", "/devices?others=1", token=mac)[0].status == 204
    assert remote(server, "GET", "/live-activity", token=phone)[0].status == 401
    assert remote(server, "GET", "/live-activity", token=mac)[0].status == 200


def test_the_callers_own_row_and_bad_queries_are_refused(on, serve):  # noqa: F811
    server = serve(on)
    mac = sign_in(server, "valid", "Dana Mac", MAC)
    mine = listed(server, mac)[0]["id"]
    assert remote(server, "DELETE", f"/devices?id={mine}", token=mac)[0].status == 409
    for query in ("", "?others=0", "?id=nothex", f"?id={mine}&others=1", "?all=1"):
        assert remote(server, "DELETE", f"/devices{query}", token=mac)[0].status == 400, query
    assert remote(server, "GET", "/live-activity", token=mac)[0].status == 200


def test_a_refresh_keeps_the_record_and_takes_an_updated_app(on, serve):  # noqa: F811
    server = serve(on)
    resp, payload = remote(server, "POST", "/session", headers=PHONE,
                           body={"grant": GRANTS["tokens"]["valid"], "name": "Dana iPhone"})
    first = doc(payload)
    (before,) = listed(server, first["access_token"])
    newer = {**PHONE, "Tickr-App": "ios 1.1 (50)", "Tickr-Device-OS": "Android"}
    resp, payload = remote(server, "POST", "/session/refresh", headers=newer,
                           body={"refresh_token": first["refresh_token"]})
    assert resp.status == 200
    (row,) = listed(server, doc(payload)["access_token"])
    assert row["app"] == "ios 1.1 (50)" and row["os"] == "iOS 26.1"
    assert row["id"] == before["id"]


def test_a_replaced_sign_in_of_the_same_name_gets_no_list(on, serve):  # noqa: F811
    server = serve(on)
    old = sign_in(server, "valid", "Dana iPhone", PHONE)
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=WAIT)
    with connect(f"ws://{REMOTE}/live", sock=sock, open_timeout=WAIT, close_timeout=1,
                 additional_headers={"Authorization": f"Bearer {old}"}) as ws:
        sign_in(server, "valid_mac_list_audience", "Dana iPhone", PHONE)  # a new sign-in
        ws.send(json.dumps({"type": "request", "id": "r1", "method": "GET",
                            "path": "/devices", "key": None, "body": None}))
        frame = json.loads(ws.recv(timeout=WAIT))
        while frame["type"] != "reply":
            frame = json.loads(ws.recv(timeout=WAIT))
        assert frame["status"] == 409, frame
    assert remote(server, "DELETE", "/devices?others=1", token=old)[0].status == 401


def test_a_browser_is_named_from_its_user_agent():
    now = ISSUED + timedelta(seconds=1)
    safari = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/26.1 Safari/605.1.15")
    chrome = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like "
              "Gecko) Chrome/131.0.0.0 Safari/537.36")
    assert (devicelist.web_about(safari, now).model,
            devicelist.web_about(safari, now).os) == ("Safari", "macOS")
    assert (devicelist.web_about(chrome, now).model,
            devicelist.web_about(chrome, now).os) == ("Chrome", "Windows")
    assert devicelist.web_about(None, now).model is None


def test_the_record_survives_the_registry_file(on):
    about = devicelist.app_about("iPhone17,1", "iOS 26.1", "ios 1.0 (42)", APP_HEADER_VALUE,
                                 ISSUED)
    session = devices.Session("0" * 32, "a" * 64, ISSUED, ISSUED, ISSUED, None, "acct", "app", 0,
                              about)
    device = devices.Device("Dana iPhone", "b" * 64, ISSUED, None, session)
    assert devices.parse(devices.render((device,))) == (device,)


def test_sign_outs_have_a_budget_per_sign_in(on, serve):  # noqa: F811
    server = serve(replace(on, sign_out_limit=2, sign_out_window_seconds=600))
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    missing = "0" * devicelist.ID_LENGTH
    # Every well-formed call counts, whatever its answer: here two ids the account does not have.
    for _ in range(2):
        assert remote(server, "DELETE", f"/devices?id={missing}", token=mac)[0].status == 404
    resp, body = remote(server, "DELETE", "/devices?others=1", token=mac)
    assert resp.status == 429 and json.loads(body)["error"] == "sign_out_rate_limited"
    assert 1 <= int(resp.headers["Retry-After"]) <= 600
    # A malformed query is answered before the budget and spends none of it.
    assert remote(server, "DELETE", "/devices?id=nothex", token=mac)[0].status == 400
    # Reads are not limited.
    assert remote(server, "GET", "/live-activity", token=mac)[0].status == 200
    # The account's other sign-in keeps its own budget and signs the busy one out.
    busy = listed(server, phone)[1]["id"]
    assert remote(server, "DELETE", f"/devices?id={busy}", token=phone)[0].status == 204
    assert remote(server, "GET", "/live-activity", token=mac)[0].status == 401


def test_the_budget_frees_a_call_once_it_leaves_the_window():
    now = [100.0]
    budget = devicelist.SignOutBudget(2, 600, clock=lambda: now[0])
    assert budget.take("dana") is None
    assert budget.take("other") is None  # a sign-in has its own budget
    now[0] = 200.0
    assert budget.take("dana") is None
    now[0] = 400.0
    assert budget.take("dana") == 300  # until its first call is 600 s old; a refusal counts none
    now[0] = 700.0
    assert budget.take("dana") is None  # the first left the window, the second still counts
    assert budget.take("dana") == 100
    now[0] = 1301.0
    assert budget.take("dana") is None
    assert budget._calls.keys() == {"dana"}  # a sign-in with no call in the window is dropped
