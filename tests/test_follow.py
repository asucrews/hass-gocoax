"""Address following: DHCP hints, verified moves, holds and the 401 grace."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from pathlib import Path
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax import follow as follow_module
from custom_components.gocoax.config_flow import GoCoaxConfigFlow
from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.coordinator import GoCoaxCoordinator
from custom_components.gocoax.follow import (
    candidate_hosts,
    followable_host,
    get_follow_state,
    remember_candidate,
    usable_ip,
)
from custom_components.gocoax.pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
)

# Documentation-range addresses and locally administered MACs (D15).
OLD_HOST = "192.0.2.21"
NEW_HOST = "198.51.100.21"
NEW_HOST_2 = "198.51.100.22"
DEAD_HOST = "192.0.2.22"
MAC_A = "02:00:00:00:00:0a"
MAC_B = "02:00:00:00:00:0b"
PEER_MAC = "02:00:00:00:00:0c"


def _conn_error() -> GoCoaxConnectionError:
    return GoCoaxConnectionError("dead")


def _entry(
    host: str = OLD_HOST, mac: str = MAC_A, title: str | None = None
) -> MockConfigEntry:
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=title if title is not None else f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "gocoax",
        },
        source=config_entries.SOURCE_USER,
        unique_id=mac,
    )


def _status(mock_adapter_status, mac: str, host: str):
    return dataclasses.replace(
        mock_adapter_status, mac_address=mac, ip_address=host
    )


async def _dhcp_flow(hass: HomeAssistant, mac: str, ip: str):
    """Start a DHCP discovery flow for a MAC given without colons."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=ip, hostname="", macaddress=mac.replace(":", "")
        ),
    )


async def _setup_served_entry(hass, hosts, entry, mock_adapter_status):
    """Serve the entry's adapter at its stored host and set the entry up."""
    hosts[entry.data[CONF_HOST]] = {
        "mac": entry.unique_id,
        "status": _status(
            mock_adapter_status, entry.unique_id, entry.data[CONF_HOST]
        ),
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _reauth_flows(hass: HomeAssistant, entry) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
        and flow["context"].get("entry_id") == entry.entry_id
    ]


def test_usable_ip() -> None:
    """Only private, non-special IPv4 literals may receive credentials (D5)."""
    assert usable_ip("192.0.2.21")
    assert usable_ip("198.51.100.21")
    assert usable_ip("10.0.0.5")
    assert not usable_ip("100.64.0.1")
    assert not usable_ip("8.8.8.8")
    assert not usable_ip("127.0.0.1")
    assert not usable_ip("169.254.1.1")
    assert not usable_ip("224.0.0.1")
    assert not usable_ip("0.0.0.0")
    assert not usable_ip("0.0.0.1")
    assert not usable_ip("0.255.255.255")
    assert not usable_ip("192.0.0.1")
    assert not usable_ip("192.0.0.170")
    assert not usable_ip("198.18.0.1")
    assert not usable_ip("198.19.255.254")
    assert not usable_ip("255.255.255.255")
    assert not usable_ip("fd00::1")
    assert not usable_ip("192.0.2.21:80")
    assert not usable_ip("gocoax-lan")
    assert not usable_ip("")


def test_followable_host() -> None:
    """Only bare IPv4 literals are ever rewritten (D6)."""
    assert followable_host("192.0.2.21")
    assert not followable_host("gocoax-lan")
    assert not followable_host("192.0.2.21:80")
    assert not followable_host("fd00::1")
    assert not followable_host("")
    assert not followable_host(None)


