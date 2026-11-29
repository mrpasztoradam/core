"""Proof of concept: entities of devices found by profile (see discovery.py).

Each entity follows its object's members by notification and commands it the
way the object type takes commands: a TF8040 manual input (with its flag), the
BACnet manual-remote priority, or an operator object's remote value. Every
command needs the object in operation (eState = 26); a dormant object accepts
writes and ignores them, so such entities are unavailable.

The entities of all kinds are kept in this one module while this is a proof of
concept; the real implementation puts each in its platform module.
"""

# pylint: disable=home-assistant-enforce-class-module

from collections.abc import Mapping
from typing import Any, ClassVar, override

import pyads

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.button import ButtonEntity
from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.cover import CoverEntity, CoverEntityFeature
from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.valve import ValveEntity, ValveEntityFeature
from homeassistant.const import ATTR_TEMPERATURE, Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_OBJECT, STATE_KEY_STATE
from .discovery import (
    CONF_AVAILABILITY,
    CONF_ENABLED,
    CONF_KIND,
    CONF_OPTIONS,
    CONF_UNIT,
    OBJECT_STATE_OPERATION,
)
from .entity import AdsEntity
from .hub import AdsConfigEntry, AdsHub
from .subentry import async_setup_subentry_entities

STATE_KEY_OBJECT_STATE = "object_state"
REAL, BOOL, USINT = pyads.PLCTYPE_REAL, pyads.PLCTYPE_BOOL, pyads.PLCTYPE_USINT
ENERGY_LEVELS = {1: "protection", 2: "economy", 3: "pre_comfort", 4: "comfort"}
ENERGY_LEVEL_PROTECTION = 1


class ProfileEntity(AdsEntity):
    """An entity following some members of one PLC object."""

    # Role to (member relative to the object, PLC type); "state" is the one
    # that decides availability, as in every ADS entity.
    ROLES: ClassVar[dict[str, tuple[str, Any]]] = {}

    def __init__(
        self, ads_hub: AdsHub, component: Mapping[str, Any], **entity_kwargs: Any
    ) -> None:
        """Initialize from a discovered component."""
        self._object: str = component[CONF_OBJECT]
        self._component = component
        super().__init__(ads_hub, "", self._object, **entity_kwargs)
        self._availability: str | None = component.get(CONF_AVAILABILITY)
        if component.get(CONF_ENABLED) is False:
            self._attr_entity_registry_enabled_default = False
        for role in self.ROLES:
            if role != "state":
                self._state_dict[role] = None
        self._state_dict[STATE_KEY_OBJECT_STATE] = None

    def _value(self, role: str = "state") -> Any:
        return self._state_dict[STATE_KEY_STATE if role == "state" else role]

    @override
    async def async_subscribe(self) -> None:
        """Follow the object's members and whether it is in operation."""
        for role, (member, plctype) in self.ROLES.items():
            await self.async_initialize_device(
                f"{self._object}.{member}",
                plctype,
                STATE_KEY_STATE if role == "state" else role,
            )
        if self._availability:
            await self.async_initialize_device(
                self._availability, USINT, STATE_KEY_OBJECT_STATE
            )

    @property
    @override
    def available(self) -> bool:
        """Return whether the value is known and the object is in operation."""
        if not super().available:
            return False
        return (
            self._availability is None
            or self._state_dict[STATE_KEY_OBJECT_STATE] == OBJECT_STATE_OPERATION
        )

    def _write(self, member: str, value: Any, plctype: Any) -> None:
        self._ads_hub.write_by_name(f"{self._object}.{member}", value, plctype)


# --- main entities of the TF8040 rows ------------------------------------------


