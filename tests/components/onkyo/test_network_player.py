"""Tests for the fork's network-player overlay on the main-zone media player."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
import math
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.onkyo._vendor.aioonkyo import (
    Code,
    Instruction,
    Kind,
    Zone,
    command,
    query,
    status,
)
from custom_components.onkyo._vendor.aioonkyo.protocol import ISCPStatusData
from homeassistant.components.media_player import (
    ATTR_MEDIA_ALBUM_NAME,
    ATTR_MEDIA_ARTIST,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    ATTR_MEDIA_REPEAT,
    ATTR_MEDIA_SEEK_POSITION,
    ATTR_MEDIA_SHUFFLE,
    ATTR_MEDIA_TITLE,
    ATTR_MEDIA_TRACK,
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    SERVICE_REPEAT_SET,
    SERVICE_SHUFFLE_SET,
    MediaPlayerEntityFeature,
    MediaType,
    RepeatMode,
)
from homeassistant.components.onkyo.media_player import (
    ART_SETTLE_DELAY,
    DATA_MP_ENTITIES,
    QUERY_AV_INFO_DELAY,
    QUERY_STATE_DELAY,
    SUPPORTED_FEATURES_TRANSPORT,
    OnkyoMediaPlayer,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_ENTITY_PICTURE,
    ATTR_SUPPORTED_FEATURES,
    SERVICE_MEDIA_NEXT_TRACK,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_PREVIOUS_TRACK,
    SERVICE_MEDIA_SEEK,
    SERVICE_MEDIA_STOP,
    STATE_IDLE,
    STATE_OFF,
    STATE_ON,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from . import DISCONNECT, receive_messages, setup_integration

ENTITY_ID = "media_player.tx_nr7100"
ART_URL = "http://192.168.0.101/album_art.cgi"
JPEG = b"\xff\xd8\xff\xe0cover\xff\xd9"


def _input_source(code: str, zone: Zone = Zone.MAIN) -> status.InputSource:
    return status.InputSource(
        Code.from_kind_zone(Kind.INPUT_SOURCE, zone),
        None,
        status.InputSource.Param(code),
    )


def _power(param: status.Power.Param) -> status.Power:
    return status.Power(Code.from_kind_zone(Kind.POWER, Zone.MAIN), None, param)


QUERIES = (
    (b"NMS", b"QSTN"),
    (b"NST", b"QSTN"),
    (b"NTI", b"QSTN"),
    (b"NAT", b"QSTN"),
    (b"NAL", b"QSTN"),
    (b"NTM", b"QSTN"),
    (b"NTR", b"QSTN"),
    (b"NJA", b"REQ"),
)


def _report(code: bytes, parameter: bytes):
    return ISCPStatusData.parse(b"!1" + code + parameter + b"\x1a\r\n").message


def _net_writes(writes: list[Instruction]) -> list[tuple[bytes, bytes]]:
    return [(w.raw[:3], w.parameter) for w in writes if w.raw.startswith(b"N")]


@pytest.fixture(autouse=True)
async def auto_setup_integration(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_config_entry: MockConfigEntry,
    mock_receiver: AsyncMock,
    writes: list[Instruction],
) -> AsyncGenerator[None]:
    """Set up the integration with the main zone on its FM source."""
    mock_config_entry.options["input_sources"].update(
        {"29": "Network", "2B": "Network"}
    )
    with patch("homeassistant.components.onkyo.PLATFORMS", [Platform.MEDIA_PLAYER]):
        await setup_integration(hass, mock_config_entry)
        await _tick(hass, freezer, max(QUERY_STATE_DELAY, QUERY_AV_INFO_DELAY))
        writes.clear()
        yield


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _receive(hass: HomeAssistant, read_queue, *messages) -> None:
    await receive_messages(read_queue, *messages)
    await hass.async_block_till_done()


async def _play_network(hass: HomeAssistant, read_queue, transport: bytes = b"Pxx1"):
    """Switch to NET and report a playing track."""
    await _receive(
        hass,
        read_queue,
        _input_source("2B"),
        _report(b"NST", transport),
        _report(b"NTI", b"When The Lavender Blooms"),
        _report(b"NAT", b"Artist"),
        _report(b"NAL", b"Album"),
        _report(b"NTM", b"00:01:00/00:03:00"),
        _report(b"NTR", b"0002/0012"),
        _report(b"NMS", b"xxxxxx10a"),
    )


def _state(hass: HomeAssistant) -> State:
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    return state


def _entity(hass: HomeAssistant) -> OnkyoMediaPlayer:
    (entities,) = hass.data[DATA_MP_ENTITIES].values()
    return entities[Zone.MAIN]


async def _call(hass: HomeAssistant, service: str, **data: Any) -> None:
    await hass.services.async_call(
        MEDIA_PLAYER_DOMAIN,
        service,
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
    )


async def test_network_playback_is_reported(hass: HomeAssistant, read_queue) -> None:
    """The network player's state and metadata reach the entity."""
    await _play_network(hass, read_queue)

    state = _state(hass)
    assert state.state == STATE_PLAYING
    assert state.attributes[ATTR_MEDIA_TITLE] == "When The Lavender Blooms"
    assert state.attributes[ATTR_MEDIA_ARTIST] == "Artist"
    assert state.attributes[ATTR_MEDIA_ALBUM_NAME] == "Album"
    assert state.attributes[ATTR_MEDIA_DURATION] == 180
    assert state.attributes[ATTR_MEDIA_POSITION] == 60
    assert state.attributes[ATTR_MEDIA_TRACK] == 2
    assert state.attributes[ATTR_MEDIA_CONTENT_TYPE] == MediaType.MUSIC
    assert state.attributes["net_service_id"] == "0A"
    assert state.attributes["net_seek_enabled"] is False

    features = MediaPlayerEntityFeature(state.attributes[ATTR_SUPPORTED_FEATURES])
    assert SUPPORTED_FEATURES_TRANSPORT in features
    # Spotify Connect (service 0A) refuses seek, repeat and shuffle.
    assert MediaPlayerEntityFeature.SEEK not in features
    assert MediaPlayerEntityFeature.REPEAT_SET not in features
    assert MediaPlayerEntityFeature.SHUFFLE_SET not in features

    await _receive(hass, read_queue, _report(b"NST", b"pxx1"))
    assert _state(hass).state == STATE_PAUSED


