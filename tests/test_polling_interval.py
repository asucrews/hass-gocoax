"""Polling interval bounds, defaults and the options form (W7, D1)."""

from __future__ import annotations

from datetime import timedelta

import pytest
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    effective_interval,
)
from custom_components.gocoax.coordinator import GoCoaxCoordinator

from .conftest import MOCK_HOST, MOCK_MAC, MOCK_PASSWORD, MOCK_USERNAME


@pytest.mark.parametrize(
    "options, expected",
    [
        ({}, 300),
        ({CONF_SCAN_INTERVAL: 300}, 300),
        ({CONF_SCAN_INTERVAL: 30}, 60),
        ({CONF_SCAN_INTERVAL: 10}, 60),
        ({CONF_SCAN_INTERVAL: 59}, 60),
        ({CONF_SCAN_INTERVAL: 60}, 60),
        ({CONF_SCAN_INTERVAL: 300.0}, 300),
        ({CONF_SCAN_INTERVAL: 3600}, 3600),
        ({CONF_SCAN_INTERVAL: 7200}, 3600),
        ({CONF_SCAN_INTERVAL: "garbage"}, 300),
        ({CONF_SCAN_INTERVAL: None}, 300),
    ],
)
def test_effective_interval_clamps_to_60_3600(options, expected):
    """W7: missing → 300, below 60 → 60, above 3600 → 3600."""
    result = effective_interval(options)
    assert result == expected
    assert isinstance(result, int)


def _interval_entry(options: dict) -> MockConfigEntry:
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({MOCK_HOST})",
        data={
            "host": MOCK_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        options=options,
        source=config_entries.SOURCE_USER,
        unique_id=MOCK_MAC,
    )


@pytest.mark.parametrize(
    "options, expected",
    [
        ({}, 300),
        ({CONF_SCAN_INTERVAL: 300}, 300),
        ({CONF_SCAN_INTERVAL: 30}, 60),
        ({CONF_SCAN_INTERVAL: 3600}, 3600),
    ],
)
async def test_coordinator_runs_effective_interval(
    hass: HomeAssistant,
    mock_coordinator_client,  # noqa: ARG001
    options,
    expected,
) -> None:
    """W7: the coordinator polls at the clamped interval."""
    coordinator = GoCoaxCoordinator(hass, _interval_entry(options))
    assert coordinator.update_interval == timedelta(seconds=expected)


def _form_default(result) -> object:
    for marker in result["data_schema"].schema:
        if marker == CONF_SCAN_INTERVAL:
            default = marker.default
            return default() if callable(default) else default
    raise AssertionError("scan_interval missing from options form")


@pytest.mark.parametrize(
    "options, expected",
    [
        ({}, DEFAULT_SCAN_INTERVAL),
        ({CONF_SCAN_INTERVAL: 300}, 300),
        ({CONF_SCAN_INTERVAL: 30}, 60),
    ],
)
async def test_options_form_shows_clamped_default(
    hass: HomeAssistant, options, expected
) -> None:
    """W7: the form opens on the interval that will run, minimum 60."""
    entry = _interval_entry(options)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert _form_default(result) == expected


async def test_options_form_accepts_3600_and_refuses_3601(
    hass: HomeAssistant,
) -> None:
    """W7: 3600 is the largest accepted interval."""
    entry = _interval_entry({})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 3600}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 3600}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: 3601}
        )
    assert entry.options == {CONF_SCAN_INTERVAL: 3600}
