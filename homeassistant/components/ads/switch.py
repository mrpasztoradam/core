"""Support for ADS switch platform."""

from typing import Any, override

import probatio
import pyads

from homeassistant.components.switch import (
    PLATFORM_SCHEMA as SWITCH_PLATFORM_SCHEMA,
    SwitchEntity,
)
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import CONF_NAME, CONF_PLATFORM, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    AddEntitiesCallback,
)
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import (
    CONF_ADS_VAR,
    CONF_COMPONENTS,
    CONF_KIND,
    DOMAIN,
    STATE_KEY_STATE,
    SUBENTRY_TYPE_DEVICE,
)
from .entity import AdsEntity, AdsObjectEntity
from .hub import AdsConfigEntry, async_wait_for_hub
from .subentry import async_setup_subentry_entities
from .tf8040 import KIND_MANUAL_OVERRIDE

DEFAULT_NAME = "ADS Switch"

# Push based, and the hub serialises the writes.
PARALLEL_UPDATES = 0

PLATFORM_SCHEMA = SWITCH_PLATFORM_SCHEMA.extend(
    {
        probatio.Required(CONF_ADS_VAR): cv.string,
        probatio.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up switch platform for ADS."""
    ads_hub = await async_wait_for_hub(hass)

    name: str = config[CONF_NAME]
    ads_var: str = config[CONF_ADS_VAR]

    async_add_entities([AdsSwitch(ads_hub, name, ads_var)])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches of the devices added in the UI."""
    hub = entry.runtime_data
    hub_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert hub_device is not None
    known: set[str] = set()

    @callback
    def _async_add_new_switches() -> None:
        # Forget deleted subentries, so their IDs are not kept until unload.
        known.intersection_update(entry.subentries)
        for subentry_id, subentry in entry.subentries.items():
            if subentry.subentry_type != SUBENTRY_TYPE_DEVICE or subentry_id in known:
                continue
            known.add(subentry_id)
            device_info = DeviceInfo(
                identifiers={(DOMAIN, subentry_id)},
                name=subentry.title,
                via_device_id=hub_device.id,
            )
            switches = [
                AdsSwitch(
                    hub,
                    subentry.title,
                    component[CONF_ADS_VAR],
                    unique_id=f"{subentry_id}_{component_id}",
                    device_info=device_info,
                )
                for component_id, component in subentry.data[CONF_COMPONENTS].items()
                if component[CONF_PLATFORM] == Platform.SWITCH
                and CONF_KIND not in component
            ]
            if switches:
                async_add_entities(switches, config_subentry_id=subentry_id)

    @callback
    def _async_entry_changed(
        change: ConfigEntryChange, changed_entry: ConfigEntry
    ) -> None:
        # Adding a subentry does not reload the entry.
        if change is ConfigEntryChange.UPDATED and changed_entry is entry:
            _async_add_new_switches()

    _async_add_new_switches()
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, _async_entry_changed
        )
    )
    async_setup_subentry_entities(
        hass,
        entry,
        async_add_entities,
        Platform.SWITCH,
        lambda hub, component, kwargs: AdsManualOverride(hub, component, **kwargs),
        include=lambda component: component.get(CONF_KIND) == KIND_MANUAL_OVERRIDE,
    )


class AdsSwitch(AdsEntity, SwitchEntity):
    """Representation of an ADS switch device."""

    @override
    async def async_subscribe(self) -> None:
        """Subscribe to the PLC variables of this entity."""
        await self.async_initialize_device(self._ads_var, pyads.PLCTYPE_BOOL)

    @property
    @override
    def is_on(self) -> bool:
        """Return True if the entity is on."""
        return self._state_dict[STATE_KEY_STATE]

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        self._ads_hub.write_by_name(self._ads_var, True, pyads.PLCTYPE_BOOL)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        self._ads_hub.write_by_name(self._ads_var, False, pyads.PLCTYPE_BOOL)


class AdsManualOverride(AdsObjectEntity, SwitchEntity):
    """The manual-remote priority of a TF8040 object (BACnet priority 8).

    On while Home Assistant holds the object's value; turning it off releases
    the object to its automatic control. Turning it on holds the present value.
    """

    ROLES = {
        STATE_KEY_STATE: ("bEnManualRm", pyads.PLCTYPE_BOOL),
        "value": ("fPresentValue", pyads.PLCTYPE_REAL),
    }

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether Home Assistant holds the object."""
        return self._value()

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Hold the present value."""
        if (value := self._value("value")) is not None:
            self._write("fValManualRm", value, pyads.PLCTYPE_REAL)
        self._write("bEnManualRm", True, pyads.PLCTYPE_BOOL)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Release the object to its automatic control."""
        self._write("bEnManualRm", False, pyads.PLCTYPE_BOOL)
