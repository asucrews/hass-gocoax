"""DataUpdateCoordinator for goCoax MoCA integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from aiohttp import DummyCookieJar
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_PASSWORD,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
)
from .follow import (
    HOLD_DEAD,
    HOLD_WRONG,
    async_probe_mac,
    candidate_hosts,
    drop_candidate,
    followable_host,
    get_follow_state,
    grace_expired,
    hold_candidate,
    note_stored_failure,
    note_success,
)
from .pygocoax import AdapterStatus, GoCoaxClient
from .pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxParseError,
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

    def _follow_target_current(self, entry: ConfigEntry) -> bool:
        """Whether the entry still holds what this coordinator polls with (A1).

        A Reconfigure or reauth, or the entry's removal, during a probe must
        not be overwritten by this poll: the follow is abandoned instead.
        """
        if self.hass.config_entries.async_get_entry(entry.entry_id) is not entry:
            return False
        data = entry.data
        return (
            data.get(CONF_HOST) == self._host
            and data.get(CONF_USERNAME, DEFAULT_USERNAME) == self._username
            and data.get(CONF_PASSWORD, DEFAULT_PASSWORD) == self._password
        )

    async def _async_try_follow(self) -> AdapterStatus | None:
        """Try remembered candidates; follow the first this adapter answers on.

        Returns the fresh status after moving the entry, or None when no
        candidate verified. Probing happens only after the stored host failed
        (D4); writing happens only after a MAC check (D1).
        """
        entry = self._entry
        if entry.unique_id is None:
            return None
        if not followable_host(entry.data.get(CONF_HOST)):
            return None
        candidates = candidate_hosts(self.hass, entry)
        if not candidates:
            return None
        for ip in candidates:
            result = await async_probe_mac(
                self.hass, ip, self._username, self._password
            )
            if not self._follow_target_current(entry):
                LOG.debug(
                    "Entry for %s changed during the probe; abandoning the follow",
                    self._host,
                )
                return None
            if (
                result.mac is not None
                and format_mac(result.mac) == format_mac(entry.unique_id)
            ):
                return await self._async_follow_verified(ip)
            if result.auth_failed or result.mac is not None:
                # A wrong device or a rejected login: keep credentials away
                # for 10 min and forget the candidate (D7).
                hold_candidate(self.hass, entry.entry_id, ip, HOLD_WRONG)
                drop_candidate(self.hass, entry.entry_id, ip)
            else:
                # No answer (still booting?): retry after 60 s (D7).
                hold_candidate(self.hass, entry.entry_id, ip, HOLD_DEAD)
        return None

    async def _async_follow_verified(self, ip: str) -> AdapterStatus | None:
        """Move the entry to an address this adapter answered on (D10).

        Returns None without writing anything when the entry changed or
        vanished while the probe ran (A1).
        """
        entry = self._entry
        if not self._follow_target_current(entry):
            LOG.debug(
                "Entry for %s changed during the probe; abandoning the follow",
                self._host,
            )
            return None
        old_host = self._host
        new_data = {**entry.data, CONF_HOST: ip}
        if entry.title == f"goCoax ({old_host})":
            self.hass.config_entries.async_update_entry(
                entry, data=new_data, title=f"goCoax ({ip})"
            )
        else:
            self.hass.config_entries.async_update_entry(entry, data=new_data)
        await self._client.close()
        self._client = GoCoaxClient(
            host=ip,
            username=self._username,
            password=self._password,
            session=self._session,
        )
        self._host = ip
        self.failure_key = None
        LOG.info("goCoax adapter moved from %s to %s; following it", old_host, ip)
        try:
            status = await self._client.get_status()
        except Exception as err:
            # The entry already points at the verified address. Reload once
            # so the device settles on the new address instead of keeping
            # the old name and URL; the error stays an UpdateFailed (even for
            # a 401, the credentials were proven seconds ago) so polling
            # goes on and no reauth starts early.
            LOG.warning(
                "Follow-up fetch at %s failed; reloading to settle there",
                ip,
            )
            if entry.state is ConfigEntryState.LOADED:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            raise UpdateFailed(
                f"Cannot fetch data from goCoax at {ip} after following it there"
            ) from err
        if not self._adapter_identity_ok(status):
            # The entry already points here, but the device name and
            # configuration_url would keep the old IP. Reload once when
            # LOADED, like the fetch-failure path; the retrying setup covers
            # the rest, so no reload happens during setup.
            self.failure_key = "wrong_adapter"
            LOG.warning(
                "A different goCoax adapter answers at %s after following it; "
                "reloading to settle there",
                ip,
            )
            if entry.state is ConfigEntryState.LOADED:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            raise UpdateFailed(f"A different goCoax adapter answers at {ip}")
        note_success(self.hass, entry.entry_id)
        if entry.state is ConfigEntryState.LOADED:
            # One reload so the device name and configuration URL show the
            # new address, as after Reconfigure.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return status

    async def _async_handle_auth_failure(self, err: GoCoaxAuthError) -> AdapterStatus:
        """Handle a 401: try candidates first, reauth only after the grace."""
        entry = self._entry
        state = get_follow_state(self.hass, entry.entry_id)
        if state.auth_fail_since is None:
            state.auth_fail_since = dt_util.utcnow()
        note_stored_failure(self.hass, entry.entry_id)
        followed = await self._async_try_follow()
        if followed is not None:
            return followed
        if grace_expired(self.hass, entry.entry_id, dt_util.utcnow()):
            raise ConfigEntryAuthFailed(
                f"Authentication failed for goCoax adapter at {self._host}"
            ) from err
        # Stay silent a while: a swap answers 401 until candidates verify.
        self.failure_key = "auth_check_move"
        LOG.warning(
            "Authentication failed for goCoax at %s; checking whether the "
            "adapter moved before asking for new credentials",
            self._host,
        )
        raise UpdateFailed(
            f"Authentication failed for goCoax at {self._host}; "
            "checking whether the adapter moved"
        ) from err

    async def _async_handle_transient_failure(
        self, err: Exception, failure: UpdateFailed
    ) -> AdapterStatus:
        """Handle a connection, timeout or parse error; follow after 2 in a row."""
        note = note_stored_failure(self.hass, self._entry.entry_id)
        if note >= 2:
            followed = await self._async_try_follow()
            if followed is not None:
                return followed
        raise failure from err

    async def _async_update_data(self) -> AdapterStatus:
        """Fetch data from goCoax adapter."""
        try:
            status = await self._client.get_status()
        except GoCoaxAuthError as err:
            self._consecutive_errors += 1
            return await self._async_handle_auth_failure(err)
        except GoCoaxTimeoutError as err:
            self._consecutive_errors += 1
            LOG.warning(
                "Timeout communicating with goCoax at %s (error %s/%s)",
                self._host,
                self._consecutive_errors,
                self._max_consecutive_errors,
            )
            if self._consecutive_errors >= self._max_consecutive_errors:
                failure: UpdateFailed = UpdateFailed(
                    f"Too many consecutive timeouts for goCoax at {self._host}"
                )
            else:
                failure = UpdateFailed(
                    f"Timeout connecting to goCoax at {self._host}"
                )
            return await self._async_handle_transient_failure(err, failure)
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
                failure = UpdateFailed(
                    f"Too many consecutive errors for goCoax at {self._host}"
                )
            else:
                failure = UpdateFailed(
                    f"Cannot connect to goCoax at {self._host}"
                )
            return await self._async_handle_transient_failure(err, failure)
        except GoCoaxParseError as err:
            self._consecutive_errors += 1
            LOG.error("Unexpected monitoring error; response details withheld")
            return await self._async_handle_transient_failure(
                err, UpdateFailed("Unexpected monitoring error")
            )
        except Exception as err:
            self._consecutive_errors += 1
            LOG.error("Unexpected monitoring error; response details withheld")
            raise UpdateFailed("Unexpected monitoring error") from err

        self._consecutive_errors = 0
        self.failure_key = None
        if not self._adapter_identity_ok(status):
            # Another adapter answers here: keep the last good data so
            # nothing from the wrong adapter is ever recorded. One mismatch
            # already qualifies the stored host as failed (D4).
            note_stored_failure(self.hass, self._entry.entry_id)
            followed = await self._async_try_follow()
            if followed is not None:
                return followed
            self.failure_key = "wrong_adapter"
            LOG.warning(
                "A different goCoax adapter answers at %s; "
                "keeping the entry unavailable",
                self._host,
            )
            raise UpdateFailed(
                f"A different goCoax adapter answers at {self._host}"
            )
        note_success(self.hass, self._entry.entry_id)
        LOG.debug("Updated goCoax monitoring data successfully")
        return status

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator."""
        await super().async_shutdown()
        await self._client.close()
        await self._session.close()
