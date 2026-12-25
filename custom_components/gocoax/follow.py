"""Follow a goCoax adapter when it moves to a new address (D1-D8, D10, D13).

A DHCP sighting is only ever a hint. An address is written to the entry
only after this entry's adapter answers there with this entry's MAC (D1),
using the stored credentials. Nothing is written from a claim alone.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aiohttp import DummyCookieJar
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .pygocoax import GoCoaxClient
from .pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxParseError,
    GoCoaxTimeoutError,
)

LOG = logging.getLogger(__name__)

# A remembered candidate is retried for an hour (D2); a wrong device that
# answers at a candidate holds it for 10 min, a dead one for 60 s (D7).
CANDIDATE_TTL = timedelta(hours=1)
HOLD_WRONG = timedelta(minutes=10)
HOLD_DEAD = timedelta(seconds=60)
MAX_CANDIDATES = 3

# A 401 first tries candidates; reauth is asked only after 10 min (D8, U1).
AUTH_GRACE = timedelta(minutes=10)

# The probe uses its own short timeout so a dead candidate never stalls a poll.
PROBE_TIMEOUT = 5


@dataclass
class FollowState:
    """Per-entry address-follow memory, kept in hass.data (never on disk)."""

    candidates: dict[str, datetime] = field(default_factory=dict)
    hold: dict[str, datetime] = field(default_factory=dict)
    auth_fail_since: datetime | None = None
    stored_failures: int = 0


@dataclass
class ProbeResult:
    """Outcome of probing one candidate address with the stored credentials."""

    mac: str | None
    auth_failed: bool


def get_follow_state(hass: HomeAssistant, entry_id: str) -> FollowState:
    """Return the follow memory for an entry, creating it when missing."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    state = domain_data.get(entry_id)
    if not isinstance(state, FollowState):
        state = FollowState()
        domain_data[entry_id] = state
    return state


def followable_host(host: object) -> bool:
    """Return True when the stored host is a bare IPv4 literal (D6).

    Hostnames, IPv6 literals and anything with a port keep DNS/manual
    handling and are never rewritten.
    """
    if not isinstance(host, str):
        return False
    try:
        ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False
    return True


# Never valid LAN hosts, but counted as private by ipaddress (N2).
_NON_LAN_V4 = (
    ipaddress.ip_network("0.0.0.0/8"),  # "this network"
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.ip_network("198.18.0.0/15"),  # benchmarking
)


def usable_ip(ip: str) -> bool:
    """Return True when an address may receive the stored credentials (D5)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    if not addr.is_private:
        return False
    if any(addr in net for net in _NON_LAN_V4):
        return False
    return not (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    )


def _prune_expired(state: FollowState, now: datetime) -> None:
    """Drop candidates and holds whose time has passed."""
    for ip, expires in list(state.candidates.items()):
        if expires <= now:
            del state.candidates[ip]
    for ip, until in list(state.hold.items()):
        if until <= now:
            del state.hold[ip]


def remember_candidate(
    hass: HomeAssistant, entry: ConfigEntry, ip: str, now: datetime | None = None
) -> None:
    """Remember an address as a candidate for an entry (D3).

    The stored host is never a candidate, and at most MAX_CANDIDATES are
    kept, newest first. Addresses that fail usable_ip are refused here too,
    as a second guard behind async_step_dhcp. Remembering alone writes
    nothing (D1).
    """
    if ip == entry.data.get("host"):
        return
    if not usable_ip(ip):
        return
    moment = now or dt_util.utcnow()
    state = get_follow_state(hass, entry.entry_id)
    _prune_expired(state, moment)
    state.candidates.pop(ip, None)
    state.candidates[ip] = moment + CANDIDATE_TTL
    while len(state.candidates) > MAX_CANDIDATES:
        state.candidates.pop(next(iter(state.candidates)))


def drop_candidate(hass: HomeAssistant, entry_id: str, ip: str) -> None:
    """Forget a candidate that answered wrongly (D7)."""
    state = get_follow_state(hass, entry_id)
    state.candidates.pop(ip, None)


def hold_candidate(
    hass: HomeAssistant,
    entry_id: str,
    ip: str,
    duration: timedelta,
    now: datetime | None = None,
) -> None:
    """Keep credentials away from an address for a while (D7)."""
    state = get_follow_state(hass, entry_id)
    state.hold[ip] = (now or dt_util.utcnow()) + duration


def candidate_hosts(
    hass: HomeAssistant, entry: ConfigEntry, now: datetime | None = None
) -> list[str]:
    """Return usable, unheld candidates for an entry, newest first."""
    moment = now or dt_util.utcnow()
    state = get_follow_state(hass, entry.entry_id)
    _prune_expired(state, moment)
    stored_host = entry.data.get("host")
    return [
        ip
        for ip in reversed(list(state.candidates))
        if ip != stored_host and state.hold.get(ip, moment) <= moment
    ]


def note_success(hass: HomeAssistant, entry_id: str) -> None:
    """Clear failure memory after the stored host answered well."""
    state = get_follow_state(hass, entry_id)
    state.stored_failures = 0
    state.auth_fail_since = None


def note_stored_failure(hass: HomeAssistant, entry_id: str) -> int:
    """Count one more consecutive stored-host failure; return the total."""
    state = get_follow_state(hass, entry_id)
    state.stored_failures += 1
    return state.stored_failures


def grace_expired(hass: HomeAssistant, entry_id: str, now: datetime) -> bool:
    """Return True when the 401 grace ran out without a good poll (D8)."""
    state = get_follow_state(hass, entry_id)
    if state.auth_fail_since is None:
        return False
    return now - state.auth_fail_since >= AUTH_GRACE


async def async_probe_mac(
    hass: HomeAssistant, host: str, username: str, password: str
) -> ProbeResult:
    """Ask what MAC answers at a candidate address (D7).

    Uses the stored credentials on its own session. Never raises and never
    logs credentials or MACs; the caller decides what a result means.
    """
    session = async_create_clientsession(
        hass, cookie_jar=DummyCookieJar(), trust_env=False
    )
    client = None
    try:
        client = GoCoaxClient(
            host=host,
            username=username,
            password=password,
            session=session,
            timeout=PROBE_TIMEOUT,
        )
        mac = await client.get_mac_address()
        if not mac:
            return ProbeResult(mac=None, auth_failed=False)
        return ProbeResult(mac=mac, auth_failed=False)
    except GoCoaxAuthError:
        return ProbeResult(mac=None, auth_failed=True)
    except (
        GoCoaxConnectionError,
        GoCoaxParseError,
        GoCoaxTimeoutError,
        ValueError,
        Exception,
    ):
        LOG.debug("Probe of a candidate address got no usable answer")
        return ProbeResult(mac=None, auth_failed=False)
    finally:
        try:
            if client is not None:
                await client.close()
        except Exception:  # noqa: BLE001 - a probe must never raise
            LOG.debug("Probe client close failed")
        try:
            await session.close()
        except Exception:  # noqa: BLE001 - a probe must never raise
            LOG.debug("Probe session close failed")
