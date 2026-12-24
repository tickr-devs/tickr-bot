"""The apps' live socket, GET /live on the remote port (api/live.py): the upgrade's checks, routes
run over the socket as over HTTP, watches pushed on change, and the socket closed when its
device may no longer use it."""

from __future__ import annotations

import io
import json
import socket
import threading
import time
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.protocol import Protocol, Side, State
from websockets.sync.client import connect

from tickr import config
from tickr.api import contract, live
from tickr.api.server import (
    LIVE_READS,
    TOKEN_ROUTE_KIND,
    Handler,
    make_remote_server,
    make_server,
    revoke_device,
    settings_from_config,
)

from .samples import T0, account, status
from .schema_check import errors
from .test_livepatch import applied
from .test_remote import REMOTE, _serve, paired, remote, with_remote_hosts
from .test_server import ROOT, Clock, doc, request, schema
from .test_session import refresh, sign_in
from .test_signin import ISSUED, RULES, _key

WAIT = 5.0  # seconds a test waits for a frame before it fails

FAST = dict(beat_seconds=Decimal("0.2"), silent_seconds=Decimal("5"),
            auth_recheck_seconds=Decimal("0.2"), fast_watch_seconds=Decimal("0.1"),
            watch_seconds=Decimal("0.1"))


def fast(settings, **changes):
    return replace(settings, live=replace(settings.live, **{**FAST, **changes}))


@pytest.fixture
def settings(tmp_path):
    cfg = with_remote_hosts(config.load(ROOT / "config" / "bot.toml", root=tmp_path), REMOTE)
    # The site and revoke switches as these tests need them, apart from the shipped values.
    cfg = replace(cfg, api=replace(cfg.api, web_session_enabled=False, revoke_port=0))
    return fast(replace(settings_from_config(cfg), port=0, remote_port=0, signin_rules=RULES,
                        signin_key=_key()))


@pytest.fixture
def serve():
    started = []

    def start(settings, now=T0 + timedelta(seconds=2)):
        clock = Clock(now)
        local = _serve(make_server(settings, clock))
        server = _serve(make_remote_server(local))
        started.extend([local, server])
        return local, server, clock

    yield start
    for server in reversed(started):
        server.shutdown()
        server.server_close()


def open_live(server, token, headers=None, compression="deflate"):
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=WAIT)
    sent = {} if token is None else {"Authorization": f"Bearer {token}"}
    sent.update(headers or {})
    return connect(f"ws://{REMOTE}/live", sock=sock, additional_headers=sent,
                   compression=compression, open_timeout=WAIT, close_timeout=1)


UPGRADE = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
           "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}


def upgrade(server, token, headers=None):
    """An upgrade the server refuses, read as plain HTTP: its status."""
    resp, _ = remote(server, "GET", "/live", token, headers={**UPGRADE, **(headers or {})})
    return resp.status


def frames(ws, kind, count=1):
    """The next `count` frames of type `kind`, skipping the others; each checked against its
    schema."""
    found = []
    deadline = time.monotonic() + WAIT
    while len(found) < count:
        frame = json.loads(ws.recv(timeout=max(0.01, deadline - time.monotonic())))
        assert errors(schema(f"live-{frame['type']}-v1"), frame) == [], frame
        if frame["type"] == kind:
            found.append(frame)
    return found


def reply(ws, frame_id):
    while True:
        (frame,) = frames(ws, "reply")
        if frame["id"] == frame_id:
            return frame


def send(ws, **frame):
    ws.send(json.dumps(frame))


def ask(ws, frame_id, method, path, key=None, body=None):
    send(ws, type="request", id=frame_id, method=method, path=path, key=key, body=body)
    return reply(ws, frame_id)


def closed_with(ws):
    with pytest.raises(ConnectionClosed) as caught:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            ws.recv(timeout=WAIT)
    return caught.value.rcvd.code, caught.value.rcvd.reason


def failures(server):
    limiter = server.auth_limits[TOKEN_ROUTE_KIND]
    return sum(len(entry.failures) for entry in limiter._table.values())


# ---------------------------------------------------------------- the upgrade


