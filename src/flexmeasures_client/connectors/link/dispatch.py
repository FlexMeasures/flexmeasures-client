"""Dispatchers: how ``ConnectorLink`` hands FlexMeasures' admin requests to a connector's own admin handlers.

A dispatcher is ``async (method, path, body) -> (status, body)``, with a ``path`` such as ``/health``, and bodies as JSON values.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable
from urllib.parse import unquote

Dispatcher = Callable[[str, str, Any], Awaitable[tuple[int, Any]]]


def asgi_dispatcher(
    app: Callable[..., Awaitable[None]],
    prefix: str = "/admin",
    token: str | None = None,
) -> Dispatcher:
    """Dispatch onto the admin routes of an ASGI app in this process, such as a FastAPI app, so that they need no port.

    The requests appear to come from the loopback address, and only reach paths under the prefix.
    So put nothing under it which FlexMeasures should not call.

    :param app:    The ASGI app.
    :param prefix: Where the app has its admin routes.
    :param token:  Sent as a bearer token, for an app which requires one on its admin routes.
    :returns:      The dispatcher.
    """
    prefix = prefix.rstrip("/")

    async def dispatch(method: str, path: str, body: Any) -> tuple[int, Any]:
        raw_path, _, query = path.partition("?")
        decoded_path = unquote(raw_path)
        if not raw_path.startswith("/") or ".." in decoded_path.split("/"):
            return 400, {"error": "bad_request"}
        content = b"" if body is None else json.dumps(body).encode()
        headers = [(b"host", b"localhost"), (b"accept", b"application/json")]
        if content:
            headers.append((b"content-type", b"application/json"))
            headers.append((b"content-length", str(len(content)).encode()))
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": prefix + decoded_path,
            "raw_path": (prefix + raw_path).encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 0),
            "server": ("localhost", 80),
        }
        requested = False
        complete = asyncio.Event()
        status = 500
        answer = bytearray()

        async def receive() -> dict:
            nonlocal requested
            if requested:
                # An app which streams its answer stops when it hears of a disconnect, so that waits for the whole answer.
                await complete.wait()
                return {"type": "http.disconnect"}
            requested = True
            return {"type": "http.request", "body": content, "more_body": False}

        async def send(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                answer.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    complete.set()

        await app(scope, receive, send)
        try:
            return status, json.loads(bytes(answer)) if answer else None
        except ValueError:
            return status, None

    return dispatch
