"""Coordinator polling: full-poll rules, backoff, lock, outage lines (T3).

Uses TEST-NET documentation addresses only; no real hardware or network.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.coordinator import GoCoaxCoordinator
from custom_components.gocoax.diagnostics import async_get_config_entry_diagnostics
from custom_components.gocoax.pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
)

from .conftest import MOCK_HOST, MOCK_MAC, MOCK_PASSWORD, MOCK_USERNAME

OTHER_MAC = "02:00:00:00:00:09"

# Documentation-range addresses for the follow-timing test (no real network).
OLD_HOST = "192.0.2.21"
NEW_HOST = "198.51.100.21"
MAC_A = "02:00:00:00:00:0a"


def _entry(
    host: str = MOCK_HOST,
    mac: str | None = MOCK_MAC,
    options: dict | None = None,
) -> MockConfigEntry:
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        options=options or {},
        source=config_entries.SOURCE_USER,
        unique_id=mac,
    )


def _coordinator(hass: HomeAssistant, entry: MockConfigEntry) -> GoCoaxCoordinator:
    entry.add_to_hass(hass)
    return GoCoaxCoordinator(hass, entry)


async def _poll(coordinator: GoCoaxCoordinator):
    """Run one poll through the real refresh path."""
    return await coordinator._async_update_data()  # noqa: SLF001


def _full_flags(mock_client) -> list:
    return [call.kwargs.get("full") for call in mock_client.get_status.await_args_list]


async def test_full_poll_rules_first_failure_and_clock(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
    freezer,
) -> None:
    """D2: first poll and post-failure polls are full; light in between."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    calls = {"n": 0}

    async def get_status(*args, **kwargs):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 5:
            mock_client.last_error_kind = "unreachable"
            raise GoCoaxConnectionError("dead")
        mock_client.last_poll_full = calls["n"] in (1, 3, 6)
        return status

    mock_client.get_status = AsyncMock(side_effect=get_status)

    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is True
    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is False

    # The 30 min clock restarts only on a full poll.
    freezer.tick(30 * 60)
    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is True
    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is False

    # A failed poll makes the next one full again.
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is True


@pytest.fixture
def mock_entry_status(mock_adapter_status):
    """An entry plus a status whose MAC matches it."""
    return mock_adapter_status, _entry()


async def test_light_polls_do_not_restart_full_clock_but_client_fulls_do(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
    freezer,
) -> None:
    """Note 2: the 30 min clock restarts on full polls only, whoever asked."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    full_on = {1, 4}

    async def get_status(*args, **kwargs):  # noqa: ARG001
        calls["n"] += 1
        # Poll 4 is a client-triggered full (topology change) answering a
        # light request.
        mock_client.last_poll_full = calls["n"] in full_on
        return status

    calls = {"n": 0}
    mock_client.get_status = AsyncMock(side_effect=get_status)

    await _poll(coordinator)  # t=0, full requested, full answered
    freezer.tick(10 * 60)
    await _poll(coordinator)  # t=10, light
    assert _full_flags(mock_client)[-1] is False
    freezer.tick(10 * 60)
    await _poll(coordinator)  # t=20, light
    assert _full_flags(mock_client)[-1] is False
    freezer.tick(5 * 60)
    await _poll(coordinator)  # t=25, light requested, client went full
    assert _full_flags(mock_client)[-1] is False
    freezer.tick(10 * 60)
    await _poll(coordinator)  # t=35, 10 min after the client full: light
    assert _full_flags(mock_client)[-1] is False
    freezer.tick(20 * 60)
    await _poll(coordinator)  # t=55, 30 min after the client full: full
    assert _full_flags(mock_client)[-1] is True


async def test_outage_line_pairs_hours_with_requests(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
    freezer,
    caplog,
) -> None:
    """A1: after 55 h of steady polling the line says 55 h, not 0 h."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    calls = {"n": 0}

    async def get_status(*args, **kwargs):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] in (12, 14):
            mock_client.last_error_kind = "refused"
            raise GoCoaxConnectionError("dead")
        mock_client.last_poll_full = False
        return status

    mock_client.get_status = AsyncMock(side_effect=get_status)
    caplog.set_level(logging.INFO, logger="custom_components.gocoax.coordinator")

    for _ in range(11):
        freezer.tick(5 * 60 * 60)
        await _poll(coordinator)
    # About 58 requests an hour on 3 nodes, so about 3200 after 55 h.
    mock_client.requests = 3200
    freezer.tick(60)
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "stopped answering" in record.message
    ]
    assert len(warnings) == 1
    assert "after 55.0 h and 3200 requests" in warnings[0].message

    # A second outage after the recovery counts from the recovery.
    await _poll(coordinator)
    freezer.tick(5 * 60 * 60)
    mock_client.requests = 3300
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "stopped answering" in record.message
    ]
    assert len(warnings) == 2
    assert "after 5.0 h and 100 requests" in warnings[1].message