@pytest.mark.parametrize("idle_report", [b"S--", b"E--"])
async def test_idle_hides_track_and_art_until_play(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, read_queue, idle_report: bytes
) -> None:
    """Old query replies and a late cover announcement stay hidden until play."""
    await _play_network(hass, read_queue, transport=b"P--")
    await _receive(
        hass,
        read_queue,
        _report(b"NMS", b"xxxxxS10e"),
        _report(b"NST", idle_report),
        _report(b"NTI", b"When The Lavender Blooms"),
        _report(b"NAT", b"Artist"),
        _report(b"NAL", b"Album"),
        _report(b"NTM", b"00:01:00/00:03:00"),
        _report(b"NTR", b"0002/0012"),
        _report(b"NJA", f"2-{ART_URL}".encode()),
    )
    await _tick(hass, freezer, ART_SETTLE_DELAY)
    state = _state(hass)
    assert state.state == STATE_IDLE
    assert {
        ATTR_MEDIA_TITLE,
        ATTR_MEDIA_ARTIST,
        ATTR_MEDIA_ALBUM_NAME,
        ATTR_MEDIA_POSITION,
        ATTR_MEDIA_POSITION_UPDATED_AT,
        ATTR_MEDIA_DURATION,
        ATTR_MEDIA_TRACK,
        ATTR_ENTITY_PICTURE,
        ATTR_MEDIA_CONTENT_TYPE,
    }.isdisjoint(state.attributes)
    assert await _entity(hass).async_get_media_image() == (None, None)
    features = MediaPlayerEntityFeature(state.attributes[ATTR_SUPPORTED_FEATURES])
    assert MediaPlayerEntityFeature.SEEK in features
    assert MediaPlayerEntityFeature.REPEAT_SET in features
    assert MediaPlayerEntityFeature.SHUFFLE_SET in features
    assert state.attributes["net_service_id"] == "0E"

    await _receive(
        hass, read_queue, _report(b"NTI", b"Next track"), _report(b"NST", b"P--")
    )
    state = _state(hass)
    assert state.state == STATE_PLAYING
    assert state.attributes[ATTR_MEDIA_TITLE] == "Next track"
    assert state.attributes[ATTR_MEDIA_POSITION] == 60
    assert state.attributes[ATTR_MEDIA_DURATION] == 180
    assert ATTR_MEDIA_POSITION_UPDATED_AT in state.attributes
    assert ATTR_ENTITY_PICTURE in state.attributes


async def test_other_sources_ignore_network_messages(
    hass: HomeAssistant, read_queue
) -> None:
    """A stale NET message on the tuner does not read as playback."""
    await _receive(
        hass, read_queue, _report(b"NST", b"Pxx1"), _report(b"NTI", b"Stale")
    )

    state = _state(hass)
    assert state.state == STATE_ON
    assert ATTR_MEDIA_TITLE not in state.attributes
    assert ATTR_MEDIA_CONTENT_TYPE not in state.attributes
    features = MediaPlayerEntityFeature(state.attributes[ATTR_SUPPORTED_FEATURES])
    assert MediaPlayerEntityFeature.PLAY not in features


async def test_zone_2_never_gets_network_state(hass: HomeAssistant, read_queue) -> None:
    """Only the main zone has a network player."""
    await _receive(hass, read_queue, _input_source("2B", Zone.ZONE2))
    await _play_network(hass, read_queue)

    zone2 = hass.states.get("media_player.tx_nr7100_zone_2")
    assert zone2 is not None
    assert zone2.state == STATE_ON
    assert ATTR_MEDIA_TITLE not in zone2.attributes


async def test_source_change_clears_and_requeries(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    read_queue,
    writes: list[Instruction],
) -> None:
    """Leaving NET drops the track; returning re-reads only the NET state."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _input_source("12"))

    state = _state(hass)
    assert state.state == STATE_ON
    assert ATTR_MEDIA_TITLE not in state.attributes

    await _tick(hass, freezer, QUERY_AV_INFO_DELAY)
    writes.clear()
    await _receive(hass, read_queue, _input_source("2B"))
    await _tick(hass, freezer, QUERY_STATE_DELAY)

    assert _net_writes(writes) == list(QUERIES)


async def test_network_inputs_with_same_label_refresh_only_on_change(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    read_queue,
    writes: list[Instruction],
) -> None:
    """Two physical NET inputs can share a display name."""
    await _play_network(hass, read_queue)
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    writes.clear()
    await _receive(hass, read_queue, _input_source("29"), _input_source("29"))
    assert _state(hass).state == STATE_ON
    assert ATTR_MEDIA_TITLE not in _state(hass).attributes
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    assert _net_writes(writes) == list(QUERIES)

    await _receive(
        hass, read_queue, _report(b"NST", b"Pxx"), _report(b"NTI", b"USB track")
    )
    writes.clear()
    await _receive(hass, read_queue, _input_source("29"))
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    assert _net_writes(writes) == []
    assert _state(hass).attributes[ATTR_MEDIA_TITLE] == "USB track"


async def test_power_on_and_source_change_share_a_refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    read_queue,
    writes: list[Instruction],
) -> None:
    """A pending power-on query already requests the newly selected NET source."""
    await _receive(hass, read_queue, _power(status.Power.Param.STANDBY))
    await _receive(hass, read_queue, _power(status.Power.Param.ON), _input_source("2B"))
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    assert _net_writes(writes) == list(QUERIES)


async def test_standby_clears_metadata(hass: HomeAssistant, read_queue) -> None:
    """Standby forgets the track."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _power(status.Power.Param.STANDBY))

    state = _state(hass)
    assert state.state == STATE_OFF
    assert ATTR_MEDIA_TITLE not in state.attributes


