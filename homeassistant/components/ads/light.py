"""Support for ADS light sources."""

from collections.abc import Mapping
from typing import Any, override

import probatio
import pyads

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGBW_COLOR,
    DEFAULT_MAX_KELVIN,
    DEFAULT_MIN_KELVIN,
    PLATFORM_SCHEMA as LIGHT_PLATFORM_SCHEMA,
    ColorMode,
    LightEntity,
    filter_supported_color_modes,
)
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    AddEntitiesCallback,
)
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import CONF_ADS_VAR, CONF_KIND, STATE_KEY_STATE
from .entity import AdsEntity, AdsObjectEntity
from .hub import AdsConfigEntry, AdsHub, async_wait_for_hub
from .subentry import async_setup_subentry_entities
from .tf8040 import KIND_DIMMABLE, KIND_RELAY, KIND_RGBW

CONF_ADS_VAR_BRIGHTNESS = "adsvar_brightness"
CONF_ADS_VAR_COLOR_TEMP_KELVIN = "adsvar_color_temp_kelvin"
CONF_MIN_COLOR_TEMP_KELVIN = "min_color_temp_kelvin"
CONF_MAX_COLOR_TEMP_KELVIN = "max_color_temp_kelvin"
STATE_KEY_BRIGHTNESS = "brightness"
STATE_KEY_COLOR_TEMP_KELVIN = "color_temp_kelvin"

