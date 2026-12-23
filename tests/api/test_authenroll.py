"""The API's enrollment (api/authprovision.py `enroll`, `python -m tickr.api auth-sync-enroll`):
nothing is asked while the request could not succeed, the answer must be bound to this
deployment and recipient, and every refusal says what it did to the claim."""

from __future__ import annotations

import contextlib
import hashlib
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
GRANT = "eyJ2IjoxfQ.c2lnbmF0dXJl"  # shaped like a grant; tickr-auth (a stand-in here) checks it
CHALLENGE = "A" * 43
CLAIM_SHA = hashlib.sha256(CLAIM.encode()).hexdigest()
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
    enrolled = authprovision.enroll(enrolling, GRANT, issuer)
    assert issuer.requests == [{"format": authprovision.ENROLL_REQUEST_FORMAT,
                                "deployment": DEPLOYMENT, "recipient": "api", "grant": GRANT}]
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
            authprovision.enroll(configured, GRANT, issuer)
        assert refused.value.cause == cause and refused.value.claim is None
        assert issuer.requests == []
    sync.checkpoint.parent.mkdir(parents=True)
    for make in (lambda p: p.write_text("any file\n", "ascii"),
                 lambda p: p.symlink_to(p.parent / "missing")):
        make(sync.checkpoint)
        issuer = Issuer(answer())
        with pytest.raises(authprovision.ProvisionRefused) as refused:
            authprovision.enroll(enrolling, GRANT, issuer)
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
        authprovision.enroll(enrolling, GRANT, Issuer(text))
    assert refused.value.cause == authprovision.MALFORMED and refused.value.claim is None
    assert not enrolling.auth_sync.checkpoint.exists()


@pytest.mark.parametrize(("cause", "state"), [
    ("bad_request", authprovision.UNTOUCHED), ("no_deployment", authprovision.UNTOUCHED),
    ("wrong_deployment", authprovision.UNTOUCHED), ("wrong_recipient", authprovision.UNTOUCHED),
    ("no_operator_key", authprovision.UNTOUCHED), ("no_challenge", authprovision.UNTOUCHED),
    ("bad_grant", authprovision.UNTOUCHED), ("bad_signature", authprovision.UNTOUCHED),
    ("grant_expired", authprovision.UNTOUCHED),
    ("already_enrolled", authprovision.SPENT), ("a_newer_cause", authprovision.MAYBE_SPENT)])
def test_a_refusal_of_tickr_auth_keeps_its_cause_and_says_what_it_spent(enrolling, cause, state):
    text = json.dumps({"format": authprovision.ENROLLMENT_FORMAT, "refused": cause})
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, GRANT, Issuer(text))
    assert refused.value.cause == "issuer_" + cause and refused.value.claim is None
    assert refused.value.claim_state == state


def test_a_lost_answer_is_unanswered_never_asked_again(enrolling):
    issuer = Issuer(authsocket.FetchError(authsocket.TIMEOUT, sent=True))
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, GRANT, issuer)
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
            authprovision.enroll(configured, GRANT)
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
        authprovision.enroll(enrolling, GRANT)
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
        authprovision.enroll(enrolling, GRANT, Issuer(answer()))
    assert refused.value.cause == authprovision.LOCAL_IO and refused.value.claim == CLAIM
    monkeypatch.undo()

    def unreadable(self, *args, **kwargs):
        raise PermissionError("path")

    monkeypatch.setattr(Path, "exists", unreadable)
    issuer = Issuer(answer())
    with pytest.raises(authprovision.ProvisionRefused) as before:
        authprovision.enroll(enrolling, GRANT, issuer)
    assert before.value.cause == authprovision.LOCAL_IO and issuer.requests == []
    assert before.value.claim_state == authprovision.UNTOUCHED


def test_a_refused_install_after_the_claim_names_the_claim(enrolling):
    floors = revocation.raised(revocation.Floors(), ACCOUNT, 4)
    enrolling.revocation_path.parent.mkdir(parents=True, exist_ok=True)
    enrolling.revocation_path.write_text(revocation.render(floors), "ascii")
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, GRANT, Issuer(answer()))
    assert refused.value.cause == authprovision.FLOOR_AHEAD and refused.value.claim == CLAIM
    bad = answer(snapshot={"generation": GEN})
    with pytest.raises(authprovision.ProvisionRefused) as malformed:
        authprovision.enroll(enrolling, GRANT, Issuer(bad))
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
    enrolled = authprovision.enroll(enrolling, GRANT)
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
         f"spent claim sha256 {CLAIM_SHA}"),
        (authprovision.ProvisionRefused(authprovision.NOT_DURABLE, CLAIM),
         "installed under claim sha256 " + CLAIM_SHA),
    ]
    for exc, said in refusals:
        def refuse(settings, grant, exc=exc):
            raise exc
        monkeypatch.setattr(authprovision, "enroll", refuse)
        assert cli.auth_sync_enroll(enrolling, GRANT) == 1
        err = capsys.readouterr().err
        assert exc.cause in err and said in err and CLAIM not in err
        assert ("recovery" in err) == (exc.claim_state != authprovision.UNTOUCHED
                                       and exc.cause != authprovision.NOT_DURABLE)
    monkeypatch.undo()
    real = authprovision.enroll
    monkeypatch.setattr(authprovision, "enroll",
                        lambda settings, grant: real(settings, grant, Issuer(answer())))
    assert cli.auth_sync_enroll(enrolling, GRANT) == 0
    out = capsys.readouterr().out
    assert CLAIM_SHA in out and CLAIM not in out


def test_a_request_with_a_real_deployment_and_the_longest_grant_fits_tickr_auth_s_limit():
    auth = tomllib.loads((ROOT / "config" / "auth.toml").read_text("utf-8"))["sync"]
    longest = "a" * (authprovision.MAX_GRANT_CHARS - 2) + ".b"
    request = json.dumps({"format": authprovision.ENROLL_REQUEST_FORMAT, "deployment": DEPLOYMENT,
                          "recipient": authsocket.RECIPIENT, "grant": longest}, sort_keys=True)
    assert len(request.encode("ascii")) <= auth["max_request_bytes"]


@pytest.mark.parametrize("grant", ["", "no-dot", "a.b.c", "a b.c", "a" * 1025 + ".b", None])
def test_a_grant_out_of_shape_is_refused_before_anything_is_sent(enrolling, grant):
    issuer = Issuer(answer())
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.enroll(enrolling, grant, issuer)
    assert refused.value.cause == authprovision.BAD_GRANT and issuer.requests == []
    assert refused.value.claim_state == authprovision.UNTOUCHED


def challenge_answer(**change):
    body = {"format": authprovision.CHALLENGE_FORMAT, "deployment": DEPLOYMENT,
            "recipient": authsocket.RECIPIENT, "challenge": CHALLENGE, "expires_at": 1_800_000_000}
    body.update(change)
    return json.dumps(body)


def test_a_challenge_is_asked_for_this_deployment_and_claims_nothing(enrolling):
    issuer = Issuer(challenge_answer())
    got = authprovision.challenge(enrolling, issuer)
    assert got == authprovision.Challenge(CHALLENGE, 1_800_000_000)
    assert issuer.requests == [{"format": authprovision.CHALLENGE_REQUEST_FORMAT,
                                "deployment": DEPLOYMENT, "recipient": "api"}]
    assert not enrolling.auth_sync.checkpoint.exists()


@pytest.mark.parametrize("text", [
    challenge_answer(deployment="1" * 32), challenge_answer(recipient="web"),
    challenge_answer(challenge="short"), challenge_answer(expires_at=True),
    challenge_answer(expires_at=1.5), challenge_answer(extra=1), "[]", "not json"])
def test_a_challenge_answer_out_of_shape_is_malformed_and_spends_nothing(enrolling, text):
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.challenge(enrolling, Issuer(text))
    assert refused.value.cause == authprovision.MALFORMED
    assert refused.value.claim_state == authprovision.UNTOUCHED


@pytest.mark.parametrize(("cause", "state"), [
    ("challenge_pending", authprovision.UNTOUCHED), ("a_newer_cause", authprovision.UNTOUCHED),
    ("already_enrolled", authprovision.SPENT)])
def test_a_refused_challenge_never_spends_the_claim(enrolling, cause, state):
    text = json.dumps({"format": authprovision.ENROLLMENT_FORMAT, "refused": cause})
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.challenge(enrolling, Issuer(text))
    assert refused.value.cause == "issuer_" + cause and refused.value.claim_state == state
    lost = Issuer(authsocket.FetchError(authsocket.TIMEOUT, sent=True))
    with pytest.raises(authprovision.ProvisionRefused) as unanswered:
        authprovision.challenge(enrolling, lost)
    assert unanswered.value.claim_state == authprovision.UNTOUCHED


def test_the_challenge_command_prints_only_the_challenge_and_its_expiry(enrolling, monkeypatch,
                                                                        capsys):
    monkeypatch.setattr(authprovision, "challenge",
                        lambda settings: authprovision.Challenge(CHALLENGE, 1_800_000_000))
    assert cli.auth_sync_challenge(enrolling) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"challenge": CHALLENGE, "expires_at": 1_800_000_000}

    def refuse(settings):
        raise authprovision.ProvisionRefused("issuer_challenge_pending")

    monkeypatch.setattr(authprovision, "challenge", refuse)
    assert cli.auth_sync_challenge(enrolling) == 1
    assert "issuer_challenge_pending" in capsys.readouterr().err


def test_the_grant_is_read_from_standard_input_never_an_argument(enrolling, monkeypatch):
    import io
    got: list[str] = []
    monkeypatch.setattr(cli, "config_module", type("C", (), {"load": staticmethod(lambda p: None)}))
    monkeypatch.setattr(cli, "settings_from_config", lambda cfg, path: enrolling)
    monkeypatch.setattr(cli, "auth_sync_enroll", lambda settings, grant: got.append(grant) or 0)
    monkeypatch.setattr("sys.stdin", io.StringIO(GRANT + "\n"))
    assert cli.main([cli.AUTH_SYNC_ENROLL, "--grant-stdin"]) == 0
    assert got == [GRANT]
    for argv in ([cli.AUTH_SYNC_ENROLL], [cli.AUTH_SYNC_ENROLL, "--grant", GRANT],
                 ["serve", "--challenge"]):
        with pytest.raises(SystemExit):
            cli.main(argv)


def test_the_status_command_shows_the_checkpoint_without_account_ids(enrolling, capsys):
    assert cli.auth_sync_status(enrolling) == 0
    assert json.loads(capsys.readouterr().out) == {"checkpoint": False, "deployment": DEPLOYMENT}
    enrolled = authprovision.enroll(enrolling, GRANT, Issuer(answer()))
    assert cli.auth_sync_status(enrolling) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {
        "checkpoint": True, "deployment": DEPLOYMENT, "generation": GEN, "revision": 5,
        "accounts": len(enrolled.checkpoint.accounts), "distrusted": None,
        "digest": enrolled.checkpoint.digest}
    assert ACCOUNT not in json.loads(out).values()  # a count, never the account ids
    enrolling.auth_sync.checkpoint.write_text("{")
    assert cli.auth_sync_status(enrolling) == 1
    assert authsync.UNREADABLE in capsys.readouterr().err
    assert cli.auth_sync_status(replace(enrolling, auth_sync=None)) == 1
