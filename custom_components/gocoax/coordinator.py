"""DataUpdateCoordinator for goCoax MoCA integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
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
    BACKOFF_CAP,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    DOMAIN,
    FULL_READ_INTERVAL,
    RECHECK_DELAY,
    effective_interval,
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

# hass.data key for the one poll lock shared by all goCoax entries. Kept
# out of hass.data[DOMAIN] so nothing walking the per-entry dict trips on it.
POLL_LOCK_KEY = f"{DOMAIN}_poll_lock"

# How the outage WARNING words failures where something did answer, so
# "stopped answering" would be wrong. Every other kind uses that default.
_OUTAGE_VERBS = {
    "auth": "rejected the login",
    "wrong_adapter": "is answered by another adapter",
}


def _backoff_delay(failures: int, answered_wrong: bool, interval_s: int) -> int:
    """Delay before the next poll after consecutive failures, in seconds.

    The first re-check comes after 60 s; answered failures (a 401 or another
    adapter at the address) stay at the interval, while unanswered ones
    double up to 15 min (or the interval when it is longer).
    """
    if failures <= 1:
        return int(RECHECK_DELAY.total_seconds())
    if failures == 2 or answered_wrong:
        return interval_s
    cap = max(int(BACKOFF_CAP.total_seconds()), interval_s)
    return min(interval_s * 2 ** (failures - 2), cap)


def _format_duration(seconds: float) -> str:
    """Format an outage length for the answers-again log line."""
    if seconds < 120:
        return f"{int(seconds)} s"
    if seconds < 7200:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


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
        scan_interval = effective_interval(entry.options)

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
        # Poll scheduling and evidence (D2, D5, D7, D8).
        self._configured_interval_s = scan_interval
        self._poll_lock: asyncio.Lock = hass.data.setdefault(
            POLL_LOCK_KEY, asyncio.Lock()
        )
        self._first_poll = True
        self._last_failed = False
        self._last_full: datetime | None = None
        self._poll_failures = 0
        self._since = dt_util.utcnow()
        self._last_success: datetime | None = None
        self._outage_since: datetime | None = None
        self._last_error_kind: str | None = None
        # Evidence epoch (A1): the request count and the hours in the outage
        # line both run from when the adapter last came back, or polling
        # started. The two move together, including across a follow, whose
        # new client counts from zero.
        self._back_at = self._since
        self._requests_at_back = 0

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
        # The new client counts from zero; the evidence epoch moves with it.
        self._back_at = dt_util.utcnow()
        self._requests_at_back = 0
        self._host = ip
        self.failure_key = None
        LOG.info("goCoax adapter moved from %s to %s; following it", old_host, ip)
        try:
            # A separate locked call: the poll lock is never held here (D7).
            status = await self._locked_get_status()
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

    async def _locked_get_status(self, full: bool = True) -> AdapterStatus:
        """Run one get_status call holding the shared poll lock (D7)."""
        async with self._poll_lock:
            return await self._client.get_status(full=full)

    def _wants_full_poll(self) -> bool:
        """Whether this poll re-reads the slow registers (D2)."""
        if self._first_poll or self._last_failed or self._last_full is None:
            return True
        return dt_util.utcnow() - self._last_full >= FULL_READ_INTERVAL

    def _note_poll_failure(self, kind: str, answered: bool) -> None:
        """Back off after a failed poll and log the outage start once (D5, D8)."""
        self._last_failed = True
        self._poll_failures += 1
        self._last_error_kind = kind
        delay = _backoff_delay(
            self._poll_failures, answered, self._configured_interval_s
        )
        # HA schedules the next poll from this, so it is set before raising.
        self.update_interval = timedelta(seconds=delay)
        now = dt_util.utcnow()
        if self._outage_since is None and self._last_success is not None:
            self._outage_since = now
            hours = (now - self._back_at).total_seconds() / 3600
            requests = self._client.requests - self._requests_at_back
            LOG.warning(
                "goCoax at %s %s (%s) after %.1f h and %d "
                "requests since it last answered after an outage or since "
                "start; next check in %d s",
                self._host,
                _OUTAGE_VERBS.get(kind, "stopped answering"),
                kind,
                hours,
                requests,
                delay,
            )

    def _note_poll_success(self) -> None:
        """Restore the interval after a good poll and log the recovery (D5, D8)."""
        now = dt_util.utcnow()
        if self._client.last_poll_full:
            self._last_full = now
        self._last_failed = False
        self._last_success = now
        self._poll_failures = 0
        self._consecutive_errors = 0
        self._last_error_kind = None
        self.update_interval = timedelta(seconds=self._configured_interval_s)
        if self._outage_since is not None:
            outage = _format_duration((now - self._outage_since).total_seconds())
            LOG.info("goCoax at %s answers again after %s", self._host, outage)
            self._outage_since = None
            self._back_at = now
            self._requests_at_back = self._client.requests

    def polling_diagnostics(self) -> dict:
        """Polling evidence for diagnostics: no host, no MAC (D8)."""
        interval = self.update_interval
        return {
            "since": self._since.isoformat(),
            # The start of the current answering streak; pairs with
            # requests_since_back, unlike last_success (the latest poll).
            "answered_since": self._back_at.isoformat(),
            "last_success": (
                self._last_success.isoformat() if self._last_success else None
            ),
            "outage_since": (
                self._outage_since.isoformat() if self._outage_since else None
            ),
            "last_error_kind": self._last_error_kind,
            "requests_since_back": self._client.requests - self._requests_at_back,
            "next_poll_s": (
                int(interval.total_seconds()) if interval is not None else None
            ),
            "configured_interval_s": self._configured_interval_s,
            "requests": self._client.requests,
            "session_starts": self._client.session_starts,
            "session_refreshes": self._client.session_refreshes,
            "full_polls": self._client.full_polls,
            "light_polls": self._client.light_polls,
            "keep_alive": self._client.keep_alive,
        }

    async def _async_update_data(self) -> AdapterStatus:
        """Fetch data from goCoax adapter."""
        full = self._wants_full_poll()
        self._first_poll = False
        self.failure_key = None
        try:
            status = await self._async_poll(full)
        except ConfigEntryAuthFailed:
            self._note_poll_failure(kind="auth", answered=True)
            raise
        except Exception:
            kind = self._client.last_error_kind
            if self.failure_key == "wrong_adapter":
                kind = "wrong_adapter"
            elif self.failure_key == "auth_check_move":
                kind = "auth"
            elif kind is None:
                kind = "other"
            answered = self.failure_key in ("wrong_adapter", "auth_check_move")
            self._note_poll_failure(kind=kind, answered=answered)
            raise
        self._note_poll_success()
        return status

    async def _async_poll(self, full: bool) -> AdapterStatus:
        """Run one poll; the follow helpers may move the entry and retry."""
        try:
            status = await self._locked_get_status(full)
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
