"""Fetch DB-IP's free IP-to-city file into the image at build time (Dockerfile).

The API names device places from it locally (src/tickr/api/places.py), so no address ever
leaves the server. DB-IP publishes "IP to City Lite" once a month as
dbip-city-lite-YYYY-MM.mmdb.gz under CC BY 4.0; the build takes this month's file, or last
month's while this month's is not out yet, checks that it opens as that database, and prints its
month and SHA-256 so the build log says which file the image holds. Anything else fails the
build: an image never ships a file it could not check.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import maxminddb

URL = "https://download.db-ip.com/free/dbip-city-lite-{month}.mmdb.gz"
DATABASE_TYPE = "DBIP-City-Lite"  # the file's own metadata name
TIMEOUT_SECONDS = 300  # one download of about 60 MB
NOT_FOUND = 404
READABLE = 0o644  # owner writes, everyone reads (a public data file)
# The download site refuses urllib's default User-Agent; this names the build, nothing else.
HEADERS = {"User-Agent": "tickr-image-build"}


def months(now: datetime) -> tuple[str, str]:
    """This month and the one before, as YYYY-MM."""
    first = now.replace(day=1)
    previous = (first.replace(year=first.year - 1, month=12) if first.month == 1
                else first.replace(month=first.month - 1))
    return first.strftime("%Y-%m"), previous.strftime("%Y-%m")


def fetch(target: Path) -> str:
    for month in months(datetime.now(UTC)):
        try:
            request = urllib.request.Request(URL.format(month=month), headers=HEADERS)
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as got, \
                    tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as raw:
                shutil.copyfileobj(gzip.GzipFile(fileobj=got), raw)
        except urllib.error.HTTPError as exc:
            if exc.code == NOT_FOUND:
                continue  # not published yet: take the month before
            raise
        # Root writes it at build time; the API runs as another user and only reads it.
        Path(raw.name).chmod(READABLE)
        Path(raw.name).replace(target)
        return month
    raise SystemExit("fetch-places: neither this month's nor last month's file is published")


def main() -> None:
    target = Path(sys.argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)
    month = fetch(target)
    with maxminddb.open_database(str(target)) as reader:
        kind = reader.metadata().database_type
    if kind != DATABASE_TYPE:
        raise SystemExit(f"fetch-places: {target.name} is {kind!r}, not {DATABASE_TYPE}")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f"fetch-places: {DATABASE_TYPE} {month} sha256 {digest}")


if __name__ == "__main__":
    main()
