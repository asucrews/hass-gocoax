"""Light vs full polls, cache invalidation, abort rules and error kinds.

Uses TEST-NET documentation addresses only; no real hardware or network.
"""

import copy
import errno
import socket

import aiohttp
import pytest
from pygocoax.client import GoCoaxClient, _HTTPStatusError
from pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxError,
    GoCoaxParseError,
)

from .conftest import load_fixture

HOST = "192.0.2.10"
OTHER_MAC = ["0x02000000", "0x00020000"]  # 02:00:00:00:00:02


class ScriptedAdapter:
    """Serve fixture responses with a mutable topology and failure injection.

    Counts every read like an HTTP request so tests can assert poll costs
    without a socket server.
    """

    def __init__(self):
        data = load_fixture()
        self.local = list(data["responses"]["local"])
        self.mac = list(data["responses"]["mac"])
        self.frames = list(data["responses"]["frames"])
        self.optionals = {
            "moca25": list(data["responses"]["moca25"]),
            "frequency": list(data["responses"]["frequency"]),
            "band": ["0x00000001"],
            "privacy": ["0x00000000"],
            "enhanced_privacy": ["0x00000003"],
        }
        self.net = copy.deepcopy(data["net"])
        self.fmr = copy.deepcopy(data["fmr"])
        self.calls: list[str] = []
        self.fail_on: int | None = None
        self.fail_error: Exception | None = None

    async def read(self, operation, data=None):
        self.calls.append(operation)
        if self.fail_on is not None and len(self.calls) == self.fail_on:
            raise self.fail_error
        if operation == "local":
            return list(self.local)
        if operation == "mac":
            return list(self.mac)
        if operation == "frames":
            return list(self.frames)
        if operation in self.optionals:
            return list(self.optionals[operation])
        if operation == "node":
            return list(self.net[data[0]])
        if operation == "phy":
            return list(self.fmr[data[0].bit_length() - 1])
        raise AssertionError(f"unexpected operation {operation}")


def _scripted_client(script: ScriptedAdapter) -> GoCoaxClient:
    client = GoCoaxClient(HOST)
    client._read = script.read  # noqa: SLF001 - scripted transport
    return client


async def test_hour_of_healthy_polls_is_two_full(adapter_server):
    """W1: 12 polls at 300 s cost 58 requests plus one session start."""
    host, state = adapter_server
    async with GoCoaxClient(host, "test-user", "test-password") as client:
        assert client.keep_alive is None
        first = None
        for index in range(12):
            status = await client.get_status(full=index in (0, 6))
            if first is None:
                first = status
            assert status.peer_count == first.peer_count == 1
        assert client.full_polls == 2
        assert client.light_polls == 10
        assert client.last_poll_full is False
        assert client.last_error_kind is None
        # 2 full polls of 12 requests (N = 2 nodes) + 10 light polls of 3,
        # plus the one page GET that starts the adapter session.
        assert len(state["requests"]) == 1 + 2 * 12 + 10 * 3
        assert client.requests == len(state["requests"])
        assert client.session_starts == 1
        assert client.session_refreshes == 0
        assert client.keep_alive is True


@pytest.mark.parametrize(
    "change",
    ["leave", "join", "nc_moves", "node_id", "link_drops"],
)
async def test_topology_change_forces_full_poll(change):
    """W2: the next poll after a topology change is full, not cached."""
    script = ScriptedAdapter()
    client = _scripted_client(script)
    await client.get_status(full=True)
    assert client.full_polls == 1
    before = len(script.calls)

    if change == "leave":
        script.local[12] = "0x00000001"
        del script.net[1]
        del script.fmr[1]
    elif change == "join":
        script.local[12] = "0x00000007"
        script.net[2] = list(script.net[1])
        script.net[2][0] = "0x02000000"
        script.fmr[2] = list(script.fmr[1])
    elif change == "nc_moves":
        script.local[1] = "0x00000001"
    elif change == "node_id":
        script.local[0] = "0x00000001"
    elif change == "link_drops":
        script.local[5] = "0x00000000"

    status = await client.get_status(full=False)
    assert client.last_poll_full is True
    assert client.full_polls == 2
    assert len(script.calls) - before > 3
    if change == "leave":
        assert status.network_peers == []
        assert status.phy_rates == []
        assert status.link_status is True
    elif change == "link_drops":
        assert status.link_status is False