async def test_follow_resets_evidence_epoch(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """A1: after a follow the hours and requests count from the move."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    entry = _entry(host=OLD_HOST, mac=MAC_A)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data

    freezer.tick(55 * 60 * 60)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    hosts[OLD_HOST] = {"error": GoCoaxConnectionError("dead")}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await _dhcp_sighting(hass, MAC_A, NEW_HOST)
    await _wait_for(lambda: coordinator._poll_failures >= 1)  # noqa: SLF001
    await hass.async_block_till_done()
    freezer.tick(60)
    await coordinator.async_refresh()
    # The nudge failure opened an outage, so the follow success closed it as
    # a recovery: the epoch starts at the move, with the new client's count
    # at that moment as the baseline (no answered_since on old code at all).
    polling = coordinator.polling_diagnostics()
    assert polling["answered_since"] == dt_util.utcnow().isoformat()
    assert polling["requests_since_back"] == 0
    await hass.async_block_till_done()
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_follow_without_outage_starts_epoch(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """Fix 1: a follow with no open outage still starts a fresh epoch."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    entry = _entry(host=OLD_HOST, mac=MAC_A)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    for _ in range(11):
        freezer.tick(5 * 60 * 60)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    from custom_components.gocoax.follow import remember_candidate

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    remember_candidate(hass, entry, NEW_HOST)
    freezer.tick(60)
    # The real verified-follow path: new client, epoch reset, entry write.
    # No outage is open, so only the follow reset can start the epoch here;
    # dropping it leaves answered_since at the 55 h old coordinator start.
    status = await coordinator._async_follow_verified(NEW_HOST)  # noqa: SLF001
    assert status.mac_address == MAC_A
    polling = coordinator.polling_diagnostics()
    assert polling["answered_since"] == dt_util.utcnow().isoformat()
    assert polling["requests_since_back"] == 1
    await hass.async_block_till_done()
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_backoff_dead_adapter(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
    freezer,
    caplog,
) -> None:
    """W5: a dead adapter at 300 s is retried at 60, 300, 600, 900, 900."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    calls = {"n": 0}

    async def get_status(*args, **kwargs):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            mock_client.last_poll_full = True
            return status
        mock_client.last_error_kind = "unreachable"
        raise GoCoaxConnectionError("dead")

    mock_client.get_status = AsyncMock(side_effect=get_status)
    caplog.set_level(logging.INFO, logger="custom_components.gocoax.coordinator")

    await _poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=300)
    freezer.tick(60 * 60 + 120)

    expected = [60, 300, 600, 900, 900]
    for delay in expected:
        with pytest.raises(UpdateFailed):
            await _poll(coordinator)
        assert coordinator.update_interval == timedelta(seconds=delay)
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "stopped answering" in record.message
    ]
    assert len(warnings) == 1
    assert "(unreachable)" in warnings[0].message
    assert "after 1.0 h" in warnings[0].message
    assert "next check in 60 s" in warnings[0].message

    # Recovery: the first good poll is full, the interval returns, one line.
    mock_client.last_poll_full = True

    async def recover(*args, **kwargs):  # noqa: ARG001
        return status

    mock_client.get_status = AsyncMock(side_effect=recover)
    await _poll(coordinator)
    assert _full_flags(mock_client)[-1] is True
    assert coordinator.update_interval == timedelta(seconds=300)
    infos = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "answers again" in record.message
    ]
    assert len(infos) == 1


async def test_backoff_answered_failures_stay_at_interval(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
    freezer,
    caplog,
) -> None:
    """W5: the 401 path retries at 60, 300, 300 and reauths after 10 min."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    calls = {"n": 0}

    async def get_status(*args, **kwargs):  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            return status
        mock_client.last_error_kind = "auth"
        raise GoCoaxAuthError("denied")

    mock_client.get_status = AsyncMock(side_effect=get_status)
    caplog.set_level(logging.INFO, logger="custom_components.gocoax.coordinator")
    await _poll(coordinator)
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=60)
    assert coordinator.failure_key == "auth_check_move"
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=300)
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=300)
    # Note 4: one WARNING for the outage, worded for a login rejection.
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "rejected the login" in record.message
    ]
    assert len(warnings) == 1
    assert "(auth)" in warnings[0].message
    assert "stopped answering" not in warnings[0].message

    freezer.tick(10 * 60 + 1)
    with pytest.raises(ConfigEntryAuthFailed):
        await _poll(coordinator)

    # Recovery after the grace logs one INFO and restores the interval.
    mock_client.get_status = AsyncMock(return_value=status)
    await _poll(coordinator)
    assert coordinator.update_interval == timedelta(seconds=300)
    infos = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "answers again" in record.message
    ]
    assert len(infos) == 1


