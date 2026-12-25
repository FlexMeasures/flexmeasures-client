"""A stand-in for a FlexMeasures server's connector link: pairing, token renewal and the channel, by the same protocol."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import secrets
import ssl
import uuid
from typing import Any, Callable

from aiohttp import WSMsgType, web

from flexmeasures_client.connectors.link.pairing import (
    installation_key,
    pairing_proof,
    split_installation_code,
)
from flexmeasures_client.connectors.link.transport import API

CODE = "FMC-K7M2QX-9TRB4-WZ8HN-3PJDK-V6FAC"
OTHER_CODE = "FMC-B3C4D5-AAAAA-BBBBB-CCCCC-DDDDD"


def refusal(status: int, error: str, message: str = "") -> web.Response:
    return web.json_response({"error": error, "message": message}, status=status)


class FakeFlexMeasures:
    def __init__(
        self,
        code: str = CODE,
        proof_origin: str | None = None,
        api_token_max_age: int = 21600,
        ssl_context: ssl.SSLContext | None = None,
    ):
        #: The origin which goes into the proofs; None means the server's own address, as on a server configured well.
        self.proof_origin = proof_origin
        self.api_token_max_age = api_token_max_age
        self.ssl_context = ssl_context
        self.hand_out(code)
        self.challenge: bytes | None = None
        self.access: str | None = None
        self.pending: str | None = None
        self.connection: str | None = None
        self.connector: dict | None = None
        self.pairings = 0
        self.api_tokens: list[str] = []
        self.channel_url: str | None = None
        #: The error with which the access token is refused, such as once it lay unused for too long.
        self.refusal: str | None = None
        #: How long an access token lasts unused, in seconds, as the server tells on confirming a session.
        self.access_token_max_idle: Any = 7 * 24 * 3600
        #: What answers instead, by path below the API's root.
        self.overrides: dict[str, Callable[[], web.StreamResponse]] = {}
        #: Every request: its path below the API's root, its body as text, and its bearer token.
        self.requests: list[tuple[str, str, str]] = []
        self.ws: web.WebSocketResponse | None = None
        self.channel_open = asyncio.Event()
        self.replies: dict[str, asyncio.Future] = {}
        self.statuses: list[dict] = []
        self.runner: web.AppRunner | None = None
        self.origin = ""

    def hand_out(self, code: str) -> None:
        self.lookup, secret = split_installation_code(code)
        self.key: bytes | None = installation_key(secret)

    async def start(self) -> "FakeFlexMeasures":
        app = web.Application(middlewares=[self._watch])
        app.router.add_post(API + "/pairing/request", self.request_pairing)
        app.router.add_post(API + "/pairing/finalize", self.finalize)
        app.router.add_post(API + "/session/initiate", self.initiate)
        app.router.add_post(API + "/session/confirm", self.confirm)
        app.router.add_post(API + "/session/api-token", self.renew_api_token)
        app.router.add_get(API + "/channel", self.channel)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=self.ssl_context)
        await site.start()
        port = self.runner.addresses[0][1]
        self.origin = f"{'https' if self.ssl_context else 'http'}://127.0.0.1:{port}"
        return self

    async def stop(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        await self.runner.cleanup()

    @web.middleware
    async def _watch(self, request, handler):
        path = request.path.removeprefix(API)
        self.requests.append((path, await request.text(), self._bearer(request)))
        override = self.overrides.get(path)
        return override() if override else await handler(request)

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.requests]

    @staticmethod
    def _bearer(request) -> str:
        return request.headers.get("Authorization", "").removeprefix("Bearer ")

    async def request_pairing(self, request):
        body = await request.json()
        if body.get("installation") != self.lookup or self.key is None:
            return refusal(400, "no_valid_installation_code")
        challenge = base64.b64decode(body["client_challenge"])
        self.challenge = secrets.token_bytes(32)
        origin = self.proof_origin or self.origin
        return web.json_response(
            {
                "server_response": base64.b64encode(
                    pairing_proof(self.key, "server", challenge, origin)
                ).decode(),
                "server_challenge": base64.b64encode(self.challenge).decode(),
                "origin": origin,
            }
        )

    async def finalize(self, request):
        body = await request.json()
        expected = pairing_proof(
            self.key, "client", self.challenge, self.proof_origin or self.origin
        )
        self.challenge = None
        if not hmac.compare_digest(expected, base64.b64decode(body["client_response"])):
            return refusal(403, "verification_failed")
        self.key = None
        self.access, self.pending = secrets.token_urlsafe(16), None
        self.refusal = None
        self.pairings += 1
        self.connector = body.get("connector")
        return web.json_response({"access_token": self.access, "connector_id": 1})

    def _refuse_access_token(self, request) -> web.Response | None:
        if self.access is None or self._bearer(request) != self.access:
            return refusal(401, "unauthorized")
        if self.refusal:
            return refusal(401, self.refusal)
        return None

    async def initiate(self, request):
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        self.pending = secrets.token_urlsafe(16)
        return web.json_response({"pending_token": self.pending})

    async def confirm(self, request):
        if self.pending is None or self._bearer(request) != self.pending:
            return refusal(401, "unauthorized")
        self.access, self.pending = self.pending, None
        self.connection = secrets.token_urlsafe(16)
        own_channel_url = self.origin.replace("http", "ws", 1) + API + "/channel"
        return web.json_response(
            {
                "connection_token": self.connection,
                "connector_id": 1,
                "channel_url": self.channel_url or own_channel_url,
                "access_token_max_idle": self.access_token_max_idle,
                **self._api_token(),
            }
        )

    def _api_token(self) -> dict:
        self.api_tokens.append(f"api-{secrets.token_urlsafe(8)}")
        return {
            "api_token": self.api_tokens[-1],
            "api_token_max_age": self.api_token_max_age,
        }

    async def renew_api_token(self, request):
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        return web.json_response(self._api_token())

    async def channel(self, request):
        if self.connection is None or self._bearer(request) != self.connection:
            return refusal(401, "unauthorized")
        self.connection = None
        ws = web.WebSocketResponse(max_msg_size=1024 * 1024)
        await ws.prepare(request)
        self.ws = ws
        self.channel_open.set()
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            frame = json.loads(message.data)
            if frame["type"] == "response" and frame["id"] in self.replies:
                self.replies.pop(frame["id"]).set_result(
                    (frame["status"], frame["body"])
                )
            elif frame["type"] == "status":
                self.statuses.append(frame["body"])
        # Unless a newer channel is open by now.
        if self.ws is ws:
            self.channel_open.clear()
        return ws

    async def ask(self, method: str, path: str, body=None, timeout: float = 5):
        """Send an admin request over the channel once that is open, and return the status and body answered."""
        await asyncio.wait_for(self.channel_open.wait(), timeout)
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.replies[request_id] = future
        frame = {"id": request_id, "method": method, "path": path, "body": body}
        await self.send({"type": "request", **frame})
        return await asyncio.wait_for(future, timeout)

    def refuse(self, path: str, status: int, error: str, message: str = "") -> None:
        """Refuse every request to this path, until ``overrides`` is cleared."""
        self.overrides[path] = lambda: refusal(status, error, message)

    def redirect(self, path: str, location: str) -> None:
        self.overrides[path] = lambda: web.Response(
            status=307, headers={"Location": location}
        )

    async def send(self, frame) -> None:
        await self.ws.send_str(json.dumps(frame))

    async def close_channel(self, reason: str) -> None:
        await self.send({"type": "close", "reason": reason})
        self.channel_open.clear()
        await self.ws.close()

    async def revoke(self) -> None:
        self.access = self.pending = self.key = None
        await self.close_channel("revoked")