async def test_mac_change_forces_full_poll_without_cached_data():
    """W3: a new MAC with the same topology re-reads everything."""
    script = ScriptedAdapter()
    client = _scripted_client(script)
    first = await client.get_status(full=True)
    assert first.mac_address == "02:00:00:00:00:01"
    before = len(script.calls)

    script.mac = list(OTHER_MAC)
    script.optionals["frequency"] = ["0x00000400"]
    status = await client.get_status(full=False)

    assert client.last_poll_full is True
    assert len(script.calls) - before > 3
    assert status.mac_address == "02:00:00:00:00:02"
    assert status.lof == 0x400


async def test_transport_failure_aborts_poll_and_drops_cache():
    """W4: a transport failure mid-poll fails fast with nothing cached."""
    script = ScriptedAdapter()
    client = _scripted_client(script)
    await client.get_status(full=True)
    assert client.full_polls == 1

    # The 6th request of a full poll is a slow read; a transport failure
    # there must end the poll at once instead of trying 8 more requests.
    script.fail_on = len(script.calls) + 6
    script.fail_error = GoCoaxConnectionError("Adapter transport failed")
    with pytest.raises(GoCoaxConnectionError):
        await client.get_status(full=True)
    assert len(script.calls) == script.fail_on
    assert client._full_cache is None  # noqa: SLF001 - cache is the point

    script.fail_on = None
    await client.get_status(full=False)
    assert client.last_poll_full is True
    assert client.full_polls == 2


@pytest.mark.parametrize("fail_at", [9, 11])
async def test_transport_failure_on_node_and_first_phy_reads_aborts(fail_at):
    """Note 1: a transport failure in a node or phy read ends the poll."""
    script = ScriptedAdapter()
    client = _scripted_client(script)
    await client.get_status(full=True)
    assert client.full_polls == 1

    # Call 9 is the first node read, call 11 the first phy read of a full
    # poll; a transport failure at either aborts at once, not after the rest.
    script.fail_on = len(script.calls) + fail_at
    script.fail_error = GoCoaxConnectionError("Adapter transport failed")
    with pytest.raises(GoCoaxConnectionError):
        await client.get_status(full=True)
    assert len(script.calls) == script.fail_on
    assert client._full_cache is None  # noqa: SLF001 - cache is the point

    script.fail_on = None
    await client.get_status(full=False)
    assert client.last_poll_full is True
    assert client.full_polls == 2


async def test_non_utf8_body_skipped_in_optional_but_fails_required():
    """Note 3: a body that isn't UTF-8 is a parse error, not a dead adapter."""
    script = ScriptedAdapter()
    real_read = script.read

    async def read(operation, data=None):
        if operation == "band":
            client.last_error_kind = "bad_response"  # as _exchange would set it
            raise GoCoaxParseError("Adapter response is not valid UTF-8")
        return await real_read(operation, data)

    client = GoCoaxClient(HOST)
    client._read = read  # noqa: SLF001 - scripted transport
    status = await client.get_status(full=True)
    assert status.frequency_band is None
    assert status.peer_count == 1
    # A2: the skipped read leaves no kind behind on a successful poll.
    assert client.last_error_kind is None

    async def read_frames(operation, data=None):
        if operation == "frames":
            raise GoCoaxParseError("Adapter response is not valid UTF-8")
        return await real_read(operation, data)

    client2 = _scripted_client(script)
    client2._read = read_frames  # noqa: SLF001 - scripted transport
    with pytest.raises(GoCoaxParseError):
        await client2.get_status(full=True)
    assert client2.last_error_kind == "bad_response"


async def test_non_utf8_body_against_a_server_is_parse_error(adapter_server):
    """Note 3, end to end: an undecodable answer maps to bad_response."""
    host, state = adapter_server
    state["invalid_utf8"] = True
    async with GoCoaxClient(host) as client:
        with pytest.raises(GoCoaxParseError):
            await client.get_status()
        assert client.last_error_kind == "bad_response"


async def test_http_status_on_optional_read_still_skips_it():
    """W4: an HTTP answer such as 404 on a slow read skips just that read."""
    script = ScriptedAdapter()
    real_read = script.read

    async def read(operation, data=None):
        if operation == "band":
            client.last_error_kind = "http_404"  # as _exchange would set it
            raise _HTTPStatusError(404)
        return await real_read(operation, data)

    client = GoCoaxClient(HOST)
    client._read = read  # noqa: SLF001 - scripted transport
    status = await client.get_status(full=True)
    assert status.frequency_band is None
    assert status.encryption_enabled is None
    assert status.peer_count == 1
    # A2: the skipped read leaves no kind behind on a successful poll.
    assert client.last_error_kind is None


