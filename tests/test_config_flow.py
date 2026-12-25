"""Tests for goCoax MoCA config flow."""

from __future__ import annotations

import dataclasses
from unittest.mock import AsyncMock, patch

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gocoax.const import DOMAIN
from custom_components.gocoax.pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
)

from .conftest import MOCK_HOST, MOCK_MAC, MOCK_PASSWORD, MOCK_USERNAME


def _serve_adapter_mac(mock_coordinator_client, mac: str) -> None:
    """Make the coordinator mock answer as the adapter with the given MAC.

    Arrange-only: entries set up below must be answered by their own adapter
    now that the coordinator checks the MAC on every poll (D9).
    """
    mock_coordinator_client.get_status.return_value = dataclasses.replace(
        mock_coordinator_client.get_status.return_value, mac_address=mac
    )


async def test_user_flow_success(
    hass: HomeAssistant,
    mock_gocoax_client,  # noqa: ARG001
) -> None:
    """Test successful user config flow."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == f"goCoax ({MOCK_HOST})"
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_USERNAME: MOCK_USERNAME,
        CONF_PASSWORD: MOCK_PASSWORD,
    }
    assert result["result"].unique_id == MOCK_MAC


async def test_user_flow_cannot_connect(
    hass: HomeAssistant,
) -> None:
    """Test user flow when connection fails."""
    with patch(
        "custom_components.gocoax.config_flow.GoCoaxClient"
    ) as mock_client_class:
        mock_client = mock_client_class.return_value
        mock_client.get_mac_address = AsyncMock(
            side_effect=GoCoaxConnectionError("Connection failed")
        )
        mock_client.close = AsyncMock()

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: MOCK_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: MOCK_PASSWORD,
            },
        )

        assert result["type"] == FlowResultType.FORM
        assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_invalid_auth(
    hass: HomeAssistant,
) -> None:
    """Test user flow when authentication fails."""
    with patch(
        "custom_components.gocoax.config_flow.GoCoaxClient"
    ) as mock_client_class:
        mock_client = mock_client_class.return_value
        mock_client.get_mac_address = AsyncMock(
            side_effect=GoCoaxAuthError("Auth failed")
        )
        mock_client.close = AsyncMock()

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: MOCK_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: "wrong_password",
            },
        )

        assert result["type"] == FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_duplicate(
    hass: HomeAssistant,
    mock_gocoax_client,  # noqa: ARG001
    mock_config_entry_data,
) -> None:
    """Test user flow when adapter is already configured."""
    # create existing entry
    entry = MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({MOCK_HOST})",
        data=mock_config_entry_data,
        source=config_entries.SOURCE_USER,
        unique_id=MOCK_MAC,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_options_flow(
    hass: HomeAssistant,
    mock_config_entry_data,
) -> None:
    """Test options flow."""
    entry = MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({MOCK_HOST})",
        data=mock_config_entry_data,
        source=config_entries.SOURCE_USER,
        unique_id=MOCK_MAC,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"scan_interval": 60},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"] == {"scan_interval": 60}


# Documentation-range addresses for the reload tests below (no real network data).
OPT_HOST = "192.0.2.10"
OPT_MAC = "02:00:00:00:00:01"


def _options_entry(options: dict) -> MockConfigEntry:
    """Build a set-up-ready entry with the given options."""
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({OPT_HOST})",
        data={
            CONF_HOST: OPT_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        options=options,
        source=config_entries.SOURCE_USER,
        unique_id=OPT_MAC,
    )


async def test_options_flow_changed_option_reloads_once(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """A changed option schedules exactly one reload and uses no update listener."""
    entry = _options_entry({"scan_interval": 30})
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, OPT_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.update_listeners == []

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] == FlowResultType.FORM

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"scan_interval": 60},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {"scan_interval": 60}
    assert mock_reload.await_count == 1


async def test_options_flow_unchanged_option_no_reload(
    hass: HomeAssistant,
    mock_coordinator_client,
) -> None:
    """Submitting unchanged options schedules no reload."""
    entry = _options_entry({"scan_interval": 60})
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, OPT_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.update_listeners == []

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] == FlowResultType.FORM

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"scan_interval": 60},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == {"scan_interval": 60}
    assert mock_reload.await_count == 0


# Documentation-range addresses for the reauth tests below (no real network data).
REAUTH_HOST = "192.0.2.11"
REAUTH_MAC = "02:00:00:00:00:03"
OTHER_MAC = "02:00:00:00:00:09"


def _reauth_entry() -> MockConfigEntry:
    """Build a reauth-ready entry using documentation-range data."""
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({REAUTH_HOST})",
        data={
            CONF_HOST: REAUTH_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        source=config_entries.SOURCE_USER,
        unique_id=REAUTH_MAC,
    )


async def _start_reauth(hass: HomeAssistant, entry: MockConfigEntry):
    """Start the reauth flow and return the confirm-form result."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    return result


