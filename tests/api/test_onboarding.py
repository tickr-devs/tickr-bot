"""The account's first-run tour mark (GET /account/onboarding, POST .../tour-seen): one per
account, shared by its apps and its browser sessions, set once."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from tickr.api import onboarding
from tickr.api.contract import parse_time

from .live_call import over_live
from .test_devicelist import MAC, PHONE, sign_in
from .test_remote import NOW, paired, remote
from .test_server import doc
from .test_session import alerts, serve, settings  # noqa: F401 - pytest fixtures

ONBOARDING = "/account/onboarding"
SEEN = "/account/onboarding/tour-seen"


def test_the_mark_is_set_once_and_shared_by_the_accounts_devices(settings, serve):  # noqa: F811
    server = serve(settings)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC)
    resp, payload = over_live(server, "GET", ONBOARDING, phone)
    assert resp.status == 200 and doc(payload)["tour_seen_at"] is None
    # On the remote port reads and writes go on the live socket only.
    assert remote(server, "GET", ONBOARDING, token=phone)[0].status == 404
    resp, payload = over_live(server, "POST", SEEN, mac, body={})
    assert resp.status == 200, payload
    first = doc(payload)["tour_seen_at"]
    assert first is not None
    # The other device of the account sees it; a repeat keeps the first time.
    assert doc(over_live(server, "GET", ONBOARDING, phone)[1])["tour_seen_at"] == first
    assert doc(over_live(server, "POST", SEEN, phone, body={})[1])["tour_seen_at"] == first
    stored = json.loads(settings.onboarding_path.read_text("utf-8"))
    assert list(stored[onboarding.TOUR_SEEN].values()) == [first]
    assert oct(settings.onboarding_path.stat().st_mode & 0o777) == "0o600"


def test_bad_requests_and_an_unreadable_file_are_refused(settings, serve):  # noqa: F811
    server = serve(settings)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    assert over_live(server, "POST", SEEN, phone, body={"at": "now"})[0].status == 400
    assert over_live(server, "GET", f"{ONBOARDING}?x=1", phone)[0].status == 400
    assert remote(server, "GET", SEEN, token=phone)[0].status == 405
    settings.onboarding_path.write_text("{not json", "utf-8")
    resp, payload = over_live(server, "POST", SEEN, phone, body={})
    assert resp.status == 503 and "onboarding_unreadable" in doc(payload)["cause"]
    assert settings.onboarding_path.read_text("utf-8") == "{not json"  # never rewritten


def test_a_caller_without_a_tickr_bot_account_has_no_marks(settings, serve):  # noqa: F811
    server = serve(settings, now=NOW)
    assert remote(server, "GET", ONBOARDING)[0].status == 401  # no token: refused first
    token = paired(server, settings)  # a paired device: no tickr.bot account
    for method, path, body in (("GET", ONBOARDING, None), ("POST", SEEN, {})):
        resp, payload = over_live(server, method, path, token, body=body)
        assert resp.status == 409, payload
    assert not settings.onboarding_path.exists()


def test_each_account_reads_only_its_own_mark(tmp_path):
    at = parse_time("2026-11-16T14:55:00.123Z")
    marks = onboarding.marked({}, "dana", at)
    assert onboarding.document(marks, "dana").tour_seen_at == at
    assert onboarding.document(marks, "other").tour_seen_at is None
    assert onboarding.marked(marks, "dana", parse_time("2026-11-17T00:00:00.000Z")) is None
    path = tmp_path / "onboarding.json"
    path.write_text(onboarding.render(marks), "utf-8")
    assert onboarding.load(path) == marks
    path.write_bytes(b"\xff")
    with pytest.raises(onboarding.OnboardingFileError):
        onboarding.load(path)
    for bad in ('{"tour_seen_at": {"dana": 1}}', '{"tour_seen_at": {"dana": "yesterday"}}',
                '{"other": {}}', "[]"):
        path.write_text(bad, "utf-8")
        with pytest.raises(onboarding.OnboardingFileError):
            onboarding.load(path)


def test_the_setup_says_whether_a_phone_gets_the_alerts_until_the_first_start(settings, serve):  # noqa: F811
    server = serve(settings)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    assert doc(over_live(server, "GET", ONBOARDING, phone)[1])["setup"] is None  # Telegram is main
    server.settings = replace(settings, alerts=replace(settings.alerts, push_is_main=True))

    def setup():
        resp, payload = over_live(server, "GET", ONBOARDING, phone)
        assert resp.status == 200, payload
        return doc(payload)["setup"]

    assert setup() == {"alert_phone": False}
    store = settings.alerts.push_tokens
    resp, payload = remote(server, "POST", "/push-token", token=phone, body={
        "token": "ab" * 32, "kind": "alert", "platform": "ios",
        "environment": sorted(settings.alerts.apns_environments)[0],
        "bundle_id": settings.alerts.apns_topics[0]})
    assert resp.status == 200, payload
    assert setup() == {"alert_phone": True}
    assert not store.phone_registered(NOW + timedelta(days=3650))  # its sign-in is over by then
    kept = store.path.read_text("utf-8")
    store.path.write_text("{", "utf-8")
    assert setup() == {"alert_phone": None}
    store.path.write_text(kept, "utf-8")
    settings.status_path.write_text("{}", "utf-8")  # the bot has started
    assert setup() is None