DEFAULT_NAME = "ADS Light"
PLATFORM_SCHEMA = LIGHT_PLATFORM_SCHEMA.extend(
    {
        probatio.Required(CONF_ADS_VAR): cv.string,
        probatio.Optional(CONF_ADS_VAR_BRIGHTNESS): cv.string,
        probatio.Optional(CONF_ADS_VAR_COLOR_TEMP_KELVIN): cv.string,
        probatio.Optional(CONF_MIN_COLOR_TEMP_KELVIN): cv.positive_int,
        probatio.Optional(CONF_MAX_COLOR_TEMP_KELVIN): cv.positive_int,
        probatio.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the light platform for ADS."""
    ads_hub = await async_wait_for_hub(hass)

    ads_var_enable: str = config[CONF_ADS_VAR]
    ads_var_brightness: str | None = config.get(CONF_ADS_VAR_BRIGHTNESS)
    ads_var_color_temp_kelvin: str | None = config.get(CONF_ADS_VAR_COLOR_TEMP_KELVIN)
    min_color_temp_kelvin: int | None = config.get(CONF_MIN_COLOR_TEMP_KELVIN)
    max_color_temp_kelvin: int | None = config.get(CONF_MAX_COLOR_TEMP_KELVIN)
    name: str = config[CONF_NAME]

    async_add_entities(
        [
            AdsLight(
                ads_hub,
                ads_var_enable,
                ads_var_brightness,
                ads_var_color_temp_kelvin,
                min_color_temp_kelvin,
                max_color_temp_kelvin,
                name,
            )
        ]
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AdsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the lights found in the PLC program."""

    def _create(
        hub: AdsHub, component: Mapping[str, Any], kwargs: dict[str, Any]
    ) -> AdsEntity:
        return TF8040_LIGHTS[component[CONF_KIND]](hub, component, **kwargs)

    async_setup_subentry_entities(
        hass,
        entry,
        async_add_entities,
        Platform.LIGHT,
        _create,
        include=lambda component: component.get(CONF_KIND) in TF8040_LIGHTS,
    )


class AdsLight(AdsEntity, LightEntity):
    """Representation of ADS light."""

    def __init__(
        self,
        ads_hub: AdsHub,
        ads_var_enable: str,
        ads_var_brightness: str | None,
        ads_var_color_temp_kelvin: str | None,
        min_color_temp_kelvin: int | None,
        max_color_temp_kelvin: int | None,
        name: str,
    ) -> None:
        """Initialize AdsLight entity."""
        super().__init__(ads_hub, name, ads_var_enable)
        self._state_dict[STATE_KEY_BRIGHTNESS] = None
        self._state_dict[STATE_KEY_COLOR_TEMP_KELVIN] = None
        self._ads_var_brightness = ads_var_brightness
        self._ads_var_color_temp_kelvin = ads_var_color_temp_kelvin

        # Determine supported color modes
        color_modes = {ColorMode.ONOFF}
        if ads_var_brightness is not None:
            color_modes.add(ColorMode.BRIGHTNESS)
        if ads_var_color_temp_kelvin is not None:
            color_modes.add(ColorMode.COLOR_TEMP)

        self._attr_supported_color_modes = filter_supported_color_modes(color_modes)
        self._attr_color_mode = next(iter(self._attr_supported_color_modes))

        # Set color temperature range
        # (static config values take precedence over defaults)
        if ads_var_color_temp_kelvin is not None:
            self._attr_min_color_temp_kelvin = (
                min_color_temp_kelvin
                if min_color_temp_kelvin is not None
                else DEFAULT_MIN_KELVIN
            )
            self._attr_max_color_temp_kelvin = (
                max_color_temp_kelvin
                if max_color_temp_kelvin is not None
                else DEFAULT_MAX_KELVIN
            )

    @override
    async def async_subscribe(self) -> None:
        """Subscribe to the PLC variables of this entity."""
        await self.async_initialize_device(self._ads_var, pyads.PLCTYPE_BOOL)

        if self._ads_var_brightness is not None:
            await self.async_initialize_device(
                self._ads_var_brightness,
                pyads.PLCTYPE_UINT,
                STATE_KEY_BRIGHTNESS,
            )

        if self._ads_var_color_temp_kelvin is not None:
            await self.async_initialize_device(
                self._ads_var_color_temp_kelvin,
                pyads.PLCTYPE_UINT,
                STATE_KEY_COLOR_TEMP_KELVIN,
            )

    @property
    @override
    def brightness(self) -> int | None:
        """Return the brightness of the light (0..255)."""
        return self._state_dict[STATE_KEY_BRIGHTNESS]

    @property
    @override
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        return self._state_dict[STATE_KEY_COLOR_TEMP_KELVIN]

    @property
    @override
    def is_on(self) -> bool:
        """Return True if the entity is on."""
        return self._state_dict[STATE_KEY_STATE]

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Turn the light on or set a specific dimmer value."""
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        color_temp = kwargs.get(ATTR_COLOR_TEMP_KELVIN)

        self._ads_hub.write_by_name(self._ads_var, True, pyads.PLCTYPE_BOOL)

        if self._ads_var_brightness is not None and brightness is not None:
            self._ads_hub.write_by_name(
                self._ads_var_brightness, brightness, pyads.PLCTYPE_UINT
            )

        if self._ads_var_color_temp_kelvin is not None and color_temp is not None:
            self._ads_hub.write_by_name(
                self._ads_var_color_temp_kelvin, color_temp, pyads.PLCTYPE_UINT
            )

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        self._ads_hub.write_by_name(self._ads_var, False, pyads.PLCTYPE_BOOL)


REAL = pyads.PLCTYPE_REAL
COLOURS = ("Red", "Green", "Blue", "White")


class Tf8040DimmableLight(AdsObjectEntity, LightEntity):
    """A TF8040 analog light actuator (FB_BA_LightAnalog).

    The state is the actual light value. Home Assistant commands the actuator's
    ActualLightValue object at the manual-remote priority, as an operator does:
    the value holds until the "Manual override" switch releases it to the light
    group's automatic control.
    """

    ROLES = {STATE_KEY_STATE: ("fActualLightValue", REAL)}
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
        return None if value is None else round(min(max(value, 0.0), 100.0) * 2.55)

    def _hold(self, percent: float) -> None:
        # The value first, so enabling the priority never applies a stale one.
        self._write("ActualLightValue.fValManualRm", percent, REAL)
        self._write("ActualLightValue.bEnManualRm", True, pyads.PLCTYPE_BOOL)

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Turn on at a brightness, else at the last level."""
        if (brightness := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            self._hold(max(brightness / 2.55, 1.0))
        else:
            self._hold(self._last_on)

    @override
    def turn_off(self, **kwargs: Any) -> None:
        """Turn off and hold it off."""
        if (value := self._value()) is not None and value > 0:
            self._last_on = value
        self._hold(0.0)


class Tf8040RelayLight(Tf8040DimmableLight):
    """A relay light actuator (FB_BA_LightRelay): on or off."""

    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}

    @property
    @override
    def brightness(self) -> None:
        """Return no brightness: a relay is on or off."""
        return None

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Turn on fully."""
        self._hold(100.0)


class Tf8040RgbwLight(Tf8040DimmableLight):
    """An RGBW light actuator (FB_BA_LightRgbw).

    Brightness as for the dimmable light; the colour is the actuator's four
    colour parameters, set through their remote value.
    """

    ROLES = {
        STATE_KEY_STATE: ("fActualLightValue", REAL),
        **{colour: (f"{colour}.fPresentValue", REAL) for colour in COLOURS},
    }
    _attr_color_mode = ColorMode.RGBW
    _attr_supported_color_modes = {ColorMode.RGBW}

    @property
    @override
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the colour mix, 0..255 per channel."""
        shares = [self._value(colour) for colour in COLOURS]
        if any(share is None for share in shares):
            return None
        red, green, blue, white = (
            round(min(max(share, 0.0), 100.0) * 2.55) for share in shares
        )
        return red, green, blue, white

    @override
    def turn_on(self, **kwargs: Any) -> None:
        """Set the colour if given, then the brightness."""
        if (rgbw := kwargs.get(ATTR_RGBW_COLOR)) is not None:
            for colour, channel in zip(COLOURS, rgbw, strict=True):
                self._write(f"{colour}.fValueRm", channel / 2.55, REAL)
            if ATTR_BRIGHTNESS not in kwargs and self.is_on:
                return
        super().turn_on(**kwargs)


TF8040_LIGHTS: dict[str, type[Tf8040DimmableLight]] = {
    KIND_DIMMABLE: Tf8040DimmableLight,
    KIND_RELAY: Tf8040RelayLight,
    KIND_RGBW: Tf8040RgbwLight,
}
