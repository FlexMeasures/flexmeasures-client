from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import re
import socket
import sys
import time
import warnings
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timedelta
from logging import Logger
from typing import Any, Callable, NamedTuple, cast, overload

import async_timeout
import pandas as pd
from aiohttp.client import ClientError, ClientResponse, ClientSession
from packaging.version import Version
from yarl import URL

from flexmeasures_client.constants import (
    API_VERSION,
    CLIENT_VERSION_HEADER,
    CONTENT_TYPE_HEADERS,
)
from flexmeasures_client.exceptions import (
    ConcurrentUpdateError,
    ContentTypeError,
    EmailValidationError,
    EmptyPasswordError,
    InsufficientServerVersionError,
    JobFailedError,
    JobTimeoutError,
    RefreshTokenCallbackError,
    RequestOutcomeUnknownError,
    StaleETagError,
    WrongAPIVersionError,
    WrongHostError,
)
from flexmeasures_client.reaction import convert_reaction_units
from flexmeasures_client.response_handling import check_for_status, check_response
from flexmeasures_client.utils import (
    apply_deprecated_parameter_aliases,
    merge_updates,
    prompt_for_input,
)

LOGGER = logging.getLogger(__name__)

MAX_REQUEST_ATTEMPTS: int = 10
REQUEST_RETRY_TIMEOUT = 200.0  # seconds, total request/retry budget
REQUEST_TIMEOUT = 40.0  # seconds
REQUEST_RETRY_INTERVAL = 10.0  # seconds
# Backward-compatible module-level aliases; use the REQUEST_* names instead.
MAX_POLLING_STEPS = MAX_REQUEST_ATTEMPTS
POLLING_TIMEOUT = REQUEST_RETRY_TIMEOUT
POLLING_INTERVAL = REQUEST_RETRY_INTERVAL
API_VERSIONS_LIST = ["v3_0"]

JOB_POLLING_INTERVAL = 2.0  # seconds, first wait between job status polls
JOB_POLLING_MAX_INTERVAL = 30.0  # seconds, cap on the backing-off wait
JOB_POLLING_TIMEOUT = 600.0  # seconds, total budget for a job to finish
# Ingestion of posted sensor data is polled on a tighter profile than the jobs above,
# because it is usually done within milliseconds, and because a caller waits for it inline,
# where a schedule or a report is asked for and collected later.
INGESTION_POLLING_INTERVAL = 0.1  # seconds, first wait between ingestion polls
INGESTION_POLLING_MAX_INTERVAL = 5.0  # seconds, cap on the backing-off wait
INGESTION_POLLING_TIMEOUT = 60.0  # seconds, total budget for ingestion to finish

# An access token whose lifetime the server reported is renewed before a request,
# once less than this share of its lifetime is left,
ACCESS_TOKEN_RENEWAL_SHARE = 0.1
# or less than this many seconds, whichever is more.
ACCESS_TOKEN_RENEWAL_MIN_MARGIN = 60.0  # seconds

# Terminal job states, as reported by GET /api/v3_0/jobs/<uuid>
JOB_STATUS_FINISHED = "FINISHED"
JOB_STATUS_UNSUCCESSFUL = frozenset({"FAILED", "STOPPED", "CANCELED"})

# The generic job status endpoint landed in FlexMeasures v0.33.0
JOB_STATUS_MIN_SERVER_VERSION = "0.33.0"

# The asset report trigger endpoint landed in FlexMeasures v1.1.0
REPORT_TRIGGER_MIN_SERVER_VERSION = "1.1.0"

# The asset automation endpoints landed in FlexMeasures v1.1.0
AUTOMATIONS_MIN_SERVER_VERSION = "1.1.0"

# GET /api/v3_0/assets/<id>/jobs landed in FlexMeasures v0.26.0,
# and its query parameters landed in FlexMeasures v1.1.0.
ASSET_JOBS_MIN_SERVER_VERSION = "0.26.0"
ASSET_JOBS_PARAMS_MIN_SERVER_VERSION = "1.1.0"

# The flex-model field ``react`` and the ``reaction`` array in the schedule landed in FlexMeasures v1.2.0;
# an older server refuses ``react`` as an unknown field.
REACTION_MIN_SERVER_VERSION = "1.2.0"

# How often a write to one attribute (namespace) is tried before giving up,
# when the server keeps answering 412 (Precondition Failed) because another client changed the attributes in between.
ATTRIBUTE_UPDATE_MAX_ATTEMPTS = 3

# Servers from this version on read and write one attribute namespace with ``?namespace=``,
# with an ``ETag`` of that namespace alone (FlexMeasures #3053).
ATTRIBUTE_NAMESPACE_MIN_SERVER_VERSION = "1.3.0"


class AttributeNamespace(NamedTuple):
    """What an asset or sensor keeps under one attribute namespace, with the ``ETag`` it was read or written with.

    Pass the ``etag`` to the matching ``update_..._attribute_namespace`` helper along with the changed values,
    so that the server refuses the write if another client changed the namespace in between.
    """

    values: dict
    etag: str | None


def _parse_json_field(data: dict, field_name: str) -> None:
    """Parse a JSON string field in-place if it exists and is a string."""
    if field_name in data and isinstance(data[field_name], str):
        try:
            data[field_name] = json.loads(data[field_name])
        except json.JSONDecodeError as e:
            # If JSON parsing fails, leave the field as-is
            LOGGER.debug(
                "Failed to parse JSON field %r: %s. Leaving as string.",
                field_name,
                e,
            )


def _parse_asset_json_fields(asset: dict) -> None:
    """Parse JSON fields in an asset dictionary in-place."""
    _parse_json_field(asset, "attributes")
    _parse_json_field(asset, "flex_context")
    _parse_json_field(asset, "flex_model")
    _parse_json_field(asset, "sensors_to_show")
    _parse_json_field(asset, "kpi_sensors_to_show")


def _parse_sensor_json_fields(sensor: dict) -> None:
    """Parse JSON fields in a sensor dictionary in-place."""
    _parse_json_field(sensor, "attributes")


def _namespace_values(attributes: dict, namespace: str, owner: str) -> dict:
    """Return a copy of what the attributes hold under a namespace, or an empty dictionary if nothing."""
    values = attributes.get(namespace, {})
    if not isinstance(values, dict):
        raise ContentTypeError(
            f"Expected the {namespace!r} attributes of {owner} to be a dict, but got {type(values)}"
        )
    return dict(values)


def _if_match(etag: str | None) -> dict[str, str] | None:
    """Return the ``If-Match`` header that sends an ``ETag`` back, or None without one.

    A proxy that compresses the response, such as nginx with gzip, marks a strong ``ETag`` weak (``W/"..."``),
    and ``If-Match`` compares strongly, so a weak ``ETag`` sent back would never match, and every write would be refused with 412.
    FlexMeasures' ``ETag`` stands for the content (the asset or sensor, or one attribute namespace), not for the bytes of the response, so it is sent back as the strong one it was.
    A server from FlexMeasures 1.3 on accepts either form.
    """
    if etag is None:
        return None
    if etag.startswith("W/"):
        etag = etag[2:]
    return {"If-Match": etag}


def _check_namespace_values(namespace: str, values: dict) -> None:
    """Refuse an empty namespace, and values that are not a dictionary."""
    if not isinstance(namespace, str) or not namespace:
        raise ValueError("An attribute namespace is a non-empty string.")
    if not isinstance(values, dict):
        raise ValueError(
            f"The values of attribute namespace {namespace!r} are a dict, not {type(values)}."
        )


def _monotonic() -> float:
    """Return the clock that access-token expiry is measured on."""
    return time.monotonic()


def _server_version_at_least(server_version: str | None, minimum: str) -> bool:
    """Compare server versions by release generation.

    FlexMeasures reports development versions such as 0.33.0.dev26 while the
    server is already exposing the 0.33 API shape. Comparing base versions keeps
    these development builds on the right side of feature checks.
    """
    if server_version is None:
        return False
    return Version(Version(server_version).base_version) >= Version(minimum)


def convert_units(
    values: list[int | float], from_unit: str, to_unit: str
) -> list[int | float]:
    """Convert values between W, kW and MW.

    :param values: list of numeric values to convert
    :param from_unit: source unit, one of "W", "kW", "MW"
    :param to_unit: target unit, one of "W", "kW", "MW"
    :returns: list of converted values
    :raises NotImplementedError: when the conversion is not supported
    """
    if from_unit == "MW" and to_unit == "W":
        values = [v * 1_000_000 for v in values]
    elif (from_unit == "MW" and to_unit == "kW") or (
        from_unit == "kW" and to_unit == "W"
    ):
        values = [v * 1_000 for v in values]
    elif from_unit == to_unit:
        pass
    elif (from_unit == "W" and to_unit == "kW") or (
        from_unit == "kW" and to_unit == "MW"
    ):
        values = [v / 1_000 for v in values]
    elif from_unit == "W" and to_unit == "MW":
        values = [v / 1_000_000 for v in values]
    else:
        raise NotImplementedError(
            f"Power conversion from {from_unit} to {to_unit} is not supported."
        )
    return values


def _describe_failed_job(job_id: str, job: dict) -> str:
    """Build an error message for a job that ended in a non-successful state."""
    msg = f"Job {job_id} ended with status {job['status']}."
    job_message = job.get("message")
    if job_message:
        msg += f" {job_message}"
    exc_info = job.get("exc-info") or job.get("exc_info")
    if exc_info:
        msg += f"\nServer traceback:\n{exc_info}"
    return msg


@dataclass
class FlexMeasuresClient:
    """Main class for connecting to the FlexMeasures API."""

    password: str | None = field(default=None, repr=False)
    email: str | None = None
    host: str = "localhost:5000"
    port: int | None = None
    ssl: bool = False
    api_version: str = API_VERSION
    path: str = f"/api/{api_version}/"
    access_token: str | None = field(default=None, repr=False)
    use_refresh_tokens: bool = field(default=True, kw_only=True)
    refresh_token: str | None = field(default=None, repr=False, kw_only=True)
    # Called with each new refresh token, and with None when the server rejected the refresh token, so that a stored copy can be removed.
    refresh_token_callback: Callable[[str | None], None] | None = field(
        default=None, repr=False, kw_only=True
    )
    _auth_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    # The access token whose expiry is known, when it expires on the _monotonic() clock, and its lifetime in seconds.
    _access_token_expiry: tuple[str, float, float] | None = field(
        default=None, init=False, repr=False
    )

    # These govern the HTTP request/retry loop used throughout the client: auth,
    # version discovery, assets and sensors, data I/O, trigger requests, result
    # retrieval, and each individual job-status lookup. They do not control how
    # often or how long a background job is polled; the job_polling_* fields do,
    # and the ingestion_polling_* fields do for the ingestion of posted sensor data.
    max_request_attempts: int = MAX_REQUEST_ATTEMPTS
    request_retry_timeout: float = REQUEST_RETRY_TIMEOUT  # total loop budget
    request_timeout: float = REQUEST_TIMEOUT  # seconds
    request_retry_interval: float = REQUEST_RETRY_INTERVAL  # seconds
    session: ClientSession | None = None
    server_version: str | None = None
    logger: Logger = LOGGER
    rate_limit_notifier: Callable[[str], None] | None = field(
        default=None, kw_only=True
    )
    job_status_notifier: Callable[[str], None] | None = field(
        default=None, kw_only=True
    )
    job_status_notification_interval: float = field(default=60.0, kw_only=True)
    job_polling_interval: float = JOB_POLLING_INTERVAL  # seconds
    job_polling_max_interval: float = JOB_POLLING_MAX_INTERVAL  # seconds
    job_polling_timeout: float = JOB_POLLING_TIMEOUT  # seconds
    # Keyword-only, so that adding them leaves the positional order of everything after them alone.
    ingestion_polling_interval: float = field(
        default=INGESTION_POLLING_INTERVAL, kw_only=True  # seconds
    )
    ingestion_polling_max_interval: float = field(
        default=INGESTION_POLLING_MAX_INTERVAL, kw_only=True  # seconds
    )
    ingestion_polling_timeout: float = field(
        default=INGESTION_POLLING_TIMEOUT, kw_only=True  # seconds
    )
    max_polling_steps: InitVar[int | None] = None
    polling_timeout: InitVar[float | None] = None
    polling_interval: InitVar[float | None] = None
    _sensor_asset_id_cache: dict[int, int] = field(
        default_factory=dict, init=False, repr=False
    )
    # When the server accepted this client's triggers (schedules and forecasts, which a server counts together),
    # for the budget of refresh_forecasts().
    _trigger_times: list[float] = field(default_factory=list, init=False, repr=False)
    # Whether the server reads and writes one attribute namespace on its own (``?namespace=``),
    # as found by the first namespace read; None until then.
    _namespace_param: bool | None = field(default=None, init=False, repr=False)

    def __post_init__(
        self,
        max_polling_steps: int | None,
        polling_timeout: float | None,
        polling_interval: float | None,
    ):
        apply_deprecated_parameter_aliases(
            self,
            (
                (
                    "max_polling_steps",
                    max_polling_steps,
                    "max_request_attempts",
                    MAX_REQUEST_ATTEMPTS,
                ),
                (
                    "polling_timeout",
                    polling_timeout,
                    "request_retry_timeout",
                    REQUEST_RETRY_TIMEOUT,
                ),
                (
                    "polling_interval",
                    polling_interval,
                    "request_retry_interval",
                    REQUEST_RETRY_INTERVAL,
                ),
            ),
        )

        if self.session is None:
            self.session = ClientSession()

        if self.email is not None and not re.match(r".+\@.+\..+", self.email):
            raise EmailValidationError(
                f"{self.email} is not an email address format string"
            )

        # Check whether API version is supported by the client
        if self.api_version not in API_VERSIONS_LIST:
            raise WrongAPIVersionError(
                f"{self.api_version} is not supported by the FlexMeasures Client. The client supports: {API_VERSIONS_LIST}"
            )

        # if ssl then scheme is https.
        if self.ssl:
            self.scheme = "https"
        else:
            self.scheme = "http"
        if re.match(r"^http\:\/\/", self.host):
            host_without_scheme = self.host.removeprefix("http://")
            raise WrongHostError(
                f"http: // should not be included in {self.host}. "
                f"Instead use host={host_without_scheme}"
            )
        if re.match(r"^https\:\/\/", self.host):
            host_without_scheme = self.host.removeprefix("https://")
            raise WrongHostError(
                f"https: // should not be included in {self.host}."
                f"To use https: // set ssl=True and host={host_without_scheme}"
            )
        if self.password == "":
            raise EmptyPasswordError("password cannot be empty")
        self.determine_port()

    def determine_port(self):
        parts = self.host.split(":")
        if len(parts) > 1:
            if self.port is not None:
                raise WrongHostError(
                    f"Cannot set port={self.port} and also as part of host={self.host}"
                )
            self.host = parts[0]
            self.port = int(parts[1])
        elif self.port is None:
            self.port = 443 if self.scheme == "https" else 80

    async def close(self):
        """Function to close FlexMeasuresClient session when all requests are done."""
        await cast(ClientSession, self.session).close()

    async def _resolve_server_version(self) -> str | None:
        """Return the server version, looking it up if it isn't known yet."""
        if self.server_version is None:
            # Fall back to explicit version lookup for older servers that don't
            # send the FlexMeasures-Version response header.
            version_info = await self.get_versions()
            self.server_version = version_info["server_version"]
        return self.server_version

    async def server_version_at_least(self, minimum: str) -> bool:
        """Whether the server is of this version or newer, looking its version up if it is not known yet.

        Release generations are compared, so a development build such as ``0.33.0.dev26`` counts as ``0.33.0``:
        a server reporting one already exposes that release's API.
        Use this to send a field or call an endpoint only where the server has it,
        and ``ensure_minimum_server_version`` where the caller cannot carry on without it.

        :param minimum: the oldest server version that has what the caller is about to use.
        :returns:       whether this server has it.
        """

        return _server_version_at_least(await self._resolve_server_version(), minimum)

    async def ensure_minimum_server_version(
        self,
        minimum_server_version: str,
        minimum_server_version_msg: str | None = None,
    ):
        """Ensure that the server version meets a minimum requirement.

        Release generations are compared, as in :meth:`server_version_at_least`,
        so a release candidate such as ``1.2.0rc1`` or a development build such as ``1.2.0.dev3`` meets a minimum of ``1.2.0``.
        """
        await self._resolve_server_version()
        if not _server_version_at_least(self.server_version, minimum_server_version):
            msg = (
                "This functionality requires FlexMeasures server of "
                f"{minimum_server_version} or above. Current server has version "
                f"{self.server_version}."
            )
            if minimum_server_version_msg:
                msg += f"\n{minimum_server_version_msg}"
            raise InsufficientServerVersionError(msg)

    async def request(
        self,
        uri: str,
        *,
        json_payload: dict | None = None,
        method: str = "POST",
        path: str = path,
        params: dict[str, Any] | None = None,
        include_auth: bool = True,
        minimum_server_version: str | None = None,
        minimum_server_version_msg: str | None = None,
        pass_through_statuses: frozenset[int] = frozenset(),
        retry_on_timeout: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[dict | list, int]:
        """Send a request to FlexMeasures.

        The request-level settings apply to all HTTP calls made by the client,
        including each individual job-status lookup. ``request_timeout`` limits
        one HTTP attempt; ``request_retry_interval``, ``request_retry_timeout``,
        and ``max_request_attempts`` govern the surrounding retry loop. The
        separate ``job_polling_*`` settings govern repeated job-status lookups.

        Retries if:
        - the client request timed out (as indicated by ``request_timeout``)
        - the server response indicates a 408 (Request Timeout) status
        - the server response indicates a 429 (Too Many Requests) status; the
          ``Retry-After`` response header is honored when present
        - the server response indicates a 503 (Service Unavailable) status with
          a ``Retry-After`` response header.

        Fails if:
        - the server response indicated a status code of 400 or higher
        - the request/retry loop exceeded ``request_retry_timeout``

        ``pass_through_statuses`` is for callers that interpret particular HTTP
        statuses themselves. Such responses are returned without generic
        polling or error handling,
        except for a 503 with a ``Retry-After`` header, which is retried as above.

        ``extra_headers`` are sent along with the client's own headers, such as an ``If-Match`` header.
        To read the response headers, too, use :meth:`request_with_headers`.
        """  # noqa: E501
        body, status, _ = await self.request_with_headers(
            uri,
            json_payload=json_payload,
            method=method,
            path=path,
            params=params,
            include_auth=include_auth,
            minimum_server_version=minimum_server_version,
            minimum_server_version_msg=minimum_server_version_msg,
            pass_through_statuses=pass_through_statuses,
            retry_on_timeout=retry_on_timeout,
            extra_headers=extra_headers,
        )
        return body, status

    async def request_with_headers(
        self,
        uri: str,
        *,
        json_payload: dict | None = None,
        method: str = "POST",
        path: str = path,
        params: dict[str, Any] | None = None,
        include_auth: bool = True,
        minimum_server_version: str | None = None,
        minimum_server_version_msg: str | None = None,
        pass_through_statuses: frozenset[int] = frozenset(),
        retry_on_timeout: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[dict | list, int, Mapping[str, str]]:
        """Send a request to FlexMeasures, as :meth:`request` does, and return the response headers, too.

        :returns: the response body, its status and its headers (looked up case-insensitively), such as an ``ETag``.
        """
        url = self.build_url(uri, path=path)

        self.ensure_session()

        polling_step = 0  # reset this counter once when starting polling
        rate_limit_retries = 0

        def report_rate_limit(message: str) -> None:
            """Report only the first 429 encountered by this request."""
            nonlocal rate_limit_retries
            rate_limit_retries += 1
            if rate_limit_retries > 1:
                return
            if self.rate_limit_notifier is not None:
                self.rate_limit_notifier(message)
            else:
                self.logger.warning(message)

        # we allow retrying once if we include authentication headers
        reauth_once = True if include_auth else False
        try:
            async with async_timeout.timeout(self.request_retry_timeout):
                while polling_step < self.max_request_attempts:
                    headers = await self.get_headers(include_auth=include_auth)
                    if extra_headers:
                        headers |= extra_headers
                    try:
                        previous_polling_step = polling_step
                        (
                            response,
                            polling_step,
                            reauth_once,
                            url,
                        ) = await self.request_once(
                            method=method,
                            url=url,
                            params=params,
                            headers=headers,
                            json_payload=json_payload,
                            polling_step=polling_step,
                            reauth_once=reauth_once,
                            pass_through_statuses=pass_through_statuses,
                            rate_limit_callback=report_rate_limit,
                            auth_token_used=headers.get("Authorization"),
                        )
                        if (
                            response.status < 300
                            or response.status in pass_through_statuses
                        ) and polling_step == previous_polling_step:
                            if rate_limit_retries:
                                response_outcome = (
                                    "succeeded"
                                    if response.status < 300
                                    else f"received HTTP {response.status}"
                                )
                                message = (
                                    f"Rate limit cleared; {method.upper()} {url.path} "
                                    f"{response_outcome} after {rate_limit_retries} "
                                    f"rate-limit {'retry' if rate_limit_retries == 1 else 'retries'}."
                                )
                                if self.rate_limit_notifier is not None:
                                    self.rate_limit_notifier(message)
                                else:
                                    self.logger.info(message)
                            break
                    except asyncio.TimeoutError:
                        if not retry_on_timeout:
                            raise RequestOutcomeUnknownError(
                                "Request timed out; its outcome is unknown."
                            )
                        sleep_interval = self.request_retry_interval * (2**polling_step)
                        message = f"Client request timeout occurred while connecting to the API. Polling step: {polling_step}. Retrying in {sleep_interval} seconds..."  # noqa: E501
                        self.logger.debug(message)
                        polling_step += 1
                        await asyncio.sleep(sleep_interval)
                    except (ClientError, socket.gaierror) as exception:
                        self.logger.debug(exception)
                        # if endpoint wasn't found, we might know why and can tell the user
                        if (
                            "404" in str(exception)
                            and minimum_server_version is not None
                        ):
                            await self.ensure_minimum_server_version(
                                minimum_server_version,
                                minimum_server_version_msg,
                            )
                        raise ConnectionError(
                            f"Error occurred while communicating with the API: {exception}"
                        ) from exception
                else:
                    raise ConnectionError(
                        "Maximum request attempts reached while waiting for the API response."
                    )

        except asyncio.TimeoutError as exception:
            raise ConnectionError(
                "Request retry timeout while connecting to the API."
            ) from exception

        # request_once has already parsed this response with aiohttp's json().
        # json() refuses a content type that is not JSON, and the loop above reports that as a ConnectionError.
        # A check used to follow here, but it also refused JSON variants that aiohttp accepts, such as application/problem+json.
        # Its error could not even be printed, so the check was removed.
        # A body that is not JSON under a JSON content type makes json() itself raise a JSONDecodeError.
        return await response.json(), response.status, response.headers

    async def request_once(
        self,
        method: str,
        url: URL,
        params: dict[str, Any] | None = None,
        headers: dict | None = None,
        json_payload: dict | None = None,
        polling_step: int = 0,
        reauth_once: bool = True,
        pass_through_statuses: frozenset[int] = frozenset(),
        rate_limit_callback: Callable[[str], None] | None = None,
        auth_token_used: str | None = None,
    ) -> tuple[ClientResponse, int, bool, URL]:
        url_msg = f"url: {url}"
        json_msg = "payload: [redacted]"
        params_msg = f"params: {params}"
        method_msg = f"method: {method}"
        headers_msg = "headers: [redacted]"
        self.logger.debug("===== Request =====")
        self.logger.debug(url_msg)
        self.logger.debug(json_msg)
        self.logger.debug(params_msg)
        self.logger.debug(method_msg)
        self.logger.debug(headers_msg)
        self.logger.debug("=" * 14)

        """Sends a single request to FlexMeasures and checks the response."""
        self.ensure_session()
        # Limit network I/O for one attempt, but do not apply this timeout to a
        # server-directed Retry-After wait in check_response below. The outer
        # request_retry_timeout still bounds the complete request/retry loop.
        async with async_timeout.timeout(self.request_timeout):
            response = await cast(ClientSession, self.session).request(
                method=method,
                url=url,
                params=params,
                headers=headers,
                json=json_payload,
                ssl=self.ssl,
                allow_redirects=False,
            )
            await response.json()
        status_msg = f"status: {response.status}"
        response_payload_msg = "payload: [redacted]"
        headers_msg = "headers: [redacted]"

        self.logger.debug("===== Response =====")
        self.logger.debug(status_msg)
        self.logger.debug(response_payload_msg)
        self.logger.debug(headers_msg)
        self.logger.debug("=" * 14)

        # Track server version from the FlexMeasures-Version response header
        header_version = response.headers.get("FlexMeasures-Version")
        if header_version is not None:
            if (
                self.server_version is not None
                and self.server_version != header_version
            ):
                self.logger.info(
                    f"FlexMeasures server version changed from {self.server_version} to {header_version}."
                )
            self.server_version = header_version

        polling_step, reauth_once, url = await check_response(
            self,
            response,
            polling_step,
            reauth_once,
            url,
            method=method,
            pass_through_statuses=pass_through_statuses,
            rate_limit_callback=rate_limit_callback,
            auth_token_used=auth_token_used,
        )
        return response, polling_step, reauth_once, url

    def _supports_job_status_api(self) -> bool:
        """Return whether the connected server exposes the generic jobs API."""
        return _server_version_at_least(
            self.server_version,
            JOB_STATUS_MIN_SERVER_VERSION,
        )

    def ensure_session(self):
        """If there is no session, start one."""
        if self.session is None:
            self.session = ClientSession()

    async def get_headers(self, include_auth: bool) -> dict:
        """Create HTTP headers dictionary with content type, client version and, optionally, access token.

        The client version lets the server adapt its responses to what this client supports.
        """  # noqa: E501
        from flexmeasures_client import __version__ as client_version

        headers = dict(CONTENT_TYPE_HEADERS) | {CLIENT_VERSION_HEADER: client_version}
        if include_auth:
            access_token = self.access_token
            if access_token is None:
                access_token = await self._authenticate(None)
            elif self._access_token_expires_soon():
                access_token = await self._renew_access_token(access_token)
            headers |= {"Authorization": access_token}
        return headers

    def build_url(self, uri: str, path: str = path) -> URL:
        """Build url for request."""
        url = URL.build(
            scheme=self.scheme, host=self.host, port=self.port, path=path
        ).join(
            URL(uri),
        )
        return url

    def _access_token_expires_soon(self) -> bool:
        """Tell whether the access token is so close to its expiry that it should be renewed before it is used.

        That is the case once less than 10% of its lifetime, or 60 seconds, is left, whichever is more.
        The margin is at most half the lifetime, so that a short-lived token is not renewed before every request.
        Without a lifetime from the server, as from a server without refresh tokens, or with a lifetime of 0, which means no expiry, the token is only renewed once the server rejects it.
        """
        if self._access_token_expiry is None:
            return False
        token, expires_at, lifetime = self._access_token_expiry
        if token != self.access_token:
            # The access token was replaced from outside the client.
            return False
        margin = min(
            max(ACCESS_TOKEN_RENEWAL_SHARE * lifetime, ACCESS_TOKEN_RENEWAL_MIN_MARGIN),
            lifetime / 2,
        )
        return expires_at - _monotonic() < margin

    async def _renew_access_token(self, access_token: str) -> str:
        """Refresh or log in ahead of the access token's expiry.

        The token is still valid, so when the server cannot be reached, it is used until the server rejects it,
        and a rejection leads to another attempt to authenticate.
        """
        try:
            return await self._authenticate(access_token)
        except ConnectionError as exception:
            self.logger.warning(
                f"Could not renew the access token ahead of its expiry, so it is used until the server rejects it: {exception}"
            )
            return access_token

    async def _authenticate(self, previous_token: str | None) -> str:
        """Refresh or log in once, even when several requests receive a 401."""
        async with self._auth_lock:
            if self.access_token is not None and self.access_token != previous_token:
                return self.access_token
            if self.use_refresh_tokens and self.refresh_token:
                response, status = await self._exchange_refresh_token(
                    self.refresh_token
                )
                if status == 401:
                    self.refresh_token = None
                    # Have a stored copy of the rejected token removed, in case the login below does not store a new one.
                    try:
                        self._call_refresh_token_callback(None)
                    except RefreshTokenCallbackError:
                        # Already logged; logging in may still store a new token over it.
                        pass
                elif status == 503:
                    # Without a Retry-After header, as a 503 with one is retried by the request loop.
                    raise ConnectionError(
                        "Refresh failed with HTTP 503; its outcome may be unknown."
                    )
                else:
                    return self._store_token_response(response, require_refresh=True)
            return await self._login()

    async def _exchange_refresh_token(
        self, refresh_token: str
    ) -> tuple[dict | list, int]:
        """Ask the server for a new access and refresh token, retrying once with the same refresh token if the response is lost.

        A retry is never worse than giving up.
        If the first request never reached the server, the retry succeeds.
        If the server did rotate the token, it rejects the reused one with a 401 and revokes its family,
        which was unusable anyway without the lost response, and the caller logs in again.
        A second timeout raises a RequestOutcomeUnknownError.
        """

        async def exchange() -> tuple[dict | list, int]:
            return await self.request(
                uri="refreshAuthToken",
                path="/api/",
                json_payload={"refresh-token": refresh_token},
                include_auth=False,
                pass_through_statuses=frozenset({401, 503}),
                retry_on_timeout=False,
            )

        try:
            return await exchange()
        except RequestOutcomeUnknownError:
            self.logger.warning(
                f"The refresh request timed out. Retrying it once with the same refresh token in {self.request_retry_interval} seconds."
            )
            await asyncio.sleep(self.request_retry_interval)
        return await exchange()

    def _store_token_response(
        self, response: dict | list, *, require_refresh: bool = False
    ) -> str:
        if not isinstance(response, dict):
            raise ValueError(
                "Expected a JSON object from requestAuthToken, but got a "
                f"{type(response).__name__}."
            )
        access_token = response["auth_token"]
        refresh_token = response.get("refresh-token")
        if require_refresh and not isinstance(refresh_token, str):
            raise ValueError("Refresh response did not contain a refresh token.")
        self.access_token = access_token
        self.refresh_token = refresh_token
        # The server reports the access token's lifetime in seconds along with a refresh token, where 0 means no expiry.
        expires_in = response.get("expires-in")
        if (
            isinstance(expires_in, (int, float))
            and not isinstance(expires_in, bool)
            and expires_in > 0
        ):
            self._access_token_expiry = (
                access_token,
                _monotonic() + expires_in,
                float(expires_in),
            )
        else:
            self._access_token_expiry = None
        if refresh_token is not None:
            self._call_refresh_token_callback(refresh_token)
        return access_token

    def _call_refresh_token_callback(self, refresh_token: str | None) -> None:
        """Pass a new refresh token to the refresh_token_callback, or None to have a rejected one forgotten.

        The callback's own exception is wrapped in a RefreshTokenCallbackError,
        so that the request loop cannot mistake it for a timeout or a connection error and retry.
        Only its type is logged, as its message might contain the token.
        """
        if self.refresh_token_callback is None:
            return
        try:
            self.refresh_token_callback(refresh_token)
        except Exception as exception:
            if refresh_token is None:
                self.logger.error(
                    f"The refresh_token_callback raised {type(exception).__name__}, so the rejected refresh token may still be stored."
                )
                raise RefreshTokenCallbackError(
                    "The refresh_token_callback failed to forget the rejected refresh token."
                ) from exception
            # Where the server has just rotated the refresh token, the one stored before is no longer valid.
            # The new tokens stay in memory, so this process can go on.
            self.logger.error(
                f"The refresh_token_callback raised {type(exception).__name__}, so the new refresh token was not stored. "
                "The client goes on with the new tokens in memory."
            )
            raise RefreshTokenCallbackError(
                "The refresh_token_callback failed to store the new refresh token. "
                "The client goes on with it in memory, but a later run cannot rely on the refresh token stored before."
            ) from exception

    async def get_access_token(self) -> str:
        """Refresh or log in, then store and return the access token."""
        return await self._authenticate(self.access_token)

    async def _login(self) -> str:
        """Log in with credentials and store and return the access token."""
        if self.email is None or self.password is None:
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "Email and password are required for login; no interactive terminal is available."
                )
            if self.email is None:
                email = prompt_for_input("FlexMeasures email: ", input)
                if not re.match(r".+\@.+\..+", email):
                    raise EmailValidationError(
                        f"{email} is not an email address format string"
                    )
                self.email = email
            if self.password is None:
                password = prompt_for_input("FlexMeasures password: ", getpass.getpass)
                if not password:
                    raise EmptyPasswordError("password cannot be empty")
                self.password = password
        payload: dict[str, Any] = {"email": self.email, "password": self.password}
        if self.use_refresh_tokens:
            payload["include-refresh-token"] = True
        response, status = await self.request(
            uri="requestAuthToken",
            path="/api/",
            json_payload=payload,
            include_auth=False,
            pass_through_statuses=(
                frozenset({409, 422}) if self.use_refresh_tokens else frozenset()
            ),
        )
        # Older servers reject unknown fields. Only retry for that specific error.
        if status == 422:
            message = (
                str(response.get("message", "")) if isinstance(response, dict) else ""
            )
            if "include-refresh-token" not in message or "Unknown field" not in message:
                raise ValueError(f"Request failed with status code 422: {message}")
        # A user with too many refresh-token families can still get an access token alone.
        # Any other conflict is an error.
        if status == 409:
            if not (
                isinstance(response, dict)
                and response.get("error") == "refresh_token_family_limit"
            ):
                errors = response.get("errors") if isinstance(response, dict) else None
                details = (
                    ", ".join(str(error) for error in errors)
                    if isinstance(errors, list)
                    else str(response)
                )
                raise ValueError(f"Request failed with status code 409: {details}")
            self.logger.warning(
                "The server refused a new refresh token, because this user has reached its limit of refresh-token families. "
                "Logging in without one, so each time the access token expires, the client logs in with the password again."
            )
        if status in (409, 422):
            del payload["include-refresh-token"]
            response, _ = await self.request(
                uri="requestAuthToken",
                path="/api/",
                json_payload=payload,
                include_auth=False,
            )
        return self._store_token_response(response)

    async def get_versions(self):
        """Get the FlexMeasures version and the supported API versions of the FlexMeasures server.

        Also returns the client's version and the API version it uses.
        """
        response, _status = await self.request(
            uri="",
            path="/api/",
            method="GET",
            include_auth=False,
        )
        if not isinstance(response, dict):
            raise ValueError(
                f"Expected a JSON object from the API root, but got a {type(response).__name__}."
            )

        # Check whether the API version used by the client is supported by the server
        server_api_versions = response["versions"]
        if self.api_version not in server_api_versions:
            raise WrongAPIVersionError(
                f"{self.api_version} is not supported by the FlexMeasures Server. The server supports: {server_api_versions}"
            )

        from flexmeasures_client import __version__ as client_version

        version_info = dict(
            server_version=response.get("flexmeasures_version"),
            server_supports_api_versions=server_api_versions,
            client_version=client_version,
            client_uses_api_version=API_VERSION,
        )

        return version_info

    async def get_asset_types(self) -> list:
        """
        Get the asset types currently supported by FlexMeasures server.

        Returns:
            list[dict]: List of asset type objects, e.g.,
                [{"id": 1, "name": "solar", "description": "solar panel(s)"}]
        """
        response, status = await self.request(
            uri="assets/types", method="GET", minimum_server_version="v0.28.0"
        )
        check_for_status(status, 200)
        if not isinstance(response, list):
            raise ContentTypeError(
                f"Expected a list of asset types, but got {type(response)}",
            )

        return response

    async def post_sensor_data(
        self,
        sensor_id: int,
        *,
        # Required for JSON data upload; optional for file upload
        unit: str | None = None,
        # Parameters for JSON data upload
        start: str | datetime | None = None,
        duration: str | timedelta | None = None,
        values: list[float] | None = None,
        prior: str | datetime | None = None,
        # Parameters for file upload
        file_path: str | None = None,
        belief_time_measured_instantly: bool = False,
        await_ingestion: bool = True,
        confirm_ingestion: bool = False,
    ):
        """
        Post sensor data for the given time range.

        This method supports two modes:
        1. JSON data upload: Provide start, duration, values, and unit parameters
        2. File upload: Provide file_path and, optionally, unit parameters
           (passing a unit here requires a FlexMeasures server of 0.30.0 or above,
           as earlier servers ignore it and read the file in the sensor's own unit)

        The method automatically chooses the appropriate API endpoint based on the provided parameters.

        Since FlexMeasures 0.33.0, a server with an available ingestion worker responds ``202 Accepted`` instead of ``200 OK``,
        with the id of a background job.
        The server then ingests the data after the request has returned.
        By default, this method waits for that job to finish.
        This way, a caller that reads the data back, or asks for a schedule over it, sees the data it just posted.

        :param await_ingestion: whether to wait for asynchronous ingestion to finish,
            when the server responded ``202 Accepted`` with a job id.
            The job is polled on the ``ingestion_polling_*`` profile, which is tighter than the profile for other jobs.
            A job that fails raises :class:`JobFailedError`.
            A job that is still pending when ``self.ingestion_polling_timeout`` is reached is logged as an error and otherwise ignored.
            The data may well land moments later, and a caller that has waited that long is better off carrying on than failing.
            Pass ``False`` to return as soon as the server has accepted the data.
            Either way, a synchronous ``200 OK`` response is unaffected.
        :param confirm_ingestion: whether to raise when ingestion could not be confirmed while waiting for it, instead of logging and ignoring that.
            If the job was still pending at the timeout, this raises :class:`JobTimeoutError`.
            If looking the job up failed, this raises the error from the lookup.
            Use this if the caller remembers having recorded the data, and would otherwise never record it again.

        This function raises a ValueError when an unhandled status code is returned.
        """
        # Check parameter combinations
        json_params = [start, duration, values]
        has_json_params = any(param is not None for param in json_params)
        has_file_param = file_path is not None

        if not has_json_params and not has_file_param:
            if unit is not None or prior is not None:
                # A unit or prior on its own only makes sense for a JSON upload, so
                # name the parameters that are missing rather than claim that
                # nothing was provided at all.
                raise ValueError(
                    "When using JSON data upload, all parameters (start, duration, values, unit) "
                    "must be provided."
                )
            raise ValueError(
                "Either provide JSON data parameters (start, duration, values) "
                "or a file_path parameter, but not neither."
            )

        if has_json_params and has_file_param:
            raise ValueError(
                "Either provide JSON data parameters (start, duration, values) "
                "or a file_path parameter, but not both."
            )

        if has_json_params:
            # Validate required JSON parameters
            if any(param is None for param in [*json_params, unit]):
                raise ValueError(
                    "When using JSON data upload, all parameters (start, duration, values, unit) "
                    "must be provided."
                )

            # Type assertions to help the type checker understand that parameters are not None
            assert start is not None
            assert duration is not None
            assert values is not None
            assert unit is not None

            # Use the existing JSON endpoint
            return await self._post_sensor_data_json(
                sensor_id=sensor_id,
                start=start,
                duration=duration,
                values=values,
                unit=unit,
                prior=prior,
                await_ingestion=await_ingestion,
                confirm_ingestion=confirm_ingestion,
            )
        else:
            # Type assertion to help the type checker understand that file_path is not None
            assert file_path is not None

            # Use the file upload endpoint
            return await self._post_sensor_data_file(
                sensor_id=sensor_id,
                file_path=file_path,
                belief_time_measured_instantly=belief_time_measured_instantly,
                unit=unit,
                await_ingestion=await_ingestion,
                confirm_ingestion=confirm_ingestion,
            )

    @staticmethod
    def _ingestion_job_id(response) -> str | None:
        """The id of the background job a sensor-data post was accepted for, if the response names one.

        FlexMeasures standardised asynchronous job responses on a ``job`` field in 1.0.0.
        ``job_id`` is the spelling 0.33.0 used, which is also the first version to answer a sensor-data post asynchronously,
        so both have to be read for every server that can queue an ingestion job at all.
        """
        if not isinstance(response, dict):
            return None
        job_id = response.get("job") or response.get("job_id")
        return job_id if isinstance(job_id, str) else None

    async def _await_sensor_data_ingestion(
        self, job_id: str, confirm_ingestion: bool = False
    ) -> None:
        """Wait for an ingestion job to finish, so that the data it carries can be read back.

        Waiting is delegated to :func:`wait_for_job`.
        So ingestion is backed off like every other job this client waits for,
        and reported through the same ``job_status_notifier``.
        The only difference is that it uses the ``ingestion_polling_*`` intervals, instead of the ``job_polling_*`` ones.

        A failed job raises :class:`JobFailedError`, which the caller handles like any other failed post.
        By default, no other error is raised.
        A timeout is logged as an error and otherwise ignored, for the reason given in :func:`post_sensor_data`.
        The same goes for a failure to look the job up at all, which says nothing about the data.
        After all, the server did accept the data.
        By the time the job is looked up, its record may be gone, or something in front of the server may respond instead.
        Raising in these cases would report a successful post as a failed post.
        If the caller asked for ingestion to be confirmed, both cases are logged and then raised.
        A lookup that returns 404 is reported as a ``ConnectionError`` by :func:`request`, which wraps every client error that way.
        So ``ConnectionError`` is among the errors caught here, alongside the ``ValueError`` that an unexpected status code raises.
        """
        try:
            await self.wait_for_job(
                job_id,
                timeout=self.ingestion_polling_timeout,
                polling_interval=self.ingestion_polling_interval,
                max_polling_interval=self.ingestion_polling_max_interval,
            )
        except JobTimeoutError as e:
            self.logger.error(
                f"Ingestion of the data posted as job {job_id} is unconfirmed, so a read of it may come back without it. {e}"
            )
            if confirm_ingestion:
                raise
        except (
            ConnectionError,
            TimeoutError,
            ValueError,
            ContentTypeError,
            ClientError,
        ) as e:
            self.logger.error(
                f"Ingestion of the data posted as job {job_id} is unconfirmed, because looking that job up failed, so a read of it may come back without it. {e}"
            )
            if confirm_ingestion:
                raise

    async def _post_sensor_data_json(
        self,
        sensor_id: int,
        start: str | datetime,
        duration: str | timedelta,
        values: list[float],
        unit: str,
        prior: str | datetime | None = None,
        await_ingestion: bool = True,
        confirm_ingestion: bool = False,
    ):
        """
        Post sensor data using JSON payload.
        """
        json_payload = dict(
            start=pd.Timestamp(
                start
            ).isoformat(),  # for example: 2021-10-13T00:00+02:00
            duration=pd.Timedelta(duration).isoformat(),  # for example: PT1H
            values=values,
            unit=unit,
        )
        if prior:
            json_payload["prior"] = pd.Timestamp(prior).isoformat()

        response, status = await self.request(
            uri=f"sensors/{sensor_id}/data",
            json_payload=json_payload,
            minimum_server_version="0.28.0",
            minimum_server_version_msg="Upgrade FlexMeasures or alternatively install client v0.7.0, where the deprecated endpoint is supported.",
        )
        # 202 is as ordinary an answer here as 200 is: it says the server queued a job for the data rather than ingesting it inline.
        check_for_status(status, (200, 202))

        job_id = self._ingestion_job_id(response)
        # What to say depends on what the server did with the data, because "sent successfully" on
        # a 202 would read, to whoever is looking at these logs, as though the data had landed.
        # The status decides that on its own: a 202 that names no job is still only accepted, and
        # saying so is also what explains why nothing was waited for.
        if status == 202:
            named = f" as job {job_id}" if job_id else " as an unnamed job"
            self.logger.info(f"Sensor data accepted via JSON for ingestion{named}.")
        else:
            self.logger.info("Sensor data sent successfully via JSON.")

        if await_ingestion and status == 202 and job_id:
            await self._await_sensor_data_ingestion(job_id, confirm_ingestion)

        return response, status

    async def _post_sensor_data_file(
        self,
        sensor_id: int,
        file_path: str,
        belief_time_measured_instantly: bool = False,
        unit: str | None = None,
        await_ingestion: bool = True,
        confirm_ingestion: bool = False,
    ):
        """
        Post sensor data using file upload.
        """
        from aiohttp import FormData

        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        if unit is not None:
            # Servers before v0.30.0 don't read a "unit" form field on this endpoint.
            # They drop it silently and then ingest the file as if its values were
            # already in the sensor's unit, returning 200 all the while. Refuse to
            # upload rather than let unconverted values be recorded.
            # Base versions are compared so that pre-release builds such as
            # 0.30.0.dev5, which already expose the field, aren't rejected.
            if not _server_version_at_least(
                await self._resolve_server_version(), "0.30.0"
            ):
                raise InsufficientServerVersionError(
                    "Uploading a file with an explicit unit requires a FlexMeasures "
                    "server of 0.30.0 or above. Current server has version "
                    f"{self.server_version}.\n"
                    "Alternatively, convert the data to the sensor's unit before "
                    "uploading, and omit the unit parameter."
                )

        # Determine content type based on file extension
        file_extension = os.path.splitext(file_path)[1].lower()
        content_type_map = {
            ".csv": "text/csv",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xls": "application/vnd.ms-excel",
            ".json": "application/json",
            ".txt": "text/plain",
        }
        content_type = content_type_map.get(file_extension, "application/octet-stream")

        # Prepare form data for file upload
        # Based on the documentation, we need to send the file content directly
        # and the server will process it based on the filename
        form_data = FormData()
        form_data.add_field(
            "uploaded-files",
            open(file_path, "rb"),
            filename=os.path.basename(file_path),
            content_type=content_type,
        )
        form_data.add_field(
            "belief-time-measured-instantly",
            str(belief_time_measured_instantly),
        )
        if unit is not None:
            form_data.add_field("unit", unit)
        # Build URL for file upload endpoint
        url = self.build_url(f"sensors/{sensor_id}/data/upload")

        # Get headers (without content-type as it will be set by FormData)
        headers = await self.get_headers(include_auth=True)
        # Remove content-type header as FormData will set it with boundary
        if "Content-Type" in headers:
            del headers["Content-Type"]

        self.ensure_session()

        try:
            async with async_timeout.timeout(self.request_timeout):
                # As a context manager, so that the response is released on every path out of
                # this block, the error path below included: a response whose body is never read
                # keeps its connection out of the pool until it is garbage collected.
                # Reading the body, which the success path does, already hands the connection
                # back before anything is waited for.
                async with cast(ClientSession, self.session).post(
                    url=url,
                    data=form_data,
                    headers=headers,
                    ssl=self.ssl,
                    allow_redirects=False,
                ) as response:
                    # Check response status (any 2xx is success, e.g. 202 Accepted
                    # for asynchronous processing, matching check_for_status()'s
                    # convention used elsewhere in this client)
                    if not (200 <= response.status < 300):
                        try:
                            error_data = await response.json()
                            error_message = f"Request failed with status code {response.status}: {error_data}"
                        except Exception as e:
                            self.logger.error(f"Error parsing response: {e}")
                            error_message = (
                                f"Request failed with status code {response.status}"
                            )
                        raise ValueError(error_message)

                    # Parse response
                    response_data = await response.json()
                    status = response.status
                    uploaded_name = os.path.basename(file_path)
                    upload_job_id = self._ingestion_job_id(response_data)
                    # As above: a 202 means accepted, not ingested, named job or not.
                    if status == 202:
                        named = (
                            f" as job {upload_job_id}"
                            if upload_job_id
                            else " as an unnamed job"
                        )
                        self.logger.info(
                            f"File accepted for ingestion{named}: {uploaded_name}"
                        )
                    else:
                        self.logger.info(
                            f"File uploaded successfully: {uploaded_name} "
                            f"(status {status})"
                        )

        except Exception as e:
            self.logger.error(f"Error uploading file {file_path}: {e}")
            raise

        # Wait for ingestion outside the request timeout above, and outside the error handler that names this an upload failure:
        # a job takes as long as self.ingestion_polling_timeout allows, which is no concern of the request that queued it.
        if await_ingestion and status == 202 and upload_job_id:
            await self._await_sensor_data_ingestion(upload_job_id, confirm_ingestion)

        return response_data, status

    # Keep the old method name for backward compatibility
    async def post_measurements(
        self,
        sensor_id: int,
        start: str | datetime,
        duration: str | timedelta,
        values: list[float],
        unit: str,
        prior: str | datetime | None = None,
        await_ingestion: bool = True,
        confirm_ingestion: bool = False,
    ):
        """
        Post sensor data for the given time range.
        This function raises a ValueError when an unhandled status code is returned.

        Waits for asynchronous ingestion exactly as :func:`post_sensor_data` does, which this is the old name for.

        DEPRECATED: Use post_sensor_data() instead.
        """
        import warnings

        warnings.warn(
            "post_measurements() is deprecated. Use post_sensor_data() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return await self._post_sensor_data_json(
            sensor_id=sensor_id,
            start=start,
            duration=duration,
            values=values,
            unit=unit,
            prior=prior,
            await_ingestion=await_ingestion,
            confirm_ingestion=confirm_ingestion,
        )

    async def get_schedule(
        self,
        sensor_id: int,
        schedule_id: str,
        duration: str | timedelta | None = None,
        unit: str | None = None,
    ) -> dict:
        """Get schedule with given ID.

        :param sensor_id: ID of the sensor to get the schedule for
        :param schedule_id: ID of the schedule to retrieve
        :param duration: duration of the schedule to retrieve
        :param unit: desired unit for the schedule values (e.g. "W", "kW", "MW").
                     If the server is FlexMeasures >= 0.32.0, the conversion is done
                     server-side by passing the unit as a query parameter.
                     Otherwise, client-side conversion is performed for W/kW/MW.
        :returns: schedule as dictionary, for example:
                  {
                      'values': [2.15, 3, 2],
                      'start': '2015-06-02T10:00:00+00:00',
                      'duration': 'PT45M',
                      'unit': 'MW'
                  }
                  A server that serves reaction rules adds a 'reaction' list with one entry per value,
                  in the same unit as the values; parse it with ``flexmeasures_client.reaction.parse_reaction``.
        """
        params = {}
        if duration is not None:
            params["duration"] = pd.Timedelta(duration).isoformat()  # for example: PT1H

        # Pass unit server-side if the server supports it (>= 0.32.0)
        server_handles_unit = (
            unit is not None
            and self.server_version is not None
            and Version(self.server_version) >= Version("0.32.0")
        )
        if server_handles_unit:
            params["unit"] = unit

        schedule, status = await self.request(
            uri=f"sensors/{sensor_id}/schedules/{schedule_id}",
            method="GET",
            params=params,
        )
        check_for_status(status, 200)
        if not isinstance(schedule, dict):
            raise ContentTypeError(
                f"Expected a dictionary schedule, but got {type(schedule)}",
            )

        # If unit was requested but server didn't handle it, convert client-side
        if unit is not None and not server_handles_unit:
            from_unit = schedule["unit"]
            schedule["values"] = convert_units(schedule["values"], from_unit, unit)
            if schedule.get("reaction") is not None:
                # The reaction rules are in the schedule's unit too, so they move along with the values.
                schedule["reaction"] = convert_reaction_units(
                    schedule["reaction"],
                    lambda numbers: convert_units(numbers, from_unit, unit),
                )
            schedule["unit"] = unit

        return schedule

    async def get_account(self) -> dict | None:
        """Get the organisation account of the current user.

        :returns: organisation account as dictionary, for example:
                {
                    "id": 1,
                    "name": "Positive Design",
                }
        """

        users, status = await self.request(uri="users", method="GET")
        check_for_status(status, 200)

        account_id = None
        for user in users:
            if user["email"] == self.email:
                account_id = user["account_id"]
        account, status = await self.request(
            uri=f"accounts/{account_id}",
            method="GET",
        )
        if not isinstance(account, dict):
            raise ContentTypeError(
                f"Expected an account dictionary, but got {type(account)}",
            )
        check_for_status(status, 200)
        return account

    async def get_user(self) -> dict | None:
        """Get the user account of the current user.

        :returns: user account as dictionary, for example:
                {
                    "id": 39,
                    "name": "toy-user",
                }
        """

        users, status = await self.request(uri="users", method="GET")
        check_for_status(status, 200)

        user = None
        for user in users:
            if user["email"] == self.email:
                break
        return user

    async def get_asset(
        self, asset_id: int, parse_json_fields: bool | None = None
    ) -> dict:
        """Fetch a single asset.

        :param asset_id:          ID of the asset to fetch.
        :param parse_json_fields: If True, parse JSON string fields (attributes, flex_context, flex_model) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        """
        uri = f"assets/{asset_id}"
        asset, status = await self.request(uri=uri, method="GET")
        check_for_status(status, 200)

        if not isinstance(asset, dict):
            raise ContentTypeError(
                f"Expected a dict for asset {asset_id}, but got {type(asset)}"
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of get_asset() will change in a future version. "
                "JSON fields (attributes, flex_context, flex_model) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            _parse_asset_json_fields(asset)

        return asset

    async def get_assets(
        self,
        all_accessible: bool = False,
        sort_dir: str = "asc",
        sort_by: str = "id",
        include_public: bool = False,
        account_id: int | None = None,
        root: int | None = None,
        depth: int | None = None,
        fields: list[str] | None = None,
        parse_json_fields: bool | None = None,
    ) -> list[dict]:
        """Get all the assets available to the current user.

        For parameter documentation, consult the FlexMeasures server docs
        (see the GET /api/v3_0/assets endpoint).

        :param parse_json_fields: If True, parse JSON string fields (attributes, flex_context, flex_model) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        :returns: list of assets as dictionaries

        This function raises a ValueError when an unhandled status code is returned.
        """
        if sort_dir not in ("asc", "desc"):
            raise ContentTypeError(
                "sort_dir needs to be one of 'asc' or 'desc'.",
            )
        uri = f"assets?all_accessible={all_accessible}&sort_by={sort_by}&sort_dir={sort_dir}&include_public={include_public}"
        if account_id and isinstance(account_id, int):
            uri += f"&account_id={account_id}"

        if root is not None or depth is not None or fields:
            if self.server_version is not None and Version(
                self.server_version
            ) < Version("0.31.0"):
                self.logger.warning(
                    "get_assets(): The 'root', 'depth' and 'fields' parameters require FlexMeasures server version 0.31.0 or above. "
                    f"These parameters will be ignored for server version {self.server_version}."
                )
            if root is not None and isinstance(root, int):
                uri += f"&root={root}"
            if depth is not None and isinstance(depth, int):
                uri += f"&depth={depth}"
            if fields and isinstance(fields, list):
                fields_str = "|".join(fields)
                uri += f"&fields={fields_str}"

        assets, status = await self.request(uri=uri, method="GET")
        check_for_status(status, 200)

        if not isinstance(assets, list):
            raise ContentTypeError(
                f"Expected a list of assets, but got {type(assets)}",
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of get_assets() will change in a future version. "
                "JSON fields (attributes, flex_context, flex_model) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            for asset in assets:
                _parse_asset_json_fields(asset)

        return assets

    async def get_sensors(
        self, asset_id: int | None = None, parse_json_fields: bool | None = None
    ) -> list[dict]:
        """Get all the sensors available to the current user.
        Can be filtered by asset.

        :param asset_id: Optional asset ID to filter sensors by
        :param parse_json_fields: If True, parse JSON string fields (attributes) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        :returns: list of sensors as dictionaries
        """
        uri = "sensors"
        if asset_id:
            uri += f"?asset_id={asset_id}"
        sensors, status = await self.request(uri=uri, method="GET")
        check_for_status(status, 200)
        if not isinstance(sensors, list):
            raise ContentTypeError(
                f"Expected a list of sensors, but got {type(sensors)}",
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of get_sensors() will change in a future version. "
                "JSON fields (attributes) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            for sensor in sensors:
                _parse_sensor_json_fields(sensor)

        return sensors

    async def trigger_and_get_schedule(
        self,
        start: str | datetime,
        duration: str | timedelta,
        flex_model: dict | list[dict] | None = None,
        flex_context: dict | None = None,
        sensor_id: int | None = None,
        asset_id: int | None = None,
        prior: datetime | None = None,
        scheduler: str | None = None,
        unit: str | None = None,
        timeout: float | None = None,
        polling_interval: float | None = None,
        max_polling_interval: float | None = None,
    ) -> dict | list[dict]:
        """Trigger a schedule and then fetch it.

        On FlexMeasures v0.33.0 and newer, wait for the scheduling job through
        the generic jobs endpoint before fetching sensor results. Older servers
        retain result-endpoint polling.

        To schedule a single flexible device, use the sensor ID of its power sensor.
        To schedule a collection of flexible devices, use the asset ID of the asset
        on which the power sensors are registered.
        If the power sensors are registered to different assets, create an asset
        hierarchy in FlexMeasures and use the asset ID of the top-level asset.

        :param unit: desired unit for the schedule values (e.g. "W", "kW", "MW").
                     Passed through to get_schedule(); see its docstring for details.
        :param timeout: total seconds to wait through the jobs endpoint.
                        Defaults to ``self.job_polling_timeout``.
        :param polling_interval: seconds before the first repeated status lookup.
                                 Defaults to ``self.job_polling_interval``.
        :param max_polling_interval: maximum delay between status lookups.
                                     Defaults to ``self.job_polling_max_interval``.
        :returns: For a single device, returns the schedule as a dictionary.
                  For example:
                  {
                      'values': [2.15, 3, 2],
                      'start': '2015-06-02T10:00:00+00:00',
                      'duration': 'PT45M',
                      'unit': 'MW'
                  }
                  For multiple devices, returns the schedules as a list of dictionaries.

        This function raises a ValueError when an unhandled status code is returned.
        """
        schedule_id = await self.trigger_schedule(
            sensor_id=sensor_id,
            asset_id=asset_id,
            start=start,
            duration=duration,
            flex_model=flex_model,
            flex_context=flex_context,
            prior=prior,
            scheduler=scheduler,
        )

        if self._supports_job_status_api():
            await self.wait_for_job(
                job_id=schedule_id,
                timeout=timeout,
                polling_interval=polling_interval,
                max_polling_interval=max_polling_interval,
            )

        if sensor_id is not None:
            # Get the schedule for a single device
            return await self.get_schedule(
                sensor_id=sensor_id,
                schedule_id=schedule_id,
                duration=duration,
                unit=unit,
            )
        elif flex_model is None:
            # If there is no flex-model referencing power sensors, no power schedules are retrieved
            return []
        else:
            # Get the schedule for a collection of devices (one by one)
            schedule: list[dict] = []
            for sensor_flex_model in flex_model:
                sensor_id = sensor_flex_model["sensor"]
                sensor_schedule = await self.get_schedule(
                    sensor_id=sensor_id,
                    schedule_id=schedule_id,
                    duration=duration,
                    unit=unit,
                )
                sensor_schedule["sensor"] = sensor_id
                schedule.append(sensor_schedule)
            return schedule

    async def get_sensor_data(
        self,
        sensor_id: int,
        start: str | datetime,
        duration: str | timedelta,
        unit: str,
        resolution: str | timedelta,
        **kwargs,
    ) -> dict:
        """Get sensor data for the given time range.

        :returns: sensor data as dictionary, for example:
                {
                    'values': [2.15, 3, 2],
                    'start': '2015-06-02T10:00:00+00:00',
                    'duration': 'PT45M',
                    'unit': 'MW'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        params = dict(
            start=pd.Timestamp(
                start
            ).isoformat(),  # for example: 2021-10-13T00:00+02:00
            duration=pd.Timedelta(duration).isoformat(),  # for example: PT1H
            unit=unit,
            resolution=pd.Timedelta(resolution).isoformat(),  # for example: PT1H
            **kwargs,
        )

        response, status = await self.request(
            uri=f"sensors/{sensor_id}/data",
            method="GET",
            params=params,
            minimum_server_version="0.28.0",
            minimum_server_version_msg="Upgrade FlexMeasures or alternatively install client v0.7.0, where the deprecated endpoint is supported.",
        )
        check_for_status(status, 200)
        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a sensor data dictionary, but got {type(response)}",
            )
        data_fields = ("values", "start", "duration", "unit")
        sensor_data = {k: v for k, v in response.items() if k in data_fields}
        return sensor_data

    async def get_sensor(
        self, sensor_id: int, parse_json_fields: bool | None = None
    ) -> dict:
        """Get a single sensor.

        :param sensor_id:         ID of the sensor to fetch.
        :param parse_json_fields: If True, parse JSON string fields (attributes) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        :returns: sensor as dictionary, for example:
                {
                    'attributes': '{}',
                    'entity_address': 'ea1.2023-09.localhost:fm1.35',
                    'event_resolution': 'PT5M',
                    'generic_asset_id': 24,
                    'id': 35,
                    'name': 'availability',
                    'timezone': 'Europe/Amsterdam',
                    'unit': '%'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        uri = f"sensors/{sensor_id}"
        sensor, status = await self.request(uri=uri, method="GET")
        check_for_status(status, 200)
        if not isinstance(sensor, dict):
            raise ContentTypeError(
                f"Expected a sensor dictionary, but got {type(sensor)}",
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of get_sensor() will change in a future version. "
                "JSON fields (attributes) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            _parse_sensor_json_fields(sensor)

        return sensor

    async def add_sensor(
        self,
        name: str,
        event_resolution: str,
        unit: str,
        generic_asset_id: int,
        timezone: str | None = None,
        attributes: dict | None = None,
    ) -> dict:
        """Post a sensor.

        :returns: sensor as dictionary, for example:
                {
                    'attributes': '{}',
                    'entity_address': 'ea1.2023-09.localhost:fm1.35',
                    'event_resolution': 'PT5M',
                    'generic_asset_id': 24,
                    'id': 35,
                    'name': 'availability',
                    'timezone': 'Europe/Amsterdam',
                    'unit': '%'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        sensor = dict(
            name=name,
            event_resolution=event_resolution,
            unit=unit,
            generic_asset_id=generic_asset_id,
        )
        if timezone:
            sensor["timezone"] = timezone
        if attributes:
            sensor["attributes"] = json.dumps(attributes)
        uri = "sensors"
        new_sensor, status = await self.request(
            uri=uri, json_payload=sensor, method="POST"
        )
        check_for_status(status, 201)
        if not isinstance(new_sensor, dict):
            raise ContentTypeError(
                f"Expected a sensor dictionary, but got {type(new_sensor)}",
            )
        return new_sensor

    async def add_sensor_annotation(
        self,
        sensor_id: int,
        content: str,
        start: str | datetime,
        end: str | datetime,
        annotation_type: str = "label",
        prior: str | datetime | None = None,
    ) -> dict:
        """Add a time-span annotation to a sensor.

        FlexMeasures returns HTTP 200 instead of 201 when the same annotation
        already exists, making repeated example-data uploads safe.
        """
        payload = {
            "content": content,
            "start": start.isoformat() if isinstance(start, datetime) else start,
            "end": end.isoformat() if isinstance(end, datetime) else end,
            "type": annotation_type,
        }
        if prior is not None:
            payload["prior"] = (
                prior.isoformat() if isinstance(prior, datetime) else prior
            )

        annotation, status = await self.request(
            uri=f"sensors/{sensor_id}/annotations",
            json_payload=payload,
            method="POST",
        )
        check_for_status(status, 201)
        if not isinstance(annotation, dict):
            raise ContentTypeError(
                f"Expected an annotation dictionary, but got {type(annotation)}"
            )
        return annotation

    async def add_asset(
        self,
        name: str,
        account_id: int,
        latitude: float | None = None,
        longitude: float | None = None,
        generic_asset_type_id: int | None = None,
        parent_asset_id: int | None = None,
        sensors_to_show: list | None = None,
        flex_context: dict | None = None,
        flex_model: dict | None = None,
        attributes: dict | None = None,
    ) -> dict:
        """Post an asset.

        :returns: asset as dictionary, for example:
                {
                    'account_id': 2,
                    'attributes': '{}',
                    'sensors_to_show': [],
                    'flex_context': {},
                    'flex_model': {},
                    'generic_asset_type_id': 5,
                    'id': 25,
                    'latitude': 51.999,
                    'longitude': 4.4833,
                    'name': 'Test Name Asset17',
                    'status': 200
                }

        This function raises a ValueError when an unhandled status code is returned,
        when no generic_asset_type_id is given, and when only one of latitude and longitude is given.
        """
        if generic_asset_type_id is None:
            # The signature makes this optional only so that latitude and longitude, which come before it, can be left out,
            # while every argument keeps its position.
            raise ValueError("add_asset needs a generic_asset_type_id.")
        if (latitude is None) != (longitude is None):
            raise ValueError(
                "add_asset takes a location as both a latitude and a longitude, or neither."
            )
        asset: dict = dict(
            name=name,
            account_id=account_id,
            generic_asset_type_id=generic_asset_type_id,
        )
        # FlexMeasures does not require a location, and many assets have no use for one, such as an asset that represents a community.
        if latitude is not None:
            asset["latitude"] = latitude
        if longitude is not None:
            asset["longitude"] = longitude
        if parent_asset_id:
            asset["parent_asset_id"] = parent_asset_id
        if sensors_to_show:
            asset["sensors_to_show"] = json.dumps(sensors_to_show)
        if flex_context:
            asset["flex_context"] = json.dumps(flex_context)
        if flex_model:
            asset["flex_model"] = json.dumps(flex_model)
        if attributes:
            asset["attributes"] = json.dumps(attributes)

        uri = "assets"
        new_asset, status = await self.request(
            uri=uri, json_payload=asset, method="POST"
        )
        check_for_status(status, 201)
        if not isinstance(new_asset, dict):
            raise ContentTypeError(
                f"Expected an asset dictionary, but got {type(new_asset)}",
            )
        return new_asset

    async def update_asset(
        self, asset_id: int, updates: dict, parse_json_fields: bool | None = None
    ) -> dict:
        """Patch an asset.

        :param asset_id:          ID of the asset to update.
        :param updates:           Dictionary with the fields to update.
        :param parse_json_fields: If True, parse JSON string fields (attributes) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        :returns: asset as dictionary, for example:
                {
                    'account_id': 2,
                    'attributes': '{}',
                    'sensors_to_show': [],
                    'generic_asset_type_id': 5,
                    'id': 25,
                    'latitude': 51.999,
                    'longitude': 4.4833,
                    'name': 'Test Name Asset17',
                    'status': 200
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        uri = f"assets/{asset_id}"
        updates = updates.copy()
        if "attributes" in updates:
            updates["attributes"] = json.dumps(updates["attributes"])
        if "flex_context" in updates:
            if (
                isinstance(updates["flex_context"], dict)
                and "aggregate-power" in updates["flex_context"]
            ):
                if self.server_version is not None and Version(
                    self.server_version
                ) < Version("0.31.0"):
                    self.logger.warning(
                        "update_asset(): The 'aggregate-power' flex-context field requires FlexMeasures server version 0.31.0 or above. "
                        f"The 'aggregate-power' field will be ignored by the server, which is at version {self.server_version}."
                    )
            updates["flex_context"] = json.dumps(updates["flex_context"])
        if "flex_model" in updates:
            updates["flex_model"] = json.dumps(updates["flex_model"])
        if "sensors_to_show" in updates:
            updates["sensors_to_show"] = json.dumps(updates["sensors_to_show"])
        if "sensors_to_show_as_kpis" in updates:
            updates["sensors_to_show_as_kpis"] = json.dumps(
                updates["sensors_to_show_as_kpis"]
            )
        for key, val in updates.items():
            if type(val) not in (int, float, str, bytes, bytearray):
                raise ContentTypeError(
                    f"Value for {key} is not allowed (needs to be int, float, str, byte or bytearray to be sent to API)"
                )
        updated_asset, status = await self.request(
            uri=uri, json_payload=updates, method="PATCH"
        )
        check_for_status(status, 200)
        if not isinstance(updated_asset, dict):
            raise ContentTypeError(
                f"Expected an asset dictionary, but got {type(updated_asset)}",
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of update_asset() will change in a future version. "
                "JSON fields (attributes) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            _parse_asset_json_fields(updated_asset)

        return updated_asset

    async def get_asset_attribute_namespace(
        self, asset_id: int, namespace: str
    ) -> AttributeNamespace:
        """Read the attributes an asset keeps under one namespace, such as ``s2``, with their ``ETag``.

        A namespace is a key in the asset's attributes,
        under which one connector or client keeps its own settings as a dictionary.
        To change them, pass the changed values and this ``ETag`` to :meth:`update_asset_attribute_namespace`,
        or let :meth:`modify_asset_attribute_namespace` read, change and write them.

        :param asset_id:  ID of the asset.
        :param namespace: key in the asset's attributes.
        :returns:         the namespace's dictionary (empty if the asset has none),
                          and its ``ETag`` (``None`` from a server that sends none).
        :raises ContentTypeError: when the namespace holds something other than a dictionary.
        """
        return await self._read_namespace("asset", asset_id, namespace)

    async def update_asset_attribute_namespace(
        self,
        asset_id: int,
        namespace: str,
        values: dict,
        etag: str | None,
    ) -> AttributeNamespace:
        """Replace what an asset keeps under one attribute namespace, unless another client changed it since it was read.

        Pass the ``etag`` that :meth:`get_asset_attribute_namespace` returned with the values this change is based on.
        It is sent in an ``If-Match`` header,
        so the server refuses the write with 412 (Precondition Failed) if another client changed the namespace after that read.
        This then raises a :class:`~flexmeasures_client.exceptions.StaleETagError`, without writing anything and without trying again:
        read the namespace again and redo the change, or use :meth:`modify_asset_attribute_namespace`, which does that.
        With ``etag=None``, the write is unconditional, and can undo a change another client made in between.

        From FlexMeasures 1.3 on, only the namespace is written (``?namespace=``), so the server keeps every other attribute and field,
        and the ``ETag`` is of the namespace alone, so a change to another namespace does not count.
        An older server gets the whole attributes: they are read again just before writing, and only this namespace is replaced in them.
        Such a server sends no ``ETag``, so there the read-modify-write is not protected:
        a change that another client makes to the namespace between the caller's read and this write is lost.

        :param asset_id:  ID of the asset.
        :param namespace: key in the asset's attributes, such as ``s2``.
        :param values:    the namespace's new dictionary, which replaces the old one as a whole.
        :param etag:      the ``ETag`` read with the values this change is based on, or ``None`` to write unconditionally.
        :returns:         the namespace's new dictionary, as the server stored it,
                          and its new ``ETag``, for a next update.
        :raises StaleETagError: when the server refused the write with 412, as the namespace changed since ``etag`` was read.
        """
        return await self._update_namespace("asset", asset_id, namespace, values, etag)

    async def modify_asset_attribute_namespace(
        self,
        asset_id: int,
        namespace: str,
        fn: Callable[[dict], dict],
        max_tries: int = ATTRIBUTE_UPDATE_MAX_ATTEMPTS,
    ) -> AttributeNamespace:
        """Change what an asset keeps under one attribute namespace with ``fn``, keeping what other clients change meanwhile.

        Reads the namespace with its ``ETag``, applies ``fn`` to its values, and writes the result with that ``ETag``.
        When the server refuses the write with 412 (Precondition Failed), as another client changed the namespace in between,
        the namespace is read again and ``fn`` is applied to what it holds now, so that both changes are kept,
        up to ``max_tries`` times in all.
        So ``fn`` may be called more than once, and should derive the new values from the ones it gets only.

        On a server older than FlexMeasures 1.3, which sends no ``ETag``, the write is not conditional,
        and a change another client makes in between can be lost (see :meth:`update_asset_attribute_namespace`).

        :param asset_id:  ID of the asset.
        :param namespace: key in the asset's attributes, such as ``s2``.
        :param fn:        takes a copy of the namespace's dictionary (empty if the asset has none) and returns the new one.
        :param max_tries: how often to read, apply ``fn`` and write before giving up.
        :returns:         the namespace's new dictionary, as the server stored it, and its new ``ETag``.
        :raises ConcurrentUpdateError: when each of the ``max_tries`` writes was refused with 412.
        """
        return await self._modify_namespace("asset", asset_id, namespace, fn, max_tries)

    async def delete_asset(self, asset_id: int, confirm_first: bool = True):
        """Deletes an asset and its sensors & data.

        This function raises a ValueError when an unhandled status code is returned.
        """
        if confirm_first is True:
            answer = input(
                f"Delete asset {asset_id} and all its sensors and data? [yN]"
            )
            if answer.lower() not in ["y", "yes"]:
                print("Aborting ...")
                return
        uri = f"assets/{asset_id}"
        _, status = await self.request(uri=uri, method="DELETE")
        check_for_status(status, 204)

    async def update_sensor(
        self, sensor_id: int, updates: dict, parse_json_fields: bool | None = None
    ) -> dict:
        """Patch a sensor.

        :param sensor_id:         ID of the sensor to update.
        :param updates:           Dictionary with the fields to update.
        :param parse_json_fields: If True, parse JSON string fields (attributes) into Python dicts.
                                  If False, leave them as JSON strings for backward compatibility.
                                  If None (default), uses old behavior (no parsing) with a deprecation warning.
                                  Default will change to True in a future version.
        :returns: sensor as dictionary, for example:
                {
                    'attributes': '{}',
                    'entity_address': 'ea1.2023-09.localhost:fm1.35',
                    'event_resolution': 'PT5M',
                    'generic_asset_id': 24,
                    'id': 35,
                    'name': 'availability',
                    'timezone': 'Europe/Amsterdam',
                    'unit': '%'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        uri = f"sensors/{sensor_id}"
        updates = updates.copy()
        if "attributes" in updates:
            updates["attributes"] = json.dumps(updates["attributes"])
        updated_sensor, status = await self.request(
            uri=uri, json_payload=updates, method="PATCH"
        )
        # Raise ValueError
        check_for_status(status, 200)
        if not isinstance(updated_sensor, dict):
            raise ContentTypeError(
                f"Expected a sensor dictionary, but got {type(updated_sensor)}",
            )

        if parse_json_fields is None:
            warnings.warn(
                "The default behavior of update_sensor() will change in a future version. "
                "JSON fields (attributes) will be automatically parsed into Python dicts. "
                "To opt into the new behavior now, pass parse_json_fields=True. "
                "To silence this warning and keep the old behavior, pass parse_json_fields=False explicitly.",
                FutureWarning,
                stacklevel=2,
            )
            parse_json_fields = False

        if parse_json_fields:
            _parse_sensor_json_fields(updated_sensor)

        return updated_sensor

    async def get_sensor_attribute_namespace(
        self, sensor_id: int, namespace: str
    ) -> AttributeNamespace:
        """Read the attributes a sensor keeps under one namespace, such as ``s2``, with their ``ETag``.

        See :meth:`get_asset_attribute_namespace`.

        :param sensor_id: ID of the sensor.
        :param namespace: key in the sensor's attributes.
        :returns:         the namespace's dictionary (empty if the sensor has none),
                          and its ``ETag`` (``None`` from a server that sends none).
        :raises ContentTypeError: when the namespace holds something other than a dictionary.
        """
        return await self._read_namespace("sensor", sensor_id, namespace)

    async def update_sensor_attribute_namespace(
        self,
        sensor_id: int,
        namespace: str,
        values: dict,
        etag: str | None,
    ) -> AttributeNamespace:
        """Replace what a sensor keeps under one attribute namespace, unless another client changed it since it was read.

        The write is conditional on ``etag`` and is not tried again after a 412,
        as described for :meth:`update_asset_attribute_namespace`
        (also: on a server older than FlexMeasures 1.3, the read-modify-write is not protected).

        :param sensor_id: ID of the sensor.
        :param namespace: key in the sensor's attributes, such as ``s2``.
        :param values:    the namespace's new dictionary, which replaces the old one as a whole.
        :param etag:      the ``ETag`` read with the values this change is based on, or ``None`` to write unconditionally.
        :returns:         the namespace's new dictionary, as the server stored it,
                          and its new ``ETag``, for a next update.
        :raises StaleETagError: when the server refused the write with 412, as the namespace changed since ``etag`` was read.
        """
        return await self._update_namespace(
            "sensor", sensor_id, namespace, values, etag
        )

    async def modify_sensor_attribute_namespace(
        self,
        sensor_id: int,
        namespace: str,
        fn: Callable[[dict], dict],
        max_tries: int = ATTRIBUTE_UPDATE_MAX_ATTEMPTS,
    ) -> AttributeNamespace:
        """Change what a sensor keeps under one attribute namespace with ``fn``, keeping what other clients change meanwhile.

        See :meth:`modify_asset_attribute_namespace`.

        :param sensor_id: ID of the sensor.
        :param namespace: key in the sensor's attributes, such as ``s2``.
        :param fn:        takes a copy of the namespace's dictionary (empty if the sensor has none) and returns the new one.
        :param max_tries: how often to read, apply ``fn`` and write before giving up.
        :returns:         the namespace's new dictionary, as the server stored it, and its new ``ETag``.
        :raises ConcurrentUpdateError: when each of the ``max_tries`` writes was refused with 412.
        """
        return await self._modify_namespace(
            "sensor", sensor_id, namespace, fn, max_tries
        )

    async def _read_namespace(
        self, entity: str, entity_id: int, namespace: str
    ) -> AttributeNamespace:
        """Read one attribute namespace of an asset or sensor, with the ``ETag`` to send back when writing it, if any.

        From FlexMeasures 1.3 on, only the namespace is read (``?namespace=``), and the ``ETag`` is of the namespace alone;
        from an older server, the whole asset or sensor is read, and its ``ETag`` (if it sends one) is of the whole.
        A server that has ``?namespace=`` sends an ``ETag`` with every namespace it serves.
        One that reports 1.3 or newer but answers without an ``ETag`` has ignored the parameter and served the whole asset or sensor,
        so this client then reads and writes the whole attributes, as with an older server.

        :param entity:    ``asset`` or ``sensor``.
        :param entity_id: its ID.
        :param namespace: key in its attributes.
        :returns:         a copy of the namespace's dictionary (empty if there is none), and the ``ETag`` (``None`` from a server that sends none).
        :raises ContentTypeError: when the namespace holds something other than a dictionary.
        """
        owner = f"{entity} {entity_id}"
        if self._namespace_param is not False and await self.server_version_at_least(
            ATTRIBUTE_NAMESPACE_MIN_SERVER_VERSION
        ):
            body, status, headers = await self.request_with_headers(
                uri=f"{entity}s/{entity_id}",
                method="GET",
                params={"namespace": namespace},
            )
            check_for_status(status, 200)
            etag = headers.get("ETag")
            if etag is not None:
                self._namespace_param = True
                return AttributeNamespace(
                    _namespace_values({namespace: body}, namespace, owner), etag
                )
            self._namespace_param = False
            self.logger.warning(
                f"The server reports version {self.server_version}, but answered ?namespace={namespace} for {owner} without an ETag, "
                "so it does not serve attribute namespaces on their own: reading and writing the whole attributes instead."
            )
        attributes, etag = await self._read_attributes(entity, entity_id)
        return AttributeNamespace(_namespace_values(attributes, namespace, owner), etag)

    async def _update_namespace(
        self,
        entity: str,
        entity_id: int,
        namespace: str,
        values: dict,
        etag: str | None,
    ) -> AttributeNamespace:
        """Replace one attribute namespace of an asset or sensor, with ``If-Match`` and the caller's ``ETag``, and without trying again.

        From FlexMeasures 1.3 on, the namespace is written on its own (``?namespace=``).
        An older server gets the whole attributes, read again just before writing, with only this namespace replaced;
        that read-modify-write is not protected unless the caller has an ``ETag`` from that server.

        :param entity:    ``asset`` or ``sensor``.
        :param entity_id: its ID.
        :param namespace: key in its attributes.
        :param values:    the namespace's new dictionary.
        :param etag:      the caller's ``ETag``, or ``None`` to write unconditionally.
        :returns:         the namespace's new dictionary, as the server stored it, and its new ``ETag``.
        :raises StaleETagError: when the server refused the write with 412.
        """
        _check_namespace_values(namespace, values)
        owner = f"{entity} {entity_id}"
        namespace_endpoint = await self.server_version_at_least(
            ATTRIBUTE_NAMESPACE_MIN_SERVER_VERSION
        )
        if namespace_endpoint and self._namespace_param is None and etag is None:
            # Only a server with ?namespace= sends an ETag (both came with FlexMeasures #3053).
            # Without one, find out whether the server takes ?namespace=, before sending it the namespace's values as if they were fields.
            await self._read_namespace(entity, entity_id, namespace)
        namespace_endpoint = namespace_endpoint and self._namespace_param is not False
        if namespace_endpoint:
            json_payload, params = values, {"namespace": namespace}
        else:
            # The whole attributes are written, so read them again, to keep the other keys as they are now.
            attributes, _ = await self._read_attributes(entity, entity_id)
            attributes[namespace] = values
            json_payload, params = {"attributes": json.dumps(attributes)}, None
        body, status, headers = await self.request_with_headers(
            uri=f"{entity}s/{entity_id}",
            json_payload=json_payload,
            method="PATCH",
            params=params,
            extra_headers=_if_match(etag),
            pass_through_statuses=frozenset({412}),
        )
        if status == 412:
            raise StaleETagError(
                f"The {namespace!r} attributes of {owner} changed since they were read, so the server refused to overwrite them (HTTP 412 Precondition Failed). "
                "Read them again and redo the change."
            )
        check_for_status(status, 200)
        if namespace_endpoint:
            return AttributeNamespace(
                _namespace_values({namespace: body}, namespace, owner),
                headers.get("ETag"),
            )
        if not isinstance(body, dict):
            raise ContentTypeError(f"Expected a dict for {owner}, but got {type(body)}")
        _parse_json_field(body, "attributes")
        return AttributeNamespace(
            _namespace_values(body.get("attributes") or {}, namespace, owner),
            headers.get("ETag"),
        )

    async def _modify_namespace(
        self,
        entity: str,
        entity_id: int,
        namespace: str,
        fn: Callable[[dict], dict],
        max_tries: int = ATTRIBUTE_UPDATE_MAX_ATTEMPTS,
    ) -> AttributeNamespace:
        """Read one attribute namespace with its ``ETag``, apply ``fn`` and write the result with that ``ETag``, again after each 412.

        :param entity:    ``asset`` or ``sensor``.
        :param entity_id: its ID.
        :param namespace: key in its attributes.
        :param fn:        takes the namespace's dictionary and returns the new one.
        :param max_tries: how often to read, apply ``fn`` and write before giving up.
        :returns:         the namespace's new dictionary, as the server stored it, and its new ``ETag``.
        :raises ConcurrentUpdateError: when each of the ``max_tries`` writes was refused with 412.
        """
        if max_tries < 1:
            raise ValueError("max_tries must be at least 1.")
        stale: StaleETagError | None = None
        for attempt in range(1, max_tries + 1):
            current = await self._read_namespace(entity, entity_id, namespace)
            try:
                return await self._update_namespace(
                    entity, entity_id, namespace, fn(current.values), current.etag
                )
            except StaleETagError as exception:
                stale = exception
                self.logger.debug(
                    f"The {namespace!r} attributes of {entity} {entity_id} changed since they were read (try {attempt} of {max_tries}); reading them again."
                )
        raise ConcurrentUpdateError(
            f"Could not update the {namespace!r} attributes of {entity} {entity_id}: "
            f"they changed between reading and writing in each of {max_tries} tries (HTTP 412 Precondition Failed)."
        ) from stale

    async def _read_attributes(
        self, entity: str, entity_id: int, unreadable_as_empty: bool = False
    ) -> tuple[dict, str | None]:
        """Read the attributes of an asset or sensor, with the ``ETag`` the server tagged them with, if any.

        :param entity:              ``asset`` or ``sensor``.
        :param entity_id:           its ID.
        :param unreadable_as_empty: whether attributes that are not valid JSON count as empty, instead of raising a ContentTypeError.
        :returns:                   its attributes, and the ``ETag`` (``None`` from a server that sends none).
        """
        body, status, headers = await self.request_with_headers(
            uri=f"{entity}s/{entity_id}", method="GET"
        )
        check_for_status(status, 200)
        if not isinstance(body, dict):
            raise ContentTypeError(
                f"Expected a dict for {entity} {entity_id}, but got {type(body)}"
            )
        attributes = body.get("attributes") or {}
        if isinstance(attributes, str):
            try:
                attributes = json.loads(attributes)
            except json.JSONDecodeError as exception:
                if unreadable_as_empty:
                    return {}, headers.get("ETag")
                # Writing back without the attributes that could not be read would lose them.
                raise ContentTypeError(
                    f"The attributes of {entity} {entity_id} are not valid JSON: {exception}"
                ) from exception
        if not isinstance(attributes, dict):
            raise ContentTypeError(
                f"Expected the attributes of {entity} {entity_id} to be a dict, but got {type(attributes)}"
            )
        return attributes, headers.get("ETag")

    async def _write_attribute(
        self,
        entity: str,
        entity_id: int,
        key: str,
        value: Any,
        max_attempts: int = ATTRIBUTE_UPDATE_MAX_ATTEMPTS,
        unreadable_as_empty: bool = False,
    ) -> dict:
        """Set one key in the attributes of an asset or sensor, re-reading them first and keeping the other keys.

        With an ``ETag`` from the read, the write is conditional (``If-Match``), and retried after a 412.

        :param entity:                 ``asset`` or ``sensor``.
        :param entity_id:              its ID.
        :param key:                    the attribute to set.
        :param value:                  its new value.
        :param max_attempts:           how often to read and write before giving up.
        :param unreadable_as_empty:    whether attributes that are not valid JSON count as empty (and are overwritten), instead of raising a ContentTypeError.
        :returns:                      the updated asset or sensor, with its JSON fields parsed.
        :raises ConcurrentUpdateError: when every attempt was refused with 412.
        """
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        for attempt in range(1, max_attempts + 1):
            attributes, etag = await self._read_attributes(
                entity, entity_id, unreadable_as_empty
            )
            attributes[key] = value
            body, status, _ = await self.request_with_headers(
                uri=f"{entity}s/{entity_id}",
                json_payload={"attributes": json.dumps(attributes)},
                method="PATCH",
                extra_headers=_if_match(etag),
                pass_through_statuses=frozenset({412}),
            )
            if status == 412:
                self.logger.debug(
                    f"The attributes of {entity} {entity_id} changed since they were read (attempt {attempt} of {max_attempts}); reading them again."
                )
                continue
            check_for_status(status, 200)
            if not isinstance(body, dict):
                raise ContentTypeError(
                    f"Expected a dict for {entity} {entity_id}, but got {type(body)}"
                )
            if entity == "asset":
                _parse_asset_json_fields(body)
            else:
                _parse_sensor_json_fields(body)
            return body
        raise ConcurrentUpdateError(
            f"Could not update the {key!r} attribute of {entity} {entity_id}: "
            f"its attributes changed between reading and writing in each of {max_attempts} attempts (HTTP 412 Precondition Failed)."
        )

    async def delete_sensor(self, sensor_id: int, confirm_first: bool = True):
        """Deletes a sensor and its data.

        This function raises a ValueError when an unhandled status code is returned.
        """
        if confirm_first is True:
            answer = input(f"Delete sensor {sensor_id} and all its data? [yN] ")
            if answer.lower() not in ["y", "yes"]:
                print("Aborting ...")
                return
        uri = f"sensors/{sensor_id}"
        _, status = await self.request(uri=uri, method="DELETE")
        check_for_status(status, 204)

    async def delete_sensor_data(
        self,
        sensor_id: int,
        confirm_first: bool = True,
        source: int | None = None,
        start: str | datetime | None = None,
        until: str | datetime | None = None,
    ) -> None:
        """Delete sensor data while preserving the sensor itself.

        Optionally limit deletion to one source and/or an event-time range.
        """
        if confirm_first:
            deletion_scope = (
                "all data"
                if source is None and start is None and until is None
                else "matching data"
            )
            answer = input(
                f"Permanently delete {deletion_scope} from sensor "
                f"{sensor_id}? [y/N] "
            )
            if answer.lower() not in ["y", "yes"]:
                print("Aborting ...")
                return
        json_payload = {}
        if source is not None:
            json_payload["source"] = source
        if start is not None:
            json_payload["start"] = pd.Timestamp(start).isoformat()
        if until is not None:
            json_payload["until"] = pd.Timestamp(until).isoformat()

        _, status = await self.request(
            uri=f"sensors/{sensor_id}/data",
            json_payload=json_payload,
            method="DELETE",
            minimum_server_version="0.33.0",
            minimum_server_version_msg=(
                "Deleting sensor data without deleting the sensor requires "
                "FlexMeasures server v0.33.0 or above."
            ),
        )
        check_for_status(status, 204)

    async def delete_sensor_annotations(
        self,
        sensor_id: int,
        confirm_first: bool = True,
    ) -> None:
        """Remove all annotations from a sensor while preserving the sensor.

        Shared annotations remain registered on other sensors, assets or accounts.
        The server deletes an annotation itself once its last link is removed.
        Requires FlexMeasures v1.1.0 or above.
        """
        if confirm_first:
            answer = input(
                f"Permanently remove all annotations from sensor {sensor_id}? [y/N] "
            )
            if answer.lower() not in ["y", "yes"]:
                print("Aborting ...")
                return
        _, status = await self.request(
            uri=f"sensors/{sensor_id}/annotations",
            json_payload={},
            method="DELETE",
            minimum_server_version="1.1.0",
            minimum_server_version_msg=(
                "Deleting sensor annotations requires FlexMeasures server v1.1.0 or above."
            ),
        )
        check_for_status(status, 200)

    async def trigger_schedule(
        self,
        start: str | datetime,
        duration: str | timedelta,
        flex_model: dict | list[dict] | None = None,
        flex_context: dict | None = None,
        sensor_id: int | None = None,
        asset_id: int | None = None,
        prior: datetime | None = None,
        scheduler: str | None = None,
    ) -> str:
        if (sensor_id is None) == (asset_id is None):
            raise ValueError("Pass either a sensor_id or an asset_id.")
        message = {
            "start": pd.Timestamp(
                start
            ).isoformat(),  # for example: 2021-10-13T00:00+02:00
            "duration": pd.Timedelta(duration).isoformat(),
        }
        if flex_model is not None:
            message["flex-model"] = flex_model
        if flex_context is not None:
            message["flex-context"] = flex_context

        force_new_job_creation_requested = False
        if prior is not None:
            message["prior"] = pd.Timestamp(prior).isoformat()
            force_new_job_creation_requested = True

        # For a sensor_id, try to resolve to the sensor's asset_id so we can use
        # the asset scheduling endpoint (preferred over the sensor endpoint).
        # Fall back to the sensor endpoint only when the server is known to be
        # older than v0.27.0, which is when the asset endpoint was introduced,
        # or in case we need to force a new job creation, when the server is older than v0.33.0,
        # which is when the asset endpoint started to support that field.
        use_sensor_endpoint = False
        if sensor_id is not None:
            if self.server_version is not None and (
                not _server_version_at_least(self.server_version, "0.27.0")
                or (
                    not _server_version_at_least(self.server_version, "0.33.0")
                    and force_new_job_creation_requested
                )
            ):
                use_sensor_endpoint = True
            else:
                # Look up asset_id from sensor (cached after first lookup)
                if sensor_id not in self._sensor_asset_id_cache:
                    sensor = await self.get_sensor(
                        sensor_id=sensor_id, parse_json_fields=False
                    )
                    self._sensor_asset_id_cache[sensor_id] = sensor["generic_asset_id"]
                asset_id = self._sensor_asset_id_cache[sensor_id]

                # Move sensor ID into the flex-model
                if flex_model is None:
                    message["flex-model"] = [{"sensor": sensor_id}]
                elif isinstance(flex_model, dict) and "sensor" not in flex_model:
                    message["flex-model"] = [{**flex_model, **{"sensor": sensor_id}}]

        if scheduler is not None:
            if asset_id is None:
                raise ValueError(
                    "Pass an asset_id instead of a sensor_id if selecting a custom scheduler."
                )
            # The scheduler can currently not be set in the trigger message itself
            # message["scheduler"] = scheduler
            # Instead, we patch the custom-scheduler attribute of the asset,
            # leaving its other attributes as they are, also when another client changes them meanwhile.
            # Attributes that are not valid JSON are overwritten rather than refused, as they always were here.
            await self._write_attribute(
                "asset",
                asset_id,
                "custom-scheduler",
                scheduler,
                unreadable_as_empty=True,
            )

        if force_new_job_creation_requested:
            if use_sensor_endpoint and not _server_version_at_least(
                self.server_version, "0.33.0"
            ):
                message["force_new_job_creation"] = True
            else:
                message["force-new-job-creation"] = True

        if use_sensor_endpoint:
            response, status = await self.request(
                uri=f"sensors/{sensor_id}/schedules/trigger",
                json_payload=message,
            )
        else:
            response, status = await self.request(
                uri=f"assets/{asset_id}/schedules/trigger",
                json_payload=message,
                minimum_server_version="v0.27.0",
            )
        # 202 is the standard answer here since FlexMeasures 1.0.0, and 200 is what a host serving
        # legacy job responses answers, so neither is a surprise. The line below already reads the
        # job out of a 202, which is what makes logging it as unexpected wrong rather than merely noisy.
        check_for_status(status, (200, 202))

        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a dictionary, but got {type(response)}",
            )

        schedule_id = response.get("job") or response.get("schedule")
        if not isinstance(schedule_id, str):
            raise ContentTypeError(
                f"Expected a schedule job ID, but got {type(schedule_id)}",
            )
        self._trigger_times.append(time.monotonic())
        self.logger.info(f"Schedule triggered successfully. Schedule ID: {schedule_id}")
        return schedule_id

    async def trigger_forecast(
        self,
        sensor_id: int,
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        duration: str | timedelta | None = None,
        train_start: str | datetime | None = None,
        train_period: str | timedelta | None = None,
        max_training_period: str | timedelta | None = None,
        retrain_frequency: str | timedelta | None = None,
        future_regressors: list[int] | None = None,
        past_regressors: list[int] | None = None,
        regressors: list[int] | None = None,
        max_forecast_horizon: str | timedelta | None = None,
        forecast_frequency: str | timedelta | None = None,
        probabilistic: bool | None = None,
    ) -> str:
        """Trigger a forecasting job for the given sensor.

        :param sensor_id: ID of the sensor to forecast.
        :param start: Start date for predictions (ISO 8601 datetime string or datetime).
        :param end: End date of the forecast period (ISO 8601 datetime string or datetime).
        :param duration: Duration of the forecast period (ISO 8601 duration or timedelta).
                         Provide at most two of start, end, and duration.
        :param train_start: Start date of historical training data.
        :param train_period: Duration of the training period (min 2 days).
        :param max_training_period: Maximum duration of the training period. Defaults to 1 year.
        :param retrain_frequency: How often to retrain (ISO 8601 duration or timedelta).
        :param future_regressors: List of sensor IDs used only as future regressors.
        :param past_regressors: List of sensor IDs used only as past regressors.
        :param regressors: List of sensor IDs used as both past and future regressors.
        :param max_forecast_horizon: Maximum forecast horizon (ISO 8601 duration or timedelta).
        :param forecast_frequency: How often to recompute forecasts (ISO 8601 duration or timedelta).
        :param probabilistic: If True, enable probabilistic forecasting.

        :returns: Forecast job UUID (string).

        This function raises a ValueError when an unhandled status code is returned.
        """
        json_payload: dict[str, Any] = {}

        if start is not None:
            json_payload["start"] = pd.Timestamp(start).isoformat()
        if end is not None:
            json_payload["end"] = pd.Timestamp(end).isoformat()
        if duration is not None:
            json_payload["duration"] = pd.Timedelta(duration).isoformat()
        if max_forecast_horizon is not None:
            json_payload["max-forecast-horizon"] = pd.Timedelta(
                max_forecast_horizon
            ).isoformat()
        if forecast_frequency is not None:
            json_payload["forecast-frequency"] = pd.Timedelta(
                forecast_frequency
            ).isoformat()
        if probabilistic is not None:
            json_payload["probabilistic"] = probabilistic

        # Build config sub-dict for training and regressor parameters
        config: dict[str, Any] = {}
        if train_start is not None:
            config["train-start"] = pd.Timestamp(train_start).isoformat()
        if train_period is not None:
            config["train-period"] = pd.Timedelta(train_period).isoformat()
        if max_training_period is not None:
            config["max-training-period"] = pd.Timedelta(
                max_training_period
            ).isoformat()
        if retrain_frequency is not None:
            config["retrain-frequency"] = pd.Timedelta(retrain_frequency).isoformat()
        if future_regressors is not None:
            config["future-regressors"] = future_regressors
        if past_regressors is not None:
            config["past-regressors"] = past_regressors
        if regressors is not None:
            config["regressors"] = regressors
        if config:
            json_payload["config"] = config

        forecast_id = await self._post_forecast_trigger(sensor_id, json_payload)
        assert forecast_id is not None  # only a status passed through gives None
        return forecast_id

    async def _post_forecast_trigger(
        self,
        sensor_id: int,
        json_payload: dict[str, Any],
        pass_through_statuses: frozenset[int] = frozenset(),
    ) -> str | None:
        """Post a forecast trigger, and return the job's ID, or None if the server answered with one of ``pass_through_statuses``."""
        response, status = await self.request(
            uri=f"sensors/{sensor_id}/forecasts/trigger",
            json_payload=json_payload,
            method="POST",
            minimum_server_version="0.31.0",
            pass_through_statuses=pass_through_statuses,
        )
        if status in pass_through_statuses:
            return None
        check_for_status(status, 200)

        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a dictionary, but got {type(response)}",
            )

        forecast_id = response.get("job") or response.get("forecast")
        if not isinstance(forecast_id, str):
            raise ContentTypeError(
                f"Expected a forecast job ID, but got {type(forecast_id)}",
            )
        self._trigger_times.append(time.monotonic())
        self.logger.info(f"Forecast triggered successfully. Forecast ID: {forecast_id}")
        return forecast_id

    async def get_forecast(
        self,
        sensor_id: int,
        forecast_id: str,
    ) -> dict:
        """Get forecast with given ID.

        Polls the server until the forecasting job is complete and returns the result.

        :returns: forecast as dictionary, for example:
                {
                    'values': [1.2, 1.5, 1.4, 0.8],
                    'start': '2025-10-15T00:00:00+01:00',
                    'duration': 'PT4H',
                    'unit': 'kW'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        forecast, status = await self.request(
            uri=f"sensors/{sensor_id}/forecasts/{forecast_id}",
            method="GET",
            minimum_server_version="0.31.0",
        )
        check_for_status(status, 200)
        if not isinstance(forecast, dict):
            raise ContentTypeError(
                f"Expected a forecast dictionary, but got {type(forecast)}",
            )
        return forecast

    async def trigger_and_get_forecast(
        self,
        sensor_id: int,
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        duration: str | timedelta | None = None,
        train_start: str | datetime | None = None,
        train_period: str | timedelta | None = None,
        max_training_period: str | timedelta | None = None,
        retrain_frequency: str | timedelta | None = None,
        future_regressors: list[int] | None = None,
        past_regressors: list[int] | None = None,
        regressors: list[int] | None = None,
        max_forecast_horizon: str | timedelta | None = None,
        forecast_frequency: str | timedelta | None = None,
        probabilistic: bool | None = None,
        timeout: float | None = None,
        polling_interval: float | None = None,
        max_polling_interval: float | None = None,
    ) -> dict:
        """Trigger a forecasting job and then fetch the result.

        On FlexMeasures v0.33.0 and newer, wait for the forecasting job through
        the generic jobs endpoint before fetching its values. Older servers
        retain result-endpoint polling.

        :param timeout: total seconds to wait through the jobs endpoint.
                        Defaults to ``self.job_polling_timeout``.
        :param polling_interval: seconds before the first repeated status lookup.
                                 Defaults to ``self.job_polling_interval``.
        :param max_polling_interval: maximum delay between status lookups.
                                     Defaults to ``self.job_polling_max_interval``.

        :returns: forecast as dictionary, for example:
                {
                    'values': [1.2, 1.5, 1.4, 0.8],
                    'start': '2025-10-15T00:00:00+01:00',
                    'duration': 'PT4H',
                    'unit': 'kW'
                }

        This function raises a ValueError when an unhandled status code is returned.
        """
        forecast_id = await self.trigger_forecast(
            sensor_id=sensor_id,
            start=start,
            end=end,
            duration=duration,
            train_start=train_start,
            train_period=train_period,
            max_training_period=max_training_period,
            retrain_frequency=retrain_frequency,
            future_regressors=future_regressors,
            past_regressors=past_regressors,
            regressors=regressors,
            max_forecast_horizon=max_forecast_horizon,
            forecast_frequency=forecast_frequency,
            probabilistic=probabilistic,
        )
        if self._supports_job_status_api():
            await self.wait_for_job(
                job_id=forecast_id,
                timeout=timeout,
                polling_interval=polling_interval,
                max_polling_interval=max_polling_interval,
            )
        return await self.get_forecast(
            sensor_id=sensor_id,
            forecast_id=forecast_id,
        )

    async def get_job_status(self, job_id: str) -> dict:
        """Get the status of a background job.

        :param job_id: UUID of the job, as returned by a trigger endpoint.

        :returns: job status as a dictionary, for example:
                {
                    'status': 'FINISHED',
                    'message': 'Report job finished.',
                    'result': None,
                    'origin': 'flexmeasures:reporting',
                    'func-name': 'flexmeasures.data.services.reporting.run_report_job',
                    'enqueued-at': '2026-08-18T09:00:00+00:00',
                    'started-at': '2026-08-18T09:00:01+00:00',
                    'ended-at': '2026-08-18T09:00:04+00:00',
                    'exc-info': None,
                }

        The ``status`` field is one of QUEUED, STARTED, FINISHED, FAILED,
        DEFERRED, SCHEDULED, STOPPED or CANCELED.

        This method performs exactly one HTTP request. Pending (HTTP 202) and
        failed (HTTP 422) job responses are returned for the caller to inspect.

        This function raises a ValueError when an unhandled status code is returned.
        """
        response, status = await self.request(
            uri=f"jobs/{job_id}",
            method="GET",
            pass_through_statuses=frozenset({202, 422}),
        )
        if status not in {200, 202, 422}:
            raise ValueError(f"Request failed with status code {status}")

        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a dictionary, but got {type(response)}",
            )

        if not isinstance(response.get("status"), str):
            raise ContentTypeError(
                f"Expected a job status string, but got {type(response.get('status'))}",
            )
        return response

    async def refresh_forecasts(
        self,
        sensor_ids: list[int],
        horizon: str | timedelta = timedelta(hours=2),
        timeout: float = 60.0,
        budget: int = 10,
        budget_period: float = 300.0,
    ) -> dict[int, str]:
        """Forecast the given sensors afresh from now, and wait for the forecasts to be recorded, before a schedule is triggered.

        A schedule rests on the forecasts recorded for its inflexible sensors, such as a house's load,
        and a new plan made from the same forecasts is the same plan.
        Forecasting them again just before a trigger lets the plan take the latest measurements into account,
        so post those first, for example with :meth:`post_sensor_data`.
        The forecasts are recorded on the sensors as usual, under the forecaster's own source, so the plan stays traceable.

        This method is experimental: FlexMeasures may come to refresh the forecasts itself when a schedule is triggered,
        so its parameters and its use may still change in a minor release, without a deprecation period.

        A refresh never holds a schedule back for long, and never fails it.
        A server limits how many triggers an account may make, schedules and forecasts together (FlexMeasures: 10 per 5 minutes by default),
        so the refresh keeps a budget of the triggers this client object made (not those of other clients on the same account, so lower ``budget`` to leave room for them), and leaves one of them for the schedule that follows:
        a sensor whose forecast would use that one is skipped, as is one the server refuses for its limit (rather than retried until it clears).
        A forecast that fails is reported and left, and whatever is not done within ``timeout`` (triggers and waits together) is reported as timed out.
        Trigger the schedule afterwards in any case, for example with :meth:`trigger_and_get_schedule`.

        Do not refresh sensors whose measurements depend on their own forecasts,
        such as a simulated panel that follows the latest forecast of its production; that would feed the forecast back into itself.

        :param sensor_ids:    The sensors to forecast, normally the inflexible sensors in the flex-context.
        :param horizon:       How far ahead to forecast, from now.
        :param timeout:       Seconds for the whole refresh: triggering all forecasts and waiting for them.
        :param budget:        How many triggers, schedules and forecasts together, this client may make within ``budget_period``;
                              set it to the server's trigger limit. One of them is kept for the schedule that follows.
        :param budget_period: The period of the budget, in seconds.
        :returns:             Per sensor, ``"refreshed"``, ``"skipped: budget"``, ``"skipped: server limit"``,
                              ``"failed: <reason>"`` or ``"timed out"``.
        """
        outcomes: dict[int, str] = {}
        started = time.monotonic()
        deadline = started + timeout
        self._trigger_times[:] = [
            t for t in self._trigger_times if started - t < budget_period
        ]
        payload = {"duration": pd.Timedelta(horizon).isoformat()}
        server_limit = False
        jobs: dict[int, str] = {}
        for sensor_id in sensor_ids:
            remaining = deadline - time.monotonic()
            if server_limit:
                outcomes[sensor_id] = "skipped: server limit"
            elif len(self._trigger_times) >= budget - 1:
                outcomes[sensor_id] = "skipped: budget"
            elif remaining <= 0:
                outcomes[sensor_id] = "timed out"
            else:
                try:
                    async with async_timeout.timeout(remaining):
                        job_id = await self._post_forecast_trigger(
                            sensor_id, payload, pass_through_statuses=frozenset({429})
                        )
                except asyncio.TimeoutError:
                    outcomes[sensor_id] = "timed out"
                except Exception as error:  # a refresh never fails the schedule
                    outcomes[sensor_id] = f"failed: {error}"
                else:
                    if job_id is None:
                        server_limit = True
                        outcomes[sensor_id] = "skipped: server limit"
                    else:
                        jobs[sensor_id] = job_id

        async def wait(sensor_id: int, job_id: str) -> None:
            try:
                if self._supports_job_status_api():
                    await self.wait_for_job(
                        job_id=job_id, timeout=max(deadline - time.monotonic(), 0)
                    )
                else:
                    await self.get_forecast(sensor_id=sensor_id, forecast_id=job_id)
                outcomes[sensor_id] = "refreshed"
            except (JobTimeoutError, asyncio.TimeoutError):
                outcomes[sensor_id] = "timed out"
            except Exception as error:  # a refresh never fails the schedule
                outcomes[sensor_id] = f"failed: {error}"

        waits = [
            asyncio.ensure_future(wait(sensor_id, job_id))
            for sensor_id, job_id in jobs.items()
        ]
        remaining = deadline - time.monotonic()
        if waits and remaining > 0:
            done, pending = await asyncio.wait(waits, timeout=remaining)
        else:
            pending = set(waits)
        for task in pending:
            task.cancel()
        for sensor_id in jobs:
            outcomes.setdefault(sensor_id, "timed out")
        self.logger.info(f"Forecasts refreshed before scheduling: {outcomes}")
        return {sensor_id: outcomes[sensor_id] for sensor_id in sensor_ids}

    async def wait_for_job(
        self,
        job_id: str,
        timeout: float | None = None,
        polling_interval: float | None = None,
        max_polling_interval: float | None = None,
    ) -> dict:
        """Poll a background job until it reaches a terminal state.

        Waits are backed off exponentially, from ``polling_interval`` up to
        ``max_polling_interval``, so that short jobs are picked up quickly
        without hammering the server on long ones.

        :param job_id: UUID of the job, as returned by a trigger endpoint.
        :param timeout: total number of seconds to wait for the job to finish.
                        Defaults to ``self.job_polling_timeout``.
        :param polling_interval: seconds to wait before a repeated status lookup.
                                 Defaults to ``self.job_polling_interval``.
        :param max_polling_interval: upper bound on the wait between polls.
                                     Defaults to ``self.job_polling_max_interval``.

        When ``job_status_notifier`` is configured, it is called immediately
        for the first pending status, whenever that status changes, every
        ``job_status_notification_interval`` seconds while it remains
        unchanged, and once when the job finishes.

        :returns: the final job status dictionary (see :func:`get_job_status`).

        :raises JobFailedError: if the job ended as FAILED, STOPPED or CANCELED.
        :raises JobTimeoutError: if the job did not finish within ``timeout``.
        """
        timeout = self.job_polling_timeout if timeout is None else timeout
        polling_interval = (
            self.job_polling_interval if polling_interval is None else polling_interval
        )
        max_polling_interval = (
            self.job_polling_max_interval
            if max_polling_interval is None
            else max_polling_interval
        )

        started_waiting_at = time.monotonic()
        deadline = started_waiting_at + timeout
        interval = polling_interval
        last_notified_at: float | None = None
        last_notified_status: str | None = None
        job = await self.get_job_status(job_id)
        while True:
            status = job["status"]
            now = time.monotonic()
            elapsed = now - started_waiting_at
            if status == JOB_STATUS_FINISHED:
                self.logger.info(f"Job {job_id} finished.")
                if (
                    self.job_status_notifier is not None
                    and last_notified_at is not None
                ):
                    self.job_status_notifier(
                        f"Job {job_id} finished after {elapsed:.0f} seconds."
                    )
                return job
            if status in JOB_STATUS_UNSUCCESSFUL:
                raise JobFailedError(_describe_failed_job(job_id, job))

            notification_due = (
                last_notified_at is None
                or status != last_notified_status
                or now - last_notified_at >= self.job_status_notification_interval
            )
            if self.job_status_notifier is not None and notification_due:
                queue = job.get("origin") or job.get("queue")
                if isinstance(queue, str):
                    queue = queue.rsplit(":", 1)[-1]
                queue_text = f" on the {queue} queue" if queue else ""
                if last_notified_at is None:
                    message = (
                        f"Job {job_id} is {status}{queue_text}; waiting up to "
                        f"{timeout:g} seconds."
                    )
                elif status != last_notified_status:
                    message = (
                        f"Job {job_id} changed to {status}{queue_text} after "
                        f"{elapsed:.0f} seconds."
                    )
                else:
                    message = (
                        f"Job {job_id} is still {status}{queue_text} after "
                        f"{elapsed:.0f} seconds."
                    )
                self.job_status_notifier(message)
                last_notified_at = now
                last_notified_status = status

            remaining = deadline - now
            if remaining <= 0:
                raise JobTimeoutError(
                    f"Job {job_id} did not finish within {timeout} seconds. "
                    f"Last known status: {status}."
                )
            self.logger.debug(
                f"Job {job_id} has status {status}. "
                f"Checking again in {interval} seconds..."
            )
            await asyncio.sleep(min(interval, remaining))
            interval = min(interval * 2, max_polling_interval)
            job = await self.get_job_status(job_id)

    @overload
    async def get_asset_jobs(
        self,
        asset_id: int,
        include_child_assets: bool | None = None,
        page: None = None,
        per_page: int | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> list[dict]: ...

    @overload
    async def get_asset_jobs(
        self,
        asset_id: int,
        include_child_assets: bool | None,
        page: int,
        per_page: int | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict: ...

    @overload
    async def get_asset_jobs(
        self,
        asset_id: int,
        include_child_assets: bool | None = None,
        *,
        page: int,
        per_page: int | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict: ...

    @overload
    async def get_asset_jobs(
        self,
        asset_id: int,
        include_child_assets: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> list[dict] | dict: ...

    async def get_asset_jobs(
        self,
        asset_id: int,
        include_child_assets: bool | None = None,
        page: int | None = None,
        per_page: int | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> list[dict] | dict:
        """List the background jobs related to an asset and its sensors.

        Jobs in Redis expire, so not all past jobs are listed.
        Only the optional query parameters that are given are sent to the server,
        so calling this method without optional parameters keeps working on older servers (from v0.26.0 on).
        Passing any optional query parameter requires FlexMeasures v1.1.0 or above.
        Note that on FlexMeasures v1.1.0 and up, ``include-child-assets`` defaults to ``true`` on the server,
        so an asset's job list includes the jobs of assets below it unless ``include_child_assets=False`` is passed.

        :param asset_id:             ID of the asset.
        :param include_child_assets: Whether to also list the jobs of assets below this one, at any depth.
                                     Requires FlexMeasures v1.1.0 or above.
        :param page:                 One-based page number.
                                     When given, the full paginated response dictionary is returned,
                                     including ``num-records`` and ``filtered-records``.
                                     Requires FlexMeasures v1.1.0 or above.
        :param per_page:             Number of jobs per page when ``page`` is given (server default: 10).
                                     Requires FlexMeasures v1.1.0 or above.
        :param sort_by:              Field to sort paginated jobs by (``"enqueued_at"`` or ``"queue"``).
                                     Requires FlexMeasures v1.1.0 or above.
        :param sort_dir:             Sort direction for paginated jobs (``"asc"`` or ``"desc"``).
                                     Requires FlexMeasures v1.1.0 or above.
        :returns:                    List of job dictionaries when ``page`` is not given,
                                     or the full response dictionary when ``page`` is given.
        :raises InsufficientServerVersionError: When any optional query parameter is passed to a server older than v1.1.0,
                                                or when a server older than v0.26.0 returns HTTP 404.
        :raises ContentTypeError:    When the server response does not contain a ``jobs`` list.
        :raises ConnectionError:     When the server returns HTTP 404 on a supported version,
                                     or another HTTP error without a JSON error message.
        :raises ValueError:          When the server rejects the request with an error message,
                                     or returns an unhandled status code.
        """
        params: dict[str, Any] = {}
        if include_child_assets is not None:
            params["include-child-assets"] = str(include_child_assets).lower()
        if page is not None:
            params["page"] = page
        if per_page is not None:
            params["per-page"] = per_page
        if sort_by is not None:
            params["sort-by"] = sort_by
        if sort_dir is not None:
            params["sort-dir"] = sort_dir

        if params and not await self.server_version_at_least(
            ASSET_JOBS_PARAMS_MIN_SERVER_VERSION
        ):
            raise InsufficientServerVersionError(
                "Query parameters on get_asset_jobs require a FlexMeasures server of "
                f"{ASSET_JOBS_PARAMS_MIN_SERVER_VERSION} or above. "
                f"Current server has version {self.server_version}."
            )

        response, status = await self.request(
            uri=f"assets/{asset_id}/jobs",
            method="GET",
            params=params or None,
            minimum_server_version=ASSET_JOBS_MIN_SERVER_VERSION,
        )
        check_for_status(status, 200)
        if not isinstance(response, dict) or not isinstance(response.get("jobs"), list):
            raise ContentTypeError(
                f"Expected a dictionary listing jobs, but got {type(response)}",
            )
        if response.get("redis-connection-err"):
            self.logger.warning(
                "Jobs of the asset could not be loaded: "
                f"{response['redis-connection-err']}"
            )
        if page is not None:
            return response
        return response["jobs"]

    async def trigger_report(
        self,
        asset_id: int,
        reporter: str,
        parameters: dict,
        config: dict | None = None,
    ) -> str:
        """Trigger a one-off reporting job for the given asset.

        The report runs on the server's ``reporting`` queue, so the server
        needs a worker listening on that queue:

            flexmeasures jobs run-worker --queue reporting

        The caller needs to be able to read every input and configuration
        sensor, and to record data on every output sensor. Each output sensor
        must belong to the given asset or one of its descendants.

        :param asset_id: ID of the asset to report on. Output sensors must sit
                         in this asset's subtree.
        :param reporter: name of the reporter class, e.g. "PandasReporter".
        :param parameters: reporter parameters, holding at least the ``input``
                           and ``output`` sensors and the ``start`` and ``end``
                           of the reporting period.
        :param config: reporter configuration. Defaults to an empty config.

        :returns: job UUID (string), to be passed to :func:`wait_for_job`.

        This function raises a ValueError when an unhandled status code is returned.
        """
        json_payload: dict[str, Any] = {
            "reporter": reporter,
            "parameters": parameters,
        }
        if config is not None:
            json_payload["config"] = config

        response, status = await self.request(
            uri=f"assets/{asset_id}/reports/trigger",
            json_payload=json_payload,
            method="POST",
            minimum_server_version=REPORT_TRIGGER_MIN_SERVER_VERSION,
            minimum_server_version_msg=(
                "Reports can only be triggered over the API from this version on. "
                "On older servers, use the `flexmeasures add report` CLI command."
            ),
        )
        check_for_status(status, 202)

        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a dictionary, but got {type(response)}",
            )

        if not isinstance(response.get("job"), str):
            raise ContentTypeError(
                f"Expected a job ID, but got {type(response.get('job'))}",
            )
        job_id = response["job"]
        self.logger.info(f"Report triggered successfully. Job ID: {job_id}")
        return job_id

    async def trigger_and_await_report(
        self,
        asset_id: int,
        reporter: str,
        parameters: dict,
        config: dict | None = None,
        timeout: float | None = None,
        polling_interval: float | None = None,
        max_polling_interval: float | None = None,
    ) -> dict:
        """Trigger a one-off reporting job and wait for it to finish.

        Reports write their result to their output sensors rather than
        returning it, so use :func:`get_sensor_data` to read the values back.

        :param timeout: total seconds to wait for the report job.
                        Defaults to ``self.job_polling_timeout``.
        :param polling_interval: seconds before a repeated status lookup.
                                 Defaults to ``self.job_polling_interval``.
        :param max_polling_interval: maximum delay between status lookups.
                                     Defaults to ``self.job_polling_max_interval``.

        :returns: the final job status dictionary (see :func:`get_job_status`).

        :raises JobFailedError: if the report job ended as FAILED, STOPPED or CANCELED.
        :raises JobTimeoutError: if the report job did not finish within ``timeout``.
        """
        job_id = await self.trigger_report(
            asset_id=asset_id,
            reporter=reporter,
            parameters=parameters,
            config=config,
        )
        return await self.wait_for_job(
            job_id=job_id,
            timeout=timeout,
            polling_interval=polling_interval,
            max_polling_interval=max_polling_interval,
        )

    async def _request_automations(
        self,
        uri: str,
        method: str,
        json_payload: dict | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict | list, int]:
        """Send a request to an automation endpoint, explaining a 404 response.

        A 404 means either that the server predates the automation endpoints,
        or that the asset or automation does not exist (an automation is only found under the asset it is defined on).
        Server versions are compared by release generation, so that release candidates of v1.1.0 are accepted.
        """
        response, status = await self.request(
            uri=uri,
            method=method,
            json_payload=json_payload,
            params=params,
            pass_through_statuses=frozenset({404}),
        )
        if status == 404:
            await self._resolve_server_version()
            if not _server_version_at_least(
                self.server_version, AUTOMATIONS_MIN_SERVER_VERSION
            ):
                raise InsufficientServerVersionError(
                    "Automations require a FlexMeasures server of "
                    f"{AUTOMATIONS_MIN_SERVER_VERSION} or above. Current server has version "
                    f"{self.server_version}."
                )
            message = (
                response.get("message") if isinstance(response, dict) else None
            ) or "Not found."
            raise ValueError(f"Request failed with status code 404: {message}")
        return response, status

    async def get_automations(
        self, asset_id: int, include_child_assets: bool = True
    ) -> list[dict]:
        """Get the automations defined on an asset.

        Automations are recurring forecasting, scheduling, reporting or plugin-defined tasks.

        :param asset_id: ID of the asset.
        :param include_child_assets: whether to also list the automations of the assets below it,
                                     at any depth, as far as you may read them.
                                     Each automation names the asset it is defined on, in ``asset`` and ``asset-name``.

        :returns: list of automations, for example:
                [
                    {
                        'id': 1,
                        'created-at': '2026-07-11T00:00:00+00:00',
                        'asset': 1,
                        'asset-name': 'Solar panels',
                        'type': 'forecasting',
                        'name': 'Day-ahead PV forecasts',
                        'cron': '0 6 * * *',
                        'timezone': 'Europe/Amsterdam',
                        'cursor': '2026-07-11T06:00:00+02:00',
                        'next-run': '2026-07-12T06:00:00+02:00',
                        'recurrence-description': 'At 06:00',
                        'schedule-revision': 1,
                        'active': True,
                        'job-stats': {'finished': 3},
                    }
                ]

        This function raises a ValueError when an unhandled status code is returned.
        """
        response, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations",
            method="GET",
            params={"include-child-assets": str(include_child_assets).lower()},
        )
        check_for_status(status, 200)
        if not isinstance(response, dict) or not isinstance(
            response.get("automations"), list
        ):
            raise ContentTypeError(
                f"Expected a dictionary listing automations, but got {type(response)}",
            )
        if response.get("redis-connection-err"):
            self.logger.warning(
                "Job statistics of the automations could not be loaded: "
                f"{response['redis-connection-err']}"
            )
        return response["automations"]

    async def get_automation(self, asset_id: int, automation_id: int) -> dict:
        """Get the details of one automation defined on an asset.

        Besides the fields listed by :func:`get_automations`, the details show the automation's ``parameters``,
        the data ``source`` it records under (including its ``config``),
        its ``input-sensors`` and ``output-sensors``, and statistics on its jobs (``job-stats``) and runs (``run-stats``).

        :param asset_id: ID of the asset the automation is defined on.
        :param automation_id: ID of the automation.

        This function raises a ValueError when an unhandled status code is returned,
        including when the asset has no automation with that ID.
        """
        response, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations/{automation_id}",
            method="GET",
        )
        check_for_status(status, 200)
        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected an automation dictionary, but got {type(response)}",
            )
        if response.get("redis-connection-err"):
            self.logger.warning(
                "Job statistics of the automation could not be loaded: "
                f"{response['redis-connection-err']}"
            )
        return response

    async def add_automation(
        self,
        asset_id: int,
        name: str,
        cron: str,
        automation_type: str = "forecasting",
        parameters: dict | None = None,
        timezone: str | None = None,
        active: bool = True,
        data_generator: str | None = None,
        config: dict | None = None,
        source: int | None = None,
    ) -> dict:
        """Create an automation on an asset.

        :param asset_id: ID of the asset to create the automation on.
        :param name: name of the automation (at most 80 characters).
        :param cron: cron expression of its recurrence, e.g. "0 6 * * *" for every day at 06:00.
        :param automation_type: "forecasting" (default), "scheduling", "reporting", or a type provided by a server plugin.
        :param parameters: parameters each run uses, validated by the server according to the automation type.
                           As an automation runs again and again, they cannot fix a moment in time:
                           use two of ``start-offset``, ``end-offset`` and ``duration`` instead of a ``start`` or ``end``.
        :param timezone: IANA timezone in which the cron expression is interpreted.
                         Defaults, on the server, to the asset's own timezone.
        :param active: whether the automation runs on its recurrence right away.
        :param data_generator: class of the data generator that computes the results, e.g. "TrainPredictPipeline".
        :param config: configuration stored on the data generator, as opposed to the parameters it runs with.
        :param source: ID of an existing data source to reuse, instead of a ``data_generator`` and ``config``.

        :returns: the automation as a dictionary, including any ``warnings`` the server gave.

        This function raises a ValueError when an unhandled status code is returned,
        including when the server rejects the automation, in which case the message says which part of the request was refused.
        """
        json_payload: dict[str, Any] = {
            "name": name,
            "cron": cron,
            "type": automation_type,
            "active": active,
        }
        if parameters is not None:
            json_payload["parameters"] = parameters
        if timezone is not None:
            json_payload["timezone"] = timezone
        if data_generator is not None:
            json_payload["data-generator"] = data_generator
        if config is not None:
            json_payload["config"] = config
        if source is not None:
            json_payload["source"] = source

        response, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations",
            method="POST",
            json_payload=json_payload,
        )
        check_for_status(status, 201)
        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected an automation dictionary, but got {type(response)}",
            )
        for warning in response.get("warnings") or []:
            self.logger.warning(f"Automation {response.get('id')}: {warning}")
        return response

    async def update_automation(
        self,
        asset_id: int,
        automation_id: int,
        updates: dict | None = None,
        **kwargs,
    ) -> dict:
        """Update an automation.

        Pass the fields to update as a dict, as keyword arguments, or both::

            await client.update_automation(1, 5, active=False)
            await client.update_automation(1, 5, {"cron": "0 7 * * *", "timezone": "Europe/Amsterdam"})

        FlexMeasures v1.1.0 accepts ``name``, ``cron``, ``timezone`` and ``active``;
        other fields of an automation cannot be updated, so create a new automation instead.
        Changing the recurrence or the timezone, or reactivating the automation, resets its cursor,
        so that runs from before the change are not caught up on.

        Field names are passed on without checking them, so that fields the server makes editable later need no client release.
        Keyword names are converted to the API's kebab-case (``depends_on`` becomes ``depends-on``), while dict keys are sent as given.

        :param asset_id: ID of the asset the automation is defined on.
        :param automation_id: ID of the automation.
        :param updates: dictionary with the fields to update.

        :returns: the updated automation as a dictionary.

        :raises ValueError: if no field is given, if a field is given both ways,
                            or when an unhandled status code is returned.
        """
        json_payload = merge_updates(updates, kwargs, kebab_case_keywords=True)
        response, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations/{automation_id}",
            method="PATCH",
            json_payload=json_payload,
        )
        check_for_status(status, 200)
        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected an automation dictionary, but got {type(response)}",
            )
        return response

    async def delete_automation(
        self, asset_id: int, automation_id: int, confirm_first: bool = True
    ):
        """Delete an automation. Any jobs it already queued are unaffected.

        This function raises a ValueError when an unhandled status code is returned.
        """
        if confirm_first is True:
            answer = input(
                f"Delete automation {automation_id} of asset {asset_id}? [yN]"
            )
            if answer.lower() not in ["y", "yes"]:
                print("Aborting ...")
                return
        _, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations/{automation_id}",
            method="DELETE",
        )
        check_for_status(status, 204)

    async def trigger_automation(self, asset_id: int, automation_id: int) -> dict:
        """Run an automation once now, in addition to its recurring runs.

        Inactive automations can be triggered too, which is how to try one out before activating it.
        An on-demand run leaves the automation's cursor where it was, so its recurring runs are unaffected.

        :param asset_id: ID of the asset the automation is defined on.
        :param automation_id: ID of the automation.

        :returns: the server's response, for example:
                {
                    'status': 'ACCEPTED',
                    'job': '364bfd06-c1fa-430b-8d25-8f5a547651fb',
                    'job-url': '/api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb',
                    'n-jobs': 2,
                    'message': 'Request has been accepted for processing.',
                }
                The ``job`` UUID can be passed to :func:`wait_for_job`.
                A run can queue more than one job, as ``n-jobs`` says.

        This function raises a ValueError when an unhandled status code is returned,
        including when the automation cannot run.
        """
        response, status = await self._request_automations(
            uri=f"assets/{asset_id}/automations/{automation_id}/trigger",
            method="POST",
        )
        check_for_status(status, 202)
        if not isinstance(response, dict):
            raise ContentTypeError(
                f"Expected a dictionary, but got {type(response)}",
            )
        if not isinstance(response.get("job"), str):
            raise ContentTypeError(
                f"Expected a job ID, but got {type(response.get('job'))}",
            )
        self.logger.info(
            f"Automation {automation_id} triggered successfully. Job ID: {response['job']}"
        )
        return response

    async def trigger_and_await_automation(
        self,
        asset_id: int,
        automation_id: int,
        timeout: float | None = None,
        polling_interval: float | None = None,
        max_polling_interval: float | None = None,
    ) -> dict:
        """Run an automation once now, and wait for its job to finish.

        This waits for the one job the server names in its response.
        When the run queues more than one job (see :func:`trigger_automation`), the others may still be running.

        :param timeout: total seconds to wait for the job.
                        Defaults to ``self.job_polling_timeout``.
        :param polling_interval: seconds before a repeated status lookup.
                                 Defaults to ``self.job_polling_interval``.
        :param max_polling_interval: maximum delay between status lookups.
                                     Defaults to ``self.job_polling_max_interval``.

        :returns: the final job status dictionary (see :func:`get_job_status`).

        :raises JobFailedError: if the job ended as FAILED, STOPPED or CANCELED.
        :raises JobTimeoutError: if the job did not finish within ``timeout``.
        """
        response = await self.trigger_automation(
            asset_id=asset_id, automation_id=automation_id
        )
        return await self.wait_for_job(
            job_id=response["job"],
            timeout=timeout,
            polling_interval=polling_interval,
            max_polling_interval=max_polling_interval,
        )

    @staticmethod
    def create_storage_flex_model(
        soc_unit: str,
        soc_at_start: float,
        soc_max: float | None = None,
        soc_min: float | None = None,
        soc_targets: list | None = None,
        roundtrip_efficiency: float | None = None,
        storage_efficiency: float | None = None,
        soc_minima: list | None = None,
        soc_maxima: list | None = None,
    ) -> dict:
        flex_model = {
            "soc-unit": soc_unit,
            "soc-at-start": soc_at_start,
        }

        if soc_max is not None:
            flex_model["soc-max"] = soc_max
        if soc_min is not None:
            flex_model["soc-min"] = soc_min
        if roundtrip_efficiency is not None:
            flex_model["roundtrip-efficiency"] = roundtrip_efficiency
        if storage_efficiency is not None:
            flex_model["storage-efficiency"] = storage_efficiency
        if soc_minima:
            flex_model["soc-minima"] = soc_minima
        if soc_maxima:
            flex_model["soc-maxima"] = soc_maxima
        if soc_targets:
            flex_model["soc-targets"] = soc_targets

        return flex_model

    # add type hints
    @staticmethod
    def create_storage_flex_context(
        consumption_price_sensor: int | None = None,
        production_price_sensor: int | None = None,
        inflexible_device_sensors: int | list[int] | None = None,
    ) -> dict:
        """Create a flex-context for a storage schedule.

        Prices go out as ``consumption-price`` and ``production-price``, referring to a sensor (FlexMeasures v0.23.0 and up).
        FlexMeasures keeps SoC constraints hard while the deprecated ``consumption-price-sensor`` and ``production-price-sensor`` fields are used,
        and it rejects relaxation settings next to them.
        """
        flex_context: dict = {}
        # Set optional flex context
        if consumption_price_sensor is not None:
            flex_context["consumption-price"] = {"sensor": consumption_price_sensor}
        if production_price_sensor is not None:
            flex_context["production-price"] = {"sensor": production_price_sensor}
        if inflexible_device_sensors:
            flex_context["inflexible-device-sensors"] = inflexible_device_sensors

        return flex_context

    @staticmethod
    def convert_units(values: list[int | float], from_unit: str, to_unit: str) -> list:
        """Convert values between W, kW and MW, as required."""
        if from_unit == "MW" and to_unit == "W":
            values = [v * 10**6 for v in values]
        elif (from_unit == "MW" and to_unit == "kW") or (
            from_unit == "kW" and to_unit == "W"
        ):
            values = [v * 10**3 for v in values]
        elif from_unit == to_unit:
            pass
        elif (from_unit == "W" and to_unit == "kW") or (
            from_unit == "kW" and to_unit == "MW"
        ):
            values = [v * 10**-3 for v in values]
        elif from_unit == "W" and to_unit == "MW":
            values = [v * 10**-6 for v in values]
        else:
            raise NotImplementedError(
                f"Power conversion from {from_unit} to {to_unit} is not supported."
            )
        return values
