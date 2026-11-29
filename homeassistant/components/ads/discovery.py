"""Proof of concept: devices from the PLC program, by profile.

A profile says what a known PLC type is in Home Assistant: a TF8040 function
block, found by its type name (also through the types extending it), or a
function block implementing one of the I_HA_* interfaces. One row covers every
instance of the type, so nothing is configured per variable.

TF8040 objects are commanded through their own manual inputs, written by ADS;
what Site Explorer offers on an object (out of service, commissioning state,
calibration, events and acknowledge) is added where the member exists.

Not for review: see beckhoff/specs/2026-11-29-ads-profile-discovery-design.md.
"""

from collections.abc import Callable
from ctypes import create_string_buffer
from dataclasses import dataclass, field
from functools import partial
import logging
import struct
from typing import Any
from uuid import uuid4

import pyads
from pyads.constants import (
    ADSIGRP_SYM_DT_UPLOAD,
    ADSIGRP_SYM_UPLOADINFO2,
    ADSIOFFS_DEVDATA_ADSSTATE,
    PLCTYPE_STRING,
)

from homeassistant.const import CONF_NAME, CONF_PLATFORM, Platform

from .const import (
    CONF_COMPONENTS,
    CONF_ENTITY_CATEGORY,
    CONF_INTERFACE,
    CONF_MODEL,
    CONF_OBJECT,
)

_LOGGER = logging.getLogger(__name__)

CONF_KIND = "kind"
CONF_AVAILABILITY = "availability"
CONF_ENABLED = "enabled"
CONF_UNIT = "unit"
CONF_OPTIONS = "options"
CONF_DEVICE_CLASS = "device_class"

# The interfaces Home Assistant knows, most specific first.
INTERFACES = {"I_HA_RgbwLight": Platform.LIGHT, "I_HA_Light": Platform.LIGHT}
NAME_ATTRIBUTE = "ha.name"

OBJECT_STATE_OPERATION = 26  # E_BA_ObjectState: the object is in operation
VALUE_SOURCE_PARAMETER = 2  # E_BA_ProcessSignalSource.eParameter
MAX_DEPTH = 10
SKIPPED_MEMBERS = {
    "SplPLC",
    "SplBACnet",
    "fbEvents",
    "fbActiveEvents",
    "iParent",
    "iLabel",
    "iProfile",
    "aListEntry",
    "stRebuildTitle",
    "stProjStruct",
    "stAxisList",
    "aSplReference",
}

_TYPEGUID, _COPYMASK, _METHODINFOS, _ATTRIBUTES, _ENUMINFOS = (
    0x80,
    0x200,
    0x800,
    0x1000,
    0x2000,
)


@dataclass(frozen=True, kw_only=True)
class Profile:
    """What a known PLC type becomes: the main entity and where diagnostics are."""

    key: str  # the type name, without its library namespace
    kind: str  # the entity class in profiles.py
    platform: Platform
    # The object whose BACnet members (eState, bEnOutOfService, ...) give the
    # Site Explorer entities, relative to the instance ("" = the instance).
    diagnostics: str = ""
    # Members that must exist for the row to apply.
    requires: tuple[str, ...] = ()


TF8040_PROFILES = (
    Profile(
        key="FB_BA_LightGroupSwitch",
        kind="tf8040_light",
        platform=Platform.LIGHT,
        requires=("fLightValue_Out", "fSetLightValueMan_In", "bSetLightValueMan_In"),
    ),
    Profile(
        key="FB_BA_SunblindZone",
        kind="tf8040_cover",
        platform=Platform.COVER,
        requires=("fSunblindPosition_Out", "fSunblindPosition_In", "bResetManual_In"),
    ),
    Profile(
        key="FB_BA_ActuatorAnalog",
        kind="tf8040_valve",
        platform=Platform.VALVE,
        diagnostics="Mdlt",
        requires=("fMdlt", "Mdlt"),
    ),
    Profile(
        key="FB_BA_HeatCool_PID",
        kind="tf8040_climate",
        platform=Platform.CLIMATE,
        requires=("fRmT_Out", "fSPHtg_Out", "fRmTAdj_Out", "fRmTAdj_In"),
    ),
    Profile(
        key="FB_BA_NtcInput",
        kind="tf8040_temperature",
        platform=Platform.SENSOR,
        diagnostics="MV",
        requires=("fPresentValue",),
    ),
    Profile(key="FB_BA_AV_Op", kind="op_number", platform=Platform.NUMBER),
    Profile(key="FB_BA_BV_Op", kind="op_switch", platform=Platform.SWITCH),
    Profile(key="FB_BA_MV_Op", kind="op_select", platform=Platform.SELECT),
)
OPERATOR_KINDS = {"op_number", "op_switch", "op_select"}
# A binary operator object inside one of these is a push button.
BUTTON_WRAPPERS = {"FB_BA_BV_Op_Val"}