async def test_reauth_success_updates_data_and_reloads_once(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Successful reauth updates credentials, reloads exactly once."""
    mock_gocoax_client.get_mac_address.return_value = REAUTH_MAC
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, REAUTH_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.update_listeners == []

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _start_reauth(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "new-admin", CONF_PASSWORD: "new-secret"},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == "new-admin"
    assert entry.data[CONF_PASSWORD] == "new-secret"
    assert entry.data[CONF_HOST] == REAUTH_HOST
    assert mock_reload.await_count == 1


async def test_reauth_different_adapter_aborts_mismatch(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Reauth against another adapter aborts and writes nothing."""
    mock_gocoax_client.get_mac_address.return_value = OTHER_MAC
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, REAUTH_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _start_reauth(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "new-admin", CONF_PASSWORD: "new-secret"},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert dict(entry.data) == before
    assert mock_reload.await_count == 0


async def test_reauth_invalid_auth_shows_form_error(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Invalid credentials during reauth show a form error and write nothing."""
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, REAUTH_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)
    mock_gocoax_client.get_mac_address.side_effect = GoCoaxAuthError("Auth failed")

    result = await _start_reauth(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_USERNAME: MOCK_USERNAME, CONF_PASSWORD: "wrong-secret"},
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert dict(entry.data) == before


async def test_reauth_recovers_setup_error_entry(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,
    freezer,
) -> None:
    """A successful reauth brings a SETUP_ERROR entry back to LOADED."""
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, REAUTH_MAC)
    mock_coordinator_client.get_status.side_effect = GoCoaxAuthError("Auth failed")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The first 401 only starts the move-check grace (D8): still retrying.
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    # Still failing after the grace: the entry goes to SETUP_ERROR.
    freezer.tick(10 * 60 + 1)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR

    mock_coordinator_client.get_status.side_effect = None
    mock_gocoax_client.get_mac_address.return_value = REAUTH_MAC
    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        # The 401 started a reauth flow by itself; finish that one.
        flows = [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["context"].get("source") == config_entries.SOURCE_REAUTH
            and flow["context"].get("entry_id") == entry.entry_id
        ]
        assert len(flows) == 1
        result = await hass.config_entries.flow.async_configure(
            flows[0]["flow_id"],
            {CONF_USERNAME: MOCK_USERNAME, CONF_PASSWORD: "fixed-secret"},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "fixed-secret"
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert mock_reload.await_count == 1


# Documentation-range addresses for the reconfigure tests (no real network data).
RECONFIG_OLD_HOST = "192.0.2.12"
RECONFIG_NEW_HOST = "198.51.100.7"
RECONFIG_MAC = "02:00:00:00:00:04"


def _reconfigure_entry(
    host: str = RECONFIG_OLD_HOST,
    title: str | None = None,
    password: str = MOCK_PASSWORD,
) -> MockConfigEntry:
    """Build a reconfigure-ready entry using documentation-range data."""
    return MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=title if title is not None else f"goCoax ({host})",
        data={
            CONF_HOST: host,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: password,
        },
        source=config_entries.SOURCE_USER,
        unique_id=RECONFIG_MAC,
    )


async def _start_reconfigure(hass: HomeAssistant, entry: MockConfigEntry):
    """Start the reconfigure flow and return the form result."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    return result


async def test_reconfigure_new_host_reloads_once(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """New host updates the entry, keeps credentials, reloads exactly once."""
    mock_gocoax_client.get_mac_address.return_value = RECONFIG_MAC
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.update_listeners == []

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _start_reconfigure(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: RECONFIG_NEW_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: "",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == RECONFIG_NEW_HOST
    assert entry.data[CONF_USERNAME] == MOCK_USERNAME
    assert entry.data[CONF_PASSWORD] == MOCK_PASSWORD
    assert entry.unique_id == RECONFIG_MAC
    assert entry.title == f"goCoax ({RECONFIG_NEW_HOST})"
    assert mock_reload.await_count == 1


async def test_reconfigure_same_values_no_reload(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Submitting unchanged values reloads nothing."""
    mock_gocoax_client.get_mac_address.return_value = RECONFIG_MAC
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _start_reconfigure(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: RECONFIG_OLD_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: "",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == RECONFIG_OLD_HOST
    assert mock_reload.await_count == 0


async def test_reconfigure_different_adapter_aborts_mismatch(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Reconfigure against another adapter aborts and writes nothing."""
    mock_gocoax_client.get_mac_address.return_value = OTHER_MAC
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = (dict(entry.data), entry.title, entry.unique_id)

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await _start_reconfigure(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: RECONFIG_NEW_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: "",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert (dict(entry.data), entry.title, entry.unique_id) == before
    assert mock_reload.await_count == 0


async def test_reconfigure_cannot_connect_shows_form_error(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """An unreachable address shows a form error and writes nothing."""
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)
    mock_gocoax_client.get_mac_address.side_effect = GoCoaxConnectionError(
        "Connection failed"
    )

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_NEW_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: "",
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert dict(entry.data) == before


async def test_reconfigure_invalid_auth_shows_form_error(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Wrong credentials show a form error and write nothing."""
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)
    mock_gocoax_client.get_mac_address.side_effect = GoCoaxAuthError("Auth failed")

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_NEW_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: "wrong-secret",
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert dict(entry.data) == before


async def test_reconfigure_new_password_replaces_stored(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """A given password replaces the stored one."""
    mock_gocoax_client.get_mac_address.return_value = RECONFIG_MAC
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_OLD_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: "brand-new-secret",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "brand-new-secret"


async def test_reconfigure_form_hides_stored_password(
    hass: HomeAssistant,
    mock_gocoax_client,  # noqa: ARG001
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """No form default or suggested value carries the stored password."""
    stored = "stored-secret-pw"
    entry = _reconfigure_entry(password=stored)
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_reconfigure(hass, entry)

    seen = []
    for marker in result["data_schema"].schema:
        if marker.default is not vol.UNDEFINED:
            default = (
                marker.default() if callable(marker.default) else marker.default
            )
            seen.append(default)
        seen.append((marker.description or {}).get("suggested_value"))
    assert stored not in seen


async def test_reconfigure_keeps_custom_title(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """A user-set title survives a host change."""
    mock_gocoax_client.get_mac_address.return_value = RECONFIG_MAC
    entry = _reconfigure_entry(title="My MoCA Link")
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_NEW_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: "",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert entry.data[CONF_HOST] == RECONFIG_NEW_HOST
    assert entry.title == "My MoCA Link"


async def test_reconfigure_recovers_setup_retry_entry(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,
    mock_adapter_status,
) -> None:
    """Reconfigure to a working host brings a SETUP_RETRY entry to LOADED."""
    mock_gocoax_client.get_mac_address.return_value = MOCK_MAC
    mock_coordinator_client.get_status.side_effect = [
        GoCoaxConnectionError("Network unreachable"),
        mock_adapter_status,
    ]
    entry = MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({RECONFIG_OLD_HOST})",
        data={
            CONF_HOST: RECONFIG_OLD_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        source=config_entries.SOURCE_USER,
        unique_id=MOCK_MAC,
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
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
                CONF_HOST: RECONFIG_NEW_HOST,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: "",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == RECONFIG_NEW_HOST
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert mock_reload.await_count == 1


async def test_user_step_reregister_new_host_reloads_once(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """Re-adding a known adapter at a new IP updates the host, reloading once."""
    mock_gocoax_client.get_mac_address.return_value = MOCK_MAC
    entry = MockConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title=f"goCoax ({MOCK_HOST})",
        data={
            CONF_HOST: MOCK_HOST,
            CONF_USERNAME: MOCK_USERNAME,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
        source=config_entries.SOURCE_USER,
        unique_id=MOCK_MAC,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    new_host = "198.51.100.9"

    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: new_host,
                CONF_USERNAME: MOCK_USERNAME,
                CONF_PASSWORD: MOCK_PASSWORD,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == new_host
    assert mock_reload.await_count == 1


async def test_reconfigure_error_keeps_typed_values(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """After an error the form keeps the typed host and username, never a password."""
    entry = _reconfigure_entry()
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)
    mock_gocoax_client.get_mac_address.side_effect = GoCoaxConnectionError(
        "Connection failed"
    )

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_NEW_HOST,
            CONF_USERNAME: "typed-admin",
            CONF_PASSWORD: "",
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    suggested = {
        marker.schema: (marker.description or {}).get("suggested_value")
        for marker in result["data_schema"].schema
    }
    assert suggested[CONF_HOST] == RECONFIG_NEW_HOST
    assert suggested[CONF_USERNAME] == "typed-admin"
    assert CONF_PASSWORD not in suggested or suggested[CONF_PASSWORD] is None
    assert dict(entry.data) == before

    # The same form then succeeds against a working host with one reload.
    mock_gocoax_client.get_mac_address.side_effect = None
    mock_gocoax_client.get_mac_address.return_value = RECONFIG_MAC
    with patch.object(
        hass.config_entries,
        "async_reload",
        wraps=hass.config_entries.async_reload,
    ) as mock_reload:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: RECONFIG_NEW_HOST,
                CONF_USERNAME: "typed-admin",
                CONF_PASSWORD: "",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == RECONFIG_NEW_HOST
    assert entry.data[CONF_USERNAME] == "typed-admin"
    assert mock_reload.await_count == 1


async def test_reconfigure_error_hides_typed_and_stored_password(
    hass: HomeAssistant,
    mock_gocoax_client,
    mock_coordinator_client,  # noqa: ARG001
) -> None:
    """After an error the form carries neither the typed nor stored password."""
    stored = "stored-secret-pw"
    typed = "typed-secret-pw"
    entry = _reconfigure_entry(password=stored)
    entry.add_to_hass(hass)
    _serve_adapter_mac(mock_coordinator_client, RECONFIG_MAC)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = dict(entry.data)
    mock_gocoax_client.get_mac_address.side_effect = GoCoaxConnectionError(
        "Connection failed"
    )

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: RECONFIG_NEW_HOST,
            CONF_USERNAME: "typed-admin",
            CONF_PASSWORD: typed,
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    seen = []
    for marker in result["data_schema"].schema:
        if marker.default is not vol.UNDEFINED:
            default = (
                marker.default() if callable(marker.default) else marker.default
            )
            seen.append(default)
        seen.append((marker.description or {}).get("suggested_value"))
    assert typed not in seen
    assert stored not in seen
    assert dict(entry.data) == before
