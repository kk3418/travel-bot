from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Protocol

import httpx

from .constants import LINE_MAX_TEXT_CHARACTERS


class LineApiError(RuntimeError):
    pass


def verify_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    """Verify LINE's HMAC-SHA256 signature over the original request bytes."""
    if not channel_secret or not signature:
        return False
    digest = hmac.new(
        channel_secret.encode("utf-8"), body, hashlib.sha256
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


class LineClient(Protocol):
    @property
    def configured(self) -> bool: ...

    async def reply(self, reply_token: str, text: str) -> None: ...

    async def push(self, recipient_id: str, text: str) -> None: ...


class HttpLineClient:
    def __init__(
        self,
        channel_access_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.channel_access_token = channel_access_token
        self._client = httpx.AsyncClient(
            base_url="https://api.line.me",
            # Keep enough headroom to use LINE reply tokens before expiry.
            timeout=httpx.Timeout(10.0),
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.channel_access_token)

    async def reply(self, reply_token: str, text: str) -> None:
        await self._post(
            "/v2/bot/message/reply",
            {"replyToken": reply_token, "messages": [{"type": "text", "text": _line_text(text)}]},
        )

    async def push(self, recipient_id: str, text: str) -> None:
        if not recipient_id:
            raise LineApiError("LINE recipient is not configured.")
        await self._post(
            "/v2/bot/message/push",
            {"to": recipient_id, "messages": [{"type": "text", "text": _line_text(text)}]},
        )

    async def _post(self, path: str, payload: dict[str, object]) -> None:
        if not self.channel_access_token:
            raise LineApiError("LINE_CHANNEL_ACCESS_TOKEN is not configured.")
        try:
            response = await self._client.post(
                path,
                json=payload,
                headers={"Authorization": f"Bearer {self.channel_access_token}"},
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise LineApiError(f"LINE API request failed: {error}") from error

    async def close(self) -> None:
        await self._client.aclose()


def _line_text(text: str) -> str:
    if len(text) > LINE_MAX_TEXT_CHARACTERS:
        raise LineApiError("LINE text message exceeds the safe character limit.")
    return text