class Tf8040Light(ProfileEntity, LightEntity):
    """FB_BA_LightGroupSwitch: value in %, set by fSetLightValueMan_In + flag."""

    ROLES = {"state": ("fLightValue_Out", REAL)}
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _last_on: float = 100.0

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the light is on."""
        value = self._value()
        return None if value is None else value > 0

    @property
    @override
    def brightness(self) -> int | None:
        """Return the brightness from the actual light value."""
        value = self._value()
        return None if value is None else round(min(max(value, 0), 100) * 2.55)

    def _set(self, percent: float) -> None:
        # The value first: the flag makes the FB take it in the next cycle.
        self._write("fSetLightValueMan_In", percent, REAL)
        self._write("bSetLightValueMan_In", True, BOOL)

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Turn on at a brightness, else at the last level."""
        if (brightness := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            percent = max(brightness / 2.55, 1.0)
        else:
            percent = self._last_on
        self._set(percent)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Turn off: a value of 0, which also hands the light back to automatic."""
        if (value := self._value()) is not None and value > 0:
            self._last_on = value
        self._set(0.0)


class Tf8040Cover(ProfileEntity, CoverEntity):
    """FB_BA_SunblindZone: TF8040 position 0 % = up, Home Assistant 0 = closed."""

    ROLES = {
        "state": ("fSunblindPosition_Out", REAL),
        "moving": ("bBlindMoving", BOOL),
    }
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )
    # Where the last command sent it, to tell opening from closing.
    _target: float = 100.0

    @property
    @override
    def current_cover_position(self) -> int | None:
        """Return the position, 100 = open."""
        value = self._value()
        return None if value is None else round(100 - value)

    @property
    @override
    def is_closed(self) -> bool | None:
        """Return whether the cover is fully down."""
        position = self.current_cover_position
        return None if position is None else position <= 0

    @property
    @override
    def is_opening(self) -> bool:
        """Return whether it moves (the zone does not say which way)."""
        return bool(self._value("moving")) and self._target > (
            self.current_cover_position or 0
        )

    @property
    @override
    def is_closing(self) -> bool:
        """Return whether it moves down."""
        return bool(self._value("moving")) and self._target < (
            self.current_cover_position or 0
        )

    def _go(self, position: float) -> None:
        self._target = position
        self._write("fSunblindPosition_In", 100.0 - position, REAL)

    @override
    def open_cover(self, **kwargs: Any) -> None:
        """Open fully."""
        self._go(100.0)

    @override
    def close_cover(self, **kwargs: Any) -> None:
        """Close fully."""
        self._go(0.0)

    @override
    def set_cover_position(self, **kwargs: Any) -> None:
        """Move to a position."""
        self._go(float(kwargs["position"]))

    @override
    def stop_cover(self, **kwargs: Any) -> None:
        """Stop where it is: ask for the position it has reached."""
        if (value := self._value()) is not None:
            self._target = 100 - value
            self._write("fSunblindPosition_In", value, REAL)


class Tf8040Valve(ProfileEntity, ValveEntity):
    """FB_BA_ActuatorAnalog: commanded through its AO's manual-remote priority."""

    ROLES = {"state": ("fMdlt", REAL)}
    _attr_reports_position = True
    _attr_supported_features = (
        ValveEntityFeature.OPEN
        | ValveEntityFeature.CLOSE
        | ValveEntityFeature.SET_POSITION
    )

    @property
    @override
    def current_valve_position(self) -> int | None:
        """Return the modulation in %."""
        value = self._value()
        return None if value is None else round(value)

    def _set(self, position: float) -> None:
        self._write("Mdlt.fValManualRm", position, REAL)
        self._write("Mdlt.bEnManualRm", True, BOOL)

    @override
    def set_valve_position(self, position: int) -> None:
        """Hold the valve at a position (manual remote; release it to resume)."""
        self._set(float(position))

    @override
    def open_valve(self) -> None:
        """Open fully."""
        self._set(100.0)

    @override
    def close_valve(self) -> None:
        """Close fully."""
        self._set(0.0)


class Tf8040Climate(ProfileEntity, ClimateEntity):
    """FB_BA_HeatCool_PID: the building setpoint plus the room's adjustment."""

    ROLES = {
        "state": ("fRmT_Out", REAL),
        "setpoint": ("fSPHtg_Out", REAL),
        "adjust": ("fRmTAdj_Out", REAL),
        "limit": ("fRmTAdjLimit_Out", REAL),
        "heating": ("bCtrlHtgActv", BOOL),
        "level": ("eActualEnergyLevel_Out", USINT),
    }
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_hvac_mode = HVACMode.HEAT
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_target_temperature_step = 0.5

    @property
    @override
    def native_current_temperature(self) -> float | None:
        """Return the room temperature."""
        return self._value()

    @property
    @override
    def native_target_temperature(self) -> float | None:
        """Return the effective heating setpoint."""
        return self._value("setpoint")

    def _base(self) -> float | None:
        """Return the building setpoint the room's adjustment is added to.

        At protection (frost) level the adjustment is not applied, so the
        setpoint is the building's as it is (verified on the runtime).
        """
        setpoint, adjust = self._value("setpoint"), self._value("adjust")
        if setpoint is None or adjust is None:
            return None
        if self._value("level") == ENERGY_LEVEL_PROTECTION:
            return setpoint
        return setpoint - adjust

    @property
    @override
    def min_temp(self) -> float:
        """Return the lowest target the adjustment allows."""
        base, limit = self._base(), self._value("limit")
        return 7.0 if base is None or limit is None else base - limit

    @property
    @override
    def max_temp(self) -> float:
        """Return the highest target the adjustment allows."""
        base, limit = self._base(), self._value("limit")
        return 35.0 if base is None or limit is None else base + limit

    @property
    @override
    def hvac_action(self) -> HVACAction | None:
        """Return whether the room is being heated."""
        heating = self._value("heating")
        if heating is None:
            return None
        return HVACAction.HEATING if heating else HVACAction.IDLE

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the room's energy level (set by the building, read only)."""
        return {"energy_level": ENERGY_LEVELS.get(self._value("level"))}

    @override
    def set_temperature(self, **kwargs: Any) -> None:
        """Set the target by adjusting the building setpoint (last writer wins)."""
        if (target := kwargs.get(ATTR_TEMPERATURE)) is None:
            return
        if (base := self._base()) is None:
            return
        self._write("fRmTAdj_In", float(target) - base, REAL)


class Tf8040Temperature(ProfileEntity, SensorEntity):
    """A temperature sensor view (FB_BA_NtcInput)."""

    ROLES = {"state": ("fPresentValue", REAL)}
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    @property
    @override
    def native_value(self) -> float | None:
        """Return the filtered temperature."""
        return self._value()


# --- operator objects (AV_Op / BV_Op / MV_Op), commanded by their remote value -


class OpNumber(ProfileEntity, NumberEntity):
    """An analog parameter."""

    ROLES = {"state": ("fPresentValue", REAL)}
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = -10000.0
    _attr_native_max_value = 10000.0
    _attr_native_step = 0.1

    def __init__(
        self, ads_hub: AdsHub, component: Mapping[str, Any], **entity_kwargs: Any
    ) -> None:
        """Initialize with the object's unit."""
        super().__init__(ads_hub, component, **entity_kwargs)
        self._attr_native_unit_of_measurement = component.get(CONF_UNIT)

    @property
    @override
    def native_value(self) -> float | None:
        """Return the present value."""
        return self._value()

    @override
    def set_native_value(self, value: float) -> None:
        """Write the remote value."""
        self._write("fValueRm", float(value), REAL)


class OpSwitch(ProfileEntity, SwitchEntity):
    """A binary parameter."""

    ROLES = {"state": ("bPresentValue", BOOL)}

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the present value."""
        return self._value()

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Write the remote value."""
        self._write("bValueRm", True, BOOL)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Write the remote value."""
        self._write("bValueRm", False, BOOL)


class OpButton(ProfileEntity, ButtonEntity):
    """A binary parameter that is a push button (it resets within a cycle)."""

    ROLES = {"state": ("bPresentValue", BOOL)}

    @override
    def press(self) -> None:
        """Press it."""
        self._write("bValueRm", True, BOOL)


class _OptionsMixin:
    """Options given as {value: name} by discovery."""

    _component: Mapping[str, Any]

    def _setup_options(self) -> None:
        self._names: dict[int, str] = {
            int(value): name for value, name in self._component[CONF_OPTIONS].items()
        }
        self._values = {name: value for value, name in self._names.items()}


class OpSelect(_OptionsMixin, ProfileEntity, SelectEntity):
    """A multistate parameter (such as the building's energy level mode)."""

    ROLES = {"state": ("nPresentValue", pyads.PLCTYPE_UDINT)}

    def __init__(
        self, ads_hub: AdsHub, component: Mapping[str, Any], **entity_kwargs: Any
    ) -> None:
        """Initialize with the object's state texts."""
        super().__init__(ads_hub, component, **entity_kwargs)
        self._setup_options()
        self._attr_options = list(self._names.values())

    @property
    @override
    def current_option(self) -> str | None:
        """Return the present state's text."""
        value = self._value()
        return None if value is None else self._names.get(value)

    @override
    def select_option(self, option: str) -> None:
        """Write the remote value."""
        self._write("nValueRm", self._values[option], pyads.PLCTYPE_UDINT)


# --- Site Explorer entities ---------------------------------------------------


class DiagOutOfService(ProfileEntity, SwitchEntity):
    """Take the object out of service."""

    ROLES = {"state": ("bEnOutOfService", BOOL)}

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the object is out of service."""
        return self._value()

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Take it out of service."""
        self._write("bEnOutOfService", True, BOOL)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Put it back in service."""
        self._write("bEnOutOfService", False, BOOL)


class DiagCommissioning(_OptionsMixin, ProfileEntity, SelectEntity):
    """The object's commissioning state."""

    ROLES = {"state": ("eCommissioningState", USINT)}

    def __init__(
        self, ads_hub: AdsHub, component: Mapping[str, Any], **entity_kwargs: Any
    ) -> None:
        """Initialize with the states from the enum."""
        super().__init__(ads_hub, component, **entity_kwargs)
        self._setup_options()
        self._attr_options = list(self._names.values())

    @property
    @override
    def current_option(self) -> str | None:
        """Return the commissioning state."""
        value = self._value()
        return None if value is None else self._names.get(value)

    @override
    def select_option(self, option: str) -> None:
        """Set the commissioning state."""
        self._write("eCommissioningState", self._values[option], USINT)


class DiagOffset(ProfileEntity, NumberEntity):
    """A sensor's calibration offset (persistent in the PLC)."""

    ROLES = {"state": ("fOffset", REAL)}
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = -10.0
    _attr_native_max_value = 10.0
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = UnitOfTemperature.KELVIN

    @property
    @override
    def native_value(self) -> float | None:
        """Return the offset."""
        return self._value()

    @override
    def set_native_value(self, value: float) -> None:
        """Set the offset."""
        self._write("fOffset", float(value), REAL)


class DiagProblem(ProfileEntity, BinarySensorEntity):
    """The object is in alarm (status flag InAlarm)."""

    ROLES = {"state": ("stStateFlags.bInAlarm", BOOL)}
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the object is in alarm."""
        return self._value()


class DiagUnacknowledged(ProfileEntity, BinarySensorEntity):
    """An event is active or not yet acknowledged (bEvent)."""

    ROLES = {"state": ("bEvent", BOOL)}

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the object needs attention."""
        return self._value()


class DiagAcknowledge(ProfileEntity, ButtonEntity):
    """Acknowledge the object's next unacknowledged transition."""

    ROLES = {"state": ("bAcknowledgeRm", BOOL)}

    @override
    def press(self) -> None:
        """Acknowledge (one press per transition)."""
        self._write("bAcknowledgeRm", True, BOOL)


class DiagReliability(_OptionsMixin, ProfileEntity, SensorEntity):
    """The object's reliability."""

    ROLES = {"state": ("eReliability", pyads.PLCTYPE_UINT)}
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(
        self, ads_hub: AdsHub, component: Mapping[str, Any], **entity_kwargs: Any
    ) -> None:
        """Initialize with the reliability names."""
        super().__init__(ads_hub, component, **entity_kwargs)
        self._setup_options()
        self._attr_options = list(self._names.values())

    @property
    @override
    def native_value(self) -> str | None:
        """Return the reliability."""
        value = self._value()
        return None if value is None else self._names.get(value)


class DiagManualRemote(ProfileEntity, SwitchEntity):
    """The BACnet manual-remote priority: on holds the value, off releases it."""

    ROLES = {
        "state": ("bEnManualRm", BOOL),
        "value": ("fPresentValue", REAL),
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
            self._write("fValManualRm", value, REAL)
        self._write("bEnManualRm", True, BOOL)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Release it to the program."""
        self._write("bEnManualRm", False, BOOL)


class CoverResetManual(ProfileEntity, ButtonEntity):
    """Hand a sunblind zone back to automatic."""

    ROLES = {"state": ("bResetManual_In", BOOL)}

    @override
    def press(self) -> None:
        """Reset the manual mode (consumed by the zone)."""
        self._write("bResetManual_In", True, BOOL)


KINDS: dict[str, type[ProfileEntity]] = {
    "tf8040_light": Tf8040Light,
    "tf8040_cover": Tf8040Cover,
    "tf8040_valve": Tf8040Valve,
    "tf8040_climate": Tf8040Climate,
    "tf8040_temperature": Tf8040Temperature,
    "op_number": OpNumber,
    "op_switch": OpSwitch,
    "op_button": OpButton,
    "op_select": OpSelect,
    "diag_out_of_service": DiagOutOfService,
    "diag_commissioning": DiagCommissioning,
    "diag_offset": DiagOffset,
    "diag_problem": DiagProblem,
    "diag_unacknowledged": DiagUnacknowledged,
    "diag_acknowledge": DiagAcknowledge,
    "diag_reliability": DiagReliability,
    "diag_manual_rm": DiagManualRemote,
    "cover_reset_manual": CoverResetManual,
}


def create_profile_entity(
    hub: AdsHub, component: Mapping[str, Any], kwargs: dict[str, Any]
) -> AdsEntity:
    """Create the entity of a discovered component."""
    return KINDS[component[CONF_KIND]](hub, component, **kwargs)


@callback
def async_setup_profile_entities(
    hass: HomeAssistant,
    entry: AdsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    platform: Platform,
) -> None:
    """Add the platform's entities of the devices found by profile."""
    async_setup_subentry_entities(
        hass,
        entry,
        async_add_entities,
        platform,
        create_profile_entity,
        include=lambda component: CONF_KIND in component,
    )