async def test_reconnect_queries_network_player(
    hass: HomeAssistant, read_queue, writes: list[Instruction]
) -> None:
    """A (re)connect asks for the NET state along with everything else."""
    await _play_network(hass, read_queue)
    writes.clear()
    await _entity(hass).query_state()
    assert _net_writes(writes) == list(QUERIES)


async def test_reconnect_recovers_early_net_replies_on_same_input(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_receiver: AsyncMock,
    read_queue,
    writes: list[Instruction],
) -> None:
    """NET replies can beat the input report after the manager reconnects."""
    await _play_network(hass, read_queue)
    writes.clear()
    await _receive(hass, read_queue, DISCONNECT)
    assert _state(hass).state == STATE_UNAVAILABLE
    assert _net_writes(writes) == [(b"NRI", b"QSTN"), *QUERIES]
    await _receive(
        hass,
        read_queue,
        _report(b"NST", b"Pxx"),
        _report(b"NTI", b"Current track"),
        _input_source("2B"),
        _input_source("2B"),
    )
    assert _state(hass).state == STATE_ON
    assert ATTR_MEDIA_TITLE not in _state(hass).attributes

    write = mock_receiver.write

    async def reply_to_refresh(message: Instruction) -> None:
        await write(message)
        if message.raw.startswith(b"N"):
            if isinstance(message, query.NetPlayStatus):
                read_queue.put_nowait(_report(b"NST", b"Pxx"))
            if isinstance(message, query.NetTitle):
                read_queue.put_nowait(_report(b"NTI", b"Current track"))

    mock_receiver.write = reply_to_refresh
    writes.clear()
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    await _receive(hass, read_queue, _input_source("2B"))
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    assert _net_writes(writes) == [*QUERIES, (b"NTM", b"QSTN")]
    assert _state(hass).state == STATE_PLAYING
    assert _state(hass).attributes[ATTR_MEDIA_TITLE] == "Current track"


@pytest.mark.parametrize(
    ("service", "key"),
    [
        (SERVICE_MEDIA_PLAY, b"PLAY"),
        (SERVICE_MEDIA_PAUSE, b"PAUSE"),
        (SERVICE_MEDIA_STOP, b"STOP"),
        (SERVICE_MEDIA_NEXT_TRACK, b"TRUP"),
        (SERVICE_MEDIA_PREVIOUS_TRACK, b"TRDN"),
    ],
)
async def test_transport_actions(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    service: str,
    key: bytes,
) -> None:
    """Transport actions are NTC key presses on the network player."""
    await _play_network(hass, read_queue)
    writes.clear()
    await _call(hass, service)
    assert _net_writes(writes) == [(b"NTC", key)]


async def test_transport_is_refused_off_network(
    hass: HomeAssistant, writes: list[Instruction]
) -> None:
    """The entity refuses transport keys on a source that would ignore them."""
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_media_play()
    assert err.value.translation_key == "net_transport_unavailable"
    assert writes == []


async def test_same_service_different_seek_flag(hass, read_queue, writes):
    """The VSX-LX303 and TX-NR6050 report different Spotify capabilities."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NMS", b"xxxxxs10a"))
    writes.clear()
    await _entity(hass).async_media_seek(30)
    assert _net_writes(writes) == [(b"NTS", b"00:00:30")]
    await _receive(hass, read_queue, _report(b"NMS", b"xxxxxx10a"))
    with pytest.raises(ServiceValidationError):
        await _entity(hass).async_media_seek(30)
    assert _net_writes(writes) == [(b"NTS", b"00:00:30")]


async def test_unavailable_playback_fields(hass, read_queue):
    """N/A from the protocol clears the affected field without dropping playback."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    assert ATTR_ENTITY_PICTURE in _state(hass).attributes
    for code, attr in (
        (b"NJA", ATTR_ENTITY_PICTURE),
        (b"NAT", ATTR_MEDIA_ARTIST),
        (b"NAL", ATTR_MEDIA_ALBUM_NAME),
        (b"NTR", ATTR_MEDIA_TRACK),
        (b"NTM", ATTR_MEDIA_POSITION),
        (b"NTI", ATTR_MEDIA_TITLE),
    ):
        await _receive(hass, read_queue, _report(code, b"N/A"))
        assert _state(hass).attributes.get(attr) is None
        assert _state(hass).state == STATE_PLAYING


async def test_seek_follows_the_receiver(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    read_queue,
    writes: list[Instruction],
) -> None:
    """Seek is offered when NMS allows it, and clamped to the track."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NMS", b"xxxxxS10e"))

    features = MediaPlayerEntityFeature(
        _state(hass).attributes[ATTR_SUPPORTED_FEATURES]
    )
    assert MediaPlayerEntityFeature.SEEK in features

    writes.clear()
    await _call(hass, SERVICE_MEDIA_SEEK, **{ATTR_MEDIA_SEEK_POSITION: 999})
    assert _net_writes(writes) == [(b"NTS", b"00:03:00")]

    # A position equal to the published one still refreshes the timestamp.
    before = _state(hass).attributes["media_position_updated_at"]
    freezer.tick(timedelta(seconds=1))
    await _receive(hass, read_queue, _report(b"NTM", b"00:01:00/00:03:00"))
    assert _state(hass).attributes["media_position_updated_at"] != before


@pytest.mark.parametrize("position", [math.nan, math.inf, -1])
async def test_seek_rejects_invalid_positions(
    hass: HomeAssistant, read_queue, writes: list[Instruction], position: float
) -> None:
    """Non-finite and negative positions are refused without a write."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NMS", b"xxxxxS10e"))
    writes.clear()
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_media_seek(position)
    assert err.value.translation_key == "invalid_seek_position"
    assert writes == []


