"""Support for ADS climate entities (proof of concept: devices found by profile only)."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .hub import AdsConfigEntry
from .profiles import async_setup_profile_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the climate entities of the devices found by profile."""
    async_setup_profile_entities(hass, entry, async_add_entities, Platform.CLIMATE)