async def test_dhcp_unchanged_ip_aborts_without_probes(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """The normal sighting at each start aborts, probes nothing, writes nothing."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    before = dict(entry.data)
    created.clear()

    result = await _dhcp_flow(hass, MAC_A, OLD_HOST)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == before
    assert created == []
    assert get_follow_state(hass, entry.entry_id).candidates == {}


async def test_dhcp_unknown_mac_aborts_without_entry_or_form(
    hass: HomeAssistant, host_client_factory
) -> None:
    """A sighting no entry matches aborts without creating anything."""
    _hosts, created = host_client_factory

    result = await _dhcp_flow(hass, PEER_MAC, NEW_HOST)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert created == []


async def test_dhcp_mac_matches_without_colons(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A MAC given without colons matches the colon form (fact 4).

    HA lowercases the sighting before the flow runs, so only the lowercase
    no-colon form is exercised here; format_mac handles any case.
    """
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=NEW_HOST, hostname="", macaddress=MAC_A.replace(":", "")
        ),
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert NEW_HOST in get_follow_state(hass, entry.entry_id).candidates


async def test_dhcp_second_flow_aborts_in_progress(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A second flow for the same MAC aborts while the first is open (A3)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    gated_set_unique_id, opened, release = _claim_gate()
    with patch.object(
        GoCoaxConfigFlow, "async_set_unique_id", gated_set_unique_id
    ):
        first = hass.async_create_task(_dhcp_flow(hass, MAC_A, NEW_HOST))
        await opened.wait()
        second = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        assert second["type"] == FlowResultType.ABORT
        assert second["reason"] == "already_in_progress"
        release.set()
        first_result = await first

    await hass.async_block_till_done()
    assert first_result["type"] == FlowResultType.ABORT
    assert first_result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_dhcp_second_sighting_remembered_while_first_open(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A second new address is remembered even though its flow aborts (A3)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    gated_set_unique_id, opened, release = _claim_gate()
    with patch.object(
        GoCoaxConfigFlow, "async_set_unique_id", gated_set_unique_id
    ):
        first = hass.async_create_task(_dhcp_flow(hass, MAC_A, NEW_HOST))
        await opened.wait()
        second = await _dhcp_flow(hass, MAC_A, NEW_HOST_2)
        assert second["type"] == FlowResultType.ABORT
        assert second["reason"] == "already_in_progress"
        release.set()
        first_result = await first

    await hass.async_block_till_done()
    assert first_result["type"] == FlowResultType.ABORT
    # Newest first: the lost sighting leads once the stored host fails.
    assert candidate_hosts(hass, entry) == [NEW_HOST_2, NEW_HOST]

    hosts[OLD_HOST] = {"error": _conn_error()}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    hosts[NEW_HOST_2] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST_2),
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST_2


async def test_dhcp_flow_does_not_wait_for_nudge(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """The flow returns while its poll nudge is still running (A3)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    entered = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()

    async def _blocked_refresh(*_args, **_kwargs):
        entered.set()
        await release.wait()
        finished.set()

    with patch.object(
        GoCoaxCoordinator, "async_request_refresh", side_effect=_blocked_refresh
    ):
        result = await asyncio.wait_for(_dhcp_flow(hass, MAC_A, NEW_HOST), 5)
        assert entered.is_set()
        assert not finished.is_set()
        assert result["type"] == FlowResultType.ABORT
        assert NEW_HOST in get_follow_state(hass, entry.entry_id).candidates
        release.set()
        await hass.async_block_till_done()

    assert finished.is_set()


async def test_dhcp_nudge_cancelled_on_unload(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """Unloading the entry cleans up a still-running poll nudge (A3)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    entered = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()

    async def _blocked_refresh(*_args, **_kwargs):
        entered.set()
        await release.wait()
        finished.set()

    with patch.object(
        GoCoaxCoordinator, "async_request_refresh", side_effect=_blocked_refresh
    ):
        result = await asyncio.wait_for(_dhcp_flow(hass, MAC_A, NEW_HOST), 5)
        assert result["type"] == FlowResultType.ABORT
        await entered.wait()
        assert await hass.config_entries.async_unload(entry.entry_id)
        release.set()
        await hass.async_block_till_done()

    assert not finished.is_set()
    assert "Unexpected error fetching" not in caplog.text


async def test_dhcp_sighting_during_open_reauth_is_followed(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A sighting while a reauth flow sits open is still honored (A3)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    hosts[OLD_HOST] = {"error": _conn_error()}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }

    reauth = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=dict(entry.data),
    )
    assert reauth["type"] == FlowResultType.FORM

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    assert NEW_HOST in get_follow_state(hass, entry.entry_id).candidates

    await _wait_for_stored_failures(hass, entry)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_dhcp_hostname_entry_and_unusable_ip_remember_nothing(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Hostname entries never follow, and 100.64.0.1 is not a usable candidate."""
    hosts, created = host_client_factory
    hosts["gocoax-lan"] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, "gocoax-lan"),
    }
    entry = _entry(host="gocoax-lan")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    created.clear()

    result = await _dhcp_flow(hass, MAC_A, "100.64.0.1")
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert get_follow_state(hass, entry.entry_id).candidates == {}
    assert "100.64.0.1" not in created
    assert entry.data[CONF_HOST] == "gocoax-lan"


async def test_dhcp_hostname_entry_never_rewritten(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A hostname entry keeps DNS handling: a usable claim is not remembered."""
    hosts, created = host_client_factory
    hosts["gocoax-lan"] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, "gocoax-lan"),
    }
    entry = _entry(host="gocoax-lan")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    created.clear()

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert get_follow_state(hass, entry.entry_id).candidates == {}
    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == "gocoax-lan"


