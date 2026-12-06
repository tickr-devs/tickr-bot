"""The API's enrollment (api/authprovision.py `enroll`, `python -m tickr.api auth-sync-enroll`):
nothing is asked while the request could not succeed, the answer must be bound to this
deployment and recipient, and every failure after the request names the claim as spent."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from tickr.api import __main__ as cli
from tickr.api import authpoll, authprovision, authsocket, authsync, revocation

from .test_authgate import GEN, snapshot
from .test_authsync import FRESH
from .test_revocation import ACCOUNT
from .test_session import settings as settings  # noqa: F401 - fixture

DEPLOYMENT = "0123456789abcdef0123456789abcdef"
CLAIM = "fedcba9876543210fedcba9876543210"
ROOT = Path(__file__).parents[2]


def answer(**change):
    body = {"format": authprovision.ENROLLMENT_FORMAT, "deployment": DEPLOYMENT,
            "recipient": authsocket.RECIPIENT, "claim": CLAIM,
            "snapshot": json.loads(snapshot(5))}
    body.update(change)
    return json.dumps(body)


class Issuer:
    """A stand-in for tickr-auth's enrollment socket: records each request, returns `text`."""

    def __init__(self, text: str | Exception) -> None:
        self.text = text
        self.requests: list[dict] = []

    def __call__(self, source, request):
        self.requests.append(json.loads(request))
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


@pytest.fixture
def enrolling(settings, tmp_path):  # noqa: F811
    sync = authpoll.SyncSettings(
        tmp_path / "sync" / "auth-sync.json", FRESH,
        authsocket.Source(tmp_path / "s.sock", os.getuid(), 2, 1024), 20,
        enroll=authsocket.Source(tmp_path / "e.sock", os.getuid(), 2, 4096),
        deployment=DEPLOYMENT)
    return replace(settings, auth_sync=sync)


def test_an_answer_bound_to_this_deployment_installs_its_snapshot(enrolling):
    issuer = Issuer(answer())
    enrolled = authprovision.enroll(enrolling, issuer)
    assert issuer.requests == [{"format": authprovision.ENROLL_REQUEST_FORMAT,
                                "deployment": DEPLOYMENT, "recipient": "api"}]
    assert enrolled.claim == CLAIM
    assert authsync.load(enrolling.auth_sync.checkpoint) == enrolled.checkpoint
    assert enrolled.checkpoint.generation == GEN and enrolled.checkpoint.revision == 5


def test_nothing_is_asked_while_the_request_could_not_succeed(enrolling, settings):  # noqa: F811
    sync = enrolling.auth_sync
    cases = [(settings, authprovision.SYNC_OFF),
             (replace(enrolling, auth_sync=replace(sync, enroll=None)), authprovision.SYNC_OFF),
             (replace(enrolling, auth_sync=replace(sync, deployment="none")),
              authprovision.NO_DEPLOYMENT)]
    for configured, cause in cases:
        issuer = Issuer(answer())
        with pytest.raises(authprovision.ProvisionRefused) as refused:
            authprovision.enroll(configured, issuer)
        assert refused.value.cause == cause and refused.value.claim is None
        assert issuer.requests == []
    sync.checkpoint.parent.mkdir(parents=True)
    for make in (lambda p: p.write_text("any file\n", "ascii"),
                 lambda p: p.symlink_to(p.parent / "missing")):
        make(sync.checkpoint)
        issuer = Issuer(answer())
        with pytest.raises(authprovision.ProvisionRefused) as refused:
            authprovision.enroll(enrolling, issuer)
        assert refused.value.cause == authprovision.EXISTS and issuer.requests == []
        sync.checkpoint.unlink()


@pytest.mark.parametrize("text", [
    answer(deployment="1" * 32), answer(recipient="other"), answer(format="v0"),
    answer(claim="short"), answer(claim=CLAIM.upper()), answer(extra=1),
    json.dumps({"format": authprovision.ENROLLMENT_FORMAT}), "[]", "not json",
    answer()[:-1] + ', "claim": "x"}',  # a key written twice
    json.dumps({"format": authprovision.ENROLLMENT_FORMAT, "refused": "Not A Cause"}),
])
def test_an_answer_out_of_shape_or_bound_elsewhere_installs_nothing(enrolling, text):
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, Issuer(text))
    assert refused.value.cause == authprovision.MALFORMED and refused.value.claim is None
    assert not enrolling.auth_sync.checkpoint.exists()


@pytest.mark.parametrize(("cause", "state"), [
    ("bad_request", authprovision.UNTOUCHED), ("no_deployment", authprovision.UNTOUCHED),
    ("wrong_deployment", authprovision.UNTOUCHED), ("wrong_recipient", authprovision.UNTOUCHED),
    ("already_enrolled", authprovision.SPENT), ("a_newer_cause", authprovision.MAYBE_SPENT)])
def test_a_refusal_of_tickr_auth_keeps_its_cause_and_says_what_it_spent(enrolling, cause, state):
    text = json.dumps({"format": authprovision.ENROLLMENT_FORMAT, "refused": cause})
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, Issuer(text))
    assert refused.value.cause == "issuer_" + cause and refused.value.claim is None
    assert refused.value.claim_state == state


def test_a_lost_answer_is_unanswered_never_asked_again(enrolling):
    issuer = Issuer(authsocket.FetchError(authsocket.TIMEOUT, sent=True))
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, issuer)
    assert refused.value.cause == authprovision.UNANSWERED and len(issuer.requests) == 1
    assert refused.value.claim_state == authprovision.MAYBE_SPENT
    assert not enrolling.auth_sync.checkpoint.exists()


