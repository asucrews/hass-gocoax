"""goCoax MoCA Integration for Home Assistant."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN as DOMAIN
from .const import PLATFORMS
from .coordinator import GoCoaxCoordinator

LOG = logging.getLogger(__name__)

type GoCoaxConfigEntry = ConfigEntry[GoCoaxCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: GoCoaxConfigEntry) -> bool:
    """Set up goCoax MoCA from a config entry."""
    host = entry.data[CONF_HOST]
    LOG.debug("Setting up goCoax integration for %s", host)

    # create coordinator
    coordinator = GoCoaxCoordinator(hass, entry)

    # fetch initial data
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await coordinator.async_shutdown()
        if coordinator.failure_key in ("wrong_adapter", "auth_check_move"):
            # No entity or device may attach to the wrong adapter, and a 401
            # waits out the move-check grace. NotReady (not Error) so setup
            # retries by itself and discovery reloads the entry.
            # From None: this replaces the refresh error deliberately.
            if coordinator.failure_key == "wrong_adapter":
                message = (
                    f"A different goCoax adapter answers at {coordinator.host}; "
                    "not attaching entities"
                )
            else:
                message = (
                    f"Authentication failed for goCoax at {coordinator.host}; "
                    "checking whether the adapter moved"
                )
            raise ConfigEntryNotReady(
                message,
                translation_domain=DOMAIN,
                translation_key=coordinator.failure_key,
                # The follow may have moved the entry during this setup.
                translation_placeholders={"host": coordinator.host},
            ) from None
        raise

    # store coordinator in runtime data
    entry.runtime_data = coordinator

    # forward to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    LOG.info("goCoax integration setup complete for %s", host)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GoCoaxConfigEntry) -> bool:
    """Unload a goCoax config entry."""
    host = entry.data[CONF_HOST]
    LOG.debug("Unloading goCoax integration for %s", host)

    # unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        LOG.info("goCoax integration unloaded for %s", host)

    return unload_ok
