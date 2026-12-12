"""Capabilities and preset names advertised by an Onkyo receiver over NRI."""

from dataclasses import dataclass, field
import re
from xml.etree import ElementTree as ET


@dataclass
class ReceiverProfile:
    services: dict[str, str] = field(default_factory=dict)
    presets: dict[int, str] = field(default_factory=dict)
    controls: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def parse(cls, payload: bytes) -> ReceiverProfile | None:
        """Keep only the fields used by the integration."""
        if len(payload) > 512 * 1024 or b"<!DOCTYPE" in payload.upper():
            return None
        try:
            device = ET.fromstring(payload.rstrip(b"\x1a\r\n\0")).find("device")
        except ET.ParseError, ValueError, LookupError:
            return None
        if device is None:
            return None
        profile = cls()
        for service in device.findall("netservicelist/netservice"):
            code = service.get("id", "").upper()
            name = service.get("name", "").strip()
            if (
                service.get("value") == "1"
                and re.fullmatch("[0-9A-F]{2}", code)
                and name
            ):
                profile.services[code] = name
        for preset in device.findall("presetlist/preset"):
            code = preset.get("id", "")
            if (
                not re.fullmatch("[0-9A-Fa-f]{2}", code)
                or not 1 <= (slot := int(code, 16)) <= 40
            ):
                continue
            name = preset.get("name", "").strip()
            if name or preset.get("band", "0") != "0":
                profile.presets[slot] = name or f"Preset {slot}"
        for control in device.findall("controllist/control"):
            if control.get("value") == "1" and (name := control.get("id")):
                profile.controls[name] = {
                    k: v
                    for k, v in control.attrib.items()
                    if k in ("value", "zone", "min", "max", "step")
                }
        return profile
