"""Pytest fixtures for goCoax MoCA integration tests."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME

from custom_components.gocoax.pygocoax import (
    AdapterStatus,
    EthernetPackets,
    PacketStats,
)
from custom_components.gocoax.pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
)

MOCK_HOST = "192.168.1.100"
MOCK_USERNAME = "admin"
MOCK_PASSWORD = "gocoax"
MOCK_MAC = "a4:81:7a:49:e3:dd"


@pytest.fixture(autouse=True)
def enable_integration_tests(enable_custom_integrations):  # noqa: ARG001
    """Load this checkout through Home Assistant's custom integration loader."""
    yield


@pytest.fixture(autouse=True)
def mocked_http_sessions():
    """HA tests never create real sockets; transport is tested in tests_client."""
    sessions = []

    def create(*_args, **_kwargs):
        session = MagicMock()
        session.closed = False
        session.close = AsyncMock()
        sessions.append(session)
        return session

    with (
        patch(
            "custom_components.gocoax.config_flow.async_create_clientsession",
            side_effect=create,
        ),
        patch(
            "custom_components.gocoax.coordinator.async_create_clientsession",
            side_effect=create,
        ),
        patch(
            "custom_components.gocoax.follow.async_create_clientsession",
            side_effect=create,
        ),
    ):
        yield sessions


@pytest.fixture(autouse=True)
def mocked_background_polling(mock_coordinator_client):
    """A successful config flow may schedule setup; never query a real device."""
    yield mock_coordinator_client


@pytest.fixture
def mock_config_entry_data() -> dict:
    """Return mock config entry data."""
    return {
        CONF_HOST: MOCK_HOST,
        CONF_USERNAME: MOCK_USERNAME,
        CONF_PASSWORD: MOCK_PASSWORD,
    }


@pytest.fixture
def mock_adapter_status() -> AdapterStatus:
    """Return mock adapter status."""
    return AdapterStatus(
        mac_address=MOCK_MAC,
        ip_address=MOCK_HOST,
        moca_version="2.5",
        link_status=True,
        adapter_name=None,
        firmware_version="2.0.11",
        model="MA2500D",
        packets=EthernetPackets(
            tx=PacketStats(ok=426959, bad=0, dropped=0),
            rx=PacketStats(ok=1361613, bad=0, dropped=0),
        ),
        network_peers=[],
        phy_rates=[],
        node_id=0,
        network_controller=True,
    )


def _serve_polling_counters(mock_client: MagicMock) -> None:
    """Give a mocked client the T1 evidence counters with quiet defaults."""
    mock_client.requests = 0
    mock_client.session_starts = 0
    mock_client.session_refreshes = 0
    mock_client.full_polls = 0
    mock_client.light_polls = 0
    mock_client.keep_alive = None
    mock_client.last_error_kind = None
    mock_client.last_poll_full = True


@pytest.fixture
def mock_gocoax_client(mock_adapter_status: AdapterStatus) -> Generator[MagicMock]:
    """Mock GoCoaxClient."""
    with patch(
        "custom_components.gocoax.config_flow.GoCoaxClient", autospec=True
    ) as mock_client_class:
        mock_client = mock_client_class.return_value
        mock_client.get_mac_address = AsyncMock(return_value=MOCK_MAC)
        mock_client.get_status = AsyncMock(return_value=mock_adapter_status)
        mock_client.test_connection = AsyncMock(return_value=True)
        mock_client.close = AsyncMock()
        _serve_polling_counters(mock_client)
        yield mock_client


@pytest.fixture
def mock_coordinator_client(
    mock_adapter_status: AdapterStatus,
) -> Generator[MagicMock]:
    """Mock GoCoaxClient for coordinator tests."""
    with patch(
        "custom_components.gocoax.coordinator.GoCoaxClient", autospec=True
    ) as mock_client_class:
        mock_client = mock_client_class.return_value
        mock_client.get_mac_address = AsyncMock(return_value=MOCK_MAC)
        mock_client.get_status = AsyncMock(return_value=mock_adapter_status)
        mock_client.close = AsyncMock()
        _serve_polling_counters(mock_client)
        yield mock_client


@pytest.fixture
def host_client_factory():
    """Host-keyed fake clients for address-follow tests (D15 data only).

    Yields (hosts, created). Map a host to a scenario, then read or change
    the map mid-test to simulate moves::

        hosts["192.0.2.21"] = {"mac": "02:00:00:00:00:01", "status": status}
        hosts["192.0.2.21"] = {"error": GoCoaxConnectionError("dead")}
        hosts["192.0.2.21"] = {"auth": True}

    A scenario may also carry "password": clients built with another
    password get a 401 there. "fetch_error" fails only get_status, so a
    probe can succeed while the following fetch fails. Unmapped hosts
    answer with a connection error. Every built client is appended to
    ``created`` keyed by host, so tests can count probes.
    """
    hosts: dict[str, dict] = {}
    created: list[str] = []

    class HostFakeClient:
        """Fake GoCoaxClient whose answers depend on the requested host."""

        def __init__(
            self,
            host: str,
            username: str = "admin",  # noqa: ARG002
            password: str = "gocoax",
            session=None,  # noqa: ARG002, ANN001
            timeout: int = 15,  # noqa: ARG002
        ) -> None:
            self._host = host
            self._password = password
            created.append(host)
            # Evidence counters the coordinator reads (D8); the fake counts
            # one request per client call and never fails for counters.
            self.requests = 0
            self.session_starts = 0
            self.session_refreshes = 0
            self.full_polls = 0
            self.light_polls = 0
            self.keep_alive = None
            self.last_error_kind = None
            self.last_poll_full = True

        async def _scenario(self) -> dict:
            scenario = hosts.get(self._host)
            if scenario is None:
                raise GoCoaxConnectionError(
                    f"Cannot connect to goCoax at {self._host}"
                )
            if (
                scenario.get("password") is not None
                and scenario["password"] != self._password
            ):
                raise GoCoaxAuthError("Auth failed")
            if scenario.get("auth"):
                raise GoCoaxAuthError("Auth failed")
            if "error" in scenario:
                raise scenario["error"]
            return scenario

        async def get_mac_address(self) -> str:
            self.requests += 1
            scenario = await self._scenario()
            return scenario.get("mac", "")

        async def get_status(self, full: bool = True):  # noqa: ARG002
            self.requests += 1
            if full:
                self.full_polls += 1
            else:
                self.light_polls += 1
            scenario = await self._scenario()
            if "fetch_error" in scenario:
                raise scenario["fetch_error"]
            status = scenario.get("status")
            if status is None:
                raise GoCoaxConnectionError(
                    f"Cannot connect to goCoax at {self._host}"
                )
            return status

        async def close(self) -> None:
            return None

    with (
        patch(
            "custom_components.gocoax.follow.GoCoaxClient",
            HostFakeClient,
        ),
        patch(
            "custom_components.gocoax.coordinator.GoCoaxClient",
            HostFakeClient,
        ),
    ):
        yield hosts, created
