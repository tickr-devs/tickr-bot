"""An account's open recovery, from tickr-auth's notice to the app's cancel
(api/accountrecovery.py, POST /internal/recovery, GET /signin/recovery)."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tickr.api import accountrecovery, stepup

from .test_devicelist import MAC, PHONE, over_live
from .test_places import Key, sign_in
from .test_remote import remote
from .test_revocation import ACCOUNT, SERVICE_TOKEN, revoker  # noqa: F401 - a fixture
from .test_server import doc, request
from .test_session import alerts, kinds, serve  # noqa: F401 - fixtures
from .test_session import settings as base_settings  # noqa: F401

CANCEL = "c" * 43
OPEN = {"opens_at": "2026-11-14T15:00:00.000Z", "browser": "Safari", "system": "macOS",
        "cancel": CANCEL}
ROUTE = "/signin/recovery"
# The body tickr-auth sends (tests/auth/test_notices.py checks that it does).
NOTICE_FIXTURE = Path(__file__).parents[1] / "fixtures" / "revoke" / "recovery.json"


@pytest.fixture
def settings(base_settings):  # noqa: F811
    return replace(base_settings, step_up=replace(base_settings.step_up, attested_only=False))


def tell(listener, recovery, account=ACCOUNT, token=SERVICE_TOKEN):
    return request(listener, "POST", "/internal/recovery",
                   {"account": account, "recovery": recovery},
                   headers={"Authorization": f"Bearer {token}"})[0].status


def ask(server, path, token, body):
    resp, payload = remote(server, "POST", ROUTE + path, token=token, body=body)
    return resp.status, doc(payload)


def cancel(server, token, key, text=stepup.recovery_cancel_text):
    status, answer = ask(server, "/challenge", token, {})
    assert status == 200, answer
    challenge = answer["challenge"]
    return ask(server, "/cancel", token,
               {"challenge": challenge, "signature": key.sign(text(challenge))})


def state(server, token):
    resp, payload = over_live(server, "GET", ROUTE, token)
    assert resp.status == 200, payload
    return doc(payload)


def test_the_notice_is_what_tickr_auth_sends():
    body = json.loads(NOTICE_FIXTURE.read_text("utf-8"))
    account, found = accountrecovery.parse_notice(body)
    assert account == body["account"]
    assert json.loads(accountrecovery.render({account: found})) == {account: body["recovery"]}


def test_a_started_recovery_is_told_once_and_shown_until_it_is_over(
        settings, revoker, alerts):  # noqa: F811
    server, listener = revoker
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    alerts.shown.clear()
    assert state(server, phone) == {"pending": False, "opens_at": None, "started_from": None,
                                    "api_version": 1}
    assert tell(listener, OPEN) == tell(listener, OPEN) == 204
    assert kinds(alerts) == ["account-recovery"]
    text = alerts.shown[0][1]
    assert "Safari on macOS" in text and "2026-11-14 15:00 UTC" in text and CANCEL not in text
    assert state(server, phone) == {
        "pending": True, "opens_at": OPEN["opens_at"],
        "started_from": {"browser": "Safari", "system": "macOS"}, "api_version": 1}
    assert stat.S_IMODE(settings.recovery_path.stat().st_mode) == 0o600
    assert tell(listener, None) == tell(listener, None) == 204
    assert state(server, phone)["pending"] is False
    assert kinds(alerts) == ["account-recovery"]
    assert CANCEL not in settings.recovery_path.read_text("utf-8")


def test_a_later_recovery_is_a_new_alert(revoker, alerts):  # noqa: F811
    _, listener = revoker
    assert tell(listener, OPEN) == 204
    assert tell(listener, {**OPEN, "browser": None, "system": None, "cancel": "d" * 43}) == 204
    assert kinds(alerts) == ["account-recovery"] * 2
    assert "from an unknown browser" in alerts.shown[1][1]


@pytest.mark.parametrize(("change", "status"), [
    ({"token": "wrong"}, 401),
    ({"account": "2"}, 409),
    ({"account": ""}, 400),
    ({"account": 1}, 400),
    ({"recovery": {}}, 400),
    ({"recovery": {**OPEN, "extra": 1}}, 400),
    ({"recovery": {**OPEN, "opens_at": "soon"}}, 400),
    ({"recovery": {**OPEN, "opens_at": 5}}, 400),
    ({"recovery": {**OPEN, "browser": "<b>"}}, 400),
    ({"recovery": {**OPEN, "system": 1}}, 400),
    ({"recovery": {**OPEN, "cancel": "short"}}, 400),
])
def test_any_other_notice_is_refused_and_keeps_nothing(
        settings, revoker, alerts, change, status):  # noqa: F811
    _, listener = revoker
    assert tell(listener, **{"recovery": OPEN, **change}) == status
    assert not settings.recovery_path.exists() and alerts.shown == []


def test_a_signed_in_app_gets_the_cancel_token_after_a_step_up(revoker):  # noqa: F811
    server, listener = revoker
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    assert ask(server, "/challenge", phone, {})[0] == 409  # none open: no Face ID in vain
    assert tell(listener, OPEN) == 204
    assert cancel(server, phone, key) == (200, {"cancel": CANCEL, "api_version": 1})
    # The recovery stays open until tickr-auth says that it is over.
    assert state(server, phone)["pending"] is True


def test_the_cancel_needs_this_devices_own_fresh_signature(revoker):  # noqa: F811
    server, listener = revoker
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    assert tell(listener, OPEN) == 204
    assert cancel(server, phone, Key())[0] == 409  # another key
    assert cancel(server, phone, key, stepup.places_text)[0] == 409  # signed for another purpose
    assert ask(server, "/challenge", mac, {})[0] == 403  # signed in without a step-up key
    _, answer = ask(server, "/challenge", phone, {})
    body = {"challenge": answer["challenge"],
            "signature": key.sign(stepup.recovery_cancel_text(answer["challenge"]))}
    assert ask(server, "/cancel", phone, body)[0] == 200
    assert ask(server, "/cancel", phone, body)[0] == 409  # spent
    assert ask(server, "/cancel", phone, {"challenge": "x"})[0] == 400
    assert ask(server, "/challenge", phone, {"a": "b"})[0] == 400


def test_a_recovery_that_ended_meanwhile_is_a_conflict(revoker):  # noqa: F811
    server, listener = revoker
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    assert tell(listener, OPEN) == 204
    challenge = ask(server, "/challenge", phone, {})[1]["challenge"]
    assert tell(listener, None) == 204
    signature = key.sign(stepup.recovery_cancel_text(challenge))
    assert ask(server, "/cancel", phone, {"challenge": challenge,
                                          "signature": signature})[0] == 409


@pytest.mark.parametrize("damage", ["an entry", "a folder"])
def test_an_unreadable_file_is_refused_and_never_replaced_by_one_accounts_notice(
        settings, revoker, damage):  # noqa: F811
    server, listener = revoker
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, Key())
    raised = []  # every alert, without the alerter's own window for repeats
    server.alerter = SimpleNamespace(alert=lambda kind, text: raised.append((kind.value, text)))
    path = settings.recovery_path
    # Another account's recovery, open and whole, beside a damaged entry.
    damaged = json.dumps({ACCOUNT: {}, "2": OPEN})
    path.write_text(damaged, "utf-8") if damage == "an entry" else path.mkdir()
    resp, payload = over_live(server, "GET", ROUTE, phone)
    assert resp.status == 503 and doc(payload)["cause"].startswith("account_recovery_unreadable")
    assert ask(server, "/challenge", phone, {})[0] == 503
    assert tell(listener, None) == tell(listener, OPEN) == tell(listener, OPEN) == 503
    ((kind, text),) = raised  # the new one is alerted all the same, once
    assert kind == "account-recovery" and "The apps cannot" in text and CANCEL not in text
    if damage == "an entry":
        assert path.read_text("utf-8") == damaged
        path.unlink()  # the repair: tickr-auth then says it again
    else:
        path.rmdir()
    assert tell(listener, OPEN) == 204
    assert state(server, phone)["pending"] is True and len(raised) == 1


def test_the_route_takes_no_query_and_no_other_method(revoker):  # noqa: F811
    server, _ = revoker
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    assert over_live(server, "GET", ROUTE + "?a=1", phone)[0].status == 400
    # Read on the live socket, as every read; the cancel is asked over HTTP only.
    assert remote(server, "GET", ROUTE, token=phone)[0].status == 404
    assert over_live(server, "POST", ROUTE + "/challenge", phone)[0].status == 404
    assert remote(server, "GET", ROUTE + "/cancel", token=phone)[0].status == 405


def test_the_file_reads_back_what_was_written(tmp_path):
    path = tmp_path / "file.json"
    assert accountrecovery.load(path) == {}
    kept = {ACCOUNT: accountrecovery.parse(OPEN)}
    path.write_text(accountrecovery.render(kept), "utf-8")
    assert accountrecovery.load(path) == kept
    assert json.loads(path.read_text("utf-8")) == {ACCOUNT: OPEN}
