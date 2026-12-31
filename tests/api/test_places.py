"""Device addresses and their places (POST /devices/places): what a sign-in keeps, the local
IP-to-city file, and the one showing after a fresh step-up."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mmdb_writer import MMDBWriter
from netaddr import IPSet

from tickr.api import authlimit, devicelist, devices, places, stepup
from tickr.api.server import APP_HEADER_VALUE

from .test_devicelist import MAC, PHONE, listed
from .test_remote import remote
from .test_server import doc
from .test_session import alerts, kinds, serve, settings  # noqa: F401 - pytest fixtures
from .test_signin import GRANTS, ISSUED

BROOKLYN = {"city": {"names": {"en": "Brooklyn"}}, "country": {"iso_code": "US"},
            "subdivisions": [{"names": {"en": "New York"}}]}
NOWHERE = {"location": {"latitude": 0.0}}  # a record that names no city, region or country


def city_file(path, rows):
    writer = MMDBWriter(ip_version=6, database_type="DBIP-City-Lite", ipv4_compatible=True)
    for network, record in rows:
        writer.insert_network(IPSet([network]), record)
    writer.to_db_file(str(path))
    return path


@pytest.fixture
def book_file(tmp_path):
    return city_file(tmp_path / "city.mmdb", [("203.0.113.0/24", BROOKLYN),
                                              ("2001:db8::/32", BROOKLYN),
                                              ("198.51.100.0/24", NOWHERE)])


@pytest.fixture
def on(settings, book_file):  # noqa: F811
    return replace(settings, devices_enabled=True, device_addresses=True, places_file=book_file,
                   step_up=replace(settings.step_up, attested_only=False))


class Key:
    """An app's step-up key, as the Secure Enclave would hold it."""

    def __init__(self) -> None:
        self._private = ec.generate_private_key(ec.SECP256R1())
        point = self._private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.public = base64.b64encode(point).decode("ascii")

    def sign(self, text: bytes) -> str:
        return base64.b64encode(self._private.sign(text, ec.ECDSA(hashes.SHA256()))).decode()


def sign_in(server, case, name, headers, key=None, address="203.0.113.7"):
    body = {"grant": GRANTS["tokens"][case], "name": name}
    if key is not None:
        body["step_up_key"] = key.public
    resp, payload = remote(server, "POST", "/session", body=body,
                           headers={**headers, authlimit.FORWARDED_FOR: address})
    assert resp.status == 200, payload
    return doc(payload)["access_token"]


def shown(server, token, key, address="203.0.113.7"):
    via = {authlimit.FORWARDED_FOR: address}
    resp, payload = remote(server, "POST", "/devices/places/challenge", token=token, body={},
                           headers=via)
    assert resp.status == 200, payload
    challenge = doc(payload)["challenge"]
    signature = key.sign(stepup.places_text(challenge))
    return remote(server, "POST", "/devices/places", token=token, headers=via,
                  body={"challenge": challenge, "signature": signature})


def test_a_fresh_step_up_shows_each_sign_ins_addresses_and_places(on, serve):  # noqa: F811
    server = serve(on)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC, address="198.51.100.9")
    resp, payload = shown(server, phone, key, address="2001:db8::7")
    assert resp.status == 200, payload
    assert resp.getheader("Cache-Control") == "no-store"
    answer = doc(payload)
    rows = {r["id"]: r for r in answer["places"]}
    ids = {r["model"]: r["id"] for r in listed(server, phone)}
    assert set(rows) == set(ids.values())
    mine = rows[ids["iPhone17,1"]]
    assert mine["signed_in_from"] == {"address": "203.0.113.7", "city": "Brooklyn",
                                      "region": "New York", "country": "US"}
    # The address the token was last used from: the place request's own, IPv6 in full.
    assert mine["last_from"]["address"] == "2001:db8::7"
    assert mine["last_from"]["city"] == "Brooklyn"
    mac = rows[ids["Mac16,10"]]
    assert mac["signed_in_from"] == {"address": "198.51.100.9", "city": None, "region": None,
                                     "country": None}
    assert answer["attribution"] == on.places_attribution


def test_the_list_itself_never_carries_an_address(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, Key())
    assert "203.0.113.7" not in str(listed(server, phone))
    assert "203.0.113.7" in on.devices_path.read_text("utf-8")  # kept with the sign-in