async def test_wrong_adapter_fails_in_same_poll_without_state_change(
    hass: HomeAssistant, mock_adapter_status, mock_coordinator_client, caplog
) -> None:
    """W3: another adapter at the address fails the poll; nothing recorded."""
    entry = _entry()
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    mock_client.get_status = AsyncMock(return_value=mock_adapter_status)
    caplog.set_level(logging.INFO, logger="custom_components.gocoax.coordinator")
    await coordinator.async_refresh()
    assert coordinator.data is mock_adapter_status

    other = dataclasses.replace(mock_adapter_status, mac_address=OTHER_MAC)
    mock_client.get_status = AsyncMock(return_value=other)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.failure_key == "wrong_adapter"
    assert coordinator.data is mock_adapter_status
    # Note 4: the outage line says another adapter answered, once only.
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "is answered by another adapter" in record.message
    ]
    assert len(warnings) == 1
    assert "(wrong_adapter)" in warnings[0].message
    assert "stopped answering" not in warnings[0].message

    mock_client.get_status = AsyncMock(return_value=mock_adapter_status)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    infos = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "answers again" in record.message
    ]
    assert len(infos) == 1


async def test_three_wrong_adapter_polls_stay_at_interval(
    hass: HomeAssistant, mock_adapter_status, mock_coordinator_client
) -> None:
    """A3: answered-but-wrong failures never double the delay."""
    entry = _entry()
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    other = dataclasses.replace(mock_adapter_status, mac_address=OTHER_MAC)
    mock_client.get_status = AsyncMock(return_value=other)
    for expected in (60, 300, 300):
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert coordinator.failure_key == "wrong_adapter"
        assert coordinator.update_interval == timedelta(seconds=expected)


async def test_consecutive_errors_reset_after_follow(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A4: a successful follow clears the consecutive-error count."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    entry = _entry(host=OLD_HOST, mac=MAC_A)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data

    hosts[OLD_HOST] = {"error": GoCoaxConnectionError("dead")}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await _dhcp_sighting(hass, MAC_A, NEW_HOST)
    # The nudge fails the stored host once; the next refresh follows.
    await _wait_for(lambda: coordinator._poll_failures >= 1)  # noqa: SLF001
    await hass.async_block_till_done()
    assert coordinator._consecutive_errors == 1  # noqa: SLF001
    await coordinator.async_refresh()
    assert coordinator._consecutive_errors == 0  # noqa: SLF001
    await hass.async_block_till_done()
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_wrong_adapter_wins_over_skipped_read_kind(
    hass: HomeAssistant, mock_adapter_status, mock_coordinator_client, caplog
) -> None:
    """A2: an optional 404 in the same poll doesn't hide a wrong adapter."""
    entry = _entry()
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    mock_client.get_status = AsyncMock(return_value=mock_adapter_status)
    await coordinator.async_refresh()
    assert coordinator.data is mock_adapter_status
    other = dataclasses.replace(mock_adapter_status, mac_address=OTHER_MAC)

    async def get_status(*args, **kwargs):  # noqa: ARG001
        # A skipped optional read set the kind mid-poll, as _exchange does.
        mock_client.last_error_kind = "http_404"
        return other

    mock_client.get_status = AsyncMock(side_effect=get_status)
    caplog.set_level(logging.INFO, logger="custom_components.gocoax.coordinator")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.failure_key == "wrong_adapter"
    assert coordinator.data is mock_adapter_status
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "is answered by another adapter" in record.message
    ]
    assert len(warnings) == 1
    assert "(wrong_adapter)" in warnings[0].message
    assert "http_404" not in warnings[0].message
    entry.runtime_data = coordinator
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["polling"]["last_error_kind"] == "wrong_adapter"


