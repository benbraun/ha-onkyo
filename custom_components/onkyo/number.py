"""Main-zone tone and amplifier level controls."""

import logging
import re
from typing import override

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import UnitOfSoundPressure
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import OnkyoConfigEntry
from ._vendor.aioonkyo import Kind, Status, Zone, command, query, status
from .amp_settings import AmpSetting, discover_settings
from .const import DOMAIN
from .receiver import ReceiverManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnkyoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover both controls from the receiver's combined tone report."""
    discover_settings(
        entry,
        (
            OnkyoLevel(entry, "vocal_level", b"VOC", "Vocal/Dialog", 0, 5),
            OnkyoLevel(entry, "center_level", b"CTL", "Center Level", -12, 12),
            OnkyoLevel(entry, "subwoofer_level", b"SWL", "Subwoofer Level", -15, 12),
        ),
        async_add_entities,
    )
    manager = entry.runtime_data.manager
    coordinator = DataUpdateCoordinator[status.Tone | None](
        hass, logging.getLogger(__name__), name="onkyo_main_tone", config_entry=entry
    )
    powered: bool | None = None
    listening_mode: status.ListeningMode.Param | None = None
    discovered = False

    async def disconnected() -> None:
        nonlocal powered, listening_mode
        powered = listening_mode = None
        coordinator.async_set_updated_data(None)

    async def update(message: Status) -> None:
        nonlocal powered, listening_mode, discovered
        match message:
            case status.Power(zone=Zone.MAIN, param=power):
                now_on = power is status.Power.Param.ON
                if now_on == powered:
                    return
                powered = now_on
                listening_mode = None
                coordinator.async_set_updated_data(None)
                # Standby receivers can report tone support before their first wake.
                await manager.write(query.Tone(Zone.MAIN))
            case status.ListeningMode(zone=Zone.MAIN, param=mode) if (
                powered and mode != listening_mode
            ):
                listening_mode = mode
                coordinator.async_set_updated_data(None)
                await manager.write(query.Tone(Zone.MAIN))
            case status.Tone(zone=Zone.MAIN):
                coordinator.async_set_updated_data(message if powered else None)
                if not discovered:
                    discovered = True
                    async_add_entities(
                        OnkyoToneNumber(coordinator, manager, band)
                        for band in ("bass", "treble")
                    )
            case status.NotAvailable(zone=Zone.MAIN, kind=Kind.TONE):
                coordinator.async_set_updated_data(None)

    manager.callbacks.update.append(update)
    manager.callbacks.disconnect.append(disconnected)


class OnkyoToneNumber(
    CoordinatorEntity[DataUpdateCoordinator[status.Tone | None]], NumberEntity
):
    """One band of the main-zone tone control."""

    _attr_has_entity_name = True
    _attr_native_min_value = -10
    _attr_native_max_value = 10
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfSoundPressure.DECIBEL
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[status.Tone | None],
        manager: ReceiverManager,
        band: str,
    ) -> None:
        super().__init__(coordinator)
        self._manager = manager
        self._band = band
        self._attr_translation_key = band
        self._attr_unique_id = f"{manager.info.identifier}-main-{band}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, manager.info.identifier)},
            name=manager.info.model_name,
            model=manager.info.model_name,
        )

    @property
    @override
    def available(self) -> bool:
        return self._manager.connected and self.coordinator.data is not None

    @property
    @override
    def native_value(self) -> int | None:
        if (tone := self.coordinator.data) is None:
            return None
        return tone.bass if self._band == "bass" else tone.treble

    @override
    async def async_update(self) -> None:
        """Request both bands for a manual entity refresh."""
        await self._manager.write(query.Tone(Zone.MAIN))

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set only this band. The receiver reports the resulting pair."""
        if not value.is_integer():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_tone_step"
            )
        await self._manager.write(command.Tone(Zone.MAIN, **{self._band: int(value)}))


class OnkyoLevel(AmpSetting, NumberEntity):
    """A profile-advertised main-zone vocal or temporary speaker level."""

    refresh_on_audio_change = True

    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        entry: OnkyoConfigEntry,
        key: str,
        code: bytes,
        control: str,
        minimum: int,
        maximum: int,
    ) -> None:
        super().__init__(entry, key, code, control)
        self._attr_native_min_value = minimum
        self._attr_native_max_value = maximum
        self._trim = code != b"VOC"
        self._attr_native_step = 0.5 if self._trim else 1
        if self._trim:
            self._attr_native_unit_of_measurement = UnitOfSoundPressure.DECIBEL

    @property
    @override
    def supported(self) -> bool:
        # NRI step 0 selects half-decibel units. Both whole- and half-decibel
        # models can report "000". ISCP v1.46 CMND(MAIN), rows 125 and 139,
        # specify signed two-digit hex magnitudes for the half-decibel variant.
        control = self.manager.profile.controls.get(self.control, {})
        return (
            super().supported
            and (not self._trim or "zone" in control)
            and control.get("min") == str(self._attr_native_min_value)
            and control.get("max") == str(self._attr_native_max_value)
            and control.get("step") == ("0" if self._trim else "1")
        )

    @override
    def accepts(self, parameter: bytes) -> bool:
        pattern = rb"000|[+-][0-9A-F]{2}" if self._trim else rb"[0-9A-F]{2}"
        if not re.fullmatch(pattern, parameter):
            return False
        value = int(parameter, 16) * self._attr_native_step
        return self._attr_native_min_value <= value <= self._attr_native_max_value

    @property
    @override
    def native_value(self) -> float | None:
        if (value := self.coordinator.data) is None:
            return None
        return int(value, 16) * self._attr_native_step

    @override
    async def async_set_native_value(self, value: float) -> None:
        units = value / self._attr_native_step
        if (
            not units.is_integer()
            or not self._attr_native_min_value <= value <= self._attr_native_max_value
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_receiver_level"
            )
        if self._trim:
            parameter = "000" if units == 0 else f"{int(units):+03X}"
        else:
            parameter = f"{int(units):02X}"
        await self.write_setting(parameter.encode("ascii"))
