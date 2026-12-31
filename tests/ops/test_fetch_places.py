"""ops/docker/fetch-places.py: the image takes only the pinned IP-to-city file."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest
from mmdb_writer import MMDBWriter
from netaddr import IPSet

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "docker" / "fetch-places.py"


def load():
    spec = importlib.util.spec_from_file_location("fetch_places", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fp = load()


def city_file(tmp_path, kind="DBIP-City-Lite"):
    writer = MMDBWriter(ip_version=6, database_type=kind, ipv4_compatible=True)
    writer.insert_network(IPSet(["203.0.113.0/24"]), {"city": {"names": {"en": "Brooklyn"}}})
    path = tmp_path / f"{kind}.mmdb"
    writer.to_db_file(str(path))
    return path.read_bytes()


def pinned(tmp_path, raw, month="2026-12"):
    pin = tmp_path / "places.pin"
    pin.write_text(f"# a comment\nmonth = {month}\nsha256 = {hashlib.sha256(raw).hexdigest()}\n")
    return pin


class Response(io.BytesIO):
    """An HTTP body: `headers`, and `read1` as http.client gives it."""

    def __init__(self, body, length=None, on_read=None):
        super().__init__(body)
        self.headers = {"Content-Length": str(len(body) if length is None else length)}
        self.on_read = on_read

    def read1(self, size=-1):
        if self.on_read:
            self.on_read()
        return super().read1(min(size, 16))


class Served:
    """Stands in for urllib: each URL answers bytes, an HTTP status or a network error."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def __call__(self, request, timeout):
        url = request.full_url
        self.asked.append(url)
        answer = self.answers.get(url, 404)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "status", {}, None)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Response):
            return answer
        return Response(answer)


def serve(monkeypatch, answers):
    served = Served(answers)
    monkeypatch.setattr(fp.urllib.request, "urlopen", served)
    return served


MIRROR = fp.MIRROR.format(month="2026-12")
SOURCE = fp.SOURCE.format(month="2026-12")


def test_the_mirror_serves_the_pinned_file_readable_by_everyone(tmp_path, monkeypatch):
    raw = city_file(tmp_path)
    served = serve(monkeypatch, {MIRROR: gzip.compress(raw)})
    target = tmp_path / "geo" / "city.mmdb"
    assert fp.fetch(target, pinned(tmp_path, raw)) == MIRROR
    assert target.read_bytes() == raw
    assert target.stat().st_mode & 0o777 == 0o644
    assert served.asked == [MIRROR]


@pytest.mark.parametrize("gap", [404, 503, urllib.error.URLError("down"), TimeoutError()])
def test_db_ip_serves_it_while_the_mirror_does_not(tmp_path, monkeypatch, gap):
    raw = city_file(tmp_path)
    serve(monkeypatch, {MIRROR: gap, SOURCE: gzip.compress(raw)})
    target = tmp_path / "city.mmdb"
    assert fp.fetch(target, pinned(tmp_path, raw)) == SOURCE
    assert target.read_bytes() == raw


def test_nowhere_to_get_it_fails_the_build(tmp_path, monkeypatch):
    raw = city_file(tmp_path)
    serve(monkeypatch, {})
    target = tmp_path / "city.mmdb"
    with pytest.raises(SystemExit, match="unavailable"):
        fp.fetch(target, pinned(tmp_path, raw))
    assert not target.exists()


def test_a_file_that_differs_from_the_pin_is_refused_and_never_falls_through(tmp_path,
                                                                             monkeypatch):
    raw = city_file(tmp_path)
    served = serve(monkeypatch, {MIRROR: gzip.compress(raw + b"x"), SOURCE: gzip.compress(raw)})
    target = tmp_path / "city.mmdb"
    with pytest.raises(SystemExit, match="pinned"):
        fp.fetch(target, pinned(tmp_path, raw))
    assert not target.exists() and served.asked == [MIRROR]


def test_check_refuses_another_file_or_another_database(tmp_path):
    raw = city_file(tmp_path)
    packed = tmp_path / "packed.mmdb.gz"
    packed.write_bytes(gzip.compress(raw))
    fp.check(packed, pinned(tmp_path, raw))
    with pytest.raises(SystemExit, match="pinned"):
        fp.check(packed, pinned(tmp_path, raw + b"x"))
    other = city_file(tmp_path, "GeoLite2-City")
    packed.write_bytes(gzip.compress(other))
    with pytest.raises(SystemExit, match="not DBIP-City-Lite"):
        fp.check(packed, pinned(tmp_path, other))


def test_pin_writes_the_month_and_its_digest(tmp_path, monkeypatch):
    raw = city_file(tmp_path)
    serve(monkeypatch, {fp.SOURCE.format(month="2027-01"): gzip.compress(raw)})
    pin = pinned(tmp_path, b"old")
    fp.pin_month("2027-01", pin)
    assert fp.read_pin(pin) == ("2027-01", hashlib.sha256(raw).hexdigest())
    assert pin.read_text().startswith("# a comment\n")


def test_the_repository_pin_names_a_month_and_a_digest():
    month, digest = fp.read_pin()
    assert len(month) == len("YYYY-MM") and month[4] == "-"
    assert len(digest) == 64 and int(digest, 16) >= 0


def test_a_source_slower_than_the_deadline_falls_through(tmp_path, monkeypatch):
    raw = city_file(tmp_path)
    now = [0.0]

    def tick():
        now[0] += fp.READ_TIMEOUT_SECONDS  # each small read waits nearly the whole read limit

    monkeypatch.setattr(fp.time, "monotonic", lambda: now[0])
    serve(monkeypatch, {MIRROR: Response(gzip.compress(raw), on_read=tick),
                        SOURCE: gzip.compress(raw)})
    target = tmp_path / "city.mmdb"
    assert fp.fetch(target, pinned(tmp_path, raw)) == SOURCE


@pytest.mark.parametrize("cut", ["length", "no_length"])
def test_a_body_cut_short_falls_through(tmp_path, monkeypatch, cut):
    raw = city_file(tmp_path)
    packed = gzip.compress(raw)
    short = packed[:len(packed) // 2]
    mirror = Response(short, length=len(packed))
    if cut == "no_length":
        mirror.headers = {}
    serve(monkeypatch, {MIRROR: mirror, SOURCE: packed})
    target = tmp_path / "city.mmdb"
    assert fp.fetch(target, pinned(tmp_path, raw)) == SOURCE
