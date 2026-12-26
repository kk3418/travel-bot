from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from .store import NotificationStore

SHORT_TOKEN_TTL = timedelta(minutes=10)
LONG_TOKEN_TTL = timedelta(days=1)
_MAX_TOKEN_CHARS = 512


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest stored in SQLite (never the raw token)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_settings_url(public_base_url: str, token: str) -> str:
    """Build the settings-page URL with the short token in the fragment."""
    return f"{public_base_url}/line/settings#token={token}"


def parse_bearer_token(header: str | None) -> str | None:
    """Return the token from an ``Authorization: Bearer <token>`` header.

    Mirrors the shape the /explore-flights-price and settings-web handlers
    previously inlined: split on the first space, require a case-insensitive
    Bearer scheme, and trim the remainder. Extra internal whitespace and
    trailing spaces are tolerated; a missing header, a non-Bearer scheme or
    an empty token returns None.
    """
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    if not token:
        return None
    return token


class LineWebAuth:
    """Short-lived one-time chat entry tokens exchanged for reusable long tokens.

    Tokens are channel-neutral: callers bind them to ``line:<userId>`` or
    ``telegram:<chat id>`` user keys and the web API serves either.
    """

    def __init__(self, store: NotificationStore) -> None:
        self.store = store

    def issue_short_token(self, user_key: str, *, now: datetime) -> str:
        token = _new_token()
        self.store.create_web_short_token(
            hash_token(token), user_key, now + SHORT_TOKEN_TTL, now
        )
        return token

    def exchange_short_token(
        self, short_token: str, *, now: datetime
    ) -> tuple[str, datetime] | None:
        if (
            not isinstance(short_token, str)
            or not short_token
            or len(short_token) > _MAX_TOKEN_CHARS
        ):
            return None
        user_key = self.store.consume_web_short_token(
            hash_token(short_token), now
        )
        if user_key is None:
            return None
        long_token = _new_token()
        expires_at = now + LONG_TOKEN_TTL
        self.store.create_web_long_token(
            hash_token(long_token), user_key, expires_at, now
        )
        return long_token, expires_at

    def authenticate_long_token(
        self, long_token: str, *, now: datetime
    ) -> str | None:
        if (
            not isinstance(long_token, str)
            or not long_token
            or len(long_token) > _MAX_TOKEN_CHARS
        ):
            return None
        return self.store.get_web_long_token_user(
            hash_token(long_token), now, max_age=LONG_TOKEN_TTL
        )
