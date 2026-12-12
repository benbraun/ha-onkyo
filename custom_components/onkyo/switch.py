"""Switch platform."""

import logging
from typing import TYPE_CHECKING, Any, override

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ._vendor.aioonkyo import command, status
from .amp_settings import AmpSetting, discover_settings
from .bluetooth import BluetoothSettings
from .const import DOMAIN
from .coordinator import Channel, ChannelMutingCoordinator

if TYPE_CHECKING:
    from . import OnkyoConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnkyoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up switch platform for config entry."""

    BluetoothSettings(entry, async_add_entities)
    discover_settings(
        entry,
        [OnkyoMusicOptimizer(entry, "music_optimizer", b"MOT", "Music Optimizer")],
        async_add_entities,
    )

    @callback
    def async_add_channel_muting_entities(
        coordinator: ChannelMutingCoordinator,
    ) -> None:
        """Add channel muting switch entities."""
        async_add_entities(
            OnkyoChannelMutingSwitch(coordinator, channel) for channel in Channel
        )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_channel_muting",
            async_add_channel_muting_entities,
        )
    )


class OnkyoChannelMutingSwitch(
    CoordinatorEntity[ChannelMutingCoordinator], SwitchEntity
):
    """Onkyo Receiver Channel Muting Switch (one per channel)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ChannelMutingCoordinator,
        channel: Channel,
    ) -> None:
        """Initialize the switch entity."""
        super().__init__(coordinator)

        self._channel = channel

        name = coordinator.manager.info.model_name
        channel_name = channel.replace("_", " ")
        identifier = coordinator.manager.info.identifier
        self._attr_name = f"{name} Mute {channel_name}"
        self._attr_unique_id = f"{identifier}-channel_muting-{channel}"

    @property
    @override
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.manager.connected

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Mute the channel."""
        await self.coordinator.async_send_command(
            self._channel, command.ChannelMuting.Param.ON
        )

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Unmute the channel."""
        await self.coordinator.async_send_command(
            self._channel, command.ChannelMuting.Param.OFF
        )

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        value = self.coordinator.data.get(self._channel)
        self._attr_is_on = (
            None if value is None else value is status.ChannelMuting.Param.ON
        )
        super()._handle_coordinator_update()


class OnkyoMusicOptimizer(AmpSetting, SwitchEntity):
    """Music Optimizer for the active main-zone input."""

    refresh_on_audio_change = True

    @override
    def accepts(self, parameter: bytes) -> bool:
        return parameter in (b"00", b"01")

    @property
    @override
    def is_on(self) -> bool | None:
        if (value := self.coordinator.data) is None:
            return None
        return value == b"01"

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.write_setting(b"01")

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.write_setting(b"00")
