"""goCoax MoCA Integration for Home Assistant."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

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
        raise

    # store coordinator in runtime data
    entry.runtime_data = coordinator

    # register update listener for options changes
    entry.async_on_unload(entry.add_update_listener(async_options_update_listener))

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


async def async_options_update_listener(
    hass: HomeAssistant, entry: GoCoaxConfigEntry
) -> None:
    """Handle options update."""
    LOG.debug(
        "Options updated for goCoax %s, reloading", entry.data[CONF_HOST]
    )
    await hass.config_entries.async_reload(entry.entry_id)