def _decode(raw: bytes) -> str:
    return " ".join(raw.decode("utf-8", errors="replace").strip("\0").split())


def _short(type_name: str) -> str:
    return type_name.rsplit(".", 1)[-1]


def _parse(buf: bytes, ptr: int) -> tuple[dict[str, Any], int]:
    """Parse one data type entry with its attributes and enum values."""
    entry_len, _, _, _, size, _, _, flags = struct.unpack_from("<8I", buf, ptr)
    name_len, type_len, comment_len, array_dims, sub_count = struct.unpack_from(
        "<5H", buf, ptr + 32
    )
    pos = ptr + 42
    name = _decode(buf[pos : pos + name_len])
    pos += name_len + 1
    type_name = _decode(buf[pos : pos + type_len])
    pos += type_len + 1 + comment_len + 1 + 8 * array_dims
    subs = []
    for _ in range(sub_count):
        sub, pos = _parse(buf, pos)
        subs.append(sub)
    if flags & _TYPEGUID:
        pos += 16
    if flags & _COPYMASK:
        pos += size
    if flags & _METHODINFOS:
        (count,) = struct.unpack_from("<H", buf, pos)
        pos += 2
        for _ in range(count):
            pos += struct.unpack_from("<I", buf, pos)[0]
    attrs: dict[str, str] = {}
    if flags & _ATTRIBUTES:
        (count,) = struct.unpack_from("<H", buf, pos)
        pos += 2
        for _ in range(count):
            attr_len, value_len = buf[pos], buf[pos + 1]
            pos += 2
            attr = _decode(buf[pos : pos + attr_len])
            pos += attr_len + 1
            attrs[attr] = _decode(buf[pos : pos + value_len])
            pos += value_len + 1
    enum: dict[int, str] = {}
    if flags & _ENUMINFOS:
        (count,) = struct.unpack_from("<H", buf, pos)
        pos += 2
        for _ in range(count):
            text_len = buf[pos]
            pos += 1
            text = _decode(buf[pos : pos + text_len])
            pos += text_len + 1
            # Several names share a value (eNormal, First); keep the first.
            enum.setdefault(int.from_bytes(buf[pos : pos + size], "little"), text)
            pos += size
    return {
        "name": name,
        "type": type_name,
        "size": size,
        "sub": subs,
        "attrs": attrs,
        "enum": enum,
    }, ptr + entry_len


def read_types(client: pyads.Connection) -> dict[str, dict[str, Any]]:
    """Read the PLC's data type table."""
    info = bytes(
        client.read(
            ADSIGRP_SYM_UPLOADINFO2,
            ADSIOFFS_DEVDATA_ADSSTATE,
            PLCTYPE_STRING,
            return_ctypes=True,
        )
    )
    count, length = struct.unpack_from("<II", info, 8)
    buf = bytes(
        client.read(
            ADSIGRP_SYM_DT_UPLOAD,
            ADSIOFFS_DEVDATA_ADSSTATE,
            partial(create_string_buffer, length),
            return_ctypes=True,
        )
    )
    types: dict[str, dict[str, Any]] = {}
    ptr = 0
    for _ in range(count):
        entry, ptr = _parse(buf, ptr)
        types[entry["name"]] = entry
    return types