async def test_seek_refused_when_service_disables_it(hass: HomeAssistant, read_queue):
    """Spotify Connect's NMS disables seek, so the entity refuses one."""
    await _play_network(hass, read_queue)
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_media_seek(10)
    assert err.value.translation_key == "seek_unavailable"


async def test_repeat_and_shuffle(
    hass: HomeAssistant, read_queue, writes: list[Instruction], mock_receiver: AsyncMock
) -> None:
    """A receiver that skips modes reaches the target with one confirmed key."""
    await _play_network(hass, read_queue, transport=b"P--")
    write = mock_receiver.write

    async def reply(message: Instruction) -> None:
        await write(message)
        if isinstance(message, command.NetOperation):
            report = b"P1-" if message.parameter == b"REPEAT" else b"P1S"
            read_queue.put_nowait(_report(b"NST", report))

    mock_receiver.write = reply
    writes.clear()
    await _call(hass, SERVICE_REPEAT_SET, **{ATTR_MEDIA_REPEAT: RepeatMode.ONE})
    await _call(hass, SERVICE_SHUFFLE_SET, **{ATTR_MEDIA_SHUFFLE: False})
    await _call(hass, SERVICE_SHUFFLE_SET, **{ATTR_MEDIA_SHUFFLE: True})
    assert _net_writes(writes) == [(b"NTC", b"REPEAT"), (b"NTC", b"RANDOM")]
    assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.ONE
    assert _state(hass).attributes[ATTR_MEDIA_SHUFFLE] is True


@pytest.mark.parametrize("opposing", [False, True])
@pytest.mark.parametrize("setting", ["repeat", "shuffle"])
async def test_overlapping_controls_wait_for_receiver_feedback(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    setting: str,
    opposing: bool,
) -> None:
    """Queue overlapping requests behind a delayed confirmation."""
    await _play_network(hass, read_queue, transport=b"P--")
    entity = _entity(hass)
    if setting == "repeat":
        change, target, initial = (
            entity.async_set_repeat,
            RepeatMode.ALL,
            RepeatMode.OFF,
        )
        key, feedback = b"REPEAT", b"PF-"
    else:
        change, target, initial = entity.async_set_shuffle, True, False
        key, feedback = b"RANDOM", b"P-S"

    writes.clear()
    first = asyncio.create_task(change(target))
    second = asyncio.create_task(change(initial if opposing else target))
    try:
        await asyncio.sleep(0)
        assert _net_writes(writes) == [(b"NTC", key)]
        assert not first.done()
        await receive_messages(read_queue, _report(b"NST", feedback))
        await first
        await asyncio.sleep(0)
        if opposing:
            assert _net_writes(writes) == [(b"NTC", key)] * 2
            await receive_messages(read_queue, _report(b"NST", b"P--"))
        await second
        assert _net_writes(writes).count((b"NTC", key)) == (2 if opposing else 1)
        assert _state(hass).attributes[setting] == (initial if opposing else target)
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_repeat_uses_each_reported_mode(
    hass: HomeAssistant, read_queue, writes: list[Instruction]
) -> None:
    """Only a distinct reported repeat mode authorizes another key."""
    await _play_network(hass, read_queue, transport=b"P--")
    writes.clear()
    change = asyncio.create_task(_entity(hass).async_set_repeat(RepeatMode.ONE))
    try:
        await asyncio.sleep(0)
        assert _net_writes(writes) == [(b"NTC", b"REPEAT")]
        for index, report in enumerate([b"PR-", b"PF-", b"P1-"], 1):
            await receive_messages(read_queue, _report(b"NST", report))
            await asyncio.sleep(0)
            assert _net_writes(writes) == [(b"NTC", b"REPEAT")] * min(index + 1, 3)
        await change
        assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.ONE
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)


@pytest.mark.parametrize(
    "event", ["source", "standby", "service", "disconnect", "unload"]
)
async def test_pending_repeat_aborts_on_context_change(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    mock_config_entry,
    event: str,
) -> None:
    """A queued or in-flight setting cannot operate in another playback context."""
    await _play_network(hass, read_queue, transport=b"P--")
    writes.clear()
    entity = _entity(hass)
    first = asyncio.create_task(entity.async_set_repeat(RepeatMode.ONE))
    queued = asyncio.create_task(entity.async_set_repeat(RepeatMode.ALL))
    try:
        await asyncio.sleep(0)
        if event == "unload":
            await hass.config_entries.async_unload(mock_config_entry.entry_id)
        else:
            message = {
                "source": _input_source("29"),
                "standby": _power(status.Power.Param.STANDBY),
                "service": _report(b"NMS", b"xxxxxS10e"),
                "disconnect": DISCONNECT,
            }[event]
            await receive_messages(read_queue, message)
        results = await asyncio.gather(first, queued, return_exceptions=True)
        assert all(isinstance(result, HomeAssistantError) for result in results)
        assert _net_writes(writes).count((b"NTC", b"REPEAT")) == 1
    finally:
        first.cancel()
        queued.cancel()
        await asyncio.gather(first, queued, return_exceptions=True)


