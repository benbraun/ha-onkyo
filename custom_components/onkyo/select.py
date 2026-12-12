"""Receiver display brightness and sleep timer presets."""

import re
from typing import override

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OnkyoConfigEntry
from .amp_settings import AmpSetting, discover_settings

DIMMER = {b"00": "bright", b"01": "dim", b"02": "dark"}
SLEEP = {b"OFF": "off", b"1E": "30_minutes", b"3C": "60_minutes", b"5A": "90_minutes"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnkyoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover the selectors from receiver feedback."""
    discover_settings(
        entry,
        (
            OnkyoSelect(entry, "display_dimmer", b"DIM", "Dimmer", DIMMER),
            OnkyoSleepTimer(entry, "sleep_timer", b"SLP", None, SLEEP),
        ),
        async_add_entities,
    )


class OnkyoSelect(AmpSetting, SelectEntity):
    """An absolute setting with named options."""

    def __init__(
        self,
        entry: OnkyoConfigEntry,
        key: str,
        code: bytes,
        control: str | None,
        options: dict[bytes, str],
    ) -> None:
        super().__init__(entry, key, code, control)
        self._options = options
        self._parameters = {option: parameter for parameter, option in options.items()}
        self._attr_options = list(options.values())

    @override
    def accepts(self, parameter: bytes) -> bool:
        return parameter in self._options

    @property
    @override
    def current_option(self) -> str | None:
        return self._options.get(self.coordinator.data)

    @override
    async def async_select_option(self, option: str) -> None:
        await self.write_setting(self._parameters[option])


class OnkyoSleepTimer(OnkyoSelect):
    """Sleep timer presets, including feedback between selectable durations."""

    @override
    def accepts(self, parameter: bytes) -> bool:
        return parameter == b"OFF" or (
            re.fullmatch(rb"[0-9A-F]{2}", parameter) is not None
            and 1 <= int(parameter, 16) <= 90
        )

    @property
    @override
    def extra_state_attributes(self) -> dict[str, int] | None:
        if (value := self.coordinator.data) is None:
            return None
        return {"remaining_minutes": 0 if value == b"OFF" else int(value, 16)}
