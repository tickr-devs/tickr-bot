"""The API's enrollment (api/authprovision.py `enroll`, `python -m tickr.api auth-sync-enroll`):
nothing is asked while the request could not succeed, the answer must be bound to this
deployment and recipient, and every failure after the request names the claim as spent."""

from __future__ import annotations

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


def test_a_refusal_of_tickr_auth_keeps_its_cause(enrolling):
    text = json.dumps({"format": authprovision.ENROLLMENT_FORMAT, "refused": "already_enrolled"})
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, Issuer(text))
    assert refused.value.cause == "issuer_already_enrolled" and refused.value.claim is None


def test_a_lost_answer_is_unanswered_never_asked_again(enrolling):
    issuer = Issuer(authsocket.FetchError(authsocket.TIMEOUT))
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, issuer)
    assert refused.value.cause == authprovision.UNANSWERED and len(issuer.requests) == 1
    assert not enrolling.auth_sync.checkpoint.exists()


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
    outcomes = {
        authprovision.NO_DEPLOYMENT: (None, "Nothing was sent"),
        authprovision.UNANSWERED: (None, "may have spent"),
        authprovision.FLOOR_AHEAD: (CLAIM, f"spent claim {CLAIM}"),
    }
    for cause, (claim, said) in outcomes.items():
        def refuse(settings, cause=cause, claim=claim):
            raise authprovision.ProvisionRefused(cause, claim)
        monkeypatch.setattr(authprovision, "enroll", refuse)
        assert cli.auth_sync_enroll(enrolling) == 1
        err = capsys.readouterr().err
        assert cause in err and said in err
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