@pytest.mark.parametrize(
    "feedback", ["absent", "unchanged", "query_only", "write_failure"]
)
async def test_unconfirmed_control_never_replays_a_toggle(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    mock_receiver: AsyncMock,
    freezer: FrozenDateTimeFactory,
    feedback: str,
) -> None:
    """Only a read-only status query may be retried after uncertain delivery."""
    await _play_network(hass, read_queue, transport=b"P--")
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    writes.clear()
    queried = asyncio.Event()
    write = mock_receiver.write

    async def reply(message: Instruction) -> None:
        await write(message)
        if not message.raw.startswith(b"N"):
            return
        if isinstance(message, query.NetPlayStatus):
            queried.set()
        if feedback == "write_failure" and isinstance(message, command.NetOperation):
            raise OSError("failed write")
        if feedback == "unchanged":
            read_queue.put_nowait(_report(b"NST", b"P--"))
        elif feedback == "query_only" and isinstance(message, query.NetPlayStatus):
            read_queue.put_nowait(_report(b"NST", b"P-S"))

    mock_receiver.write = reply
    change = asyncio.create_task(_entity(hass).async_set_shuffle(True))
    duplicate = asyncio.create_task(_entity(hass).async_set_shuffle(True))
    try:
        await asyncio.sleep(0)
        await _tick(hass, freezer, 2)
        await queried.wait()
        if feedback != "query_only":
            await _tick(hass, freezer, 12)
        results = await asyncio.gather(change, duplicate, return_exceptions=True)
        if feedback == "query_only":
            assert results == [None, None]
            assert _state(hass).attributes[ATTR_MEDIA_SHUFFLE] is True
        else:
            assert all(isinstance(result, HomeAssistantError) for result in results)
        assert _net_writes(writes).count((b"NTC", b"RANDOM")) == 1
        if feedback != "write_failure":
            assert _net_writes(writes).count((b"NST", b"QSTN")) == 1
    finally:
        change.cancel()
        duplicate.cancel()
        await asyncio.gather(change, duplicate, return_exceptions=True)


async def test_repeat_queries_each_unannounced_step(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    mock_receiver: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A receiver can change its repeat mode silently after each press."""
    await _play_network(hass, read_queue, transport=b"P--")
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    writes.clear()
    write = mock_receiver.write
    reports = iter([b"PF-", b"P1-"])
    pressed = asyncio.Queue()

    async def reply(message: Instruction) -> None:
        await write(message)
        if message.raw.startswith(b"N"):
            if isinstance(message, command.NetOperation):
                pressed.put_nowait(message.parameter)
            if isinstance(message, query.NetPlayStatus):
                read_queue.put_nowait(_report(b"NST", next(reports)))

    mock_receiver.write = reply
    change = asyncio.create_task(_entity(hass).async_set_repeat(RepeatMode.ONE))
    try:
        for _ in range(2):
            assert await pressed.get() == b"REPEAT"
            await _tick(hass, freezer, 2)
        # Let the two query replies reach the entity before expiring the budget.
        for _ in range(6):
            await asyncio.sleep(0)
        await _tick(hass, freezer, 12)
        await change
        assert _net_writes(writes) == [(b"NTC", b"REPEAT"), (b"NST", b"QSTN")] * 2
        assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.ONE
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)


async def test_new_service_gets_its_own_control_status(
    hass: HomeAssistant, read_queue, writes: list[Instruction]
) -> None:
    """A service change invalidates old controls and requests the new modes once."""
    await _play_network(hass, read_queue, transport=b"P--")
    writes.clear()
    await _receive(
        hass, read_queue, _report(b"NMS", b"xxxxxS10e"), _report(b"NMS", b"xxxxxS10e")
    )
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_set_repeat(RepeatMode.ALL)
    assert err.value.translation_key == "repeat_unavailable"
    assert _net_writes(writes) == [(b"NST", b"QSTN")]
    await _receive(hass, read_queue, _report(b"NST", b"PF-"))
    await _entity(hass).async_set_repeat(RepeatMode.ALL)
    assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.ALL


async def test_cancelled_key_is_reconciled_before_an_opposing_request(
    hass: HomeAssistant,
    read_queue,
    writes: list[Instruction],
    mock_receiver: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Cancellation leaves delivery unknown. Read before deciding to toggle again."""
    await _play_network(hass, read_queue, transport=b"P--")
    await _tick(hass, freezer, QUERY_STATE_DELAY)
    set_shuffle = _entity(hass).async_set_shuffle
    writes.clear()
    first = asyncio.create_task(set_shuffle(True))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert _net_writes(writes) == [(b"NTC", b"RANDOM")]

    writes.clear()
    reports = iter([b"P-S", b"P--"])
    write = mock_receiver.write
    pressed = asyncio.Event()

    async def reply(message: Instruction) -> None:
        await write(message)
        if message.raw.startswith(b"N"):
            if isinstance(message, query.NetPlayStatus):
                read_queue.put_nowait(_report(b"NST", next(reports)))
            elif isinstance(message, command.NetOperation):
                pressed.set()

    mock_receiver.write = reply
    change = asyncio.create_task(set_shuffle(False))
    try:
        await pressed.wait()
        await _tick(hass, freezer, 2)
        await change
        assert _net_writes(writes) == [
            (b"NST", b"QSTN"),
            (b"NTC", b"RANDOM"),
            (b"NST", b"QSTN"),
        ]
        assert _state(hass).attributes[ATTR_MEDIA_SHUFFLE] is False
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)


async def test_repeat_stops_if_receiver_cycles_without_the_target(
    hass: HomeAssistant, read_queue, writes: list[Instruction], mock_receiver: AsyncMock
) -> None:
    """A service exposing only off and folder cannot be driven into repeat-one."""
    await _play_network(hass, read_queue, transport=b"P--")
    write = mock_receiver.write
    modes = iter([b"PF-", b"P--"])

    async def reply(message: Instruction) -> None:
        await write(message)
        if isinstance(message, command.NetOperation):
            read_queue.put_nowait(_report(b"NST", next(modes)))

    mock_receiver.write = reply
    writes.clear()
    with pytest.raises(HomeAssistantError) as err:
        await _entity(hass).async_set_repeat(RepeatMode.ONE)
    assert err.value.translation_key == "net_control_unconfirmed"
    assert _net_writes(writes) == [(b"NTC", b"REPEAT")] * 2
    assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.OFF


async def test_repeat_refused_when_unsupported(hass: HomeAssistant, read_queue):
    """A service that reports x for repeat gets no repeat control."""
    await _play_network(hass, read_queue)
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_set_repeat(RepeatMode.ALL)
    assert err.value.translation_key == "repeat_unavailable"
    with pytest.raises(ServiceValidationError) as err:
        await _entity(hass).async_set_shuffle(True)
    assert err.value.translation_key == "shuffle_unavailable"


async def test_cover_art_is_restamped_after_it_settles(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, read_queue
) -> None:
    """The art URL changes once, ART_SETTLE_DELAY after the last NJA."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    first = _state(hass).attributes[ATTR_ENTITY_PICTURE]

    # The receiver sends a second NJA about a second later.
    await _tick(hass, freezer, 1)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    await _tick(hass, freezer, ART_SETTLE_DELAY - 1)
    assert _state(hass).attributes[ATTR_ENTITY_PICTURE] == first

    await _tick(hass, freezer, 1)
    assert _state(hass).attributes[ATTR_ENTITY_PICTURE] != first
    assert _entity(hass)._net.art_revision == 1


async def test_invalid_art_does_not_restart_art_timer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, read_queue
) -> None:
    """A malformed NJA cannot delay the valid cover or trigger another revision."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    before = _state(hass).attributes[ATTR_ENTITY_PICTURE]
    await _tick(hass, freezer, 1)
    await _receive(hass, read_queue, _report(b"NJA", b"2-ftp://receiver/art"))
    await _tick(hass, freezer, ART_SETTLE_DELAY - 1)
    after = _state(hass).attributes[ATTR_ENTITY_PICTURE]
    assert after != before
    await _receive(hass, read_queue, _report(b"NJA", b"2-http://[bad"))
    await _tick(hass, freezer, ART_SETTLE_DELAY)
    assert _state(hass).attributes[ATTR_ENTITY_PICTURE] == after


async def test_cover_art_is_proxied_and_repaired(
    hass: HomeAssistant, read_queue, aioclient_mock: AiohttpClientMocker
) -> None:
    """The CGI's leaked header block is stripped and its type declared."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    aioclient_mock.get(
        f"{ART_URL}?rev=0",
        content=b"Content-size: 10\nContent-type: image/jpeg\n\n" + JPEG,
    )

    assert await _entity(hass).async_get_media_image() == (JPEG, "image/jpeg")


@pytest.mark.parametrize("changed", [True, False], ids=["late-cover", "same-album"])
async def test_cover_retry_after_new_revision(hass, read_queue, freezer, changed):
    """Compare repaired image bytes once per revision and bound same-album retries."""
    await _play_network(hass, read_queue)
    art = _report(b"NJA", f"2-{ART_URL}".encode())
    await _receive(hass, read_queue, art)
    entity = _entity(hass)
    old = (JPEG, "image/jpeg")
    new = (JPEG + b"new", "image/jpeg") if changed else old
    with (
        patch("homeassistant.components.onkyo.media_player.ART_RETRY_DELAYS", (0, 0)),
        patch(
            "homeassistant.components.onkyo.media_player.fetch_cover",
            side_effect=[old, old, new, new, new],
        ) as fetch,
    ):
        assert await entity.async_get_media_image() == old
        await _receive(hass, read_queue, _report(b"NTI", b"Next"), art)
        await _tick(hass, freezer, ART_SETTLE_DELAY)
        assert await entity.async_get_media_image() == new
        assert fetch.await_count == (3 if changed else 4)
        # A second viewer of the same revision should never start another retry loop.
        assert await entity.async_get_media_image() == new
        assert fetch.await_count == (4 if changed else 5)


async def test_failed_retries_preserve_cover(hass, read_queue, freezer):
    """A valid image survives two failures, but never an explicit no-art report."""
    await _play_network(hass, read_queue)
    art = _report(b"NJA", f"2-{ART_URL}".encode())
    await _receive(hass, read_queue, art)
    entity = _entity(hass)
    old = (JPEG, "image/jpeg")
    with (
        patch("homeassistant.components.onkyo.media_player.ART_RETRY_DELAYS", (0, 0)),
        patch(
            "homeassistant.components.onkyo.media_player.fetch_cover",
            side_effect=[old, old, (None, None), (None, None), old],
        ) as fetch,
    ):
        assert await entity.async_get_media_image() == old
        await _tick(hass, freezer, ART_SETTLE_DELAY)
        assert await entity.async_get_media_image() == old
        assert fetch.await_count == 4
        await _receive(hass, read_queue, _report(b"NJA", b"n-"))
        assert await entity.async_get_media_image() == (None, None)
        await _receive(hass, read_queue, art)
        await _tick(hass, freezer, ART_SETTLE_DELAY)
        assert await entity.async_get_media_image() == old
        assert fetch.await_count == 5


async def test_skip_during_cover_retry(hass, read_queue, freezer):
    """An intervening skip supersedes the old request even at the same CGI URL."""
    await _play_network(hass, read_queue)
    art = _report(b"NJA", f"2-{ART_URL}".encode())
    await _receive(hass, read_queue, art)
    entity = _entity(hass)
    old = (JPEG, "image/jpeg")

    with (
        patch("homeassistant.components.onkyo.media_player.ART_RETRY_DELAYS", (0, 0)),
        patch(
            "homeassistant.components.onkyo.media_player.fetch_cover", return_value=old
        ) as fetch,
    ):
        assert await entity.async_get_media_image() == old
        await _tick(hass, freezer, ART_SETTLE_DELAY)

        async def fetch_during_skip(*_args):
            if fetch.await_count == 2:
                return old
            await entity.process_net_update(art)
            return JPEG + b"obsolete", "image/jpeg"

        fetch.side_effect = fetch_during_skip
        assert await entity.async_get_media_image() == (None, None)
        assert fetch.await_count == 3
        await _tick(hass, freezer, ART_SETTLE_DELAY)
        latest = (JPEG + b"latest", "image/jpeg")
        fetch.side_effect = [old, latest]
        assert await entity.async_get_media_image() == latest
        assert fetch.await_count == 5


async def test_cover_art_fetch_failure(
    hass: HomeAssistant, read_queue, aioclient_mock: AiohttpClientMocker
) -> None:
    """An unreachable CGI yields no image rather than an error."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    aioclient_mock.get(f"{ART_URL}?rev=0", exc=TimeoutError)

    assert await _entity(hass).async_get_media_image() == (None, None)


@pytest.mark.parametrize(
    ("status_code", "headers", "body"),
    [
        (302, {"Location": "http://other.invalid/cover"}, JPEG),
        (200, {"Content-Type": "image/jpeg"}, b"<html>unavailable</html>"),
        (200, {}, JPEG + bytes(4 * 1024 * 1024)),
    ],
    ids=["redirect", "non-image", "oversize-without-length"],
)
async def test_invalid_cover_then_valid_cover(
    hass, read_queue, aioclient_mock, status_code, headers, body
):
    """A bad cover never prevents a subsequent ordinary JPEG from loading."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    aioclient_mock.get(ART_URL, content=body, headers=headers, status=status_code)
    entity = _entity(hass)
    assert await entity.async_get_media_image() == (None, None)
    aioclient_mock.clear_requests()
    aioclient_mock.get(ART_URL, content=JPEG, headers={"Content-Type": "image/jpeg"})
    assert await entity.async_get_media_image() == (JPEG, "image/jpeg")
    assert _state(hass).state == STATE_PLAYING


async def test_cover_destination(hass, read_queue, aioclient_mock):
    """Only fetch art from the configured receiver or its interviewed address."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", b"2-https://other.invalid/art"))
    assert await _entity(hass).async_get_media_image() == (None, None)
    assert aioclient_mock.call_count == 0


async def test_same_origin_art_redirect(hass, read_queue, aioclient_mock):
    """Receiver firmware may redirect the CGI to its own image file."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    aioclient_mock.get(ART_URL, status=302, headers={"Location": "/current.jpg"})
    aioclient_mock.get("http://192.168.0.101/current.jpg", content=JPEG)
    assert await _entity(hass).async_get_media_image() == (JPEG, "image/jpeg")


async def test_allowlisted_external_art(hass, read_queue, aioclient_mock):
    """An authorized DLNA image directory can supply covers for other receivers."""
    await _play_network(hass, read_queue)
    address = "https://music.invalid/art/cover.jpg"
    hass.config.allowlist_external_urls.add("https://music.invalid/art/")
    await _receive(hass, read_queue, _report(b"NJA", f"2-{address}".encode()))
    aioclient_mock.get(address, content=JPEG)
    assert await _entity(hass).async_get_media_image() == (JPEG, "image/jpeg")
    aioclient_mock.clear_requests()
    aioclient_mock.get(address, status=302, headers={"Location": "/private/file"})
    assert await _entity(hass).async_get_media_image() == (None, None)
    assert aioclient_mock.call_count == 1


async def test_no_image_report_clears_previous_track_art(
    hass, read_queue, aioclient_mock
):
    """A track without jacket art must drop the previous cover immediately."""
    await _play_network(hass, read_queue)
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    assert ATTR_ENTITY_PICTURE in _state(hass).attributes
    await _receive(hass, read_queue, _report(b"NJA", b"n-"))
    assert ATTR_ENTITY_PICTURE not in _state(hass).attributes
    assert await _entity(hass).async_get_media_image() == (None, None)
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize("source", ["27", "2B"])
async def test_music_server_requires_independent_mode_evidence(
    hass: HomeAssistant, read_queue, writes: list[Instruction], source: str
) -> None:
    """A single Music Server URL reports both modes off even when keys do nothing."""
    entity = _entity(hass)
    await _receive(hass, read_queue, _input_source(source), _report(b"NST", b"P--1"))
    modes = MediaPlayerEntityFeature.REPEAT_SET | MediaPlayerEntityFeature.SHUFFLE_SET
    for service_known in (False, True):
        if service_known:
            await _receive(hass, read_queue, _report(b"NMS", b"xxxxxS100"))
        state = _state(hass)
        assert not state.attributes[ATTR_SUPPORTED_FEATURES] & modes
        assert {ATTR_MEDIA_REPEAT, ATTR_MEDIA_SHUFFLE}.isdisjoint(state.attributes)
        writes.clear()
        with pytest.raises(ServiceValidationError):
            await entity.async_set_repeat(RepeatMode.ALL)
        with pytest.raises(ServiceValidationError):
            await entity.async_set_shuffle(True)
        assert _net_writes(writes) == []
    assert _state(hass).state == STATE_PLAYING
    assert (
        _state(hass).attributes[ATTR_SUPPORTED_FEATURES] & MediaPlayerEntityFeature.SEEK
    )

    await _receive(hass, read_queue, _report(b"NST", b"PR-1"), _report(b"NST", b"P--1"))
    assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.OFF
    assert ATTR_MEDIA_SHUFFLE not in _state(hass).attributes
    await _receive(hass, read_queue, _report(b"NST", b"PxS1"), _report(b"NST", b"P--1"))
    assert ATTR_MEDIA_REPEAT not in _state(hass).attributes
    assert _state(hass).attributes[ATTR_MEDIA_SHUFFLE] is False

    await _receive(
        hass,
        read_queue,
        _power(status.Power.Param.STANDBY),
        _power(status.Power.Param.ON),
        _report(b"NMS", b"xxxxxS100"),
        _report(b"NST", b"P--1"),
    )
    assert not _state(hass).attributes[ATTR_SUPPORTED_FEATURES] & modes


async def test_unidentified_usb_keeps_off_modes(
    hass: HomeAssistant, read_queue
) -> None:
    """An attached USB device need not report a NET service ID to offer its modes."""
    await _receive(hass, read_queue, _input_source("29"), _report(b"NST", b"P--1"))
    assert _state(hass).attributes[ATTR_MEDIA_REPEAT] == RepeatMode.OFF
    assert _state(hass).attributes[ATTR_MEDIA_SHUFFLE] is False


@pytest.mark.parametrize("reconnect", [True, False])
async def test_cast_delegates_playback_until_service_changes(
    hass: HomeAssistant, read_queue, writes: list[Instruction], reconnect: bool
) -> None:
    """Cast owns its transport even if the receiver reports stopped or stale music."""
    await _play_network(hass, read_queue, transport=b"PRS1")
    await _receive(hass, read_queue, _report(b"NJA", f"2-{ART_URL}".encode()))
    if reconnect:
        await _receive(hass, read_queue, DISCONNECT)
        await _receive(
            hass,
            read_queue,
            _report(b"NMS", b"xxxxxx140"),  # Receiver has not confirmed the input yet.
            _input_source("2B"),
            _report(b"NST", b"Sxx1"),
            _report(b"NTI", b"Old native track"),
        )
    await _receive(
        hass, read_queue, _report(b"NMS", b"xxxxxx140"), _report(b"NST", b"Sxx1")
    )
    assert _state(hass).state == STATE_ON
    await _receive(
        hass,
        read_queue,
        _report(b"NST", b"PRS1"),
        _report(b"NTI", b"Stale"),
        _report(b"NTM", b"00:01:00/00:02:00"),
        _report(b"NJA", f"2-{ART_URL}".encode()),
    )
    state = _state(hass)
    assert state.state == STATE_ON
    assert state.attributes["net_service_id"] == "40"
    assert {
        ATTR_MEDIA_TITLE,
        ATTR_MEDIA_POSITION,
        ATTR_MEDIA_DURATION,
        ATTR_MEDIA_CONTENT_TYPE,
        ATTR_MEDIA_REPEAT,
        ATTR_MEDIA_SHUFFLE,
        ATTR_ENTITY_PICTURE,
    }.isdisjoint(state.attributes)
    features = MediaPlayerEntityFeature(state.attributes[ATTR_SUPPORTED_FEATURES])
    assert not features & (
        SUPPORTED_FEATURES_TRANSPORT
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.REPEAT_SET
        | MediaPlayerEntityFeature.SHUFFLE_SET
    )
    assert MediaPlayerEntityFeature.VOLUME_SET in features
    entity = _entity(hass)
    assert await entity.async_get_media_image() == (None, None)
    writes.clear()
    for action, args in (
        (entity.async_media_play, ()),
        (entity.async_media_seek, (6,)),
        (entity.async_set_repeat, (RepeatMode.ALL,)),
        (entity.async_set_shuffle, (True,)),
    ):
        with pytest.raises(ServiceValidationError):
            await action(*args)
    assert _net_writes(writes) == []
    # Early replies for the next service can arrive before its NMS.
    await _receive(
        hass,
        read_queue,
        _report(b"NST", b"P--1"),
        _report(b"NTI", b"New title"),
        _report(b"NMS", b"xxxxxS100"),
        _report(b"NMS", b"xxxxxS100"),
    )
    assert _state(hass).state == STATE_ON
    assert ATTR_MEDIA_TITLE not in _state(hass).attributes
    assert _net_writes(writes).count((b"NST", b"QSTN")) == 1
    assert _net_writes(writes).count((b"NTI", b"QSTN")) == 1
    await _receive(
        hass, read_queue, _report(b"NST", b"P--1"), _report(b"NTI", b"New title")
    )
    assert _state(hass).state == STATE_PLAYING
    assert _state(hass).attributes[ATTR_MEDIA_TITLE] == "New title"


@pytest.mark.parametrize("setting", ["repeat", "shuffle"])
async def test_toggle_cannot_cross_loss_and_recovery_of_its_capability(
    hass: HomeAssistant, read_queue, writes: list[Instruction], setting: str
) -> None:
    """An intervening unsupported NST retires both outstanding and queued keys."""
    await _play_network(hass, read_queue, transport=b"PRS1")
    entity = _entity(hass)
    if setting == "repeat":
        change, target, recover = entity.async_set_repeat, RepeatMode.ONE, b"P1S1"
    else:
        change, target, recover = entity.async_set_shuffle, False, b"PR-1"
    writes.clear()
    requests = [asyncio.create_task(change(target)) for _ in range(2)]
    try:
        await asyncio.sleep(0)
        # Both replies are already in the socket buffer when the caller wakes.
        await entity.process_net_update(_report(b"NST", b"Pxx1"))
        await entity.process_net_update(_report(b"NST", recover))
        results = await asyncio.gather(*requests, return_exceptions=True)
        assert all(isinstance(result, HomeAssistantError) for result in results)
        assert len(_net_writes(writes)) == 1
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
