"""Canonical session ownership and routing helpers.

This module is intentionally lightweight: the Python client imports it to
validate session IDs without importing browser/selenium dependencies.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from uuid import uuid4

OWNER_PATTERN = r"[a-z0-9][a-z0-9-]{0,23}"
SESSION_ID_PATTERN = rf"{OWNER_PATTERN}[.]v1[.][0-9a-f]{{32}}"
OWNER_RE = re.compile(rf"^{OWNER_PATTERN}$")
SESSION_ID_RE = re.compile(rf"^{SESSION_ID_PATTERN}$")
SESSION_HEADER = "X-FlareSolverr-Session"


class SessionRoutingError(ValueError):
    """Base error for canonical session routing/validation failures."""


class InvalidSessionIdError(SessionRoutingError):
    """Raised when a session ID does not use the canonical wire format."""


class SessionOwnerMismatchError(SessionRoutingError):
    """Raised when a canonical session belongs to another FlareSolverr instance."""


def validate_owner_id(owner: str) -> str:
    """Validate and return a canonical owner/instance identifier."""
    if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner):
        raise ValueError(f"FLARESOLVERR_INSTANCE_ID must match {OWNER_PATTERN!r} (lowercase alphanumeric or hyphen, max 24 characters); got {owner!r}")
    return owner


@lru_cache(maxsize=1)
def get_instance_id() -> str:
    """Return this process' stable owner ID, read once from the environment."""
    return validate_owner_id(os.environ.get("FLARESOLVERR_INSTANCE_ID", "local").strip())


def require_session_header_enabled() -> bool:
    """Whether session IDs supplied in body/path must also be sent as a header."""
    return os.environ.get("FLARESOLVERR_REQUIRE_SESSION_HEADER", "false").strip().lower() in ("1", "true", "yes", "on")


def new_session_id() -> str:
    """Generate a canonical session ID owned by this instance."""
    return f"{get_instance_id()}.v1.{uuid4().hex}"


def parse_session_id(session_id: str) -> tuple[str, str]:
    """Parse a canonical session ID into ``(owner, generation)``.

    Raises InvalidSessionIdError when the value is not canonical.
    """
    if not isinstance(session_id, str):
        raise InvalidSessionIdError(_invalid_session_message(session_id))
    match = SESSION_ID_RE.fullmatch(session_id)
    if match is None:
        raise InvalidSessionIdError(_invalid_session_message(session_id))
    owner, _version, generation = session_id.split(".", 2)
    return owner, generation


def validate_session_id(session_id: str, expected_owner: str | None = None) -> str:
    """Validate canonical format and optionally local ownership.

    Returns the owner embedded in the session ID.
    """
    owner, _generation = parse_session_id(session_id)
    if expected_owner is not None and owner != expected_owner:
        raise SessionOwnerMismatchError(
            f"Session belongs to owner '{owner}', but this instance is '{expected_owner}'. Route the request to the owning backend or create a new session."
        )
    return owner


def is_canonical_session_id(session_id: object) -> bool:
    """Return True when *session_id* matches the canonical wire grammar."""
    return isinstance(session_id, str) and SESSION_ID_RE.fullmatch(session_id) is not None


def _invalid_session_message(session_id: object) -> str:
    return (
        f"Invalid session ID {session_id!r}. Persistent session IDs must be canonical "
        "'<owner>.v1.<32 lowercase hex>' values returned by sessions.create. "
        "Create a session first and use the returned canonical ID."
    )
