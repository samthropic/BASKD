"""Reject request bodies above a fixed size, before anything parses them (both services).

A declared ``Content-Length`` above the limit is refused at once. A body sent without one
(chunked) is counted as it arrives; when it passes the limit the request ends with the same
``413`` and whatever the application was about to answer is discarded. A chunked body
that the application never reads is not counted (nothing parses or keeps it). It limits
one request's size, not how many requests a caller sends (see the rate limits).
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _TooLarge(Exception):
    pass


class BodyLimit:
    """ASGI middleware. ``max_bytes`` counts the request body only."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self._app = app
        self._max = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self._max:
            await self._refuse(send)
            return

        seen = 0
        overflow = False
        started = False

        async def counted_receive() -> Message:
            nonlocal seen, overflow
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self._max:
                    overflow = True
                    raise _TooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if overflow:
                return  # the application's answer to a body it never fully read
            started = started or message["type"] == "http.response.start"
            await send(message)

        with contextlib.suppress(_TooLarge):
            await self._app(scope, counted_receive, guarded_send)
        if overflow and not started:
            await self._refuse(send)

    async def _refuse(self, send: Send) -> None:
        error: dict[str, Any] = {
            "code": "payload_too_large",
            "message": f"The request body is larger than {self._max} bytes",
            "retryable": False,
        }
        body = json.dumps({"error": error}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
