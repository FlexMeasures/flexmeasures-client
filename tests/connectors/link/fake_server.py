"""A stand-in for a FlexMeasures server's connector link: pairing, token renewal and check-ins, by the same protocol."""

from __future__ import annotations

import asyncio
import base64
import hmac
import secrets
import ssl
import uuid
from typing import Any, Callable

from aiohttp import web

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
        self.connector: dict | None = None
        self.pairings = 0
        self.api_tokens: list[str] = []
        #: The token of each call to the API itself, which refuses them all while ``api_down``.
        self.api_calls: list[str | None] = []
        self.api_down = False
        #: The error with which the access token is refused, such as once it lay unused for too long.
        self.refusal: str | None = None
        #: What the server asks a connector to report, and in how many seconds to check in again.
        self.reported_paths: Any = ["/health", "/devices"]
        self.next_check_in: Any = 0.02
        #: What answers instead, by path below the API's root.
        self.overrides: dict[str, Callable[[], web.StreamResponse]] = {}
        #: Every request: its path below the API's root, its body as text, and its bearer token.
        self.requests: list[tuple[str, str, str]] = []
        #: The client's port of every request, which tells connections apart.
        self.client_ports: list[int] = []
        #: Requests for the connector to pick up, and what it reported and answered.
        self.waiting: list[Any] = []
        self.reports: list[dict] = []
        #: The devices which the connector announced, by protocol and identifier, and when one was last decided on.
        self.devices: dict[tuple[str, str], dict] = {}
        self.decided_at: str | None = None
        self.announcements: list[list[dict]] = []
        self.revoked = False
        self.replies: dict[str, asyncio.Future] = {}
        self.runner: web.AppRunner | None = None
        self.origin = ""

    def hand_out(self, code: str) -> None:
        self.lookup, secret = split_installation_code(code)
        self.key: bytes | None = installation_key(secret)

    async def start(self) -> "FakeFlexMeasures":
        # As FlexMeasures does, refuse a larger check-in.
        app = web.Application(middlewares=[self._watch], client_max_size=1024 * 1024)
        app.router.add_post(API + "/pairing/request", self.request_pairing)
        app.router.add_post(API + "/pairing/finalize", self.finalize)
        app.router.add_post(API + "/session/initiate", self.initiate)
        app.router.add_post(API + "/session/confirm", self.confirm)
        app.router.add_post(API + "/session/api-token", self.renew_api_token)
        app.router.add_get("/api/v3_0/assets/types", self.asset_types)
        app.router.add_post(API + "/check-in", self.check_in)
        app.router.add_post(API + "/devices", self.post_devices)
        app.router.add_get(API + "/devices", self.get_devices)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=self.ssl_context)
        await site.start()
        port = self.runner.addresses[0][1]
        self.origin = f"{'https' if self.ssl_context else 'http'}://127.0.0.1:{port}"
        return self

    async def stop(self) -> None:
        await self.runner.cleanup()

    @web.middleware
    async def _watch(self, request, handler):
        path = request.path.removeprefix(API)
        self.requests.append((path, await request.text(), self._bearer(request)))
        self.client_ports.append(request.transport.get_extra_info("peername")[1])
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
        challenge = base64.b64decode(body["client-challenge"])
        self.challenge = secrets.token_bytes(32)
        origin = self.proof_origin or self.origin
        return web.json_response(
            {
                "server-response": base64.b64encode(
                    pairing_proof(self.key, "server", challenge, origin)
                ).decode(),
                "server-challenge": base64.b64encode(self.challenge).decode(),
                "origin": origin,
            }
        )

    async def finalize(self, request):
        body = await request.json()
        expected = pairing_proof(
            self.key, "client", self.challenge, self.proof_origin or self.origin
        )
        self.challenge = None
        if not hmac.compare_digest(expected, base64.b64decode(body["client-response"])):
            return refusal(403, "verification_failed")
        self.key = None
        self.access, self.pending = secrets.token_urlsafe(16), None
        self.refusal = None
        self.revoked = False
        self.pairings += 1
        self.connector = body.get("connector")
        return web.json_response({"access-token": self.access, "connector-id": 1})

    def _refuse_access_token(self, request) -> web.Response | None:
        if self.revoked:
            return refusal(401, "revoked")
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
        return web.json_response({"pending-token": self.pending})

    async def confirm(self, request):
        if self.pending is None or self._bearer(request) != self.pending:
            return refusal(401, "unauthorized")
        self.access, self.pending = self.pending, None
        return web.json_response(
            {
                "connector-id": 1,
                "reported-paths": self.reported_paths,
                **self._api_token(),
            }
        )

    def _api_token(self) -> dict:
        self.api_tokens.append(f"api-{secrets.token_urlsafe(8)}")
        return {
            "api-token": self.api_tokens[-1],
            "api-token-max-age": self.api_token_max_age,
        }

    async def renew_api_token(self, request):
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        return web.json_response(self._api_token())

    async def asset_types(self, request):
        """One endpoint of the API itself, which only takes the API token handed out last."""
        token = request.headers.get("Authorization")
        self.api_calls.append(token)
        if token != self.api_tokens[-1] or self.api_down:
            return web.json_response({"status": "UNAUTHORIZED"}, status=401)
        return web.json_response([{"id": 1, "name": "process"}])

    async def check_in(self, request):
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        body = await request.json()
        self.reports.append(body["reports"])
        for answer in body["answers"]:
            self.replies.pop(answer["id"]).set_result(
                (answer["status"], answer["body"])
            )
        requests, self.waiting = self.waiting, []
        return web.json_response(
            {
                "requests": requests,
                "next-check-in": self.next_check_in,
                "devices-decided-at": self.decided_at,
            }
        )

    async def post_devices(self, request):
        """Take in the devices, and refuse them all if there is one without an asset type."""
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        devices = (await request.json())["devices"]
        self.announcements.append(devices)
        if not all("asset-type" in device["template"] for device in devices):
            return web.json_response(
                {
                    "error": "invalid_devices",
                    "message": "These devices cannot be announced like this.",
                    "details": {"devices": "There is no such asset type."},
                },
                status=422,
            )
        states = [
            self.devices.setdefault(
                (device["protocol"], device["identifier"]),
                {
                    "protocol": device["protocol"],
                    "identifier": device["identifier"],
                    "status": "pending",
                    "asset-id": None,
                    "sensors": {},
                },
            )
            for device in devices
        ]
        return web.json_response({"devices": states})

    async def get_devices(self, request):
        refused = self._refuse_access_token(request)
        if refused is not None:
            return refused
        return web.json_response({"devices": list(self.devices.values())})

    def decide(self, protocol: str, identifier: str, **state) -> None:
        self.devices[protocol, identifier].update(state)
        self.decided_at = f"decision {uuid.uuid4()}"

    async def ask(self, method: str, path: str, body=None, timeout: float = 5):
        """Leave an admin request for the connector, and return the status and body it answers."""
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.replies[request_id] = future
        self.waiting.append(
            {"id": request_id, "method": method, "path": path, "body": body}
        )
        return await asyncio.wait_for(future, timeout)

    def refuse(self, path: str, status: int, error: str, message: str = "") -> None:
        """Refuse every request to this path, until ``overrides`` is cleared."""
        self.overrides[path] = lambda: refusal(status, error, message)

    def redirect(self, path: str, location: str) -> None:
        self.overrides[path] = lambda: web.Response(
            status=307, headers={"Location": location}
        )

    def revoke(self) -> None:
        self.revoked = True
