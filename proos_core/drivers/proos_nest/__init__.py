"""ProOS Nest — Google Nest thermostats, linked with one Google sign-in through ProOS Connect (register 1627, 2 Dec 2026).

Dave, 2 Dec 2026: "build and integration for Nest Thermostats that connects like the Control4 integration does where it just has
account linking … the native nest integration is shocking with the way it integrates".

This driver holds no Google key and no lasting sign-in. ProOS Core keeps an hour's pass fresh in a file in the platform's own
store; the driver reads it, lists the home's thermostats from Google once a minute and sends the person's changes.
"""
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import NestCoordinator

PLATFORMS = [Platform.CLIMATE, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coord = NestCoordinator(hass, entry)
    await coord.async_refresh()          # no pass yet is not a failure to load: the thermostats appear when it arrives
    entry.runtime_data = coord
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