class TypeTable:
    """The data type table, with what profile and interface each type has."""

    def __init__(self, types: dict[str, dict[str, Any]]) -> None:
        """Index the types."""
        self.types = types
        self._profiles = {profile.key: profile for profile in TF8040_PROFILES}

    def chain(self, type_name: str) -> list[str]:
        """Return the type and the types it extends, most specific first."""
        names: list[str] = []
        while type_name in self.types and type_name not in names:
            names.append(type_name)
            type_name = self.types[type_name]["attrs"].get("TcExtends", "").strip()
        return names

    def members(self, type_name: str) -> dict[str, dict[str, Any]]:
        """Return a type's members by name."""
        entry = self.types.get(type_name)
        return {sub["name"]: sub for sub in entry["sub"]} if entry else {}

    def profile(self, type_name: str) -> Profile | None:
        """Return the profile of a type, along its TcExtends chain.

        A project template such as FB_BA_NtcInput is matched by its own name; a
        type the project derives from a library type falls back to the library's.
        """
        members = self.members(type_name)
        for name in self.chain(type_name):
            profile = self._profiles.get(_short(name))
            if profile is not None and all(m in members for m in profile.requires):
                return profile
        return None

    def interface(self, type_name: str) -> str | None:
        """Return the most specific I_HA_* interface a type implements."""
        implemented: set[str] = set()
        for name in self.chain(type_name):
            implemented.update(
                _short(item.strip())
                for item in self.types[name]["attrs"].get("TcImplements", "").split(";")
            )
        return next((name for name in INTERFACES if name in implemented), None)

    def enum_names(self, type_name: str) -> dict[int, str]:
        """Return an enum's values and names, without the e prefix."""
        entry = self.types.get(type_name)
        if not entry:
            return {}
        return {
            value: name.removeprefix("e")
            for value, name in entry["enum"].items()
            if name not in ("Invalid", "First", "Last", "Count")
        }

    def member_type(self, type_name: str, path: str) -> str | None:
        """Return the type of a member path such as MV.eState."""
        for part in path.split("."):
            member = self.members(type_name).get(part)
            if member is None:
                return None
            type_name = member["type"]
        return type_name


@dataclass
class Found:
    """An instance that becomes a device."""

    path: str
    fb_type: str
    profile: Profile | None = None
    interface: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)
    parent_type: str | None = None
    name: str = ""
    area: str | None = None
    group: str | None = None
    components: list[dict[str, Any]] = field(default_factory=list)


def find(table: TypeTable, symbols: list[tuple[str, str]]) -> list[Found]:
    """Walk the program's symbols for instances of a known type."""
    found: list[Found] = []

    def walk(
        path: str, type_name: str, attrs: dict[str, str], parent: str | None, depth: int
    ) -> None:
        if (interface := table.interface(type_name)) is not None:
            found.append(Found(path, type_name, interface=interface, attrs=attrs))
            return
        if (profile := table.profile(type_name)) is not None:
            found.append(
                Found(path, type_name, profile=profile, attrs=attrs, parent_type=parent)
            )
        if depth >= MAX_DEPTH:
            return
        entry = table.types.get(type_name)
        if entry is None:
            return
        for sub in entry["sub"]:
            if (
                sub["name"].startswith("_")
                or sub["name"] in SKIPPED_MEMBERS
                or " OF " in sub["type"]
                or "REFERENCE" in sub["type"]
                or "POINTER" in sub["type"]
            ):
                continue
            walk(
                f"{path}.{sub['name']}", sub["type"], sub["attrs"], type_name, depth + 1
            )

    for name, type_name in symbols:
        if name.startswith("MAIN.") and name.count(".") == 1:
            walk(name, type_name, {}, None, 0)
    return found


def _last_segment(text: str) -> str:
    return text.rsplit(" - ", 1)[-1].strip()


def _humanize(name: str) -> str:
    text = name.removeprefix("HaObj").removeprefix("Ha")
    words: list[str] = []
    for char in text:
        if char.isupper() and words and not words[-1].endswith(" "):
            words.append(" ")
        words.append(char)
    out = "".join(words).replace("_", " ").strip().lower()
    return out[:1].upper() + out[1:]


UNITS = (
    ("DegreesCelsius", "°C"),
    ("Kelvin", "K"),
    ("Percent", "%"),
    ("Seconds", "s"),
    ("Minutes", "min"),
    ("Hours", "h"),
    ("Lux", "lx"),
    ("Watts", "W"),
)