def test_a_challenge_is_spent_by_any_try_and_serves_only_its_device(on, serve):  # noqa: F811
    server = serve(on)
    key, other = Key(), Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    mac = sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC, other)
    resp, payload = remote(server, "POST", "/devices/places/challenge", token=phone, body={})
    challenge = doc(payload)["challenge"]
    signed = {"challenge": challenge, "signature": key.sign(stepup.places_text(challenge))}
    # Another device cannot spend it, even with a signature of its own key...
    stolen = {"challenge": challenge,
              "signature": other.sign(stepup.places_text(challenge))}
    resp, payload = remote(server, "POST", "/devices/places", token=mac, body=stolen)
    assert resp.status == 409 and doc(payload)["cause"] == stepup.CAUSE_TEXT[
        stepup.StepUpCause.EXPIRED]
    # A try spends the challenge whoever makes it: the owner's device asks again, and its own
    # challenge serves once.
    assert remote(server, "POST", "/devices/places", token=phone, body=signed)[0].status == 409
    resp, payload = remote(server, "POST", "/devices/places/challenge", token=phone, body={})
    challenge = doc(payload)["challenge"]
    signed = {"challenge": challenge, "signature": key.sign(stepup.places_text(challenge))}
    assert remote(server, "POST", "/devices/places", token=phone, body=signed)[0].status == 200
    resp, payload = remote(server, "POST", "/devices/places", token=phone, body=signed)
    assert resp.status == 409 and doc(payload)["cause"] == stepup.CAUSE_TEXT[
        stepup.StepUpCause.EXPIRED]


def test_a_signature_for_anything_else_never_shows_them(on, serve):  # noqa: F811
    server = serve(on)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    resp, payload = remote(server, "POST", "/devices/places/challenge", token=phone, body={})
    challenge = doc(payload)["challenge"]
    live_on = key.sign(stepup.signed_text(challenge, "production", 1, "a" * 64, "Dana iPhone"))
    resp, payload = remote(server, "POST", "/devices/places", token=phone,
                           body={"challenge": challenge, "signature": live_on})
    assert resp.status == 409 and doc(payload)["cause"] == stepup.CAUSE_TEXT[
        stepup.StepUpCause.INVALID]
    # The failed try spent the challenge.
    good = key.sign(stepup.places_text(challenge))
    resp, _ = remote(server, "POST", "/devices/places", token=phone,
                     body={"challenge": challenge, "signature": good})
    assert resp.status == 409


def test_a_sign_in_without_a_step_up_key_is_refused(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE)
    resp, payload = remote(server, "POST", "/devices/places/challenge", token=phone, body={})
    assert resp.status == 403 and doc(payload)["error"] == "biometric_required"


def test_off_keeps_no_address_and_answers_404(settings, serve, book_file):  # noqa: F811
    off = replace(settings, devices_enabled=True, device_addresses=False, places_file=book_file)
    server = serve(off)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    assert "203.0.113.7" not in off.devices_path.read_text("utf-8")
    resp, _ = remote(server, "POST", "/devices/places/challenge", token=phone, body={})
    assert resp.status == 404
    assert remote(server, "POST", "/devices/places", token=phone,
                  body={"challenge": "x", "signature": "y"})[0].status == 404


def test_bodies_out_of_shape_are_refused(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, Key())
    for path, body in (("/devices/places/challenge", {"kind": "x"}),
                       ("/devices/places", {"challenge": "x"}),
                       ("/devices/places", {"challenge": 1, "signature": "y"})):
        assert remote(server, "POST", path, token=phone, body=body)[0].status == 400


def test_no_city_file_still_shows_the_addresses_without_attribution(settings, serve):  # noqa: F811
    bare = replace(settings, devices_enabled=True, device_addresses=True, places_file=None,
                   step_up=replace(settings.step_up, attested_only=False))
    server = serve(bare)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    resp, payload = shown(server, phone, key)
    (row,) = doc(payload)["places"]
    assert row["signed_in_from"] == {"address": "203.0.113.7", "city": None, "region": None,
                                     "country": None}
    assert doc(payload)["attribution"] is None


def test_the_book_names_places_and_never_guesses(book_file, tmp_path):
    book = places.PlaceBook(book_file)
    assert book.place("203.0.113.200") == places.Place("Brooklyn", "New York", "US")
    assert book.place("2001:db8:1::1") == places.Place("Brooklyn", "New York", "US")
    assert book.place("198.51.100.1") is None  # a record without a name
    assert book.place("192.0.2.1") is None  # not covered
    assert book.place("not an address") is None
    broken = tmp_path / "broken.mmdb"
    broken.write_bytes(b"not a city file")
    assert places.PlaceBook(broken).place("203.0.113.7") is None
    assert places.PlaceBook(tmp_path / "missing.mmdb").place("203.0.113.7") is None
    assert places.PlaceBook(None).place("203.0.113.7") is None


def test_the_addresses_survive_the_registry_file_and_bad_ones_are_refused():
    about = devicelist.app_about("iPhone17,1", "iOS 26.1", "ios 1.0 (42)", APP_HEADER_VALUE,
                                 ISSUED, "2001:db8::7")
    session = devices.Session("0" * 32, "a" * 64, ISSUED, ISSUED, ISSUED, None, "acct", "app", 0,
                              replace(about, last_from="203.0.113.7"))
    device = devices.Device("Dana iPhone", "b" * 64, ISSUED, None, session)
    text = devices.render((device,))
    assert devices.parse(text) == (device,)
    for bad in ("2001:DB8::7", "203.0.113.7/32", "", "fe80::1%eth0"):
        with pytest.raises(devices.DeviceFileError):
            devices.parse(text.replace('"2001:db8::7"', f'"{bad}"'))


def test_use_from_a_new_address_moves_last_from_only():
    about = devicelist.app_about(None, None, None, APP_HEADER_VALUE, ISSUED, "203.0.113.7")
    session = devices.Session("0" * 32, "a" * 64, ISSUED, ISSUED, ISSUED, about=about)
    device = devices.Device("Dana iPhone", "b" * 64, ISSUED, None, session)
    later = ISSUED + timedelta(minutes=1)
    (moved,) = devices.used((device,), "Dana iPhone", later, "198.51.100.9")
    assert moved.session.about.signed_in_from == "203.0.113.7"
    assert moved.session.about.last_from == "198.51.100.9"
    # Same minute, same address: nothing to write.
    assert devices.used((moved,), "Dana iPhone", later, "198.51.100.9") is None
    # Same minute, new address: held to the minute too, so two alternating addresses never
    # rewrite the file on every request.
    assert devices.used((moved,), "Dana iPhone", later, "203.0.113.8") is None
    (again,) = devices.used((moved,), "Dana iPhone", later + timedelta(minutes=1), "203.0.113.8")
    assert again.session.about.last_from == "203.0.113.8"


def test_the_client_address_is_whole_and_the_proxys_last_entry():
    proxy = "127.0.0.1"
    assert authlimit.client_address(proxy, ["198.51.100.1, 2001:db8::7"], proxy) == "2001:db8::7"
    assert authlimit.client_address(proxy, ["::ffff:203.0.113.7"], proxy) == "203.0.113.7"
    assert authlimit.client_address("192.0.2.9", ["203.0.113.7"], proxy) == "192.0.2.9"
    with pytest.raises(authlimit.BadForwardedFor):
        authlimit.client_address(proxy, ["unknown"], proxy)
    # A zone names this host's interface: dropped, so the registry can read the address back.
    for zoned in (authlimit.client_address(proxy, ["fe80::1%eth0"], proxy),
                  authlimit.client_address("fe80::1%eth0", [], proxy)):
        assert zoned == "fe80::1" and devices.plain_address(zoned)
    # The budgets still count an IPv6 client by its prefix.
    assert authlimit.client_key(proxy, ["2001:db8::7"], proxy, 64) == "2001:db8::/64"


def test_an_ended_sign_in_loses_its_addresses_at_the_next_use_of_any_device(on, serve):  # noqa: F811
    server = serve(on)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    sign_in(server, "valid_mac_list_audience", "Dana Mac", MAC, address="198.51.100.9")
    (mac,) = [d for d in devices.parse(on.devices_path.read_text("utf-8"))
              if d.name == "Dana Mac"]
    ended = devices.without_ended_addresses((mac,), mac.session.refresh_expires_at)
    assert ended is not None and ended[0].session.about.signed_in_from is None
    assert ended[0].session.about.kind == "app"  # the row itself stays
    assert devices.without_ended_addresses((mac,), ISSUED) is None  # still live: kept
    # In the server: the Mac's sign-in ran out; the phone's next request drops its addresses.
    rows = devices.parse(on.devices_path.read_text("utf-8"))
    past = ISSUED - timedelta(days=1)
    rows = tuple(replace(d, session=replace(d.session, refresh_expires_at=past))
                 if d.name == "Dana Mac" else d for d in rows)
    on.devices_path.write_text(devices.render(rows), "utf-8")
    listed(server, phone)
    assert "198.51.100.9" not in on.devices_path.read_text("utf-8")
    assert "203.0.113.7" in on.devices_path.read_text("utf-8")


def test_a_configured_file_that_is_missing_names_no_place_and_no_attribution(tmp_path):
    book = places.PlaceBook(tmp_path / "missing.mmdb")
    assert not book.available
    about = devicelist.app_about(None, None, None, APP_HEADER_VALUE, ISSUED, "203.0.113.7")
    session = devices.Session("0" * 32, "a" * 64, ISSUED, ISSUED, ISSUED, about=about)
    answer = devicelist.places_document(devicelist.Mine((("Dana iPhone", session),)), book, "x")
    assert answer.attribution is None
    assert answer.places[0].signed_in_from.city is None


def test_a_zoned_address_is_kept_without_its_zone(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, Key(), address="fe80::1%eth0")
    assert listed(server, phone)  # the registry still reads
    (row,) = devices.parse(on.devices_path.read_text("utf-8"))
    assert row.session.about.signed_in_from == "fe80::1"


def test_turned_off_every_kept_address_goes_at_the_next_request(on, serve):  # noqa: F811
    server = serve(on)
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, Key())
    assert "203.0.113.7" in on.devices_path.read_text("utf-8")
    later = serve(replace(on, device_addresses=False))  # restarted with the setting off
    listed(later, phone)
    (row,) = devices.parse(on.devices_path.read_text("utf-8"))
    assert row.session.about.signed_in_from is None and row.session.about.last_from is None
    assert row.session.about.kind == "app"  # the sign-in itself stays


def test_a_browser_past_its_idle_end_loses_its_addresses_an_app_waiting_to_refresh_keeps_them():
    about = devicelist.app_about(None, None, None, APP_HEADER_VALUE, ISSUED, "203.0.113.7")
    later = ISSUED + timedelta(hours=1)
    session = devices.Session("0" * 32, "a" * 64, ISSUED, later + timedelta(days=1),
                              later + timedelta(days=1), about=about)
    web = devices.Device(devices.WEB_PREFIX + "x", "b" * 64, ISSUED, None, session)
    app = devices.Device("Dana iPhone", "c" * 64, ISSUED, None, session)
    # Both access tokens expired an hour ago; only the app may still refresh.
    out = devices.without_ended_addresses((web, app), later)
    assert out is not None
    assert out[0].session.about.signed_in_from is None
    assert out[1].session.about.signed_in_from == "203.0.113.7"


def test_a_new_sign_in_or_a_sign_out_voids_the_open_places_challenge(on, serve):  # noqa: F811
    server = serve(on)
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    old = doc(remote(server, "POST", "/devices/places/challenge", token=phone, body={})[1])
    again = sign_in(server, "valid_mac_list_audience", "Dana iPhone", MAC, key)
    with pytest.raises(stepup.StepUpRefused):
        server.place_challenges.redeem(old["challenge"], "Dana iPhone", ISSUED)
    pending = doc(remote(server, "POST", "/devices/places/challenge", token=again, body={})[1])
    assert remote(server, "DELETE", "/session", token=again)[0].status == 204
    with pytest.raises(stepup.StepUpRefused):
        server.place_challenges.redeem(pending["challenge"], "Dana iPhone", ISSUED)


def test_a_broken_city_file_shows_addresses_without_attribution(on, serve, tmp_path):  # noqa: F811
    broken = tmp_path / "broken.mmdb"
    broken.write_bytes(b"not a city file")
    server = serve(replace(on, places_file=broken))
    key = Key()
    phone = sign_in(server, "valid", "Dana iPhone", PHONE, key)
    resp, payload = shown(server, phone, key)
    assert resp.status == 200, payload
    (row,) = doc(payload)["places"]
    assert row["signed_in_from"]["address"] == "203.0.113.7" and row["signed_in_from"]["city"] \
        is None
    assert doc(payload)["attribution"] is None
