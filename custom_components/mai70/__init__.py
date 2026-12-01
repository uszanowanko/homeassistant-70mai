"""The 70mai Dashcam integration."""
from __future__ import annotations

import uuid as uuid_module

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant

import client70mai.client as client70mai_client
from client70mai import MaiClient

from .const import (
    CONF_BASE_URL,
    CONF_LOGIN_CHANNEL,
    CONF_LOGIN_DEVICE_TYPE,
    CONF_UUID,
    DEFAULT_LOGIN_CHANNEL,
    DEFAULT_LOGIN_DEVICE_TYPE,
    DOMAIN,
    SERVER_EU,
)
from .coordinator import Mai70Coordinator

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.SENSOR,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up 70mai from a config entry."""
    # client70mai reads its module-level CHANNEL_ID on every request, so
    # this switches the channel for the whole process. Fine: only one 70mai
    # account entry is expected.
    client70mai_client.CHANNEL_ID = entry.options.get(
        CONF_LOGIN_CHANNEL, DEFAULT_LOGIN_CHANNEL
    )
    device_uuid = entry.data.get(CONF_UUID) or str(uuid_module.uuid4()).upper()
    # Entries from before region support have no base URL: they were all
    # created against the EU server.
    client = MaiClient(
        uuid=device_uuid, base_url=entry.data.get(CONF_BASE_URL, SERVER_EU)
    )

    coordinator = Mai70Coordinator(
        hass,
        client,
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        entry.options.get(CONF_LOGIN_DEVICE_TYPE, DEFAULT_LOGIN_DEVICE_TYPE),
    )
    await coordinator.async_config_entry_first_refresh()
    # Needs the device list from the main coordinator's first refresh.
    await coordinator.position_coordinator.async_config_entry_first_refresh()
    # Records the alarms already in the cloud, and needs both refreshes
    # above (device list, parked state) to pick its poll interval.
    await coordinator.alarm_coordinator.async_config_entry_first_refresh()
    entry.async_on_unload(
        coordinator.position_coordinator.async_add_listener(
            coordinator.alarm_coordinator.async_update_interval
        )
    )

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload so a changed login deviceType/channel takes effect (fresh login)."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded
