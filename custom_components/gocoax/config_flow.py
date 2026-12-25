"""Config flow for goCoax MoCA integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from aiohttp import DummyCookieJar
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    effective_interval,
)
from .coordinator import GoCoaxCoordinator
from .follow import followable_host, remember_candidate, usable_ip
from .pygocoax import GoCoaxClient
from .pygocoax.exceptions import (
    GoCoaxAuthError,
    GoCoaxConnectionError,
    GoCoaxParseError,
    GoCoaxTimeoutError,
)

LOG = logging.getLogger(__name__)


class GoCoaxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for goCoax MoCA."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._host: str | None = None
        self._username: str | None = None
        self._password: str | None = None
        self._mac_address: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(_config_entry: ConfigEntry) -> GoCoaxOptionsFlow:
        """Get the options flow for this handler."""
        return GoCoaxOptionsFlow()

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle DHCP discovery: remember the address, never write it (D3).

        The flow never probes and never writes; it hands the candidate to the
        coordinator, which follows it only after this entry's adapter answers
        there with this entry's MAC (D1). Remembering happens before the
        unique-ID claim, so a sighting lost to an in-progress flow is not
        forgotten (A3). The poll nudge runs as an entry-tied background task
        instead of holding the flow open. Unchanged addresses and unknown,
        disabled or ignored adapters abort without any network request.
        """
        mac = format_mac(discovery_info.macaddress)
        ip = discovery_info.ip
        for entry in self._async_current_entries(include_ignore=False):
            if (
                entry.unique_id is None
                or format_mac(entry.unique_id) != mac
                or entry.disabled_by is not None
            ):
                continue
            stored_host = entry.data.get(CONF_HOST)
            if not (
                followable_host(stored_host) and usable_ip(ip) and ip != stored_host
            ):
                continue
            remember_candidate(self.hass, entry, ip)
            if entry.state is ConfigEntryState.LOADED and isinstance(
                entry.runtime_data, GoCoaxCoordinator
            ):
                entry.async_create_background_task(
                    self.hass,
                    entry.runtime_data.async_request_refresh(),
                    "gocoax_dhcp_nudge",
                )
            elif entry.state is ConfigEntryState.SETUP_ERROR:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
        await self.async_set_unique_id(mac)
        # Without updates: reloads a SETUP_RETRY entry (which is evidently
        # online), aborts when already configured, and writes nothing.
        self._abort_if_unique_id_configured()
        return self.async_abort(reason="already_configured")

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._host = user_input[CONF_HOST]
            self._username = user_input.get(CONF_USERNAME, DEFAULT_USERNAME)
            self._password = user_input.get(CONF_PASSWORD, DEFAULT_PASSWORD)

            # validate connection
            error = await self._async_validate_connection()
            if error:
                errors["base"] = error
            else:
                # check for duplicate entry
                await self.async_set_unique_id(self._mac_address)
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})

                return self.async_create_entry(
                    title=f"goCoax ({self._host})",
                    data={
                        CONF_HOST: self._host,
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(CONF_USERNAME, default=DEFAULT_USERNAME): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(CONF_PASSWORD, default=DEFAULT_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth when authentication fails."""
        self._host = entry_data[CONF_HOST]
        self._username = entry_data.get(CONF_USERNAME, DEFAULT_USERNAME)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input.get(CONF_USERNAME, self._username)
            self._password = user_input.get(CONF_PASSWORD)

            error = await self._async_validate_connection()
            if error:
                errors["base"] = error
            else:
                entry = self._get_reauth_entry()
                await self.async_set_unique_id(self._mac_address)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                    },
                    reason="reauth_successful",
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_USERNAME, default=self._username): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"host": self._host},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfigure when the adapter moves to a new address."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        # First show uses the stored values; a re-show after an error keeps
        # what the user just typed (never the password, typed or stored).
        host = entry.data[CONF_HOST]
        username = entry.data.get(CONF_USERNAME, DEFAULT_USERNAME)

        if user_input is not None:
            host = user_input[CONF_HOST]
            username = user_input.get(CONF_USERNAME) or username
            self._host = host
            self._username = username
            new_password = user_input.get(CONF_PASSWORD)
            # Blank password keeps the stored one; it is never written back.
            self._password = (
                new_password
                if new_password
                else entry.data.get(CONF_PASSWORD, DEFAULT_PASSWORD)
            )

            error = await self._async_validate_connection()
            if error:
                errors["base"] = error
            else:
                await self.async_set_unique_id(self._mac_address)
                self._abort_if_unique_id_mismatch()
                data_updates: dict[str, Any] = {
                    CONF_HOST: self._host,
                    CONF_USERNAME: self._username,
                }
                if new_password:
                    data_updates[CONF_PASSWORD] = new_password
                if entry.title == f"goCoax ({entry.data[CONF_HOST]})":
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates=data_updates,
                        title=f"goCoax ({self._host})",
                        reload_even_if_entry_is_unchanged=False,
                    )
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=data_updates,
                    reload_even_if_entry_is_unchanged=False,
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_HOST): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.TEXT)
                        ),
                        vol.Optional(CONF_USERNAME): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.TEXT)
                        ),
                        vol.Optional(CONF_PASSWORD): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                    }
                ),
                {
                    CONF_HOST: host,
                    CONF_USERNAME: username,
                },
            ),
            errors=errors,
        )

    async def _async_validate_connection(self) -> str | None:
        """Validate connection to goCoax adapter."""
        session = async_create_clientsession(
            self.hass, cookie_jar=DummyCookieJar(), trust_env=False
        )
        client = None
        try:
            client = GoCoaxClient(
                host=self._host,
                username=self._username,
                password=self._password,
                session=session,
            )
            self._mac_address = await client.get_mac_address()
            if not self._mac_address:
                return "cannot_connect"
            return None
        except GoCoaxAuthError:
            return "invalid_auth"
        except (
            GoCoaxConnectionError,
            GoCoaxParseError,
            GoCoaxTimeoutError,
            ValueError,
        ):
            return "cannot_connect"
        except Exception:
            LOG.error("Unexpected error during connection validation; details withheld")
            return "unknown"
        finally:
            if client is not None:
                await client.close()
            await session.close()


class GoCoaxOptionsFlow(OptionsFlowWithReload):
    """Handle options flow for goCoax."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle options flow."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        # Values stored by older versions below the minimum run, and show,
        # at the minimum; nothing is written until the user saves the form.
        current_interval = effective_interval(self.config_entry.options)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL, default=current_interval
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=5,
                            unit_of_measurement="seconds",
                            mode=NumberSelectorMode.SLIDER,
                        )
                    ),
                }
            ),
        )
