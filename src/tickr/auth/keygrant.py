"""What a broker grant asks for: one change of a broker key, or a look at one (docs/broker-keys.md).

The site names the request before the passkey check. It is validated here, kept with the challenge
as canonical text and signed only from there, so the assertion covers exactly what the grant says.
The credentials worker (`tickr.api.brokergrant`) checks every claim again; whether the
environment, key generation or attempt exists is its question, not this service's.
"""

from __future__ import annotations

import json
import re
from typing import Any

TYPE = "tickr-broker+jwt"  # the header `typ` only a broker grant carries
SCOPE = "broker"  # the whole `scope` claim
READ = "read"  # the action that changes nothing
# The claims each action names besides `action` and `environment`.
SHAPES = {READ: frozenset(), "create": frozenset({"generation", "envelope"}),
          "select": frozenset({"generation", "attempt"}),
          "remove": frozenset({"generation", "mode"})}
MODES = ("now", "when_flat")
ENVIRONMENT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
DIGEST = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url of 32 bytes, no padding
ATTEMPT = re.compile(r"[A-Za-z0-9_-]{1,64}")  # the worker's random attempt id


def bound(request: Any) -> str | None:
    """The canonical text of a well-formed request, None for anything else."""
    if not isinstance(request, dict):
        return None
    action = request.get("action")
    shape = SHAPES.get(action) if isinstance(action, str) else None
    if shape is None or set(request) != shape | {"action", "environment"}:
        return None
    checks = {"environment": _matches(ENVIRONMENT), "envelope": _matches(DIGEST),
              "attempt": _matches(ATTEMPT), "generation": _generation,
              "mode": lambda value: isinstance(value, str) and value in MODES}
    if not all(checks[name](value) for name, value in request.items() if name != "action"):
        return None
    return json.dumps(request, separators=(",", ":"), sort_keys=True)


def unbound(text: str) -> dict[str, Any]:
    """The request kept as `bound` text."""
    return json.loads(text)


def _matches(pattern: re.Pattern[str]):
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _generation(value: object) -> bool:
    """None (no key yet) or a positive whole number."""
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value > 0)
