"""Discover main-zone settings from receiver capabilities and current feedback."""

from collections.abc import Iterable
import logging
import re
from typing import override

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import OnkyoConfigEntry
from ._vendor.aioonkyo import Status, Zone, instruction, status
from .const import DOMAIN


class AmpSetting(CoordinatorEntity[DataUpdateCoordinator[bytes | None]]):
    """One main-zone setting, backed by its last valid receiver response."""

    _attr_has_entity_name = True
    refresh_on_audio_change = False

    def __init__(
        self, entry: OnkyoConfigEntry, key: str, code: bytes, control: str | None
    ) -> None:
        self.manager = entry.runtime_data.manager
        self.code = code
        self.control = control
        self.powered = False
        self._attr_translation_key = key
        self._attr_unique_id = f"{self.manager.info.identifier}-main-{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.manager.info.identifier)},
            name=self.manager.info.model_name,
            model=self.manager.info.model_name,
        )
        super().__init__(
            DataUpdateCoordinator(
                self.manager.hass,
                logging.getLogger(__name__),
                name=f"onkyo_main_{key}",
                config_entry=entry,
                always_update=False,
            )
        )

    @property
    def supported(self) -> bool:
        """Check the current connection's profile before querying or writing."""
        if self.control is None:
            return True
        if (control := self.manager.profile.controls.get(self.control)) is None:
            return False
        # Zone-less controls are receiver-wide or implicitly in the main zone.
        if (zone := control.get("zone")) is None:
            return True
        if re.fullmatch(r"[0-9]{1,3}", zone) is None:
            return False
        mask = int(zone)
        return mask <= 255 and bool(mask & 1)

    def accepts(self, parameter: bytes) -> bool:
        """Whether a parameter establishes a readable, adjustable setting."""
        raise NotImplementedError

    @property
    @override
    def available(self) -> bool:
        return (
            self.manager.connected
            and self.powered
            and self.supported
            and self.coordinator.data is not None
        )

    @override
    async def async_update(self) -> None:
        """Query the setting on the manager's existing connection."""
        if self.manager.connected and self.powered and self.supported:
            await self.manager.write(instruction.Raw(self.code, b"QSTN"))

    async def write_setting(self, parameter: bytes) -> None:
        """Send one absolute adjustment and let feedback publish the result."""
        if not self.available:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="setting_unavailable"
            )
        await self.manager.write(instruction.Raw(self.code, parameter))


def discover_settings(
    entry: OnkyoConfigEntry,
    settings: Iterable[AmpSetting],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Query supported controls on wake and discover each on its first valid reply."""
    by_code = {setting.code: setting for setting in settings}
    discovered: set[bytes] = set()
    powered = False
    audio_context: dict[type[Status], object] = {}

    async def disconnect() -> None:
        nonlocal powered
        powered = False
        audio_context.clear()
        for setting in by_code.values():
            setting.powered = False
            setting.coordinator.async_set_updated_data(None)

    async def update(message: Status) -> None:
        nonlocal powered
        match message:
            case status.Power(zone=Zone.MAIN, param=power):
                now_on = power is status.Power.Param.ON
                if powered == now_on:
                    return
                powered = now_on
                audio_context.clear()
                refresh = by_code.values()
            case status.Raw(raw_code=b"NRI") if powered:
                refresh = [s for s in by_code.values() if s.control is not None]
            case (
                status.ListeningMode(zone=Zone.MAIN)
                | status.InputSource(zone=Zone.MAIN)
            ) if powered:
                report_type = type(message)
                if audio_context.get(report_type) == message.param:
                    return
                audio_context[report_type] = message.param
                refresh = [s for s in by_code.values() if s.refresh_on_audio_change]
            case status.Raw(raw_code=code, parameter=raw) if (
                powered and code in by_code
            ):
                setting = by_code[code]
                param = raw.rstrip(b"\x1a\r\n\0")
                value = param if setting.supported and setting.accepts(param) else None
                if setting.coordinator.data != value:
                    setting.coordinator.async_set_updated_data(value)
                if value is not None and code not in discovered:
                    discovered.add(code)
                    async_add_entities([setting])
                return
            case _:
                return

        for setting in refresh:
            setting.powered = powered
            setting.coordinator.async_set_updated_data(None)
            await setting.async_update()

    entry.runtime_data.manager.callbacks.update.append(update)
    entry.runtime_data.manager.callbacks.disconnect.append(disconnect)
