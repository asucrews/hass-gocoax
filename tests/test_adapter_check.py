"""Adapter identity check: never attach to, or record, the wrong adapter (D9)."""

from __future__ import annotations

import dataclasses
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.pygocoax import AdapterStatus

from .conftest import MOCK_HOST, MOCK_MAC

# Documentation-range addresses and locally administered MACs (D15).
STORED_HOST = "192.0.2.21"
STORED_MAC = "02:00:00:00:00:01"
OTHER_MAC = "02:00:00:00:00:02"
OTHER_MOCA = "9.9-sentinel-never-real"


def _entry(host: str = STORED_HOST, mac: str = STORED_MAC) -> MockConfigEntry:
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "gocoax",
        },
        source=config_entries.SOURCE_USER,
        unique_id=mac,
    )


def _wrong_status(mock_adapter_status: AdapterStatus) -> AdapterStatus:
    """Status as answered by a different adapter."""
    return dataclasses.replace(
        mock_adapter_status,
        mac_address=OTHER_MAC,
        ip_address=STORED_HOST,
        moca_version=OTHER_MOCA,
    )


async def test_setup_wrong_adapter_retries_without_devices_or_entities(
    hass: HomeAssistant, mock_adapter_status: AdapterStatus
) -> None:
    """The stored host answers another MAC: SETUP_RETRY, no devices/entities."""
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.gocoax.coordinator.GoCoaxClient"
    ) as mock_client_class:
        mock_client = mock_client_class.return_value
        mock_client.get_status = AsyncMock(
            return_value=_wrong_status(mock_adapter_status)
        )
        mock_client.close = AsyncMock()
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert entry.reason is not None and "different goCoax adapter" in entry.reason
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []


async def test_running_wrong_adapter_keeps_last_good_data(
    hass: HomeAssistant,
    mock_coordinator_client,
    mock_adapter_status: AdapterStatus,  # noqa: ARG001
) -> None:
    """While running, another MAC means unavailable with no wrong state."""
    entry = _entry(host=MOCK_HOST, mac=MOCK_MAC)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{MOCK_MAC}_moca_version"
    )
    assert entity_id is not None
    assert hass.states.get(entity_id).state == "2.5"

    seen_states: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: seen_states.append(event.data["new_state"].state)
        if event.data["new_state"] is not None
        else None,
    )

    mock_coordinator_client.get_status = AsyncMock(
        return_value=dataclasses.replace(
            mock_adapter_status,
            mac_address="02:00:00:00:00:09",
            moca_version=OTHER_MOCA,
        )
    )
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.failure_key == "wrong_adapter"
    # Last good data is kept, so no peer entities come from the wrong adapter.
    assert coordinator.data.mac_address == MOCK_MAC
    assert hass.states.get(entity_id).state == "unavailable"
    assert OTHER_MOCA not in seen_states