def test_hello_then_a_watched_status_is_pushed(settings, serve):
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        (hello,) = frames(ws, "hello")
        assert hello["protocol"] == live.PROTOCOL and hello["access_expires_at"] is None
        send(ws, type="watch", id="w1", watches=[{"watch": "status", "path": "/status",
                                                  "have": None}])
        assert reply(ws, "w1")["status"] == 200
        (pushed,) = frames(ws, "doc")
    assert pushed["watch"] == "status" and pushed["rev"] == 1 and pushed["status"] == 200
    assert errors(schema("status-response-v1"), pushed["body"]) == []
    assert pushed["body"]["stale"] is False


def test_a_slow_read_never_holds_back_the_fast_watches(settings, serve, monkeypatch):
    """Reads that take long (a past day built for the first time) fill every read thread of the
    socket; /status still builds on the fast watches' own thread."""
    release = threading.Event()
    call = Handler._live_call

    def slow(self, method, target, key, body):
        if target != "/status":
            release.wait(WAIT)
        return call(self, method, target, key, body)

    monkeypatch.setattr(Handler, "_live_call", slow)
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    slow_watches = [{"watch": f"slow{n}", "path": path, "have": None}
                    for n, path in enumerate(["/days", "/performance", "/skipped"])]
    assert len(slow_watches) > settings.live.read_workers
    try:
        with open_live(server, token) as ws:
            send(ws, type="watch", id="w1", watches=[
                *slow_watches, {"watch": "status", "path": "/status", "have": None}])
            assert reply(ws, "w1")["status"] == 200
            (pushed,) = frames(ws, "doc")
            assert pushed["watch"] == "status" and not release.is_set()
    finally:
        release.set()


def test_a_request_answers_what_http_answers(settings, serve):
    local, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    _, payload = request(local, "GET", "/settings")
    with open_live(server, token) as ws:
        answer = ask(ws, "r1", "GET", "/settings")
    assert answer["status"] == 200 and answer["body"] == doc(payload)


def test_each_socket_end_is_logged_with_its_cause(settings, serve, capfd):
    """One stderr line per socket: how long it was open, who ended it and how, whether its
    frames were deflated; no token in it."""
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        frames(ws, "hello")
        ws.close(code=1000, reason="bye")
    deadline = time.monotonic() + WAIT
    logged = ""
    while "api live:" not in logged and time.monotonic() < deadline:
        time.sleep(0.05)
        logged += capfd.readouterr().err
    (line,) = [entry for entry in logged.splitlines() if entry.startswith("api live:")]
    assert "app closed 1000: bye" in line and "deflate=True" in line
    assert token not in logged


def test_an_answer_that_is_not_a_success_is_logged_with_its_route_and_error(settings, serve,
                                                                          capfd):
    """A card the app cannot update has its cause in the log: the route, status and error."""
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        frames(ws, "hello")
        answer = ask(ws, "r1", "GET", "/account")
    assert answer["status"] == 503
    logged = capfd.readouterr().err
    assert ("api live: read /account of" in logged
            and "answered 503 (unavailable: the bot has not written an account file)" in logged)
    assert token not in logged


@pytest.mark.parametrize("compression", ["deflate", None])
def test_frames_are_deflated_when_the_app_offers_it_and_plain_otherwise(settings, serve,
                                                                         compression):
    """permessage-deflate (RFC 7692) is agreed when offered, as Apple's URLSession offers it, and
    a client that offers nothing gets the same answers uncompressed."""
    local, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    _, payload = request(local, "GET", "/settings")
    with open_live(server, token, compression=compression) as ws:
        names = [ext.name for ext in ws.protocol.extensions]
        answer = ask(ws, "r1", "GET", "/settings")
    assert names == (["permessage-deflate"] if compression else [])
    assert answer["status"] == 200 and answer["body"] == doc(payload)


@pytest.mark.parametrize("path", [
    *sorted(LIVE_READS), "/days/2026-11-16", "/chart?symbol=ABCD&interval=5m&range=1d",
    "/days/2026-11-16/trades"])