def test_a_socket_that_fails_before_the_request_left_spends_nothing(enrolling):
    sync = enrolling.auth_sync
    for configured in (enrolling,  # no socket at the path
                       replace(enrolling, auth_sync=replace(
                           sync, enroll=replace(sync.enroll, uid=os.getuid() + 1)))):
        if configured is not enrolling:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(sync.enroll.path))
            listener.listen(1)
        with pytest.raises(authprovision.ProvisionRefused) as refused:
            authprovision.enroll(configured)
        assert refused.value.cause == authprovision.NOT_SENT
        assert refused.value.claim_state == authprovision.UNTOUCHED
    listener.close()


def test_a_peer_that_closes_after_the_request_may_have_spent_the_claim(enrolling):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(enrolling.auth_sync.enroll.path))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(5)
            while conn.recv(1024):
                pass  # reads the request whole, then closes without an answer

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling)
    thread.join(5)
    listener.close()
    assert refused.value.claim_state == authprovision.MAYBE_SPENT


def test_unusable_local_files_are_typed_and_keep_the_claim(enrolling, monkeypatch):
    from tickr.api import server

    @contextlib.contextmanager
    def broken_lock(settings):
        raise PermissionError("lock")
        yield

    monkeypatch.setattr(server, "_pairing_lock", broken_lock)
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, Issuer(answer()))
    assert refused.value.cause == authprovision.LOCAL_IO and refused.value.claim == CLAIM
    monkeypatch.undo()

    def unreadable(self, *args, **kwargs):
        raise PermissionError("path")

    monkeypatch.setattr(Path, "exists", unreadable)
    issuer = Issuer(answer())
    with pytest.raises(authprovision.ProvisionRefused) as before:
        authprovision.enroll(enrolling, issuer)
    assert before.value.cause == authprovision.LOCAL_IO and issuer.requests == []
    assert before.value.claim_state == authprovision.UNTOUCHED


def test_a_refused_install_after_the_claim_names_the_claim(enrolling):
    floors = revocation.raised(revocation.Floors(), ACCOUNT, 4)
    enrolling.revocation_path.parent.mkdir(parents=True, exist_ok=True)
    enrolling.revocation_path.write_text(revocation.render(floors), "ascii")
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, Issuer(answer()))
    assert refused.value.cause == authprovision.FLOOR_AHEAD and refused.value.claim == CLAIM
    bad = answer(snapshot={"generation": GEN})
    with pytest.raises(authprovision.ProvisionRefused) as malformed:
        authprovision.enroll(enrolling, Issuer(bad))
    assert malformed.value.cause == authprovision.MALFORMED and malformed.value.claim == CLAIM
    assert not enrolling.auth_sync.checkpoint.exists()


def test_the_request_travels_over_the_enrollment_socket(enrolling):
    """Through authsocket.exchange: the request is sent whole, then the answer read."""
    path = enrolling.auth_sync.enroll.path
    received: list[bytes] = []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(5)
            data = b""
            while chunk := conn.recv(1024):
                data += chunk
            received.append(data)
            conn.sendall(answer().encode())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    enrolled = authprovision.enroll(enrolling)
    thread.join(5)
    listener.close()
    assert json.loads(received[0])["deployment"] == DEPLOYMENT
    assert enrolled.claim == CLAIM


def test_the_command_says_whether_the_claim_may_be_spent(enrolling, monkeypatch, capsys):
    refusals = [
        (authprovision.ProvisionRefused(authprovision.NO_DEPLOYMENT), "No claim was spent"),
        (authprovision.ProvisionRefused(authprovision.NOT_SENT), "No claim was spent"),
        (authprovision.ProvisionRefused("issuer_wrong_deployment"), "No claim was spent"),
        (authprovision.ProvisionRefused(authprovision.UNANSWERED,
                                        claim_state=authprovision.MAYBE_SPENT), "may have spent"),
        (authprovision.ProvisionRefused("issuer_already_enrolled",
                                        claim_state=authprovision.SPENT), "already holds a claim"),
        (authprovision.ProvisionRefused(authprovision.FLOOR_AHEAD, CLAIM),
         f"spent claim {CLAIM}"),
        (authprovision.ProvisionRefused(authprovision.NOT_DURABLE, CLAIM),
         "installed under claim " + CLAIM),
    ]
    for exc, said in refusals:
        def refuse(settings, exc=exc):
            raise exc
        monkeypatch.setattr(authprovision, "enroll", refuse)
        assert cli.auth_sync_enroll(enrolling) == 1
        err = capsys.readouterr().err
        assert exc.cause in err and said in err
        assert ("recovery" in err) == (exc.claim_state != authprovision.UNTOUCHED
                                       and exc.cause != authprovision.NOT_DURABLE)
    monkeypatch.undo()
    real = authprovision.enroll
    monkeypatch.setattr(authprovision, "enroll", lambda settings: real(settings, Issuer(answer())))
    assert cli.auth_sync_enroll(enrolling) == 0
    assert CLAIM in capsys.readouterr().out


def test_a_request_with_a_real_deployment_fits_tickr_auth_s_limit():
    auth = tomllib.loads((ROOT / "config" / "auth.toml").read_text("utf-8"))["sync"]
    request = json.dumps({"format": authprovision.ENROLL_REQUEST_FORMAT, "deployment": DEPLOYMENT,
                          "recipient": authsocket.RECIPIENT}, sort_keys=True)
    assert len(request.encode("ascii")) <= auth["max_request_bytes"]
