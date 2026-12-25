"""Async goCoax monitoring client with an explicit read-operation allowlist."""

from __future__ import annotations

import asyncio
import base64
import errno
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from .exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxParseError,
    GoCoaxTimeoutError,
)
from .models import AdapterStatus
from .protocol import decode_status, local_nodes, mac_address, word, words

DEFAULT_TIMEOUT = 15
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
READ_OPERATIONS = {
    "local": ("/ms/0/0x15", "empty"),
    "mac": ("/ms/1/0x103/GET", "node"),
    "node": ("/ms/0/0x16", "node"),
    "frames": ("/ms/0/0x14", "zero"),
    "moca25": ("/ms/0/0x7f", "empty"),
    "frequency": ("/ms/0/0x1003/GET", "empty"),
    "phy": ("/ms/0/0x1D", "phy"),
    "band": ("/ms/0/0x1009/GET", "empty"),
    "privacy": ("/ms/0/0x1059/GET", "empty"),
    "enhanced_privacy": ("/ms/0/0x130D/GET", "empty"),
}
READ_PAGES = frozenset(
    {"/devStatus.html", "/phyRates.html", "/index.html", "/security.html"}
)


class _HTTPStatusError(GoCoaxConnectionError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Adapter returned HTTP {status}")


# errnos that mean the adapter (or its network path) is not there at all.
_UNREACHABLE_ERRNOS = {errno.EHOSTUNREACH, errno.ENETUNREACH}
if hasattr(errno, "EHOSTDOWN"):
    _UNREACHABLE_ERRNOS.add(errno.EHOSTDOWN)


def _connector_kind(error: aiohttp.ClientConnectorError) -> str:
    """Classify a failed TCP connect without logging addresses."""
    number = getattr(getattr(error, "os_error", None), "errno", None)
    if number is None:
        number = getattr(error, "errno", None)
    if number == errno.ECONNREFUSED:
        return "refused"
    if number in _UNREACHABLE_ERRNOS:
        return "unreachable"
    if number == errno.ECONNRESET:
        return "reset"
    return "other"


def _os_error_kind(error: aiohttp.ClientOSError) -> str:
    """Classify a mid-request socket error without logging addresses."""
    if getattr(error, "errno", None) == errno.ECONNRESET:
        return "reset"
    return "other"


@dataclass
class _FullCache:
    """Last full poll's slow reads, bound to the light reads taken with them.

    The key identifies the network the slow reads were taken on, so cached
    peer and PHY data can never be joined to another adapter's light reads.
    """

    key: tuple
    optionals: dict[str, list]
    net: dict[int, list]
    fmr: dict[int, list]


def validate_operation(operation: str, data: list[int]) -> str:
    if (
        operation not in READ_OPERATIONS
        or not isinstance(data, list)
        or any(type(v) is not int for v in data)
    ):
        raise ValueError("Only allowlisted status operations are supported")
    path, shape = READ_OPERATIONS[operation]
    if not (
        (shape == "empty" and not data)
        or (shape == "zero" and data == [0])
        or (shape == "node" and len(data) == 1 and 0 <= data[0] < 16)
        or (
            shape == "phy"
            and len(data) == 2
            and data[0] in [1 << n for n in range(16)]
            and data[1] in (1, 2)
        )
    ):
        raise ValueError("Invalid parameters for a status read")
    return path


class GoCoaxClient:
    """Read adapter state. No setters, arbitrary request API, or raw-response logs."""

    def __init__(
        self,
        host: str,
        username: str = "admin",
        password: str = "gocoax",
        session: aiohttp.ClientSession | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        if (
            not isinstance(host, str)
            or not host
            or not isinstance(username, str)
            or not isinstance(password, str)
            or ":" in username
        ):
            raise ValueError("Invalid host or credentials")
        parsed = urlsplit(f"http://{host}")
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
            or any(c.isspace() for c in host)
        ):
            raise ValueError(
                "Host must be a hostname or IP address, optionally with a port"
            )
        try:
            _port = parsed.port
        except ValueError:
            raise ValueError("Invalid host port") from None
        self._base_url = f"http://{host}"
        self._host = host
        self._authorization = "Basic " + base64.b64encode(
            f"{username}:{password}".encode()
        ).decode("ascii")
        self._session = session
        self._owns_session = session is None
        self._timeout = timeout
        self._cookies: dict[str, str] = {}
        self._csrf: str | None = None
        self._lock = asyncio.Lock()
        # Evidence counters (D8): kept in memory, reset with the client.
        self.requests = 0
        self.session_starts = 0
        self.session_refreshes = 0
        self.full_polls = 0
        self.light_polls = 0
        self.keep_alive: bool | None = None
        self.last_error_kind: str | None = None
        self.last_poll_full = True
        self._full_cache: _FullCache | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(), trust_env=False
            )
            self._owns_session = True
        if self._session.closed:
            raise GoCoaxConnectionError("HTTP session is closed")
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session:
            await self._session.close()
            self._session = None
        self._cookies.clear()
        self._csrf = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def _exchange(
        self,
        method: str,
        path: str,
        data: list[int] | None = None,
        referer: str = "/devStatus.html",
    ):
        if method == "GET":
            if path not in READ_PAGES or data is not None:
                raise ValueError("Only fixed status pages can be fetched")
        elif method == "POST":
            operation = next(
                (key for key, spec in READ_OPERATIONS.items() if spec[0] == path), ""
            )
            validate_operation(operation, data)
        else:
            raise ValueError("Unsupported monitoring method")
        if referer not in READ_PAGES:
            raise ValueError("Invalid status referer")
        headers = {
            "Authorization": self._authorization,
            "Accept": "text/html, */*",
            "Origin": self._base_url,
            "Referer": self._base_url + referer,
        }
        if self._cookies:
            headers["Cookie"] = "; ".join(
                f"{key}={value}" for key, value in self._cookies.items()
            )
        if self._csrf:
            headers["X-CSRF-TOKEN"] = self._csrf
        payload = None
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            payload = json.dumps({"data": data}, separators=(",", ":"))
        session = await self._get_session()
        try:
            async with asyncio.timeout(self._timeout):
                self.requests += 1
                async with session.request(
                    method,
                    self._base_url + path,
                    headers=headers,
                    data=payload,
                    allow_redirects=False,
                ) as response:
                    self._note_keep_alive(response)
                    if response.status == 401:
                        self.last_error_kind = "auth"
                        raise GoCoaxAuthError(
                            "Adapter rejected the configured credentials"
                        )
                    if response.status != 200:
                        self.last_error_kind = f"http_{response.status}"
                        raise _HTTPStatusError(response.status)
                    for name, cookie in response.cookies.items():
                        self._cookies[name] = cookie.value
                        if name.lower() in ("csrf_token", "xsrf-token"):
                            self._csrf = cookie.value
                    chunks, size = [], 0
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            self.last_error_kind = "bad_response"
                            raise GoCoaxParseError(
                                "Adapter response exceeds size limit"
                            )
                        chunks.append(chunk)
                    try:
                        text = b"".join(chunks).decode("utf-8")
                    except UnicodeError:
                        # A body that isn't UTF-8 is a bad answer, not a
                        # transport failure: optional reads skip it as a
                        # parse error, required reads fail the poll as one.
                        self.last_error_kind = "bad_response"
                        raise GoCoaxParseError(
                            "Adapter response is not valid UTF-8"
                        ) from None
                    if method == "GET":
                        return text
                    try:
                        decoded = json.loads(text)
                        values = decoded["data"]
                        words(values)
                    except GoCoaxParseError:
                        self.last_error_kind = "bad_response"
                        raise
                    except (ValueError, TypeError, KeyError, RecursionError):
                        self.last_error_kind = "bad_response"
                        raise GoCoaxParseError("Invalid JSON status response") from None
                    return values
        except _HTTPStatusError:
            raise
        except TimeoutError:
            self.last_error_kind = "timeout"
            raise GoCoaxTimeoutError("Adapter request timed out") from None
        except aiohttp.ClientConnectorError as error:
            self.last_error_kind = _connector_kind(error)
            raise GoCoaxConnectionError("Adapter transport failed") from None
        except aiohttp.ServerDisconnectedError:
            self.last_error_kind = "reset"
            raise GoCoaxConnectionError("Adapter transport failed") from None
        except aiohttp.ClientOSError as error:
            self.last_error_kind = _os_error_kind(error)
            raise GoCoaxConnectionError("Adapter transport failed") from None
        except aiohttp.ClientError:
            self.last_error_kind = "other"
            raise GoCoaxConnectionError("Adapter transport failed") from None

    def _note_keep_alive(self, response: aiohttp.ClientResponse) -> None:
        """Record whether the last answer allowed the connection to stay open."""
        version = getattr(response, "version", None)
        major = getattr(version, "major", 1)
        minor = getattr(version, "minor", 1)
        connection = response.headers.get("Connection", "")
        self.keep_alive = bool(
            (major == 1 and minor == 1 and connection.lower() != "close") or major > 1
        )

    async def _initialize(self):
        self._cookies.clear()
        self._csrf = None
        self.session_starts += 1
        await self._exchange("GET", "/devStatus.html")
        if not self._csrf:
            self.last_error_kind = "bad_response"
            raise GoCoaxConnectionError(
                "Adapter did not provide the expected CSRF session cookie"
            )

    async def _read(self, operation: str, data: list[int] | None = None):
        values = [] if data is None else data
        path = validate_operation(operation, values)
        if not self._csrf:
            await self._initialize()
        referer = (
            "/phyRates.html" if operation in ("node", "phy") else "/devStatus.html"
        )
        if operation == "band":
            referer = "/index.html"
        elif operation in ("privacy", "enhanced_privacy"):
            referer = "/security.html"
        try:
            return await self._exchange("POST", path, values, referer)
        except _HTTPStatusError as error:
            if error.status not in (400, 403):
                raise
            self.session_refreshes += 1
            await self._initialize()
            return await self._exchange("POST", path, values, referer)

    async def get_mac_address(self) -> str:
        async with self._lock:
            self.last_error_kind = None
            try:
                local = await self._read("local")
                node, _, _ = local_nodes(local)
                return mac_address(await self._read("mac", [node]))
            except Exception:
                self._full_cache = None
                raise

    async def get_status(self, full: bool = True) -> AdapterStatus:
        """Read the adapter; light polls reuse the cached slow reads.

        A light poll reads local, MAC and packet counters, then builds the
        status from those plus the cached slow reads. A full poll reads
        everything, and also runs whenever the cache is empty or the light
        reads show a changed node set, controller, node ID, link state or
        MAC. Any failed read drops the cache, so the next poll is full.
        """
        async with self._lock:
            self.last_error_kind = None
            try:
                status = await self._get_status(full)
            except GoCoaxParseError:
                self.last_error_kind = "bad_response"
                self._full_cache = None
                raise
            except Exception:
                self._full_cache = None
                raise
            # A poll that succeeds leaves no kind behind: a skipped optional
            # or phy read must not color the next failure's verdict.
            self.last_error_kind = None
            return status

    async def _get_status(self, full: bool) -> AdapterStatus:
        responses = {"local": await self._read("local")}
        node, controller, active = local_nodes(responses["local"])
        responses["mac"] = await self._read("mac", [node])
        responses["frames"] = await self._read("frames", [0])
        address = mac_address(responses["mac"])
        link_up = bool(words(responses["local"], 13)[5])
        key = (address, node, controller, tuple(active), link_up)
        cached = self._full_cache
        if full or cached is None or cached.key != key:
            optionals = await self._read_optionals()
            net, fmr = await self._read_topology(active, controller)
            self._full_cache = _FullCache(
                key=key, optionals=optionals, net=net, fmr=fmr
            )
            self.full_polls += 1
            self.last_poll_full = True
            responses.update(optionals)
        else:
            responses.update(cached.optionals)
            net, fmr = cached.net, cached.fmr
            self.light_polls += 1
            self.last_poll_full = False
        return decode_status(self._host, responses, net, fmr)

    async def _read_optionals(self) -> dict[str, list]:
        """Read the slow setting registers; skip ones the adapter refuses.

        Only answers that came back (an HTTP status error such as 404, or
        a parse error) are skipped. A transport failure or a timeout aborts
        the poll at once, so a dying adapter costs one request, not many.
        """
        optionals: dict[str, list] = {}
        optional_lengths = {
            "moca25": 4,
            "frequency": 1,
            "band": 1,
            "privacy": 1,
            "enhanced_privacy": 1,
        }
        for operation, minimum in optional_lengths.items():
            try:
                values = await self._read(operation)
                words(values, minimum)
                optionals[operation] = values
            except (_HTTPStatusError, GoCoaxParseError):
                continue
        return optionals

    async def _read_topology(
        self, active: list[int], controller: int
    ) -> tuple[dict[int, list], dict[int, list]]:
        """Read per-node entries and PHY rates for the active set."""
        net, fmr = {}, {}
        for n in active:
            net[n] = await self._read("node", [n])
            words(net[n], 5)
        if controller in net:
            nc_version = word(net[controller][4]) & 255
            for n in active:
                node_version = word(net[n][4]) & 255
                payload_version = 1 if min(nc_version, node_version) < 0x20 else 2
                try:
                    values = await self._read("phy", [1 << n, payload_version])
                    words(values, 34)
                    fmr[n] = values
                except (_HTTPStatusError, GoCoaxParseError):
                    continue
        return net, fmr

    async def test_connection(self) -> bool:
        return bool(await self.get_mac_address())
