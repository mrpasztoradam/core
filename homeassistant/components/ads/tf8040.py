"""Test branch: TF8040 light actuators found in the PLC program.

The PLC's data type and symbol tables say which function blocks there are and
where their instances sit. A light actuator is matched by its type, following
the types it extends, so a project type built on a TF8040 one is matched too:

- FB_BA_LightRelay: on/off (extends FB_BA_LightAnalog)
- FB_BA_LightRgbw: brightness and an RGBW colour (extends FB_BA_LightAnalog)
- FB_BA_LightAnalog: TF8040's dimmable analog actuator

Each actuator publishes its light value as a BACnet analog output
(ActualLightValue), which Home Assistant commands at the manual-remote priority,
as Site Explorer or a BACnet client does. The RGBW colour is four operator
parameters (Red, Green, Blue, White), written through their remote value.

Design: beckhoff/specs/2026-11-29-ads-profile-discovery-design.md, section 9a.
"""

from collections.abc import Callable
from ctypes import create_string_buffer
from dataclasses import dataclass, field
from functools import partial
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
    CONF_AREA,
    CONF_AVAILABILITY,
    CONF_COMPONENTS,
    CONF_ENTITY_CATEGORY,
    CONF_KIND,
    CONF_MODEL,
    CONF_OBJECT,
)

KIND_RELAY = "light_relay"
KIND_DIMMABLE = "light_dimmable"
KIND_RGBW = "light_rgbw"
KIND_MANUAL_OVERRIDE = "manual_override"

# Most specific first: the first type along an instance's TcExtends chain wins.
LIGHT_TYPES = {
    "FB_BA_LightRelay": KIND_RELAY,
    "FB_BA_LightRgbw": KIND_RGBW,
    "FB_BA_LightAnalog": KIND_DIMMABLE,
}
# Members a type must have for its row to apply.
REQUIRED = {
    KIND_RELAY: ("ActualLightValue", "fActualLightValue"),
    KIND_DIMMABLE: ("ActualLightValue", "fActualLightValue"),
    KIND_RGBW: (
        "ActualLightValue",
        "fActualLightValue",
        "Red",
        "Green",
        "Blue",
        "White",
    ),
}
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
_TYPEGUID, _COPYMASK, _METHODINFOS, _ATTRIBUTES = 0x80, 0x200, 0x800, 0x1000


def _decode(raw: bytes) -> str:
    return " ".join(raw.decode("utf-8", errors="replace").strip("\0").split())


def _short(type_name: str) -> str:
    return type_name.rsplit(".", 1)[-1]


def _parse(buf: bytes, ptr: int) -> tuple[dict[str, Any], int]:
    """Parse one data type table entry with its attributes."""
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
    return {"name": name, "type": type_name, "sub": subs, "attrs": attrs}, (
        ptr + entry_len
    )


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


def light_kind(types: dict[str, dict[str, Any]], type_name: str) -> str | None:
    """Return the light kind of a type, following the types it extends."""
    entry = types.get(type_name)
    if entry is None:
        return None
    members = {sub["name"] for sub in entry["sub"]}
    seen: list[str] = []
    while type_name in types and type_name not in seen:
        seen.append(type_name)
        kind = LIGHT_TYPES.get(_short(type_name))
        if kind is not None:
            return kind if all(m in members for m in REQUIRED[kind]) else None
        type_name = types[type_name]["attrs"].get("TcExtends", "").strip()
    return None


@dataclass
class Light:
    """A light actuator instance that becomes a device."""

    path: str
    fb_type: str
    kind: str
    name: str = ""
    area: str | None = None
    group: str | None = None
    components: list[dict[str, Any]] = field(default_factory=list)


def find_lights(
    types: dict[str, dict[str, Any]], symbols: list[tuple[str, str]]
) -> list[Light]:
    """Walk the program's symbols for light actuator instances."""
    found: list[Light] = []

    def walk(path: str, type_name: str, depth: int) -> None:
        if (kind := light_kind(types, type_name)) is not None:
            found.append(Light(path, type_name, kind))
            return
        entry = types.get(type_name)
        if entry is None or depth >= MAX_DEPTH:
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
            walk(f"{path}.{sub['name']}", sub["type"], depth + 1)

    for name, type_name in symbols:
        if name.startswith("MAIN.") and name.count(".") == 1:
            walk(name, type_name, 0)
    return found


def _last_segment(text: str) -> str:
    return text.strip("{}").rsplit(" - ", 1)[-1].strip()


def describe(lights: list[Light], read: Callable[[str, Any], Any]) -> None:
    """Name each light, suggest its area and build its components.

    The area is the view the actuator is declared in; the group, the view above.
    """
    descriptions: dict[str, str] = {}

    def description(path: str) -> str:
        if path not in descriptions:
            try:
                descriptions[path] = read(f"{path}.sDescription", PLCTYPE_STRING) or ""
            except pyads.ADSError, RuntimeError:
                descriptions[path] = ""
        return descriptions[path]

    for light in lights:
        parts = light.path.split(".")
        parent = ".".join(parts[:-1])
        light.name = _last_segment(description(light.path)) or parts[-1]
        if parent.count(".") >= 1:
            light.area = _last_segment(description(parent)) or parts[-2]
        if parent.count(".") >= 2:
            light.group = _last_segment(description(".".join(parts[:-2]))) or None
        availability = f"{light.path}.ActualLightValue.eState"
        light.components = [
            {
                CONF_PLATFORM: Platform.LIGHT,
                CONF_KIND: light.kind,
                CONF_OBJECT: light.path,
                CONF_AVAILABILITY: availability,
            },
            {
                CONF_PLATFORM: Platform.SWITCH,
                CONF_KIND: KIND_MANUAL_OVERRIDE,
                CONF_OBJECT: f"{light.path}.ActualLightValue",
                CONF_NAME: "Manual override",
                CONF_ENTITY_CATEGORY: "config",
                CONF_AVAILABILITY: availability,
            },
        ]


def subentry_data(light: Light) -> dict[str, Any]:
    """Return the data of the device subentry of a light."""
    data: dict[str, Any] = {
        CONF_OBJECT: light.path,
        CONF_MODEL: _short(light.fb_type),
        CONF_COMPONENTS: {uuid4().hex: component for component in light.components},
    }
    if light.area:
        data[CONF_AREA] = light.area
    return data