async def test_follow_while_running_after_two_failures(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """DHCP claim + 2 failing polls moves the entry with exactly 1 reload."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    created.clear()

    hosts[OLD_HOST] = {"error": _conn_error()}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.title == f"goCoax ({NEW_HOST})"
    assert mock_reload.await_count == 1
    assert NEW_HOST in created
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_moca_version"
    )
    assert entity_id is not None
    assert hass.states.get(entity_id).state == "2.5"


async def test_one_failing_poll_probes_nothing(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A single connection failure never contacts a candidate (guard)."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    async with _count_polls() as polls:
        result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()
        await _wait_for_polls(polls, 1)
    assert result["type"] == FlowResultType.ABORT
    created.clear()

    hosts[OLD_HOST] = {"error": _conn_error()}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_healthy_stored_host_never_probed(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """While the adapter answers at home, a claim elsewhere gets no probe."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    created.clear()

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_follow_at_setup_dead_host(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A SETUP_RETRY entry is reloaded and follows in the same setup attempt."""
    hosts, created = host_client_factory
    entry = _entry()
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT

    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data[CONF_HOST] == NEW_HOST
    # The DHCP-step reload ran, but the follow scheduled none of its own.
    assert mock_reload.await_count == 1
    assert entry.title == f"goCoax ({NEW_HOST})"
    assert entry.runtime_data.data.mac_address == MAC_A
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_moca_version"
    )
    assert hass.states.get(entity_id).state == "2.5"


async def test_follow_at_setup_wrong_adapter(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """The stored host answers another MAC; the entry follows its own adapter."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {
        "mac": MAC_B,
        "status": _status(mock_adapter_status, MAC_B, OLD_HOST),
    }
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data[CONF_HOST] == NEW_HOST
    # Nothing from the wrong adapter was ever recorded.
    assert entry.runtime_data.data.mac_address == MAC_A
    assert entry.runtime_data.data.moca_version == "2.5"


async def test_follow_at_setup_titles_and_identity(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """The default title follows; a custom title and every identity stay."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(
        hass, hosts, _entry(title="My MoCA Link"), mock_adapter_status
    )

    def _identity_snapshot(entry):
        dev_reg = dr.async_get(hass)
        device = dev_reg.async_get_device_by_identifier(
            ("gocoax", MAC_A), entry.entry_id
        )
        ent_reg = er.async_get(hass)
        pairs = sorted(
            (ent.entity_id, ent.unique_id)
            for ent in er.async_entries_for_device(ent_reg, device.id)
        )
        return device, pairs

    device_before, pairs_before = _identity_snapshot(entry)

    hosts[OLD_HOST] = {"error": _conn_error()}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    await _wait_for_stored_failures(hass, entry)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.title == "My MoCA Link"
    device_after, pairs_after = _identity_snapshot(entry)
    assert device_after.id == device_before.id
    assert pairs_after == pairs_before
    assert device_after.identifiers == {("gocoax", MAC_A)}
    assert ("mac", MAC_A) in device_after.connections
    assert device_after.name == f"goCoax {NEW_HOST}"


async def test_follow_at_setup_from_setup_error(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """A SETUP_ERROR entry (401 after the grace) is reloaded and follows."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {"auth": True}
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    freezer.tick(10 * 60 + 1)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data[CONF_HOST] == NEW_HOST
    # The DHCP-step reload ran, but the follow scheduled none of its own.
    assert mock_reload.await_count == 1


async def test_dead_candidate_held_then_retried(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """A dead candidate is held 60 s: no re-probe inside, a new one after."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    async with _count_polls() as polls:
        await _dhcp_flow(hass, MAC_A, DEAD_HOST)
        await hass.async_block_till_done()
        await _wait_for_polls(polls, 1)
    hosts[OLD_HOST] = {"error": _conn_error()}
    created.clear()

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert DEAD_HOST not in created

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert created.count(DEAD_HOST) == 1
    assert entry.data[CONF_HOST] == OLD_HOST

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert created.count(DEAD_HOST) == 1

    freezer.tick(61)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert created.count(DEAD_HOST) == 2
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_wrong_and_unauthorized_candidates_dropped(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Another MAC or a 401 drops the candidate and holds it for 10 min."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    hosts[NEW_HOST] = {
        "mac": MAC_B,
        "status": _status(mock_adapter_status, MAC_B, NEW_HOST),
    }
    hosts[NEW_HOST_2] = {"auth": True}

    async with _count_polls() as polls:
        await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await _dhcp_flow(hass, MAC_A, NEW_HOST_2)
        await hass.async_block_till_done()
        # One nudge suffices; the second shares the 10 s debounce cooldown.
        await _wait_for_polls(polls, 1)
    hosts[OLD_HOST] = {"error": _conn_error()}
    created.clear()

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert NEW_HOST not in created
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert created.count(NEW_HOST) == 1
    assert created.count(NEW_HOST_2) == 1
    assert entry.data[CONF_HOST] == OLD_HOST
    from custom_components.gocoax.follow import candidate_hosts

    assert candidate_hosts(hass, entry) == []

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert created.count(NEW_HOST) == 1
    assert created.count(NEW_HOST_2) == 1


async def test_candidate_expires_after_an_hour(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """A candidate older than an hour is never contacted."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    freezer.tick(3601)
    hosts[OLD_HOST] = {"error": _conn_error()}
    created.clear()

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_grace_no_candidate_no_reauth(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A 401 with no candidate raises UpdateFailed; polling goes on, no reauth."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    hosts[OLD_HOST] = {"auth": True}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data.failure_key == "auth_check_move"
    assert _reauth_flows(hass, entry) == []
    # Last good data is kept and the entry stays pollable.
    assert entry.runtime_data.data.mac_address == MAC_A
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_moca_version"
    )
    assert hass.states.get(entity_id).state == "unavailable"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _reauth_flows(hass, entry) == []


async def test_grace_expiry_starts_reauth(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """After 10 min of 401s the next poll asks for reauth."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    hosts[OLD_HOST] = {"auth": True}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _reauth_flows(hass, entry) == []

    freezer.tick(10 * 60 + 1)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert len(_reauth_flows(hass, entry)) == 1


async def test_grace_follow_no_reauth(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A 401 with a verifiable candidate follows instead of asking reauth."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    hosts[OLD_HOST] = {"auth": True}
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert _reauth_flows(hass, entry) == []


async def test_success_resets_grace(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A good poll clears the 401 timer."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    hosts[OLD_HOST] = {"auth": True}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert get_follow_state(hass, entry.entry_id).auth_fail_since is not None

    hosts[OLD_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, OLD_HOST),
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    state = get_follow_state(hass, entry.entry_id)
    assert state.auth_fail_since is None
    assert state.stored_failures == 0


def _setup_move_scenario(hosts, entry, mock_adapter_status, new_host):
    """Serve the entry's adapter at a new address and kill the stored one."""
    hosts[new_host] = {
        "mac": entry.unique_id,
        "status": _status(mock_adapter_status, entry.unique_id, new_host),
    }
    hosts[entry.data[CONF_HOST]] = {"error": _conn_error()}


async def _wait_for_stored_failures(hass, entry, minimum: int = 1) -> None:
    """Wait until background nudges have failed (A3 schedules them async)."""
    for _ in range(500):
        if get_follow_state(hass, entry.entry_id).stored_failures >= minimum:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background nudge did not poll in time")


@contextlib.asynccontextmanager
async def _count_polls():
    """Count coordinator polls while background nudges run (A3)."""
    counter = {"n": 0}
    real_update = GoCoaxCoordinator._async_update_data

    async def _counting_update(self):
        counter["n"] += 1
        return await real_update(self)

    with patch.object(GoCoaxCoordinator, "_async_update_data", _counting_update):
        yield counter


async def _wait_for_polls(counter: dict, minimum: int) -> None:
    """Wait until the counted polls have run."""
    for _ in range(500):
        if counter["n"] >= minimum:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background nudge did not poll in time")


def _claim_gate():
    """Hold the first unique-ID claim open to model overlapping sightings (A3)."""
    real_set_unique_id = GoCoaxConfigFlow.async_set_unique_id
    opened = asyncio.Event()
    release = asyncio.Event()
    claimed: list = []

    async def _gated_set_unique_id(self, unique_id, **kwargs):
        result = await real_set_unique_id(self, unique_id, **kwargs)
        if not claimed:
            claimed.append(unique_id)
            opened.set()
            await release.wait()
        return result

    return _gated_set_unique_id, opened, release


async def test_follow_abandoned_when_entry_reconfigured_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A host change mid-probe is left alone: no write, no reload (A1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    other_new = "198.51.100.23"
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)
    hosts[other_new] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, other_new),
    }

    real_probe = follow_module.async_probe_mac

    async def _probe_then_reconfigure(hass, host, username, password):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: other_new}
        )
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with (
        patch(
            "custom_components.gocoax.coordinator.async_probe_mac",
            side_effect=_probe_then_reconfigure,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == other_new
    assert mock_reload.await_count == 0
    assert "UnknownEntry" not in caplog.text
    assert "Unexpected error fetching" not in caplog.text


async def test_follow_abandoned_when_entry_renamed_to_hostname_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A hostname change mid-probe is left alone: no write, no reload (A1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)

    real_probe = follow_module.async_probe_mac

    async def _probe_then_rename(hass, host, username, password):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: "gocoax-lan"}
        )
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with (
        patch(
            "custom_components.gocoax.coordinator.async_probe_mac",
            side_effect=_probe_then_rename,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == "gocoax-lan"
    assert mock_reload.await_count == 0
    assert "UnknownEntry" not in caplog.text
    assert "Unexpected error fetching" not in caplog.text


async def test_follow_abandoned_when_password_changes_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A password change mid-probe keeps the new credentials: no write (N1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)
    new_password = "changed-during-probe"

    real_probe = follow_module.async_probe_mac

    async def _probe_then_change_password(hass, host, username, password):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PASSWORD: new_password}
        )
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with (
        patch(
            "custom_components.gocoax.coordinator.async_probe_mac",
            side_effect=_probe_then_change_password,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == OLD_HOST
    assert entry.data[CONF_PASSWORD] == new_password
    assert mock_reload.await_count == 0
    assert "Unexpected error fetching" not in caplog.text


async def test_follow_abandoned_when_username_changes_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A username change mid-probe is left alone: no write, no reload (N1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)

    real_probe = follow_module.async_probe_mac

    async def _probe_then_change_username(hass, host, username, password):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_USERNAME: "changed-admin"}
        )
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with (
        patch(
            "custom_components.gocoax.coordinator.async_probe_mac",
            side_effect=_probe_then_change_username,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == OLD_HOST
    assert entry.data[CONF_USERNAME] == "changed-admin"
    assert mock_reload.await_count == 0
    assert "Unexpected error fetching" not in caplog.text


async def test_follow_abandoned_before_hold_when_entry_changes_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A change mid-probe records no hold or drop for the new config (A1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)
    # The candidate serves another adapter: only hold/drop are at stake.
    hosts[NEW_HOST] = {
        "mac": MAC_B,
        "status": _status(mock_adapter_status, MAC_B, NEW_HOST),
    }

    real_probe = follow_module.async_probe_mac

    async def _probe_then_reconfigure(hass, host, username, password):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: "gocoax-lan"}
        )
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with patch(
        "custom_components.gocoax.coordinator.async_probe_mac",
        side_effect=_probe_then_reconfigure,
    ):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    state = get_follow_state(hass, entry.entry_id)
    assert NEW_HOST in state.candidates
    assert NEW_HOST not in state.hold
    assert entry.data[CONF_HOST] == "gocoax-lan"


