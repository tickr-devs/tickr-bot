"""Where a sign-in's addresses are, for the owner's device list: a local IP-to-city file looked up
at read time, never a network service.

The file is DB-IP's "IP to City Lite" in MaxMind DB form (`[api] device_places_file`), which
carries a city, a region and a country for an address. Nothing is looked up when a sign-in is
recorded: the device list keeps the address only (api/devices.py `About`), and the place is named
from the file when the owner asks to see it (POST /devices/places). A newer file therefore names
old addresses with newer data, and a missing or unreadable file names no place, never a guess.

Neither an address nor a place is logged or written anywhere by this module; an error names only
its exception type.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import maxminddb

ENGLISH = "en"  # the one language every record of the file names (its `names` map)


@dataclass(frozen=True)
class Place:
    """An address's city, region (state or province) and country (ISO 3166-1 alpha-2); each None
    when the file names none for it."""

    city: str | None
    region: str | None
    country: str | None


class PlaceBook:
    """The IP-to-city file, opened on the first lookup and kept open (memory-mapped, so only the
    pages a lookup touches are read). With no file configured, or one that cannot be opened,
    every lookup names no place."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._reader: maxminddb.Reader | None = None
        self._failed = False
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        """Whether places can be named: a file is configured and it opens."""
        return self._open() is not None

    def place(self, address: str) -> Place | None:
        """The place of `address`, or None: no file, an unreadable one, an address it does not
        cover, or a record with no city, region or country."""
        reader = self._open()
        if reader is None:
            return None
        try:
            record = reader.get(ipaddress.ip_address(address))
        except (ValueError, maxminddb.InvalidDatabaseError, OSError) as exc:
            sys.stderr.write(f"api: place lookup failed ({type(exc).__name__})\n")
            return None
        found = _place(record)
        return None if found == Place(None, None, None) else found

    def _open(self) -> maxminddb.Reader | None:
        with self._lock:
            if self._reader is None and not self._failed and self._path is not None:
                try:
                    self._reader = maxminddb.open_database(str(self._path), maxminddb.MODE_MMAP)
                except (OSError, ValueError, maxminddb.InvalidDatabaseError) as exc:
                    # Once per process: the file is replaced only with a new image.
                    self._failed = True
                    sys.stderr.write(f"api: the IP-to-city file cannot be opened "
                                     f"({type(exc).__name__}); no place is named\n")
            return self._reader


def _name(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return None
    names = entry.get("names")
    name = names.get(ENGLISH) if isinstance(names, dict) else None
    return name if isinstance(name, str) and name else None


def _place(record: object) -> Place:
    if not isinstance(record, dict):
        return Place(None, None, None)
    subdivisions = record.get("subdivisions")
    region = _name(subdivisions[0]) if isinstance(subdivisions, list) and subdivisions else None
    country = record.get("country")
    code = country.get("iso_code") if isinstance(country, dict) else None
    return Place(_name(record.get("city")), region,
                 code if isinstance(code, str) and code else None)
