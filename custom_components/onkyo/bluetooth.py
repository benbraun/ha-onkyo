"""Bluetooth receiver settings reported together by the sBT setup command."""

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import re
from typing import Any, override

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import OnkyoConfigEntry
from ._vendor.aioonkyo import Status, Zone, instruction, status
from .const import DOMAIN

FIELDS = {
    b"BR": "bluetooth_receiver",
    b"DC": "bluetooth_auto_input_change",
    b"AR": "bluetooth_auto_reconnect",
}
_QUERY = instruction.Raw(b"sBT", b"CQSTN")


class BluetoothSettings(DataUpdateCoordinator[dict[bytes, bool]]):
    """Share one read and one coherent snapshot across the three switches."""

    def __init__(
        self, entry: OnkyoConfigEntry, add_entities: AddConfigEntryEntitiesCallback
    ) -> None:
        self.manager = entry.runtime_data.manager
        super().__init__(
            self.manager.hass,
            logging.getLogger(__name__),
            name="onkyo_bluetooth_receiver",
            config_entry=entry,
            always_update=False,
        )
        self.data = {}
        self.powered = False
        self._retry_discovery = False
        self._add_entities = add_entities
        self._discovered: set[bytes] = set()
        self._cancel_timeout: Callable[[], None] | None = None
        self.manager.callbacks.update.append(self.receive)
        self.manager.callbacks.disconnect.append(self.disconnect)
        entry.async_on_unload(self._clear_timeout)

    @callback
    def _clear_timeout(self) -> None:
        if self._cancel_timeout:
            self._cancel_timeout()
            self._cancel_timeout = None

    async def _expired(self, _now: datetime) -> None:
        self._cancel_timeout = None
        self.async_set_updated_data({})
        if self._retry_discovery:
            self._retry_discovery = False
            await self.query()

    async def query(self, _now: datetime | None = None) -> None:
        if self.powered and self.manager.connected:
            if self._cancel_timeout is None:
                self._cancel_timeout = async_call_later(self.hass, 5, self._expired)
            await self.manager.write(_QUERY)

    async def disconnect(self) -> None:
        self.powered = False
        self._clear_timeout()
        self.async_set_updated_data({})

    async def receive(self, message: Status) -> None:
        if isinstance(message, status.Power) and message.zone is Zone.MAIN:
            powered = message.param is status.Power.Param.ON
            if self.powered != powered:
                if powered:
                    self.powered = True
                    self._retry_discovery = not self._discovered
                    await self.query()
                else:
                    await self.disconnect()
            return
        if (
            not self.powered
            or not isinstance(message, status.Raw)
            or message.raw_code != b"sBT"
        ):
            return
        raw = message.parameter.rstrip(b"\x1a\r\n\0")
        if raw == b"N/A":
            self._retry_discovery = False
            self._clear_timeout()
            self.async_set_updated_data({})
            return
        if not re.fullmatch(rb"C(?:[A-Z]{2}[A-Za-z0-9-]{3}){3,64}", raw):
            return
        pairs = re.findall(rb"([A-Z]{2})([A-Za-z0-9-]{3})", raw[1:])
        values = dict(pairs)
        if len(values) != len(pairs) or not FIELDS.keys() <= values.keys():
            return
        self._retry_discovery = False
        self._clear_timeout()
        snapshot = {
            key: value == b"001"
            for key, value in values.items()
            if key in FIELDS and value in (b"000", b"001")
        }
        self.async_set_updated_data(snapshot)
        new = snapshot.keys() - self._discovered
        if b"BR" not in snapshot or not new:
            return
        if not self._discovered:
            # Another controller's writes need not be broadcast to our connection.
            self.config_entry.async_on_unload(
                async_track_time_interval(self.hass, self.query, timedelta(minutes=1))
            )
        self._discovered.update(new)
        self._add_entities(BluetoothSwitch(self, key) for key in FIELDS if key in new)


class BluetoothSwitch(CoordinatorEntity[BluetoothSettings], SwitchEntity):
    """One receiver preference, updated only from the settings readback."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BluetoothSettings, field: bytes) -> None:
        super().__init__(coordinator)
        self.field = field
        key = FIELDS[field]
        info = coordinator.manager.info
        self._attr_translation_key = key
        self._attr_unique_id = f"{info.identifier}-main-{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, info.identifier)},
            name=info.model_name,
            model=info.model_name,
        )

    @property
    @override
    def available(self) -> bool:
        settings = self.coordinator
        return (
            settings.manager.connected
            and settings.powered
            and self.field in settings.data
            and (self.field == b"BR" or settings.data.get(b"BR") is True)
        )

    @property
    @override
    def is_on(self) -> bool | None:
        return self.coordinator.data.get(self.field)

    @override
    async def async_update(self) -> None:
        """Refresh all three settings together when HA requests an entity update."""
        await self.coordinator.query()

    async def _write(self, value: bytes) -> None:
        if not self.available:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="setting_unavailable"
            )
        await self.coordinator.manager.write(
            instruction.Raw(b"sBT", b"C" + self.field + value)
        )
        await self.coordinator.query()

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(b"001")

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(b"000")