async def test_follow_abandoned_when_entry_removed_during_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A removal mid-probe writes and schedules nothing, with no traceback (A1)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    _setup_move_scenario(hosts, entry, mock_adapter_status, NEW_HOST)

    real_probe = follow_module.async_probe_mac

    async def _probe_then_remove(hass, host, username, password):
        await hass.config_entries.async_remove(entry.entry_id)
        return await real_probe(hass, host, username, password)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    coordinator = entry.runtime_data
    with (
        patch(
            "custom_components.gocoax.coordinator.async_probe_mac",
            side_effect=_probe_then_remove,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert mock_reload.await_count == 0
    assert "UnknownEntry" not in caplog.text
    assert "Unexpected error fetching" not in caplog.text


async def test_holds_outlast_a_minute(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, freezer
) -> None:
    """Dropped candidates stay dropped past a minute; no re-probe (A5)."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    hosts[NEW_HOST] = {
        "mac": MAC_B,
        "status": _status(mock_adapter_status, MAC_B, NEW_HOST),
    }
    hosts[NEW_HOST_2] = {"auth": True}

    async with _count_polls() as polls:
        await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await _dhcp_flow(hass, MAC_A, NEW_HOST_2)
        await hass.async_block_till_done()
        await _wait_for_polls(polls, 1)
    hosts[OLD_HOST] = {"error": _conn_error()}
    created.clear()

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    # Both are gone from the candidates right away, after a single probe each.
    assert get_follow_state(hass, entry.entry_id).candidates == {}
    assert created.count(NEW_HOST) == 1
    assert created.count(NEW_HOST_2) == 1

    freezer.tick(61)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert created.count(NEW_HOST) == 1
    assert created.count(NEW_HOST_2) == 1
    assert entry.data[CONF_HOST] == OLD_HOST

    # A fresh sighting re-remembers them, but the 10-minute hold still
    # keeps credentials away past the minute mark.
    await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await _dhcp_flow(hass, MAC_A, NEW_HOST_2)
    await hass.async_block_till_done()
    assert get_follow_state(hass, entry.entry_id).candidates != {}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert created.count(NEW_HOST) == 1
    assert created.count(NEW_HOST_2) == 1
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_hostname_reconfigure_keeps_leftover_candidate_grounded(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A hostname entry never follows, even with a remembered candidate (A5)."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    assert NEW_HOST in get_follow_state(hass, entry.entry_id).candidates

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOST: "gocoax-lan"}
    )
    assert entry.data[CONF_HOST] == "gocoax-lan"

    hosts[OLD_HOST] = {"error": _conn_error()}
    created.clear()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert NEW_HOST not in created
    assert entry.data[CONF_HOST] == "gocoax-lan"


async def test_setup_401_shows_move_check_reason(
    hass: HomeAssistant, host_client_factory
) -> None:
    """A 401 during setup retries with the translated move-check reason (A5)."""
    hosts, _created = host_client_factory
    hosts[OLD_HOST] = {"auth": True}
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert entry.reason is not None
    assert "checking whether the adapter moved" in entry.reason
    assert entry.error_reason_translation_key == "auth_check_move"


async def test_dhcp_sighting_for_disabled_entry_nudges_nothing(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A sighting for a disabled entry remembers and nudges nothing (A5)."""
    from homeassistant.config_entries import ConfigEntryDisabler

    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    assert await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    created.clear()

    with patch.object(
        GoCoaxCoordinator, "async_request_refresh",
        wraps=GoCoaxCoordinator.async_request_refresh,
    ) as mock_refresh:
        result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert get_follow_state(hass, entry.entry_id).candidates == {}
    assert mock_refresh.await_count == 0
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_manifest_registers_dhcp() -> None:
    """The manifest opts this domain into DHCP discovery for known devices."""
    manifest = json.loads(
        (
            Path(__file__).resolve().parent.parent
            / "custom_components"
            / "gocoax"
            / "manifest.json"
        ).read_text()
    )
    assert {"registered_devices": True} in manifest["dhcp"]


async def test_dhcp_unusable_claims_reach_no_candidate_or_probe(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Unusable claims are dropped by the DHCP step itself, not just downstream (N1)."""
    hosts, created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    created.clear()

    with patch(
        "custom_components.gocoax.config_flow.remember_candidate",
        wraps=remember_candidate,
    ) as mock_remember:
        for ip in ("100.64.0.1", "169.254.9.9", "8.8.8.8"):
            result = await _dhcp_flow(hass, MAC_A, ip)
            assert result["type"] == FlowResultType.ABORT
        await hass.async_block_till_done()
        assert mock_remember.call_count == 0

    assert get_follow_state(hass, entry.entry_id).candidates == {}

    # Even after the stored host fails, nothing is probed and nothing moves.
    hosts[OLD_HOST] = {"error": _conn_error()}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert created == []
    assert entry.data[CONF_HOST] == OLD_HOST


async def test_remember_candidate_refuses_unusable_addresses(
    hass: HomeAssistant,
) -> None:
    """remember_candidate is a second guard behind async_step_dhcp (N3)."""
    entry = _entry()
    for ip in (
        "100.64.0.1",
        "169.254.9.9",
        "8.8.8.8",
        "0.1.2.3",
        "192.0.0.1",
        "198.18.0.1",
        "gocoax-lan",
        "",
    ):
        remember_candidate(hass, entry, ip)
    assert get_follow_state(hass, entry.entry_id).candidates == {}
    remember_candidate(hass, entry, NEW_HOST)
    assert NEW_HOST in get_follow_state(hass, entry.entry_id).candidates


async def test_follow_fetch_failure_reloads_once(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """A verified move whose fetch fails still reloads exactly once (N4)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    hosts[NEW_HOST] = {"mac": MAC_A, "fetch_error": _conn_error()}
    hosts[OLD_HOST] = {"error": _conn_error()}

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert mock_reload.await_count == 1
    assert _reauth_flows(hass, entry) == []
    # The failure is normalized, not an "unexpected" traceback-logging error.
    assert "Unexpected error fetching" not in caplog.text

    # No loop: the reloaded setup polls the new host, fails, and schedules
    # nothing new, because the stored host is never its own candidate.

    follow_up = GoCoaxCoordinator(hass, entry)
    try:
        await follow_up.async_refresh()
    finally:
        await follow_up.async_shutdown()
    await hass.async_block_till_done()
    assert mock_reload.await_count == 1
    assert _reauth_flows(hass, entry) == []


async def test_follow_fetch_401_no_early_reauth(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A 401 on the post-write fetch stays an UpdateFailed; no reauth yet (N4)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)

    hosts[NEW_HOST] = {"mac": MAC_A, "fetch_error": GoCoaxAuthError("Auth failed")}
    hosts[OLD_HOST] = {"error": _conn_error()}

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == NEW_HOST
    assert mock_reload.await_count == 1
    # The reloaded setup sees the 401 inside the grace: still no reauth.
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert _reauth_flows(hass, entry) == []


async def test_follow_at_setup_fetch_failure_no_extra_reload(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A setup-time follow whose fetch fails retries without another reload (N4)."""
    hosts, _created = host_client_factory
    entry = _entry()
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    hosts[NEW_HOST] = {"mac": MAC_A, "fetch_error": _conn_error()}

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert entry.data[CONF_HOST] == NEW_HOST
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert mock_reload.await_count == 1
    assert _reauth_flows(hass, entry) == []

    # The adapter recovers; the next reload completes the same setup.
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": _status(mock_adapter_status, MAC_A, NEW_HOST),
    }
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.runtime_data.data.mac_address == MAC_A


async def test_follow_fetch_wrong_adapter_records_nothing(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Probe says MAC_A but the fetch serves another adapter: no data lands (M13)."""
    hosts, _created = host_client_factory
    entry = await _setup_served_entry(hass, hosts, _entry(), mock_adapter_status)
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{MAC_A}_moca_version"
    )
    assert entity_id is not None

    intruder_moca = "9.9-intruder-adapter"
    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": dataclasses.replace(
            _status(mock_adapter_status, MAC_B, NEW_HOST),
            moca_version=intruder_moca,
        ),
    }
    hosts[OLD_HOST] = {"error": _conn_error()}

    seen: list = []

    def _collect(event):
        new_state = event.data.get("new_state")
        if new_state is not None:
            seen.append((event.data["entity_id"], new_state.state))

    hass.bus.async_listen("state_changed", _collect)

    result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    await _wait_for_stored_failures(hass, entry)

    coordinator = entry.runtime_data
    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    # The probe-sanctioned host write happened, but the intruder's data did not.
    assert entry.data[CONF_HOST] == NEW_HOST
    assert coordinator.data.mac_address == MAC_A
    assert (entity_id, intruder_moca) not in seen
    # One reload so the device settles on the new address; the reloaded
    # setup keeps failing on the mismatch without scheduling another.
    assert mock_reload.await_count == 1
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY


    follow_up = GoCoaxCoordinator(hass, entry)
    try:
        await follow_up.async_refresh()
    finally:
        await follow_up.async_shutdown()
    await hass.async_block_till_done()
    assert mock_reload.await_count == 1


async def test_follow_at_setup_fetch_wrong_adapter_no_entities(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Setup follow whose fetch serves another adapter attaches nothing (M13)."""
    hosts, _created = host_client_factory
    entry = _entry()
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    hosts[NEW_HOST] = {
        "mac": MAC_A,
        "status": dataclasses.replace(
            _status(mock_adapter_status, MAC_B, NEW_HOST),
            moca_version="9.9-intruder-adapter",
        ),
    }

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _dhcp_flow(hass, MAC_A, NEW_HOST)
        await hass.async_block_till_done()
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT

    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert entry.reason is not None and "different goCoax adapter" in entry.reason
    # The reason names the address the entry now points at (A4), not the old one.
    assert NEW_HOST in entry.reason
    assert OLD_HOST not in entry.reason
    # The DHCP-step reload ran, but the follow scheduled none of its own (N2).
    assert mock_reload.await_count == 1
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []
