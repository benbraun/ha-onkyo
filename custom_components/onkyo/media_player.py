"""Media player platform."""

import asyncio
from datetime import datetime
from hashlib import sha256
import logging
import math
from typing import TYPE_CHECKING, Any, override

from yarl import URL

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    ATTR_MEDIA_ENQUEUE,
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from ._vendor.aioonkyo import Code, Kind, Status, Zone, command, query, status
from ._vendor.aioonkyo.protocol import OnkyoConnectionError  # FORK
from .const import (
    DOMAIN,
    LEGACY_HDMI_OUTPUT_MAPPING,
    LEGACY_REV_HDMI_OUTPUT_MAPPING,
    OPTION_MAX_VOLUME,
    OPTION_VOLUME_RESOLUTION,
    ZONES,
    InputSource,
    ListeningMode,
    VolumeResolution,
)
from .cover_art import fetch_cover  # FORK
from .dlna import ReceiverRenderer
from .net_browser import MEDIA_TYPE as NET_MEDIA_TYPE, NetBrowser
from .net_controls import NetControl  # FORK: acknowledged repeat/shuffle keys
from .net_metadata import CAST_SERVICE, NET_CODES, NetMetadata
from .receiver import ReceiverManager
from .util import get_meaning
from .volume import CappedVolume  # FORK

if TYPE_CHECKING:
    from . import OnkyoConfigEntry

_LOGGER = logging.getLogger(__name__)


DATA_MP_ENTITIES: HassKey[dict[str, dict[Zone, OnkyoMediaPlayer]]] = HassKey(DOMAIN)


SUPPORTED_FEATURES_BASE = (
    MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY_MEDIA
)
SUPPORTED_FEATURES_VOLUME = (
    MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
)
# FORK: offered only while the network player is actually running -- these keys
# do nothing on an HDMI or tuner source, and buttons that do nothing are worse
# than no buttons.
SUPPORTED_FEATURES_TRANSPORT = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
)

PLAYABLE_SOURCES = (
    InputSource.FM,
    InputSource.AM,
    InputSource.DAB,
)

ATTR_PRESET = "preset"
ATTR_AUDIO_INFORMATION = "audio_information"
ATTR_VIDEO_INFORMATION = "video_information"
ATTR_VIDEO_OUT = "video_out"

QUERY_STATE_DELAY = 4
QUERY_AV_INFO_DELAY = 8
# FORK: the receiver announces new cover art (NJA) fractionally before
# album_art.cgi starts serving it -- measured at ~120ms, and it sends two NJAs
# about a second apart per track change. Re-stamp this long after the LAST one
# so the refetch cannot beat the image into place.
ART_SETTLE_DELAY = 2
ART_RETRY_DELAYS = (0.5, 1.0)
# FORK: inputs backed by the NET/USB player (aioonkyo InputSource codes).
NETWORK_SOURCE_CODES = {"27", "28", "29", "2A", "2B", "2D", "2E"}

AUDIO_INFORMATION_MAPPING = [
    "audio_input_port",
    "input_signal_format",
    "input_frequency",
    "input_channels",
    "listening_mode",
    "output_channels",
    "output_frequency",
    "precision_quartz_lock_system",
    "auto_phase_control_delay",
    "auto_phase_control_phase",
    "upmix_mode",
]
VIDEO_INFORMATION_MAPPING = [
    "video_input_port",
    "input_resolution",
    "input_color_schema",
    "input_color_depth",
    "video_output_port",
    "output_resolution",
    "output_color_schema",
    "output_color_depth",
    "picture_mode",
    "input_hdr",
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnkyoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up media player platform for config entry."""
    data = entry.runtime_data

    manager = data.manager
    all_entities = hass.data[DATA_MP_ENTITIES]

    entities: dict[Zone, OnkyoMediaPlayer] = {}
    all_entities[entry.entry_id] = entities

    @callback
    def del_mp_entities() -> None:
        del all_entities[entry.entry_id]

    entry.async_on_unload(del_mp_entities)

    volume_resolution: VolumeResolution = entry.options[OPTION_VOLUME_RESOLUTION]
    max_volume: float = entry.options[OPTION_MAX_VOLUME]
    sources = data.sources
    sound_modes = data.sound_modes

    async def connect_callback(reconnect: bool) -> None:
        if reconnect:
            for entity in entities.values():
                if entity.enabled:
                    await entity.query_state()

    async def disconnect_callback() -> None:
        for entity in entities.values():
            if entity.enabled:
                if entity._capped_volume:  # FORK: previous session
                    entity._capped_volume.invalidate()
                entity._volume_mute = False
                entity.cancel_pending()
                entity._clear_net_metadata()
                entity._source_code = None
                entity.async_write_ha_state()

    async def update_callback(message: Status) -> None:
        if isinstance(message, status.Raw) or message.code in NET_CODES:
            # Only the main zone owns the network player.
            main_entity = entities.get(Zone.MAIN)
            if main_entity is not None and main_entity.enabled:
                await main_entity.process_net_update(message)
            return

        zone = message.zone

        entity = entities.get(zone)
        if entity is not None:
            if entity.enabled:
                entity.process_update(message)
        elif not isinstance(message, status.NotAvailable):
            # When we receive a valid status for a zone, then
            # that zone is available on the receiver,
            # so we create the entity for it.
            _LOGGER.debug(
                "Discovered %s on %s (%s)",
                ZONES[zone],
                manager.info.model_name,
                manager.info.host,
            )
            zone_entity = OnkyoMediaPlayer(
                manager,
                zone,
                volume_resolution=volume_resolution,
                max_volume=max_volume,
                sources=sources,
                sound_modes=sound_modes,
            )
            entities[zone] = zone_entity
            async_add_entities([zone_entity])

    manager.callbacks.connect.append(connect_callback)
    manager.callbacks.disconnect.append(disconnect_callback)
    manager.callbacks.update.append(update_callback)


class OnkyoMediaPlayer(MediaPlayerEntity):
    """Onkyo Receiver Media Player (one per each zone)."""

    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_should_poll = False
    _attr_has_entity_name = True

    _supports_volume: bool = False
    # None means no technical possibility of support
    _supports_sound_mode: bool | None = None
    _supports_audio_info: bool = False
    _supports_video_info: bool = False

    _query_state_unsub: CALLBACK_TYPE | None = None
    _query_av_info_unsub: CALLBACK_TYPE | None = None
    _query_net_unsub: CALLBACK_TYPE | None = None  # FORK
    _art_refresh_unsub: CALLBACK_TYPE | None = None  # FORK

    # FORK: the network player's now-playing state (main zone only).
    _net: NetMetadata

    def __init__(
        self,
        manager: ReceiverManager,
        zone: Zone,
        *,
        volume_resolution: VolumeResolution,
        max_volume: float,
        sources: dict[InputSource, str],
        sound_modes: dict[ListeningMode, str],
    ) -> None:
        """Initialize the Onkyo Receiver."""
        self._playback_generation = 0
        self._art_generation = 0
        self._last_cover: tuple[str, bytes] | None = None
        self._media_lock = asyncio.Lock()
        self._input_confirmation: asyncio.Future[bool] | None = None
        self._expected_inputs: set[str] = set()
        self._browser = NetBrowser(manager.write)
        self._volume_lock = asyncio.Lock()
        self._volume_mute = False
        self._manager = manager
        self._zone = zone

        name = manager.info.model_name
        identifier = manager.info.identifier
        self._attr_name = f"{name}{' ' + ZONES[zone] if zone is not Zone.MAIN else ''}"
        self._attr_unique_id = f"{identifier}_{zone.value}"

        # FORK: use only whole receiver steps at or below the configured limit.
        self._volume_ceiling = math.floor(volume_resolution * max_volume / 100)
        self._capped_volume = (
            CappedVolume(zone, self._volume_ceiling, manager.write)
            if max_volume < 100
            else None
        )

        zone_sources = InputSource.for_zone(zone)
        self._source_mapping = {
            key: value for key, value in sources.items() if key in zone_sources
        }
        self._rev_source_mapping = {
            value: key for key, value in self._source_mapping.items()
        }

        zone_sound_modes = ListeningMode.for_zone(zone)
        self._sound_mode_mapping = {
            key: value for key, value in sound_modes.items() if key in zone_sound_modes
        }
        self._rev_sound_mode_mapping = {
            value: key for key, value in self._sound_mode_mapping.items()
        }

        self._hdmi_output_mapping = LEGACY_HDMI_OUTPUT_MAPPING
        self._rev_hdmi_output_mapping = LEGACY_REV_HDMI_OUTPUT_MAPPING

        self._attr_source_list = list(self._rev_source_mapping)
        self._attr_sound_mode_list = list(self._rev_sound_mode_mapping)

        self._attr_supported_features = SUPPORTED_FEATURES_BASE
        if zone is Zone.MAIN:
            self._attr_supported_features |= SUPPORTED_FEATURES_VOLUME
            self._supports_volume = True
            self._attr_supported_features |= MediaPlayerEntityFeature.SELECT_SOUND_MODE
            self._supports_sound_mode = True
        elif Code.get_from_kind_zone(Kind.LISTENING_MODE, zone) is not None:
            # To be detected later:
            self._supports_sound_mode = False

        self._attr_extra_state_attributes = {}

        self._net = NetMetadata()
        # FORK: each toggle waits for its own receiver-reported mode.
        self._repeat_control = NetControl(
            command.NetOperation.Param.REPEAT, self._net, manager.write
        )
        self._shuffle_control = NetControl(
            command.NetOperation.Param.RANDOM, self._net, manager.write
        )
        self._source_code: str | None = None
        self._position_refresh_pending = False
        # FORK: the art MUST be proxied rather than handed to the browser --
        # see async_get_media_image for why. It also spares the browser from
        # needing a route to the receiver's VLAN.
        self._attr_media_image_remotely_accessible = False

    @override
    async def async_added_to_hass(self) -> None:
        """Entity has been added to hass."""
        # FORK: this runs in HA's registration task. If the stream closes
        # now, keep the entity registered for the manager's reconnect query.
        try:
            await self.query_state()
        except OnkyoConnectionError, OSError:
            _LOGGER.debug("Connection lost while registering %s", self.entity_id)
        except RuntimeError as err:
            # aioonkyo uses RuntimeError for a write after close.
            if not str(err).startswith("Write called on receiver in CLOSED state"):
                raise
            _LOGGER.debug(
                "Receiver already closed while registering %s", self.entity_id
            )

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Entity will be removed from hass."""
        self.cancel_pending()
        self._browser.reset()
        self._invalidate_controls()  # FORK

    @property
    @override
    def available(self) -> bool:
        """Return if entity is available."""
        return self._manager.connected

    @property
    def _network_active(self) -> bool:
        """FORK: the NET player can report while another input is selected."""
        return (
            self._zone is Zone.MAIN
            and self._attr_state is MediaPlayerState.ON
            and self._source_code in NETWORK_SOURCE_CODES
        )

    @property
    @override
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return the supported features.

        FORK: add the transport controls only while the network player is
        reporting, which is exactly when the state overlay below is active.
        _attr_supported_features is still read live, so upstream's dynamic
        volume and sound-mode detection keeps working.
        """
        features = self._attr_supported_features
        profile = self._manager.profile
        if (
            self._zone is Zone.MAIN
            and self._attr_state is MediaPlayerState.ON
            and (profile.services or profile.presets)
        ):
            features |= MediaPlayerEntityFeature.BROWSE_MEDIA
        if self._network_active and self._net.transport is not None:
            features |= SUPPORTED_FEATURES_TRANSPORT
            # Seek is per streaming service and the receiver says whether it
            # will accept one (NMS), so only offer it when it will.
            if self._net.seek_enabled:
                features |= MediaPlayerEntityFeature.SEEK
            if self._net.repeat is not None:
                features |= MediaPlayerEntityFeature.REPEAT_SET
            if self._net.shuffle is not None:
                features |= MediaPlayerEntityFeature.SHUFFLE_SET
        return features

    @property
    @override
    def media_content_type(self) -> MediaType | str | None:
        """FORK: the network player's now-playing data is music."""
        if self._network_active and self._net.transport in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.PAUSED,
        ):
            return MediaType.MUSIC
        return self._attr_media_content_type

    @property
    @override
    def state(self) -> MediaPlayerState | None:
        """Return the state of the device.

        FORK: while the network player is running, report its transport state
        (ISCP NST) rather than a flat "on". Upstream only ever reports on/off,
        which is why this entity never showed playback.
        """
        if self._network_active and self._net.transport is not None:
            return self._net.transport
        return self._attr_state

    @override
    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Fetch the cover art.

        FORK: the receiver's album_art.cgi is a broken CGI -- it writes its own
        header block into the response *body* and sets no HTTP Content-Type, so
        the response is untyped and the JPEG is preceded by
        b"Content-size: ...\nContent-type: image/jpeg\n\n". Neither a browser
        nor Home Assistant's default proxy can make an image out of that, so
        fetch it here, strip the preamble and identify the image format.
        """
        url = self._net.image_url
        if url is None:
            return None, None

        generation = self._art_generation
        title = self._net.title

        def current() -> bool:
            return (
                generation == self._art_generation
                and title == self._net.title
                and url == self._net.image_url
            )

        image, mime = await fetch_cover(self.hass, url, self._manager.info)
        if not current() or image is None:
            return None, None

        digest = sha256(image).digest()
        previous = self._last_cover
        if previous and previous[0] != url and previous[1] == digest:
            # A valid JPEG may still belong to the previous track. Keep it as a
            # fallback for shared album covers or a temporary fetch failure.
            try:
                async with asyncio.timeout(3):
                    for delay in ART_RETRY_DELAYS:
                        await asyncio.sleep(delay)
                        if not current():
                            return None, None
                        candidate, content_type = await fetch_cover(
                            self.hass, url, self._manager.info
                        )
                        if not current():
                            return None, None
                        if candidate is None:
                            continue
                        candidate_digest = sha256(candidate).digest()
                        if candidate_digest != digest:
                            image, mime = candidate, content_type
                            digest = candidate_digest
                            break
            except TimeoutError:
                if not current():
                    return None, None

        self._last_cover = (url, digest)
        return image, mime

    # FORK: transport controls, sent as network-player key presses (ISCP NTC).
    async def _net_command(self, parameter: command.NetOperation.Param) -> None:
        if not self._network_active or self._net.transport is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="net_transport_unavailable",
                translation_placeholders={"entity_id": self.entity_id},
            )
        await self._manager.write(command.NetOperation(parameter))

    @override
    async def async_media_play(self) -> None:
        """Send play command."""
        await self._net_command(command.NetOperation.Param.PLAY)

    @override
    async def async_media_pause(self) -> None:
        """Send pause command."""
        await self._net_command(command.NetOperation.Param.PAUSE)

    @override
    async def async_media_stop(self) -> None:
        """Send stop command."""
        await self._net_command(command.NetOperation.Param.STOP)

    @override
    async def async_media_seek(self, position: float) -> None:
        """Seek to a position, in seconds."""
        if not self._network_active or not self._net.seek_enabled:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="seek_unavailable",
                translation_placeholders={"entity_id": self.entity_id},
            )
        if not math.isfinite(position) or position < 0:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_seek_position",
                translation_placeholders={"position": str(position)},
            )
        if self._net.duration is not None:
            position = min(position, self._net.duration)
        self._position_refresh_pending = True
        await self._manager.write(command.NetTimeSeek(min(int(position), 359999)))

    @override
    async def async_media_next_track(self) -> None:
        """Send next track command."""
        await self._net_command(command.NetOperation.Param.NEXT)

    @override
    async def async_media_previous_track(self) -> None:
        """Send previous track command."""
        await self._net_command(command.NetOperation.Param.PREVIOUS)

    @override
    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Set network-player shuffle, using the receiver's toggle key."""
        if not self._network_active or self._net.shuffle is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="shuffle_unavailable",
                translation_placeholders={"entity_id": self.entity_id},
            )
        await self._shuffle_control.set(shuffle, self.entity_id)

    @override
    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Set repeat by cycling the receiver's repeat key."""
        if not self._network_active or self._net.repeat is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="repeat_unavailable",
                translation_placeholders={"entity_id": self.entity_id},
            )
        await self._repeat_control.set(repeat, self.entity_id)

    def _invalidate_controls(self) -> None:
        """FORK: cancel outstanding keys when their playback context ends."""
        self._repeat_control.notify(context_changed=True)
        self._shuffle_control.notify(context_changed=True)

    def _refresh_art_delayed(self) -> None:
        """FORK: re-stamp the cover art once the receiver can actually serve it.

        Every NJA carries the same URL, so nothing about the message changes
        state -- the re-stamp IS the update. Restarting the timer on each NJA
        debounces the pair the receiver sends per track change into one bump.
        """
        self._cancel_art_refresh(keep_cover=True)

        @callback
        def refresh(_now: datetime) -> None:
            self._art_refresh_unsub = None
            if self._net.bump_art_revision():
                self._publish_net(position_changed=False)
                self.async_write_ha_state()

        self._art_refresh_unsub = async_call_later(self.hass, ART_SETTLE_DELAY, refresh)

    def _cancel_art_refresh(self, *, keep_cover: bool = False) -> None:
        """FORK: invalidate outstanding requests even if a new NJA repeats the URL."""
        self._art_generation += 1
        if not keep_cover:
            self._last_cover = None
        if self._art_refresh_unsub is not None:
            self._art_refresh_unsub()
            self._art_refresh_unsub = None

    # FORK: fold in the network-player messages upstream discards.
    async def process_net_update(self, message: Status) -> None:
        """Route receiver and browser feedback and publish NET/USB playback."""
        if isinstance(message, status.Raw):
            if message.raw_code == b"NRI":
                if self.hass is not None and self.entity_id is not None:
                    self.async_write_ha_state()
            elif self._network_active:
                self._browser.feed(message.raw_code, message.parameter)
            return
        if not self._network_active:
            return
        if message.code is Code.NMS:
            self._browser.service_changed(
                message.service if isinstance(message, status.NetMenu) else None
            )
        elif self._net.service_id == CAST_SERVICE:
            return
        previous_position = self._net.position
        previous_transport = self._net.transport
        previous_service = self._net.service_id
        changed = self._net.apply(message, source_code=self._source_code)
        # FORK: a mode query can reply with an unchanged NST.
        if previous_service != self._net.service_id:
            self._playback_generation += 1
            self._invalidate_controls()
        if isinstance(message, status.NetPlayStatus) and message.playback is not None:
            self._repeat_control.notify()
            self._shuffle_control.notify()
        if message.code is Code.NJA and changed:
            if self._net.art_url:
                self._refresh_art_delayed()
            else:
                self._cancel_art_refresh()
        if previous_transport != self._net.transport:
            self._position_refresh_pending = True
        force_position = (
            isinstance(message, status.NetTime) and self._position_refresh_pending
        )
        if force_position:
            self._net.position = message.position
            self._position_refresh_pending = False
        if not changed and not force_position:
            return
        self._publish_net(
            position_changed=force_position or self._net.position != previous_position
        )
        self.async_write_ha_state()

        if self._net.service_id == CAST_SERVICE:
            self._cancel_art_refresh()
            self._position_refresh_pending = False
        elif previous_service == CAST_SERVICE:
            # Native replies for the next service may have preceded its NMS.
            await self._query_net()
        elif previous_transport != self._net.transport:
            await self._manager.write(query.NetTime())
        elif previous_service is not None and previous_service != self._net.service_id:
            # The new service's NST may have arrived before its NMS.
            await self._manager.write(query.NetPlayStatus())

    def _publish_net(self, *, position_changed: bool) -> None:
        """FORK: copy the network-player state onto the entity attributes."""
        net = self._net
        # FORK: stopped and EOF reports leave the last track in receiver memory.
        visible = net.transport is not MediaPlayerState.IDLE
        self._attr_media_title = net.title if visible else None
        self._attr_media_artist = net.artist if visible else None
        self._attr_media_album_name = net.album if visible else None
        self._attr_media_track = net.track if visible else None
        self._attr_repeat = net.repeat
        self._attr_shuffle = net.shuffle
        self._attr_extra_state_attributes["net_service_id"] = net.service_id
        if net.service_id and net.service_id in self._manager.profile.services:
            self._attr_extra_state_attributes["net_service"] = (
                self._manager.profile.services[net.service_id]
            )
        else:
            self._attr_extra_state_attributes.pop("net_service", None)
        self._attr_extra_state_attributes["net_seek_enabled"] = net.seek_enabled
        self._attr_media_duration = net.duration if visible else None
        self._attr_media_image_url = net.image_url
        position = net.position if visible else None
        if position_changed or self._attr_media_position != position:
            self._attr_media_position = position
            self._attr_media_position_updated_at = (
                dt_util.utcnow() if position is not None else None
            )

    def _clear_net_metadata(self) -> None:
        """FORK: drop stale now-playing state.

        Standby, a source change and a disconnect invalidate the cached track.
        """
        self._playback_generation += 1
        self._browser.reset()
        self._cancel_art_refresh()
        self._invalidate_controls()
        self._position_refresh_pending = False
        if self._net.clear():
            self._publish_net(position_changed=True)

    async def query_state(self) -> None:
        """Query the receiver for all the info, that we care about."""
        await self._manager.write(query.Power(self._zone))
        await self._manager.write(query.Volume(self._zone))
        await self._manager.write(query.Muting(self._zone))
        await self._manager.write(query.InputSource(self._zone))
        await self._manager.write(query.TunerPreset(self._zone))
        if self._supports_sound_mode is not None:
            await self._manager.write(query.ListeningMode(self._zone))
        if self._zone is Zone.MAIN:
            await self._manager.write(query.HDMIOutput())
            await self._manager.write(query.AudioInformation())
            await self._manager.write(query.VideoInformation())
            await self._query_net()  # FORK

    async def _query_net(self) -> None:
        """Request an initial snapshot before relying on pushed updates."""
        for request in (
            query.NetMenu(),
            query.NetPlayStatus(),
            query.NetTitle(),
            query.NetArtist(),
            query.NetAlbum(),
            query.NetTime(),
            query.NetTrack(),
            # QSTN reports the art mode. REQ asks for the actual cover.
            command.NetJacketArt(command.NetJacketArt.Param.REQUEST),
        ):
            await self._manager.write(request)

    def cancel_pending(self) -> None:
        """Cancel the pending work."""
        self._finish_input_wait(False)
        if self._query_state_unsub is not None:
            self._query_state_unsub()
            self._query_state_unsub = None
        if self._query_av_info_unsub is not None:
            self._query_av_info_unsub()
            self._query_av_info_unsub = None
        self._cancel_query_net()  # FORK
        self._cancel_art_refresh()  # FORK

    @override
    async def async_turn_on(self) -> None:
        """Turn the media player on."""
        message = command.Power(self._zone, command.Power.Param.ON)
        await self._manager.write(message)

    @override
    async def async_turn_off(self) -> None:
        """Turn the media player off."""
        message = command.Power(self._zone, command.Power.Param.STANDBY)
        await self._manager.write(message)

    @override
    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level, range 0..1.

        However full volume on the amp is usually far too loud so allow the user to
        specify the upper range with CONF_MAX_VOLUME. We change as per max_volume
        set by user. This means that if max volume is 80 then full volume in HA
        will give 80% volume on the receiver. Then we convert that to the correct
        scale for the receiver.
        """
        # FORK: scale against an attainable whole-step ceiling in both directions.
        value = round(volume * self._volume_ceiling)
        await self._write_volume(value)

    @override
    async def async_volume_up(self) -> None:
        """Increase volume by 1 step."""
        await self._write_volume(command.Volume.Param.UP)  # FORK

    @override
    async def async_volume_down(self) -> None:
        """Decrease volume by 1 step."""
        await self._write_volume(command.Volume.Param.DOWN)  # FORK

    async def _write_volume(self, param: int | command.Volume.Param) -> None:
        """FORK: coordinate HA volume commands only when a cap is configured."""
        async with self._volume_lock:
            muted = self._volume_mute
            session = self._manager.receiver
            if self._capped_volume:
                if not await self._capped_volume.send(param):
                    return
            else:
                await self._manager.write(command.Volume(self._zone, param))
            if muted and self._manager.connected and self._manager.receiver is session:
                # MVL clears AMT on the TX-NR6050, including on a volume decrease.
                await self._manager.write(
                    command.Muting(self._zone, command.Muting.Param.ON)
                )

    @override
    async def async_mute_volume(self, mute: bool) -> None:
        """Mute the volume."""
        message = command.Muting(
            self._zone, command.Muting.Param.ON if mute else command.Muting.Param.OFF
        )
        async with self._volume_lock:
            await self._manager.write(message)
            self._volume_mute = mute

    @override
    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        if source not in self._rev_source_mapping:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_source",
                translation_placeholders={
                    "invalid_source": source,
                    "entity_id": self.entity_id,
                },
            )

        message = command.InputSource(self._zone, self._rev_source_mapping[source])
        await self._manager.write(message)

    @override
    async def async_select_sound_mode(self, sound_mode: str) -> None:
        """Select listening sound mode."""
        if sound_mode not in self._rev_sound_mode_mapping:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_sound_mode",
                translation_placeholders={
                    "invalid_sound_mode": sound_mode,
                    "entity_id": self.entity_id,
                },
            )

        message = command.ListeningMode(
            self._zone, self._rev_sound_mode_mapping[sound_mode]
        )
        await self._manager.write(message)

    async def async_select_output(self, hdmi_output: str) -> None:
        """Set hdmi-out."""
        message = command.HDMIOutput(self._rev_hdmi_output_mapping[hdmi_output])
        await self._manager.write(message)

    def _finish_input_wait(self, confirmed: bool) -> None:
        if self._input_confirmation and not self._input_confirmation.done():
            self._input_confirmation.set_result(confirmed)

    async def _ensure_input(self, source: InputSource, accepted: set[str]) -> None:
        """Wait for physical input confirmation before sending service-specific commands."""
        if not self.available or self._attr_state is not MediaPlayerState.ON:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="playback_context_lost"
            )
        if self._source_code in accepted:
            return
        self._expected_inputs = accepted
        self._input_confirmation = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(6):
                await self._manager.write(command.InputSource(self._zone, source))
                if (
                    await self._input_confirmation
                    and self.available
                    and self._source_code in accepted
                    and self._attr_state is MediaPlayerState.ON
                ):
                    return
        except TimeoutError:
            pass
        finally:
            self._input_confirmation.cancel()
            self._input_confirmation = None
            self._expected_inputs = set()
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="playback_context_lost"
        )

    @override
    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """List advertised services, receiver menus, and programmed radio presets."""
        if (
            self._zone is not Zone.MAIN
            or not self.available
            or self._attr_state is not MediaPlayerState.ON
        ):
            raise BrowseError("The main zone must be on to browse media.")
        profile = self._manager.profile
        presets = BrowseMedia(
            title="Radio presets",
            media_class=MediaClass.DIRECTORY,
            media_content_type="onkyo_preset",
            media_content_id="presets",
            can_play=False,
            can_expand=True,
        )
        if (media_content_type, media_content_id) == ("onkyo_preset", "presets"):
            presets.children = [
                BrowseMedia(
                    title=name,
                    media_class=MediaClass.CHANNEL,
                    media_content_type="onkyo_preset",
                    media_content_id=str(slot),
                    can_play=True,
                    can_expand=False,
                )
                for slot, name in sorted(profile.presets.items())
            ]
            return presets
        result = await self._browser.browse(
            media_content_type,
            media_content_id,
            services=profile.services,
            active_service=self._browser.current_service,
        )
        if result.media_content_id == "root" and profile.presets:
            result.children = [*(result.children or []), presets]
        return result

    async def _play_receiver_media(self, media_type: str, media_id: str) -> None:
        if (
            self._zone is not Zone.MAIN
            or not self.available
            or self._attr_state is not MediaPlayerState.ON
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="playback_context_lost"
            )
        profile = self._manager.profile
        if media_type == "onkyo_preset":
            slot = next((n for n in profile.presets if str(n) == media_id), None)
            if slot is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="preset_unavailable"
                )
            await self._ensure_input(
                InputSource.FM,
                {s.value for s in (*PLAYABLE_SOURCES, InputSource.TUNER)},
            )
            await self._manager.write(command.TunerPreset(self._zone, slot))
            return
        if media_type == NET_MEDIA_TYPE:
            if media_id.startswith("service/") and media_id[8:] in profile.services:
                await self._ensure_input(InputSource.NETWORK, NETWORK_SOURCE_CODES)
            await self._browser.play(
                media_type,
                media_id,
                services=profile.services,
                active_service=self._browser.current_service,
            )
            return

        generation = self._playback_generation
        if media_source.is_media_source_id(media_id):
            resolved = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = resolved.url
            media_type = resolved.mime_type
        try:
            address = (
                URL(async_process_play_media_url(self.hass, media_id))
                if media_id
                else URL()
            )
            if (
                address.scheme not in ("http", "https")
                or not address.host
                or address.user is not None
            ):
                raise ValueError
        except ValueError as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_media_url"
            ) from exc
        if "00" not in profile.services:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="renderer_unavailable"
            )
        renderer = await ReceiverRenderer.discover(self.hass, self._manager.info)
        if generation != self._playback_generation:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="playback_context_lost"
            )
        await self._ensure_input(InputSource.NETWORK, NETWORK_SOURCE_CODES)
        await self._browser.select_service(
            "00",
            services=profile.services,
            active_service=self._browser.current_service,
        )

        def check_context() -> None:
            if (
                not self.available
                or not self._network_active
                or self._browser.current_service != "00"
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="playback_context_lost"
                )

        check_context()
        await renderer.play(
            str(address), media_type=media_type, check_context=check_context
        )

    @override
    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play a receiver menu selection, audio URL, or legacy tuner preset."""
        if (
            media_type in (NET_MEDIA_TYPE, "onkyo_preset", MediaType.URL)
            or (
                media_type == MediaType.MUSIC
                and media_id.startswith(("http://", "https://", "/"))
            )
            or media_source.is_media_source_id(media_id)
            or media_type.startswith("audio/")
        ):
            if kwargs.get(ATTR_MEDIA_ENQUEUE) in (
                MediaPlayerEnqueue.ADD,
                MediaPlayerEnqueue.NEXT,
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="enqueue_unsupported"
                )
            async with self._media_lock:
                await self._play_receiver_media(media_type, media_id)
            return
        if self.source is None:
            return

        source = self._rev_source_mapping.get(self.source)
        if media_type.lower() != "radio" or source not in PLAYABLE_SOURCES:
            return

        message = command.TunerPreset(self._zone, int(media_id))
        await self._manager.write(message)

    def process_update(self, message: status.Known) -> None:
        """Process update."""
        match message:
            case status.Power(param=status.Power.Param.ON):
                # FORK: compare _attr_state, not state -- the latter is now
                # overlaid with the transport state and would not equal ON
                # during playback, re-querying on every keepalive.
                if self._attr_state != MediaPlayerState.ON:
                    self._query_state_delayed()
                self._attr_state = MediaPlayerState.ON
            case status.Power(param=status.Power.Param.STANDBY):
                self._finish_input_wait(False)
                self._volume_mute = False
                self._attr_state = MediaPlayerState.OFF
                if self._capped_volume:  # FORK: wait for the new power cycle
                    self._capped_volume.invalidate()
                self._clear_net_metadata()  # FORK

            case status.NotAvailable(kind=Kind.VOLUME):
                if self._capped_volume:  # FORK: wait for a fresh volume
                    self._capped_volume.invalidate()
            case status.Volume(param=volume):
                if self._capped_volume:  # FORK: physical level before clipping
                    self._capped_volume.reported(volume)
                if not self._supports_volume:
                    self._attr_supported_features |= SUPPORTED_FEATURES_VOLUME
                    self._supports_volume = True
                # FORK: with a ceiling below one step, only silence is in range.
                volume_level = volume / max(1, self._volume_ceiling)
                self._attr_volume_level = min(1, volume_level)

            case status.Muting(param=muting):
                self._volume_mute = self._attr_is_volume_muted = (
                    muting is status.Muting.Param.ON
                )

            case status.InputSource(param=source):
                previous_source = self._source_code  # FORK: physical input
                self._source_code = source.value
                if self._source_code in self._expected_inputs:
                    self._finish_input_wait(True)
                if source in self._source_mapping:
                    self._attr_source = self._source_mapping[source]
                else:
                    source_meaning = get_meaning(source)
                    _LOGGER.warning(
                        'Input source "%s" for entity: %s is not'
                        " in the list. Check integration options",
                        source_meaning,
                        self.entity_id,
                    )
                    self._attr_source = source_meaning

                # FORK: the first input after reconnect can follow the NET
                # replies we ignored while the source was unknown.
                if previous_source != self._source_code:
                    self._clear_net_metadata()
                    if self._network_active:
                        self._query_net_delayed()
                self._query_av_info_delayed()

            case status.ListeningMode(param=sound_mode):
                if not self._supports_sound_mode:
                    self._attr_supported_features |= (
                        MediaPlayerEntityFeature.SELECT_SOUND_MODE
                    )
                    self._supports_sound_mode = True

                if sound_mode in self._sound_mode_mapping:
                    self._attr_sound_mode = self._sound_mode_mapping[sound_mode]
                else:
                    sound_mode_meaning = get_meaning(sound_mode)
                    _LOGGER.warning(
                        'Listening mode "%s" for entity: %s is'
                        " not in the list. Check integration"
                        " options",
                        sound_mode_meaning,
                        self.entity_id,
                    )
                    self._attr_sound_mode = sound_mode_meaning

                self._query_av_info_delayed()

            case status.HDMIOutput(param=hdmi_output):
                self._attr_extra_state_attributes[ATTR_VIDEO_OUT] = (
                    self._hdmi_output_mapping[hdmi_output]
                )
                self._query_av_info_delayed()

            case status.TunerPreset(param=preset):
                self._attr_extra_state_attributes[ATTR_PRESET] = preset

            case status.AudioInformation():
                self._supports_audio_info = True
                audio_information = {}
                for item in AUDIO_INFORMATION_MAPPING:
                    item_value = getattr(message, item)
                    if item_value is not None:
                        audio_information[item] = item_value
                self._attr_extra_state_attributes[ATTR_AUDIO_INFORMATION] = (
                    audio_information
                )

            case status.VideoInformation():
                self._supports_video_info = True
                video_information = {}
                for item in VIDEO_INFORMATION_MAPPING:
                    item_value = getattr(message, item)
                    if item_value is not None:
                        video_information[item] = item_value
                self._attr_extra_state_attributes[ATTR_VIDEO_INFORMATION] = (
                    video_information
                )

            case status.FLDisplay():
                self._query_av_info_delayed()

            case status.NotAvailable(kind=Kind.AUDIO_INFORMATION):
                # Not available right now, but still supported
                self._supports_audio_info = True

            case status.NotAvailable(kind=Kind.VIDEO_INFORMATION):
                # Not available right now, but still supported
                self._supports_video_info = True

        self.async_write_ha_state()

    def _query_state_delayed(self) -> None:
        self._cancel_query_net()  # FORK: the full query includes NET.
        if self._query_state_unsub is not None:
            self._query_state_unsub()
            self._query_state_unsub = None

        async def coro(_now: datetime) -> None:
            self._query_state_unsub = None
            await self.query_state()

        self._query_state_unsub = async_call_later(self.hass, QUERY_STATE_DELAY, coro)

    def _query_net_delayed(self) -> None:
        """FORK: re-read the network player once a new source has settled."""
        if self._query_state_unsub is not None:
            return
        self._cancel_query_net()

        async def coro(_now: datetime) -> None:
            self._query_net_unsub = None
            if self._network_active:
                await self._query_net()

        self._query_net_unsub = async_call_later(self.hass, QUERY_STATE_DELAY, coro)

    def _cancel_query_net(self) -> None:
        """FORK: cancel the standalone refresh when a full query covers it."""
        if self._query_net_unsub is not None:
            self._query_net_unsub()
            self._query_net_unsub = None

    def _query_av_info_delayed(self) -> None:
        if self._zone is not Zone.MAIN or self._query_av_info_unsub is not None:
            return

        async def coro(_now: datetime) -> None:
            self._query_av_info_unsub = None
            if self._supports_audio_info:
                await self._manager.write(query.AudioInformation())
            if self._supports_video_info:
                await self._manager.write(query.VideoInformation())

        self._query_av_info_unsub = async_call_later(
            self.hass, QUERY_AV_INFO_DELAY, coro
        )