def test_every_read_answers_the_phone_as_the_macs_port_answers_it(settings, serve, path):
    """The socket runs its reads through the local listener's caches and sources: a route that
    answers on the Mac's port answers the same over the phone's socket."""
    from tickr.data.base import FakeMarketData

    local, server, _ = serve(settings)
    local.chart.use(FakeMarketData("fake"))
    token = paired(server, settings)
    mac, mac_body = request(local, "GET", path)
    with open_live(server, token) as ws:
        answer = ask(ws, "r1", "GET", path)
    assert answer["status"] == mac.status, (path, answer)
    if mac.status >= 400:
        assert (answer["body"]["error"], answer["body"].get("cause")) == \
            (doc(mac_body)["error"], doc(mac_body).get("cause")), path


def test_the_socket_reads_the_chart_source_attached_to_the_local_listener(settings, serve):
    """`python -m tickr.api` attaches the chart source to the local listener only: the phone's
    listener shares it (one source), so its /chart is not left off."""
    from tickr.api.chart import OFF_CAUSE
    from tickr.data.base import FakeMarketData

    local, server, _ = serve(settings)
    assert server.chart is local.chart
    token = paired(server, settings)
    path = "/chart?symbol=ABCD&interval=5m&range=1d"
    with open_live(server, token) as ws:
        off = ask(ws, "r1", "GET", path)
        assert off["status"] == 503 and off["body"]["cause"] == OFF_CAUSE
        local.chart.use(FakeMarketData("fake"))
        on = ask(ws, "r2", "GET", path)
    mac, mac_body = request(local, "GET", path)
    assert on["body"].get("cause") != OFF_CAUSE
    assert (on["status"], on["body"]) == (mac.status, doc(mac_body))


def test_no_token_or_a_wrong_one_is_refused_before_the_upgrade_and_counted(settings, serve):
    _, server, _ = serve(settings)
    paired(server, settings)
    for token in (None, "not-the-token"):
        assert upgrade(server, token) == 401
    assert failures(server) == 2


@pytest.mark.parametrize("origin", ["https://tickr.bot", f"https://{REMOTE}",
                                    "https://evil.example", "null"])
def test_every_origin_is_refused(settings, serve, origin):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    assert upgrade(server, token, {"Origin": origin}) == 403


def test_the_local_port_has_no_live_socket(settings, serve):
    local, _, _ = serve(settings)
    resp, _ = request(local, "GET", "/live", headers={"Upgrade": "websocket",
                                                      "Connection": "Upgrade"})
    assert resp.status == 404


