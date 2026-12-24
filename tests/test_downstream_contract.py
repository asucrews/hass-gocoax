"""Pin the registry contract a downstream topology integration reads.

A downstream topology integration matches goCoax devices and entities by the
identifier domain, the MAC connection, the entity platform, the link-status
unique ID suffix and the PHY TX unique ID pattern below. Changing any of these
breaks it.
"""

from __future__ import annotations

import re

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.pygocoax import AdapterStatus, PhyRate

from .conftest import MOCK_PASSWORD, MOCK_USERNAME

# Documentation-range addresses (no real network data).
CONTRACT_MAC = "02:00:00:00:00:05"
CONTRACT_HOST = "192.0.2.14"
CONTRACT_NEW_HOST = "198.51.100.10"
PEER_ONE = "02:00:00:aa:bb:01"
PEER_TWO = "02:00:00:CC:DD:02"

# Copied verbatim from the plan (D13.6).
PHY_TX_PATTERN = r"^.*_phy_tx_([0-9A-Fa-f]{6})$"


def _contract_status(mac: str = CONTRACT_MAC, host: str = CONTRACT_HOST) -> AdapterStatus:
    """Build an adapter status with two peers and PHY rates."""
    return AdapterStatus(
        mac_address=mac,
        ip_address=host,
        moca_version="2.5",
        link_status=True,
        model="MA2500D",
        firmware_version="2.0.11",
        phy_rates=[
            PhyRate(
                source_mac=mac,
                target_mac=PEER_ONE,
                tx_rate=1500,
                rx_rate=1600,
            ),
            PhyRate(
                source_mac=mac,
                target_mac=PEER_TWO,
                tx_rate=1400,
                rx_rate=1500,
            ),
        ],
    )


async def _setup_contract_entry(
    hass: HomeAssistant,
    mock_coordinator_client,
    mac: str = CONTRACT_MAC,
    host: str = CONTRACT_HOST,
) -> MockConfigEntry:
    """Set up a goCoax entry whose status has peers in phy_rates."""
    mock_coordinator_client.get_status.return_value = _contract_status(mac, host)
    entry = MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        source=config_entries.SOURCE_USER,
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _device_and_entities(hass: HomeAssistant, entry: MockConfigEntry, mac: str):
    """Return the goCoax device and its entity registry entries."""
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier(("gocoax", mac), entry.entry_id)
    assert device is not None
    ent_reg = er.async_get(hass)
    return device, list(er.async_entries_for_device(ent_reg, device.id))