def _unit(unit_name: str | None) -> str | None:
    if not unit_name:
        return None
    return next((unit for word, unit in UNITS if word in unit_name), None)


class Reader:
    """Reads by name, returning None when a member is absent or unreadable."""

    def __init__(self, read: Callable[[str, Any], Any]) -> None:
        """Wrap the hub's read."""
        self._read = read

    def __call__(self, name: str, plctype: Any) -> Any:
        """Read one value."""
        try:
            return self._read(name, plctype)
        except pyads.ADSError, RuntimeError:
            return None


def _diagnostics(
    table: TypeTable, item: Found, read: Reader, units: dict[int, str]
) -> list[dict[str, Any]]:
    """Return the Site Explorer entities of an object, where its members exist."""
    profile = item.profile
    assert profile is not None
    base = f"{item.path}.{profile.diagnostics}" if profile.diagnostics else item.path
    base_type = (
        table.member_type(item.fb_type, profile.diagnostics)
        if profile.diagnostics
        else item.fb_type
    )
    if base_type is None:
        return []
    members = table.members(base_type)
    own = table.members(item.fb_type)
    out: list[dict[str, Any]] = []

    def add(platform: Platform, kind: str, name: str, obj: str, **extra: Any) -> None:
        out.append(
            {
                CONF_PLATFORM: platform,
                CONF_KIND: kind,
                CONF_NAME: name,
                CONF_OBJECT: obj,
            }
            | extra
        )

    if "bEnOutOfService" in members:
        add(
            Platform.SWITCH,
            "diag_out_of_service",
            "Out of service",
            base,
            **{CONF_ENTITY_CATEGORY: "config", CONF_ENABLED: False},
        )
    if "eCommissioningState" in members:
        options = table.enum_names(members["eCommissioningState"]["type"])
        add(
            Platform.SELECT,
            "diag_commissioning",
            "Commissioning state",
            base,
            **{
                CONF_ENTITY_CATEGORY: "config",
                CONF_ENABLED: False,
                CONF_OPTIONS: {str(k): v for k, v in options.items()},
            },
        )
    if "fOffset" in own:
        add(
            Platform.NUMBER,
            "diag_offset",
            "Calibration offset",
            item.path,
            **{CONF_ENTITY_CATEGORY: "config", CONF_ENABLED: False, CONF_UNIT: "K"},
        )
    if "stStateFlags" in members:
        add(
            Platform.BINARY_SENSOR,
            "diag_problem",
            "Problem",
            base,
            **{CONF_ENTITY_CATEGORY: "diagnostic"},
        )
    if "bEvent" in members:
        add(
            Platform.BINARY_SENSOR,
            "diag_unacknowledged",
            "Unacknowledged event",
            base,
            **{CONF_ENTITY_CATEGORY: "diagnostic"},
        )
    if "bAcknowledgeRm" in members and "stAckedTransitions" in members:
        add(
            Platform.BUTTON,
            "diag_acknowledge",
            "Acknowledge",
            base,
            **{CONF_ENTITY_CATEGORY: "diagnostic"},
        )
    if "eReliability" in members:
        options = table.enum_names(members["eReliability"]["type"])
        add(
            Platform.SENSOR,
            "diag_reliability",
            "Reliability",
            base,
            **{
                CONF_ENTITY_CATEGORY: "diagnostic",
                CONF_ENABLED: False,
                CONF_OPTIONS: {str(k): v for k, v in options.items()},
            },
        )
    if "bEnManualRm" in members and "fValManualRm" in members:
        add(
            Platform.SWITCH,
            "diag_manual_rm",
            "Manual override",
            base,
            **{CONF_ENTITY_CATEGORY: "config"},
        )
    if profile.kind == "tf8040_cover":
        add(
            Platform.BUTTON,
            "cover_reset_manual",
            "Back to automatic",
            item.path,
            **{CONF_ENTITY_CATEGORY: "config"},
        )
    availability = f"{base}.eState" if "eState" in members else None
    for component in out:
        component[CONF_AVAILABILITY] = availability
    return out