async def test_entry_without_unique_id_accepts_fresh_status(
    hass: HomeAssistant, mock_adapter_status, mock_coordinator_client
) -> None:
    """W3: without a unique ID the fresh full read is recorded as-is."""
    entry = _entry(mac=None)
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    other = dataclasses.replace(mock_adapter_status, mac_address=OTHER_MAC)
    mock_client.get_status = AsyncMock(return_value=other)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert coordinator.data is other


async def test_three_entries_share_one_poll_lock(
    hass: HomeAssistant, mock_adapter_status, mock_coordinator_client
) -> None:
    """W8: concurrent polls never overlap, even when one hangs."""
    mock_client = mock_coordinator_client
    intervals: list[tuple[float, float]] = []
    loop = asyncio.get_running_loop()

    async def get_status(*args, **kwargs):  # noqa: ARG001
        start = loop.time()
        await asyncio.sleep(0.2)
        intervals.append((start, loop.time()))
        return mock_adapter_status

    mock_client.get_status = AsyncMock(side_effect=get_status)
    coordinators = [
        _coordinator(hass, _entry(host=f"192.0.2.{10 + index}", mac=None))
        for index in range(3)
    ]
    await asyncio.gather(*(_poll(coordinator) for coordinator in coordinators))
    assert len(intervals) == 3
    for first in intervals:
        for second in intervals:
            if first is second:
                continue
            assert first[1] <= second[0] or second[1] <= first[0]


def _follow_status(mock_adapter_status, mac: str, host: str):
    return dataclasses.replace(mock_adapter_status, mac_address=mac, ip_address=host)


async def _dhcp_sighting(hass: HomeAssistant, mac: str, ip: str):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(ip=ip, hostname="", macaddress=mac.replace(":", "")),
    )


async def _wait_for(condition, timeout_s: float = 5.0) -> None:
    for _ in range(int(timeout_s / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


async def test_follow_within_two_minutes_at_long_interval(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """W6: sighting, 60 s re-check, then the move is followed."""
    hosts, created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    entry = _entry(host=OLD_HOST, mac=MAC_A)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=300)

    hosts[OLD_HOST] = {"error": GoCoaxConnectionError("dead")}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await _dhcp_sighting(hass, MAC_A, NEW_HOST)
    # The nudge polls at once and fails: the next check comes in 60 s.
    await _wait_for(lambda: coordinator._poll_failures >= 1)  # noqa: SLF001
    await hass.async_block_till_done()
    assert coordinator.update_interval == timedelta(seconds=60)

    # The 60 s re-check fails the stored host a second time and follows.
    freezer.tick(60)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_healthy_adapter_with_candidate_gets_no_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """W6: a candidate is only contacted after its stored host failed."""
    hosts, created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _follow_status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    entry = _entry(host=OLD_HOST, mac=MAC_A)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    created.clear()

    polls = {"n": 0}
    real_update = GoCoaxCoordinator._async_update_data

    async def counting(self):
        polls["n"] += 1
        return await real_update(self)

    with patch.object(GoCoaxCoordinator, "_async_update_data", counting):
        await _dhcp_sighting(hass, MAC_A, NEW_HOST)
        await _wait_for(lambda: polls["n"] >= 1)
        await hass.async_block_till_done()
    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_diagnostics_polling_block_has_no_identifiers(
    hass: HomeAssistant,
    mock_entry_status,
    mock_coordinator_client,
) -> None:
    """W9: the diagnostics polling block carries counters, no host or MAC."""
    status, entry = mock_entry_status
    coordinator = _coordinator(hass, entry)
    mock_client = mock_coordinator_client
    mock_client.get_status = AsyncMock(return_value=status)
    mock_client.requests = 12
    mock_client.session_starts = 1
    await _poll(coordinator)
    mock_client.get_status = AsyncMock(side_effect=GoCoaxConnectionError("dead"))
    mock_client.last_error_kind = "refused"
    with pytest.raises(UpdateFailed):
        await _poll(coordinator)

    entry.runtime_data = coordinator
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    polling = diagnostics["polling"]
    assert polling["configured_interval_s"] == 300
    assert polling["next_poll_s"] == 60
    assert polling["last_error_kind"] == "refused"
    assert polling["requests"] == 12
    assert polling["session_starts"] == 1
    assert polling["session_refreshes"] == 0
    assert polling["requests_since_back"] == 12
    dumped = json.dumps(diagnostics)
    assert MOCK_HOST not in dumped
    assert MOCK_MAC not in dumped
    assert MOCK_USERNAME not in dumped
