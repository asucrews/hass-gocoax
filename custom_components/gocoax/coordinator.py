"""DataUpdateCoordinator for goCoax MoCA integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from aiohttp import DummyCookieJar
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_PASSWORD,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
)
from .pygocoax import AdapterStatus, GoCoaxClient
from .pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxTimeoutError,
)

if TYPE_CHECKING:
    pass

LOG = logging.getLogger(__name__)


class GoCoaxCoordinator(DataUpdateCoordinator[AdapterStatus]):
    """Coordinator for goCoax MoCA adapter data."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self._host = entry.data[CONF_HOST]
        self._username = entry.data.get(CONF_USERNAME, DEFAULT_USERNAME)
        self._password = entry.data.get(CONF_PASSWORD, DEFAULT_PASSWORD)
        self._entry = entry

        # get scan interval from options or use default
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            LOG,
            name=f"{DOMAIN}_{self._host}",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )

        # Keep each adapter's HTTP authentication/session state isolated.
        session = async_create_clientsession(
            hass, cookie_jar=DummyCookieJar(), trust_env=False
        )
        self._session = session
        self._client = GoCoaxClient(
            host=self._host,
            username=self._username,
            password=self._password,
            session=session,
        )

        self._consecutive_errors = 0
        self._max_consecutive_errors = 5
        # Why the last refresh failed ("wrong_adapter" when another adapter
        # answers at the stored address). Read by async_setup_entry to pick
        # the translated setup error; UpdateFailed text is lost on 2025.8.
        self.failure_key: str | None = None

    @property
    def host(self) -> str:
        """Return the host address."""
        return self._host

    @property
    def mac_address(self) -> str | None:
        """Return the MAC address if available."""
        if self.data:
            return self.data.mac_address
        return None

    def _adapter_identity_ok(self, status: AdapterStatus) -> bool:
        """Return True when the answering adapter is this entry's adapter."""
        unique_id = self._entry.unique_id
        if unique_id is None:
            return True
        return format_mac(status.mac_address) == format_mac(unique_id)

    async def _async_update_data(self) -> AdapterStatus:
        """Fetch data from goCoax adapter."""
        try:
            status = await self._client.get_status()
            self._consecutive_errors = 0
            self.failure_key = None
            if not self._adapter_identity_ok(status):
                # Another adapter answers here: keep the last good data so
                # nothing from the wrong adapter is ever recorded.
                self.failure_key = "wrong_adapter"
                LOG.warning(
                    "A different goCoax adapter answers at %s; "
                    "keeping the entry unavailable",
                    self._host,
                )
                raise UpdateFailed(
                    f"A different goCoax adapter answers at {self._host}"
                )
            LOG.debug("Updated goCoax monitoring data successfully")
            return status

        except GoCoaxAuthError as err:
            self._consecutive_errors += 1
            LOG.error("Authentication failed for goCoax at %s", self._host)
            raise ConfigEntryAuthFailed(
                f"Authentication failed for goCoax adapter at {self._host}"
            ) from err

        except GoCoaxTimeoutError as err:
            self._consecutive_errors += 1
            LOG.warning(
                "Timeout communicating with goCoax at %s (error %s/%s)",
                self._host,
                self._consecutive_errors,
                self._max_consecutive_errors,
            )
            if self._consecutive_errors >= self._max_consecutive_errors:
                raise UpdateFailed(
                    f"Too many consecutive timeouts for goCoax at {self._host}"
                ) from err
            raise UpdateFailed(f"Timeout connecting to goCoax at {self._host}") from err

        except GoCoaxConnectionError as err:
            self._consecutive_errors += 1
            LOG.warning(
                "Connection error to goCoax at %s: %s (error %s/%s)",
                self._host,
                err,
                self._consecutive_errors,
                self._max_consecutive_errors,
            )
            if self._consecutive_errors >= self._max_consecutive_errors:
                raise UpdateFailed(
                    f"Too many consecutive errors for goCoax at {self._host}"
                ) from err
            raise UpdateFailed(f"Cannot connect to goCoax at {self._host}") from err

        except Exception as err:
            self._consecutive_errors += 1
            LOG.error("Unexpected monitoring error; response details withheld")
            raise UpdateFailed("Unexpected monitoring error") from err

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator."""
        await super().async_shutdown()
        await self._client.close()
        await self._session.close()