def describe(table: TypeTable, found: list[Found], read: Reader) -> list[Found]:
    """Name each instance, suggest its area and build its components.

    Operator objects driven by the program (eValueSource = eVarInput) are
    feedback the program already shows elsewhere, so they are left out.
    """
    descriptions: dict[str, str | None] = {}
    units = table.enum_names("Tc3_XBA.E_BA_Unit") or table.enum_names("E_BA_Unit")

    def description(path: str) -> str | None:
        if path not in descriptions:
            descriptions[path] = read(f"{path}.sDescription", PLCTYPE_STRING) or None
        return descriptions[path]

    result: list[Found] = []
    for item in found:
        parts = item.path.split(".")
        # MAIN.<floor or trade>.<room or area>...: the area is the view the
        # device sits in, the group the one above it.
        if len(parts) > 3:
            area_path = ".".join(parts[:3])
            item.area = _last_segment(description(area_path) or _humanize(parts[2]))
            item.group = _last_segment(description(".".join(parts[:2])) or parts[1])
        if item.interface is not None:
            item.name = item.attrs.get(NAME_ATTRIBUTE) or _humanize(parts[-1])
            item.components = [
                {
                    CONF_PLATFORM: INTERFACES[item.interface],
                    CONF_OBJECT: item.path,
                    CONF_INTERFACE: item.interface,
                }
            ]
            result.append(item)
            continue
        profile = item.profile
        assert profile is not None
        own_description = description(item.path)
        item.name = _last_segment(own_description) if own_description else ""
        if not item.name:
            item.name = _humanize(parts[-1])
        main: dict[str, Any] = {
            CONF_PLATFORM: profile.platform,
            CONF_KIND: profile.kind,
            CONF_OBJECT: item.path,
        }
        members = table.members(item.fb_type)
        if profile.kind in OPERATOR_KINDS:
            source = read(f"{item.path}.eValueSource", pyads.PLCTYPE_USINT)
            if source != VALUE_SOURCE_PARAMETER:
                continue
            if profile.kind == "op_switch" and _short(item.parent_type or "") in (
                BUTTON_WRAPPERS
            ):
                main[CONF_PLATFORM] = Platform.BUTTON
                main[CONF_KIND] = "op_button"
                # The wrapper is the object people see; name the device after it.
                item.name = _last_segment(
                    description(item.path.rsplit(".", 1)[0]) or item.name
                )
            if profile.kind == "op_number" and "eUnit" in members:
                unit_value = read(f"{item.path}.eUnit", pyads.PLCTYPE_UDINT)
                main[CONF_UNIT] = _unit(units.get(unit_value or -1))
            if profile.kind == "op_select":
                count = read(f"{item.path}.nStateCount", pyads.PLCTYPE_UDINT) or 0
                options = {}
                for index in range(1, count + 1):
                    text = read(f"{item.path}.aStateText[{index}]", PLCTYPE_STRING)
                    options[str(index)] = text or str(index)
                main[CONF_OPTIONS] = options
        if profile.kind == "tf8040_temperature":
            main[CONF_UNIT] = "°C"
            main[CONF_DEVICE_CLASS] = "temperature"
        diagnostics = _diagnostics(table, item, read, units)
        main[CONF_AVAILABILITY] = next(
            (c[CONF_AVAILABILITY] for c in diagnostics if c[CONF_AVAILABILITY]),
            f"{item.path}.eState" if "eState" in members else None,
        )
        item.components = [main, *diagnostics]
        result.append(item)
    return result


def subentry_data(item: Found) -> dict[str, Any]:
    """Return the data of the device subentry of a found instance."""
    data: dict[str, Any] = {
        CONF_OBJECT: item.path,
        CONF_MODEL: _short(item.fb_type),
        CONF_COMPONENTS: {uuid4().hex: component for component in item.components},
    }
    if item.area:
        data["area"] = item.area
    return data


def describe_kind(item: Found) -> str:
    """Return what a found device is, for the selection list."""
    if item.interface is not None:
        return item.interface
    assert item.profile is not None
    platform = (
        item.components[0][CONF_PLATFORM] if item.components else item.profile.platform
    )
    return f"{_short(item.fb_type)} → {platform}"