async def test_device_identifier_domain_is_gocoax(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """The device carries an identifier whose domain is gocoax."""
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    device, _ = _device_and_entities(hass, entry, CONTRACT_MAC)
    assert any(domain == "gocoax" for domain, _value in device.identifiers)


async def test_device_mac_connection_type_is_mac(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """The device connection type is the literal "mac" with the adapter MAC."""
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    device, _ = _device_and_entities(hass, entry, CONTRACT_MAC)
    assert ("mac", CONTRACT_MAC) in device.connections


async def test_entities_are_gocoax_platform_enabled_on_device(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """Every entity on the device has platform gocoax and is enabled."""
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    _device, entries = _device_and_entities(hass, entry, CONTRACT_MAC)
    assert entries
    for entity_entry in entries:
        assert entity_entry.platform == "gocoax"
        assert entity_entry.disabled_by is None


async def test_exactly_one_link_status_binary_sensor(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """Exactly one unique ID ends with _link_status and its state reads on/off."""
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    _device, entries = _device_and_entities(hass, entry, CONTRACT_MAC)
    matches = [
        entity_entry
        for entity_entry in entries
        if entity_entry.unique_id.endswith("_link_status")
    ]
    assert len(matches) == 1
    assert matches[0].domain == "binary_sensor"
    state = hass.states.get(matches[0].entity_id)
    assert state is not None
    assert state.state in ("on", "off")


async def test_phy_tx_unique_ids_match_peer_macs(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """Each peer has a PHY TX unique ID ending in the last 6 hex of its MAC."""
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    _device, entries = _device_and_entities(hass, entry, CONTRACT_MAC)
    by_suffix = {}
    for entity_entry in entries:
        match = re.match(PHY_TX_PATTERN, entity_entry.unique_id)
        if match:
            by_suffix[match.group(1)] = entity_entry
    assert len(by_suffix) == 2
    for peer in (PEER_ONE, PEER_TWO):
        suffix = peer.replace(":", "")[-6:]
        assert suffix in by_suffix
        state = hass.states.get(by_suffix[suffix].entity_id)
        assert state is not None
        float(state.state)


async def test_registry_stable_across_reconfigure(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,
) -> None:
    """Reconfigure keeps IDs and MAC bindings; only the device name follows."""
    mock_gocoax_client.get_mac_address.return_value = CONTRACT_MAC
    entry = await _setup_contract_entry(hass, mock_coordinator_client)
    device, entries = _device_and_entities(hass, entry, CONTRACT_MAC)
    before_ids = {(e.entity_id, e.unique_id) for e in entries}
    before_identifiers = set(device.identifiers)
    before_connections = set(device.connections)
    assert before_identifiers == {("gocoax", CONTRACT_MAC)}
    assert before_connections == {("mac", CONTRACT_MAC)}

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: CONTRACT_NEW_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: "",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert entry.data[CONF_HOST] == CONTRACT_NEW_HOST
    device, entries = _device_and_entities(hass, entry, CONTRACT_MAC)
    assert {(e.entity_id, e.unique_id) for e in entries} == before_ids
    assert set(device.identifiers) == {("gocoax", CONTRACT_MAC)}
    assert set(device.connections) == {("mac", CONTRACT_MAC)}
    assert device.name == f"goCoax {CONTRACT_NEW_HOST}"


async def test_no_credentials_logged(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,
    mock_adapter_status,  # noqa: ARG001
    caplog,
) -> None:
    """Usernames and passwords never reach the logs at any level."""
    import logging

    from custom_components.gocoax.pygocoax.exceptions import (
        GoCoaxAuthError,
        GoCoaxConnectionError,
    )

    sentinel = "pw-sentinel-not-logged"
    mock_gocoax_client.get_mac_address.return_value = CONTRACT_MAC
    entry = await _setup_contract_entry(hass, mock_coordinator_client)

    with caplog.at_level(logging.DEBUG, logger="custom_components.gocoax"):
        # Reauth success with the sentinel as the new password.
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": entry.entry_id,
            },
            data=dict(entry.data),
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: MOCK_USERNAME, CONF_PASSWORD: sentinel},
        )
        await hass.async_block_till_done()

        # Reauth failures carrying the sentinel.
        for error in (
            GoCoaxAuthError("denied"),
            GoCoaxConnectionError("down"),
            RuntimeError("boom"),
        ):
            mock_gocoax_client.get_mac_address.side_effect = error
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={
                    "source": config_entries.SOURCE_REAUTH,
                    "entry_id": entry.entry_id,
                },
                data=dict(entry.data),
            )
            await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_USERNAME: MOCK_USERNAME, CONF_PASSWORD: sentinel},
            )
            await hass.async_block_till_done()
        mock_gocoax_client.get_mac_address.side_effect = None
        mock_gocoax_client.get_mac_address.return_value = CONTRACT_MAC

        # Reconfigure success and failures carrying the sentinel.
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: CONTRACT_NEW_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: sentinel,
            },
        )
        await hass.async_block_till_done()
        for error in (
            GoCoaxAuthError("denied"),
            GoCoaxConnectionError("down"),
            RuntimeError("boom"),
        ):
            mock_gocoax_client.get_mac_address.side_effect = error
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={
                    "source": config_entries.SOURCE_RECONFIGURE,
                    "entry_id": entry.entry_id,
                },
            )
            await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_HOST: CONTRACT_NEW_HOST,
                    CONF_USERNAME: MOCK_USERNAME,
                    CONF_PASSWORD: sentinel,
                },
            )
            await hass.async_block_till_done()

    assert sentinel not in caplog.text
