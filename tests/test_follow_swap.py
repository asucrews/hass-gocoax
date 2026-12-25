"""Swaps, shuffles and the credentials silence (D2 walk-throughs, D4, D15)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.pygocoax.exceptions import GoCoaxConnectionError

# Documentation-range addresses and locally administered MACs (D15).
IP_1 = "192.0.2.21"
IP_2 = "192.0.2.22"
IP_3 = "192.0.2.23"
NEW_IP_3 = "198.51.100.23"
NEW_IP_4 = "198.51.100.24"
MAC_A = "02:00:00:00:00:0a"
MAC_B = "02:00:00:00:00:0b"
MAC_C = "02:00:00:00:00:0c"
MOCA_A = "2.5-for-A"
MOCA_B = "2.5-for-B"
MOCA_C = "2.5-for-C"


async def _wait_for_reloads(mock_reload, count: int) -> None:
    """Wait until background nudges have scheduled their reloads (A3)."""
    for _ in range(500):
        if mock_reload.await_count >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nudge follow did not reload in time")


def _entry(host: str, mac: str, password: str = "gocoax") -> MockConfigEntry:
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: "admin",
            CONF_PASSWORD: password,
        },
        source=config_entries.SOURCE_USER,
        unique_id=mac,
    )


def _status(mock_adapter_status, mac: str, host: str, moca: str):
    return dataclasses.replace(
        mock_adapter_status, mac_address=mac, ip_address=host, moca_version=moca
    )


def _serve(hosts, host: str, mac: str, moca: str, mock_adapter_status, password=None):
    scenario = {"mac": mac, "status": _status(mock_adapter_status, mac, host, moca)}
    if password is not None:
        scenario["password"] = password
    hosts[host] = scenario


async def _sighting(hass: HomeAssistant, mac: str, ip: str):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=ip, hostname="", macaddress=mac.replace(":", "")
        ),
    )


def _writes_for(mock_update, entry) -> int:
    return sum(1 for call in mock_update.call_args_list if call.args[0] is entry)


async def _setup_two(hass, hosts, mock_adapter_status, password_a="gocoax", password_b="gocoax"):
    _serve(hosts, IP_1, MAC_A, MOCA_A, mock_adapter_status, password_a)
    _serve(hosts, IP_2, MAC_B, MOCA_B, mock_adapter_status, password_b)
    entry_a = _entry(IP_1, MAC_A, password_a)
    entry_b = _entry(IP_2, MAC_B, password_b)
    for entry in (entry_a, entry_b):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry_a, entry_b


def _moca_listener(hass: HomeAssistant, seen: list):
    ent_reg = er.async_get(hass)

    def _collect(event):
        new_state = event.data.get("new_state")
        if new_state is not None:
            seen.append((event.data["entity_id"], new_state.state))

    hass.bus.async_listen("state_changed", _collect)
    return {
        "sensor": (
            lambda mac: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}_moca_version")
        )
    }


async def test_swap_two_adapters_running(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Both moves are sighted; each entry follows its own adapter exactly once."""
    hosts, _created = host_client_factory
    entry_a, entry_b = await _setup_two(hass, hosts, mock_adapter_status)
    seen: list = []
    ids = _moca_listener(hass, seen)
    entity_a, entity_b = ids["sensor"](MAC_A), ids["sensor"](MAC_B)

    # The swap: each address now serves the other adapter.
    _serve(hosts, IP_1, MAC_B, MOCA_B, mock_adapter_status)
    _serve(hosts, IP_2, MAC_A, MOCA_A, mock_adapter_status)

    with (
        patch.object(
            hass.config_entries, "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as mock_update,
        patch.object(
            hass.config_entries, "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        assert (await _sighting(hass, MAC_A, IP_2))["type"] == FlowResultType.ABORT
        assert (await _sighting(hass, MAC_B, IP_1))["type"] == FlowResultType.ABORT
        await _wait_for_reloads(mock_reload, 2)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry_a.data[CONF_HOST] == IP_2
    assert entry_b.data[CONF_HOST] == IP_1
    assert _writes_for(mock_update, entry_a) == 1
    assert _writes_for(mock_update, entry_b) == 1
    assert mock_reload.await_count == 2
    assert hass.states.get(entity_a).state == MOCA_A
    assert hass.states.get(entity_b).state == MOCA_B
    assert (entity_a, MOCA_B) not in seen
    assert (entity_b, MOCA_A) not in seen


async def test_swap_different_passwords_no_reauth(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """With different passwords the first failures are 401s, yet no reauth appears."""
    hosts, _created = host_client_factory
    entry_a, entry_b = await _setup_two(
        hass, hosts, mock_adapter_status, password_a="pw-a", password_b="pw-b"
    )

    # The swap, with each address keeping its own adapter's password.
    _serve(hosts, IP_1, MAC_B, MOCA_B, mock_adapter_status, "pw-b")
    _serve(hosts, IP_2, MAC_A, MOCA_A, mock_adapter_status, "pw-a")

    with patch.object(
        hass.config_entries, "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update:
        assert (await _sighting(hass, MAC_A, IP_2))["type"] == FlowResultType.ABORT
        assert (await _sighting(hass, MAC_B, IP_1))["type"] == FlowResultType.ABORT
        await _wait_for_both(entry_a, entry_b, IP_2, IP_1)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry_a.data[CONF_HOST] == IP_2
    assert entry_b.data[CONF_HOST] == IP_1
    assert _writes_for(mock_update, entry_a) == 1
    assert _writes_for(mock_update, entry_b) == 1
    reauth = [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"].get("source") == config_entries.SOURCE_REAUTH
    ]
    assert reauth == []


async def _wait_for_both(entry_a, entry_b, host_a, host_b) -> None:
    for _ in range(500):
        if entry_a.data[CONF_HOST] == host_a and entry_b.data[CONF_HOST] == host_b:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nudge follow did not move the entries in time")


async def test_swap_at_setup(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """Two SETUP_RETRY entries are reloaded by sightings and follow in setup."""
    hosts, _created = host_client_factory
    entry_a = _entry(IP_1, MAC_A)
    entry_b = _entry(IP_2, MAC_B)
    for entry in (entry_a, entry_b):
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry_a.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert entry_b.state is config_entries.ConfigEntryState.SETUP_RETRY

    _serve(hosts, IP_1, MAC_B, MOCA_B, mock_adapter_status)
    _serve(hosts, IP_2, MAC_A, MOCA_A, mock_adapter_status)

    with patch.object(
        hass.config_entries, "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update:
        assert (await _sighting(hass, MAC_A, IP_2))["type"] == FlowResultType.ABORT
        assert (await _sighting(hass, MAC_B, IP_1))["type"] == FlowResultType.ABORT
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry_a.state is config_entries.ConfigEntryState.LOADED
    assert entry_b.state is config_entries.ConfigEntryState.LOADED
    assert entry_a.data[CONF_HOST] == IP_2
    assert entry_b.data[CONF_HOST] == IP_1
    assert _writes_for(mock_update, entry_a) == 1
    assert _writes_for(mock_update, entry_b) == 1
    assert entry_a.runtime_data.data.mac_address == MAC_A
    assert entry_b.runtime_data.data.mac_address == MAC_B


async def test_three_way_shuffle(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A -> IP_2, B -> IP_3, C -> IP_1: each entry follows its own adapter."""
    hosts, _created = host_client_factory
    _serve(hosts, IP_1, MAC_A, MOCA_A, mock_adapter_status)
    _serve(hosts, IP_2, MAC_B, MOCA_B, mock_adapter_status)
    _serve(hosts, IP_3, MAC_C, MOCA_C, mock_adapter_status)
    entries = {}
    for host, mac in ((IP_1, MAC_A), (IP_2, MAC_B), (IP_3, MAC_C)):
        entry = _entry(host, mac)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        entries[mac] = entry
    await hass.async_block_till_done()
    seen: list = []
    _moca_listener(hass, seen)

    _serve(hosts, IP_1, MAC_C, MOCA_C, mock_adapter_status)
    _serve(hosts, IP_2, MAC_A, MOCA_A, mock_adapter_status)
    _serve(hosts, IP_3, MAC_B, MOCA_B, mock_adapter_status)

    with (
        patch.object(
            hass.config_entries, "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as mock_update,
        patch.object(
            hass.config_entries, "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload,
    ):
        for mac, ip in ((MAC_A, IP_2), (MAC_B, IP_3), (MAC_C, IP_1)):
            assert (await _sighting(hass, mac, ip))["type"] == FlowResultType.ABORT
        await _wait_for_reloads(mock_reload, 3)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entries[MAC_A].data[CONF_HOST] == IP_2
    assert entries[MAC_B].data[CONF_HOST] == IP_3
    assert entries[MAC_C].data[CONF_HOST] == IP_1
    for entry in entries.values():
        assert _writes_for(mock_update, entry) == 1
    assert mock_reload.await_count == 3
    ent_reg = er.async_get(hass)
    for mac, moca in ((MAC_A, MOCA_A), (MAC_B, MOCA_B), (MAC_C, MOCA_C)):
        entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}_moca_version")
        assert hass.states.get(entity_id).state == moca
    for mac, moca in ((MAC_A, MOCA_A), (MAC_B, MOCA_B), (MAC_C, MOCA_C)):
        entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{mac}_moca_version")
        others = {MOCA_A, MOCA_B, MOCA_C} - {moca}
        assert not [s for s in seen if s[0] == entity_id and s[1] in others]


async def test_swap_with_one_adapter_off(
    hass: HomeAssistant, host_client_factory, mock_adapter_status
) -> None:
    """A takes B's old address; B stays put with no write until it returns."""
    hosts, _created = host_client_factory
    entry_a, entry_b = await _setup_two(hass, hosts, mock_adapter_status)
    ent_reg = er.async_get(hass)
    entity_b = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC_B}_moca_version")

    # B is off and A takes IP_2. Only A is sighted there.
    hosts[IP_1] = {"error": GoCoaxConnectionError("dead")}
    _serve(hosts, IP_2, MAC_A, MOCA_A, mock_adapter_status)

    with patch.object(
        hass.config_entries, "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as mock_update:
        assert (await _sighting(hass, MAC_A, IP_2))["type"] == FlowResultType.ABORT
        await hass.async_block_till_done()
        await entry_a.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()
        await entry_b.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert entry_a.data[CONF_HOST] == IP_2
    assert _writes_for(mock_update, entry_a) == 1
    # B kept its last address, wrote nothing, and shows no wrong data.
    assert entry_b.data[CONF_HOST] == IP_2
    assert _writes_for(mock_update, entry_b) == 0
    assert hass.states.get(entity_b).state == "unavailable"
    assert entry_b.runtime_data.data.mac_address == MAC_B

    # B comes back on a new address: its sighting moves it there.
    _serve(hosts, NEW_IP_3, MAC_B, MOCA_B, mock_adapter_status)
    with (
        patch.object(
            hass.config_entries, "async_update_entry",
            wraps=hass.config_entries.async_update_entry,
        ) as mock_update2,
        patch.object(
            hass.config_entries, "async_reload",
            wraps=hass.config_entries.async_reload,
        ) as mock_reload2,
    ):
        assert (await _sighting(hass, MAC_B, NEW_IP_3))["type"] == FlowResultType.ABORT
        await _wait_for_reloads(mock_reload2, 1)
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert entry_b.data[CONF_HOST] == NEW_IP_3
    assert _writes_for(mock_update2, entry_b) == 1
    assert hass.states.get(entity_b).state == MOCA_B


async def test_credentials_never_logged(
    hass: HomeAssistant, host_client_factory, mock_adapter_status, caplog
) -> None:
    """The sentinel password crosses every path without ever reaching the logs."""
    hosts, created = host_client_factory
    sentinel = "pw-sentinel-not-logged"
    entry = _entry(IP_1, MAC_A, sentinel)
    hosts[IP_1] = {
        "mac": MAC_A,
        "password": sentinel,
        "status": _status(mock_adapter_status, MAC_A, IP_1, MOCA_A),
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with caplog.at_level(logging.DEBUG):
        # DHCP flow path.
        await _sighting(hass, MAC_A, NEW_IP_3)
        await hass.async_block_till_done()
        # Hold path: the candidate answers with a 401.
        hosts[NEW_IP_3] = {"auth": True}
        hosts[IP_1] = {"error": GoCoaxConnectionError("dead")}
        await entry.runtime_data.async_refresh()
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        # Grace path: the stored host answers 401 with no verifiable candidate.
        hosts[IP_1] = {"auth": True, "password": sentinel}
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        # Follow path: a fresh candidate verifies.
        hosts[NEW_IP_4] = {
            "mac": MAC_A,
            "password": sentinel,
            "status": _status(mock_adapter_status, MAC_A, NEW_IP_4, MOCA_A),
        }
        await _sighting(hass, MAC_A, NEW_IP_4)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        await hass.async_block_till_done()

    assert sentinel not in caplog.text
    gocoax_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.gocoax")
    ]
    assert not [line for line in gocoax_lines if MAC_A in line]
    assert entry.data[CONF_HOST] == NEW_IP_4
