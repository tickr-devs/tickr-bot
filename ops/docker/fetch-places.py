"""DB-IP's free IP-to-city file for the server image, pinned by month and SHA-256.

The API names device places from it locally (src/tickr/api/places.py), so no address ever
leaves the server. DB-IP publishes "IP to City Lite" once a month as
dbip-city-lite-YYYY-MM.mmdb.gz under CC BY 4.0 and keeps only the last few months, so the
pinned month (ops/docker/places.pin) is mirrored as an asset of this repository's release
places-YYYY-MM (.github/workflows/places-mirror.yml) and the build reads it from there, or from
DB-IP while that month is still published. Either way the unpacked file must have the pinned
SHA-256: the same commit always builds the same file, and an image never holds one nobody
checked.

  fetch-places.py fetch TARGET   the build (Dockerfile): writes the pinned file to TARGET
  fetch-places.py pin YYYY-MM    a bump: takes that month from DB-IP, checks that it opens as
                                 DBIP-City-Lite, writes its digest into places.pin
  fetch-places.py check FILE     the mirror: FILE (the .mmdb.gz) is the pinned month's file

`fetch` uses the standard library only, so it runs before the image installs anything.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PIN = Path(__file__).with_name("places.pin")
NAME = "dbip-city-lite-{month}.mmdb.gz"
MIRROR = "https://github.com/tickr-devs/tickr-bot/releases/download/places-{month}/" + NAME
SOURCE = "https://download.db-ip.com/free/" + NAME
DATABASE_TYPE = "DBIP-City-Lite"  # the file's own metadata name
# The longest wait for the connection or for one read, seconds (urllib's timeout is per
# socket operation, not for the whole download).
READ_TIMEOUT_SECONDS = 60
# The whole download of one source, seconds: about 60 MB, a minute on a slow runner; a source
# that trickles past it is given up like one that is down.
DOWNLOAD_SECONDS = 600
CHUNK_BYTES = 1 << 20  # read unit, bytes
READABLE = 0o644  # owner writes, everyone reads (a public data file)
# The download site refuses urllib's default User-Agent; this names the build, nothing else.
HEADERS = {"User-Agent": "tickr-image-build"}


class Unavailable(Exception):
    """A source that does not serve the file now: not found, down, or too slow."""


def read_pin(path: Path = PIN) -> tuple[str, str]:
    """The pinned month (YYYY-MM) and the SHA-256 of its unpacked file."""
    fields = dict((key.strip(), value.strip()) for key, value in (
        line.split("=", 1) for line in path.read_text("utf-8").splitlines()
        if line.strip() and not line.startswith("#")))
    return fields["month"], fields["sha256"]


def download(url: str, into: Path) -> None:
    """`url` into the file `into`, whole within DOWNLOAD_SECONDS, or Unavailable. Each read is
    one socket read (`read1`), so the deadline is looked at least every READ_TIMEOUT_SECONDS
    however slowly the source sends; a body shorter than its Content-Length is Unavailable."""
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS),
                                    timeout=READ_TIMEOUT_SECONDS) as got, into.open("wb") as out:
            length, size = got.headers.get("Content-Length"), 0
            while True:
                if time.monotonic() > deadline:
                    raise Unavailable(f"{url}: slower than {DOWNLOAD_SECONDS} s")
                chunk = got.read1(CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
                size += len(chunk)
        if length is not None and size != int(length):
            raise Unavailable(f"{url}: {size} of {length} bytes")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
            ConnectionError) as exc:
        raise Unavailable(f"{url}: {type(exc).__name__}") from exc


def unpacked_digest(packed: Path, into: Path) -> str:
    with gzip.open(packed) as raw, into.open("wb") as out:
        shutil.copyfileobj(raw, out)
    return hashlib.sha256(into.read_bytes()).hexdigest()


def fetch(target: Path, pin: Path = PIN) -> str:
    """Write the pinned file to `target`, from the mirror or else DB-IP; refuse any other
    content. Returns where it came from."""
    month, digest = read_pin(pin)
    target.parent.mkdir(parents=True, exist_ok=True)
    tried = []
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        packed, raw = Path(work) / "packed", Path(work) / "raw"
        for url in (MIRROR.format(month=month), SOURCE.format(month=month)):
            try:
                download(url, packed)
                got = unpacked_digest(packed, raw)
            except Unavailable as exc:
                tried.append(str(exc))
                continue
            except (EOFError, gzip.BadGzipFile) as exc:  # cut short without a Content-Length
                tried.append(f"{url}: {type(exc).__name__}")
                continue
            if got != digest:
                # Never fall through to another source: a file that differs is not a gap.
                raise SystemExit(f"fetch-places: {url} has sha256 {got}, pinned {digest}")
            # Root writes it at build time; the API runs as another user and only reads it.
            raw.chmod(READABLE)
            raw.replace(target)
            return url
    raise SystemExit("fetch-places: the pinned file is unavailable: " + "; ".join(tried))


def database_type(file: Path) -> str:
    import maxminddb  # the bump and the mirror only; the build's fetch needs no package

    with maxminddb.open_database(str(file)) as reader:
        return reader.metadata().database_type


def check(packed: Path, pin: Path = PIN) -> None:
    """Refuse a .mmdb.gz that is not the pinned month's file."""
    month, digest = read_pin(pin)
    with tempfile.TemporaryDirectory() as work:
        raw = Path(work) / "raw"
        got = unpacked_digest(packed, raw)
        if got != digest:
            raise SystemExit(f"fetch-places: {packed.name} has sha256 {got}, pinned {digest}")
        kind = database_type(raw)
    if kind != DATABASE_TYPE:
        raise SystemExit(f"fetch-places: {packed.name} is {kind!r}, not {DATABASE_TYPE}")
    print(f"fetch-places: {DATABASE_TYPE} {month} sha256 {digest}")


def pin_month(month: str, pin: Path = PIN) -> None:
    """Take `month` from DB-IP, check it, and pin it."""
    with tempfile.TemporaryDirectory() as work:
        packed, raw = Path(work) / "packed", Path(work) / "raw"
        download(SOURCE.format(month=month), packed)
        digest = unpacked_digest(packed, raw)
        kind = database_type(raw)
    if kind != DATABASE_TYPE:
        raise SystemExit(f"fetch-places: {month} is {kind!r}, not {DATABASE_TYPE}")
    head = [line for line in pin.read_text("utf-8").splitlines() if line.startswith("#")]
    pin.write_text("\n".join([*head, f"month = {month}", f"sha256 = {digest}"]) + "\n", "utf-8")
    print(f"fetch-places: pinned {DATABASE_TYPE} {month} sha256 {digest}")


def main(argv: list[str]) -> None:
    match argv:
        case ["fetch", target]:
            print(f"fetch-places: {read_pin()[0]} from {fetch(Path(target))}")
        case ["pin", month]:
            pin_month(month)
        case ["check", packed]:
            check(Path(packed))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