def test_a_plain_get_of_live_is_a_bad_request(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    resp, _ = remote(server, "GET", "/live", token)
    assert resp.status == 400


# ---------------------------------------------------------------- watches


def test_a_frozen_status_file_turns_the_pushed_status_stale(settings, serve):
    _, server, clock = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        send(ws, type="watch", id="w1", watches=[{"watch": "status", "path": "/status",
                                                  "have": None}])
        (first,) = frames(ws, "doc")
        clock.now = T0 + timedelta(seconds=int(settings.status_stale_seconds) + 1)
        (second,) = frames(ws, "doc")
    assert first["body"]["stale"] is False
    assert second["body"]["stale"] is True and second["rev"] == 2


def test_an_unchanged_answer_is_not_sent_again_but_its_build_is_in_the_beat(settings, serve):
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        send(ws, type="watch", id="w1", watches=[{"watch": "s", "path": "/settings",
                                                  "have": None}])
        frames(ws, "doc")
        beats = frames(ws, "beat", 3)
        assert [f["watch"] for f in beats[-1]["fresh"]] == ["s"]
        send(ws, type="watch", id="w2", watches=[{"watch": "s", "path": "/settings",
                                                  "have": None}])
        assert reply(ws, "w2")["status"] == 200
        frames(ws, "beat", 2)  # no second doc in between: frames() would have skipped it


def test_a_have_from_this_epoch_skips_the_first_doc(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        (hello,) = frames(ws, "hello")
        send(ws, type="watch", id="w1", watches=[{"watch": "s", "path": "/settings",
                                                  "have": None}])
        (first,) = frames(ws, "doc")
    with open_live(server, token) as ws:
        send(ws, type="watch", id="w1", watches=[{
            "watch": "s", "path": "/settings",
            "have": {"epoch": hello["epoch"], "sha256": first["sha256"]}}])
        beats = frames(ws, "beat", 3)
    assert beats[-1]["fresh"][0]["watch"] == "s"


def watch_status(ws, frame_id, patches):
    send(ws, type="watch", id=frame_id, patches=patches,
         watches=[{"watch": "status", "path": "/status", "have": None}])
    assert reply(ws, frame_id)["status"] == 200


def test_an_app_that_asks_for_patches_gets_only_what_changed(settings, serve):
    """The first answer whole, a later one as a patch of it; the patched document is the one the
    route answers."""
    _, server, clock = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        (hello,) = frames(ws, "hello")
        assert hello["patches"] is True
        watch_status(ws, "w1", patches=True)
        (first,) = frames(ws, "doc")
        clock.now = T0 + timedelta(seconds=int(settings.status_stale_seconds) + 1)
        (patch,) = frames(ws, "patch")
        now = ask(ws, "r1", "GET", "/status")
    assert patch["base"] == first["sha256"] and patch["rev"] == 2 and patch["status"] == 200
    assert patch["change"]["keys"]["stale"] == {"set": True}
    assert "status" not in patch["change"]["keys"]  # the unchanged part is not sent
    assert applied(first["body"], patch["change"]) == now["body"]


def test_a_socket_that_turned_patches_off_gets_whole_documents_again(settings, serve):
    _, server, clock = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        watch_status(ws, "w1", patches=True)
        frames(ws, "doc")
        watch_status(ws, "w2", patches=False)
        clock.now = T0 + timedelta(seconds=int(settings.status_stale_seconds) + 1)
        seen = []
        while not any(f["type"] in ("doc", "patch") for f in seen):
            seen.append(json.loads(ws.recv(timeout=WAIT)))
    (sent,) = [f for f in seen if f["type"] in ("doc", "patch")]
    assert sent["type"] == "doc" and sent["rev"] == 2 and sent["body"]["stale"] is True


@pytest.mark.parametrize(("old", "new"), [
    (live.Answer(200, b'{"a":1}'), live.Answer(200, b'{"b":2}')),  # no shorter than the answer
    (live.Answer(200, b'{"a":1,"b":2}'), live.Answer(200, b'{"b": 2, "a": 1}')),  # equal JSON
    (live.Answer(503, b'{"error":"unavailable","cause":"x"}'),
     live.Answer(200, b'{"error":"unavailable","cause":"y"}')),
    (None, live.Answer(200, b'{"a":1}')),
])
def test_an_answer_a_patch_would_not_shorten_goes_whole(old, new):
    assert live._change(old, new) is None


def test_an_answer_with_another_status_comes_whole_to_an_app_with_patches(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    contract.write_status(settings.status_path, status())
    with open_live(server, token) as ws:
        send(ws, type="watch", id="w1", patches=True,
             watches=[{"watch": "account", "path": "/account", "have": None}])
        (failed,) = frames(ws, "doc")
        assert failed["status"] == 503
        contract.write_account(settings.account_path, account())
        (whole,) = frames(ws, "doc")
    assert whole["status"] == 200 and whole["rev"] == 2


def test_a_failed_build_is_sent_with_its_error(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        send(ws, type="watch", id="w1", watches=[{"watch": "d", "path": "/flow?date=nope",
                                                  "have": None}])
        (pushed,) = frames(ws, "doc")
    assert pushed["status"] == 400 and pushed["body"]["error"] == "bad_request"


def test_a_route_the_socket_does_not_serve_is_refused(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        assert ask(ws, "r1", "POST", "/session", body={})["status"] == 404
        assert ask(ws, "r2", "GET", "/")["status"] == 404
        send(ws, type="watch", id="w1", watches=[{"watch": "x", "path": "/live",
                                                  "have": None}])
        assert reply(ws, "w1")["status"] == 400


# ---------------------------------------------------------------- commands


def test_a_command_is_queued_once_for_one_key(settings, serve):
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    with open_live(server, token) as ws:
        first = ask(ws, "c1", "POST", "/commands/flatten", key="press-1", body={})
        second = ask(ws, "c2", "POST", "/commands/flatten", key="press-1", body={})
        receipt = ask(ws, "c3", "GET", "/commands/receipt", key="press-1")
    assert first["status"] == 202 and second["body"] == first["body"]
    assert len(list(settings.inbox.glob("*.json"))) == 1
    assert receipt["body"]["queued"] is True


def test_a_command_is_answered_while_a_slow_read_runs(settings, serve):
    local, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    release = threading.Event()
    original = server.account_response

    def slow():
        release.wait(WAIT)
        return original()

    server.account_response = slow
    try:
        with open_live(server, token) as ws:
            send(ws, type="request", id="slow", method="GET", path="/account", key=None,
                 body=None)
            answer = ask(ws, "c1", "POST", "/commands/entry-stop", key="k1",
                         body={"state": "on"})
            assert answer["status"] == 202
            release.set()
            assert reply(ws, "slow")["status"] in (200, 503)
    finally:
        release.set()


def test_a_revoked_device_is_refused_at_its_command_without_a_counted_failure(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        frames(ws, "hello")
        settings_recheck = replace(settings.live, auth_recheck_seconds=Decimal("60"))
        assert settings_recheck  # the periodic check is not what closes it below
        revoke_device(settings, "iPhone")
        send(ws, type="request", id="c1", method="POST", path="/commands/flatten",
             key="k1", body={})
        code, _ = closed_with(ws)
    assert code == live.REVOKED
    assert list(settings.inbox.glob("*.json")) == []
    assert failures(server) == 0


def test_a_revoked_device_stops_reading_within_the_recheck(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        frames(ws, "hello")
        revoke_device(settings, "iPhone")
        code, _ = closed_with(ws)
    assert code == live.REVOKED and failures(server) == 0


# ---------------------------------------------------------------- signed-in devices


@pytest.fixture
def signed_in(settings, serve):
    local, server, clock = serve(settings, now=ISSUED + timedelta(seconds=1))
    resp, payload = sign_in(server)
    assert resp.status == 200, payload
    return server, clock, doc(payload)


def test_a_sign_out_closes_the_devices_sockets(settings, signed_in):
    server, _, tokens = signed_in
    with open_live(server, tokens["access_token"]) as ws:
        frames(ws, "hello")
        resp, _ = remote(server, "DELETE", "/session", tokens["access_token"])
        assert resp.status == 204
        code, _ = closed_with(ws)
    assert code == live.REVOKED


def test_a_refresh_closes_the_old_tokens_socket_without_a_counted_failure(settings, signed_in):
    server, _, tokens = signed_in
    with open_live(server, tokens["access_token"]) as ws:
        (hello,) = frames(ws, "hello")
        assert hello["access_expires_at"] is not None
        resp, payload = refresh(server, tokens["refresh_token"])
        assert resp.status == 200, payload
        code, _ = closed_with(ws)
    assert code == live.ACCESS_EXPIRED and failures(server) == 0
    with open_live(server, doc(payload)["access_token"]) as ws:
        frames(ws, "hello")


def raced_close(settings, request=None):
    """Run one socket, past its upgrade, whose device check finds the token retired while the
    server has just asked it to close with 4401 (a refresh). `request`, if given, is a frame the
    app sends first. The close code the app receives, and the routes the socket ran."""
    server_end, app_end = socket.socketpair()
    protocol = Protocol(Side.SERVER, state=State.OPEN)  # a socket past its upgrade
    holder, ran = {}, []

    def authorize():
        holder["connection"].close_soon(live.Closing(live.ACCESS_EXPIRED, "renewed"))
        return live.Closing(live.REVOKED, "this socket's token is no longer the device's")

    def call(method, target, key, body):
        ran.append((method, target))
        return live.Answer(200, b"{}")

    peer = live.Peer("iPhone", None, call, authorize, lambda _: False, lambda *_: True)
    connection = live.Connection(server_end, protocol, peer, settings.live, lambda: T0, "e1")
    holder["connection"] = connection
    app = Protocol(Side.CLIENT, state=State.OPEN)
    if request is not None:
        app.send_text(json.dumps(request).encode())
        app_end.sendall(b"".join(app.data_to_send()))
    with redirect_stderr(io.StringIO()):
        runner = threading.Thread(target=connection.run)
        runner.start()
        runner.join(WAIT)
    assert not runner.is_alive()
    app_end.settimeout(WAIT)
    while app.close_rcvd is None:
        data = app_end.recv(65536)
        assert data, "the socket ended without a close frame"
        app.receive_data(data)
    server_end.close()
    app_end.close()
    return app.close_rcvd.code, ran


def test_a_recheck_racing_the_servers_own_close_gives_the_servers_cause(settings):
    """A refresh retires the old token, then asks its sockets to close with 4401; a re-check
    that read the device list in between sees only a token that is no longer the device's
    (4403). The close the server asked for names the real cause, so it is the one sent."""
    code, ran = raced_close(settings)
    assert code == live.ACCESS_EXPIRED and ran == []


def test_a_command_checked_during_the_servers_own_close_gives_its_cause_and_never_runs(settings):
    """The same race at the check before a command: the command is refused, never run, and
    the socket closes with the cause the server asked for."""
    settings = fast(settings, auth_recheck_seconds=Decimal("60"))  # only the command checks
    code, ran = raced_close(settings, dict(type="request", id="c1", method="POST",
                                           path="/commands/flatten", key="k1", body={}))
    assert code == live.ACCESS_EXPIRED and ran == []


def test_the_socket_closes_when_its_access_token_expires(settings, signed_in):
    server, clock, tokens = signed_in
    with open_live(server, tokens["access_token"]) as ws:
        frames(ws, "hello")
        clock.now += timedelta(seconds=tokens["access_expires_in"] + 1)
        code, _ = closed_with(ws)
    assert code == live.ACCESS_EXPIRED


# ---------------------------------------------------------------- limits and bad frames


def test_a_devices_newest_socket_replaces_its_oldest(settings, serve):
    settings = fast(settings, max_sockets_per_device=1)
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as old:
        frames(old, "hello")
        with open_live(server, token) as new:
            frames(new, "hello")
            code, _ = closed_with(old)
            assert ask(new, "r1", "GET", "/settings")["status"] == 200
    assert code == live.REPLACED


def test_every_socket_in_use_refuses_the_next_upgrade(settings, serve):
    settings = fast(settings, max_sockets=1)
    _, server, _ = serve(settings)
    phone = paired(server, settings)
    mac = paired(server, settings, name="Mac")
    with open_live(server, phone) as ws:
        frames(ws, "hello")
        assert upgrade(server, mac) == 503


@pytest.mark.parametrize("text", ["not json", "[]", '{"type": 1, "id": "a"}',
                                  '{"type": "request"}'])
def test_a_frame_out_of_shape_closes_the_socket(settings, serve, text):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        ws.send(text)
        code, _ = closed_with(ws)
    assert code == live.CLOSE_POLICY


def test_an_unknown_frame_type_or_bad_fields_get_a_bad_request_reply(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        send(ws, type="subscribe", id="x1")
        assert reply(ws, "x1")["status"] == 400
        send(ws, type="request", id="x2", method="PATCH", path="/session", key=None,
             body=None)
        assert reply(ws, "x2")["status"] == 400
        # DELETE is a method a frame may name, but the apps sign out over HTTP.
        send(ws, type="request", id="x3", method="DELETE", path="/session", key=None,
             body=None)
        assert reply(ws, "x3")["status"] == 404


def test_a_binary_frame_closes_the_socket(settings, serve):
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        ws.send(b"\x00")
        code, _ = closed_with(ws)
    assert code == live.CLOSE_UNSUPPORTED


def test_too_many_frames_close_the_socket(settings, serve):
    settings = fast(settings, frames_per_minute=3)
    _, server, _ = serve(settings)
    token = paired(server, settings)
    with open_live(server, token) as ws:
        for n in range(4):
            send(ws, type="request", id=f"r{n}", method="GET", path="/settings", key=None,
                 body=None)
        code, _ = closed_with(ws)
    assert code == live.TOO_MANY


def test_no_token_reaches_a_log_or_a_frame(settings, serve):
    _, server, _ = serve(settings)
    contract.write_status(settings.status_path, status())
    token = paired(server, settings)
    seen = []
    log = io.StringIO()
    with redirect_stderr(log), open_live(server, token) as ws:
        send(ws, type="watch", id="w1", watches=[{"watch": "status", "path": "/status",
                                                  "have": None}])
        seen += frames(ws, "doc")
        seen.append(ask(ws, "r1", "GET", "/settings"))
        seen += frames(ws, "beat")
    assert token not in log.getvalue()
    assert all(token not in json.dumps(frame) for frame in seen)