async def _closed_port() -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return f"127.0.0.1:{port}"


class _Boom:
    """Fake session.request that fails at transport level."""

    def __init__(self, error: Exception):
        self.error = error

    def __call__(self, *args, **kwargs):  # noqa: ARG002 - signature must match session.request
        return self

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *args):
        return False


@pytest.mark.parametrize(
    "make_error, kind",
    [
        (lambda: aiohttp.ServerDisconnectedError(), "reset"),
        (
            lambda: aiohttp.ClientConnectorError(
                None, OSError(errno.EHOSTUNREACH, "unreachable")
            ),
            "unreachable",
        ),
        (
            lambda: aiohttp.ClientOSError(errno.ECONNRESET, "reset"),
            "reset",
        ),
        (lambda: TimeoutError(), "timeout"),
    ],
)
async def test_transport_error_kinds_without_a_server(monkeypatch, make_error, kind):
    """W9: refused, unreachable, reset and timeout map to their kinds."""
    async with aiohttp.ClientSession() as session:
        client = GoCoaxClient(HOST, session=session)
        monkeypatch.setattr(session, "request", _Boom(make_error()))
        with pytest.raises(GoCoaxError):
            await client.get_status()
        assert client.last_error_kind == kind


async def test_refused_error_kind_against_a_closed_port():
    """W9: nothing listening maps to refused."""
    async with GoCoaxClient(await _closed_port(), timeout=5) as client:
        with pytest.raises(GoCoaxConnectionError):
            await client.get_status()
        assert client.last_error_kind == "refused"


@pytest.mark.parametrize(
    "setup, kind, error",
    [
        ("auth", "auth", GoCoaxAuthError),
        ("http", "http_503", GoCoaxConnectionError),
        ("json", "bad_response", GoCoaxParseError),
    ],
)
async def test_answer_error_kinds_against_a_server(adapter_server, setup, kind, error):
    """W9: auth, HTTP status and bad JSON map to their kinds."""
    host, state = adapter_server
    if setup == "auth":
        state["failures"] = [401]
    elif setup == "http":
        state["failures"] = [503]
    else:
        state["invalid_json"] = True
    async with GoCoaxClient(host) as client:
        with pytest.raises(error):
            await client.get_status()
        assert client.last_error_kind == kind


async def test_counters_add_up_on_a_full_poll(adapter_server):
    """W9: request, session-start and refresh counters match the traffic."""
    host, state = adapter_server
    async with GoCoaxClient(host) as client:
        status = await client.get_status()
        assert status.peer_count == 1
        assert len(state["requests"]) == 13  # 1 page GET + 12 reads
        assert client.requests == 13
        assert client.session_starts == 1
        assert client.session_refreshes == 0
        assert client.full_polls == 1
        assert client.light_polls == 0


async def test_three_node_request_counts_match_counters(adapter_server):
    """Fix 2: on 3 nodes a full poll costs 14 requests, a light poll 3."""
    host, state = adapter_server
    fixture = state["fixture"]
    node2 = list(fixture["net"][1])
    node2[1] = "0x00030000"
    fixture["net"][2] = node2
    fixture["fmr"][2] = list(fixture["fmr"][1])
    fixture["responses"]["local"][12] = "0x00000007"
    async with GoCoaxClient(host) as client:
        status = await client.get_status(full=True)
        assert status.peer_count == 2
        assert len(state["requests"]) == 15  # session GET + 8 + 2*3 reads
        assert client.requests == 15
        assert client.full_polls == 1
        status = await client.get_status(full=False)
        assert status.peer_count == 2
        assert len(state["requests"]) == 18
        assert client.requests == 18
        assert client.light_polls == 1
        assert client.last_poll_full is False


async def test_session_refresh_counter_counts_400_recovery(adapter_server):
    """A 400 refresh costs a page GET plus a retry and counts both."""
    host, state = adapter_server
    state["failures"] = [400]
    async with GoCoaxClient(host) as client:
        await client.get_mac_address()
        assert client.session_starts == 2
        assert client.session_refreshes == 1


async def test_light_poll_never_touches_slow_reads():
    """A light poll with a warm cache costs exactly three reads."""
    script = ScriptedAdapter()
    client = _scripted_client(script)
    await client.get_status(full=True)
    before = len(script.calls)
    status = await client.get_status(full=False)
    assert script.calls[before:] == ["local", "mac", "frames"]
    assert client.last_poll_full is False
    assert status.peer_count == 1
    assert status.lof is not None
