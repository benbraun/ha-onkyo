"""Exercise the receiver browser and URL playback through the HA player."""

import asyncio

import pytest

from custom_components.onkyo._vendor.aioonkyo import Code, Zone, command, status
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.exceptions import HomeAssistantError

from . import receive_messages, setup_integration
from .test_dlna import CONTROL, DESC, descriptor
from .test_profile import PROFILE


@pytest.fixture
async def player(hass, mock_config_entry, mock_receiver, read_queue):
    from custom_components.onkyo.media_player import DATA_MP_ENTITIES

    await setup_integration(hass, mock_config_entry)
    await receive_messages(read_queue, status.Raw(b"NRI", PROFILE))
    return hass.data[DATA_MP_ENTITIES][mock_config_entry.entry_id][Zone.MAIN]


async def test_browse_services_and_presets(player, read_queue, writes):
    assert player.supported_features & MediaPlayerEntityFeature.BROWSE_MEDIA
    writes.clear()
    root = await player.async_browse_media()
    assert [child.title for child in root.children] == [
        "Music Server",
        "Spotify",
        "Play Queue",
        "Radio presets",
    ]
    radio = root.children[-1]
    stations = await player.async_browse_media(
        radio.media_content_type, radio.media_content_id
    )
    assert [s.title for s in stations.children] == ["Jazz"]
    assert not writes
    await player.async_play_media(
        stations.children[0].media_content_type, stations.children[0].media_content_id
    )
    assert writes == [command.TunerPreset(Zone.MAIN, 10)]


async def test_service_selection_from_tuner(player, read_queue, writes):
    writes.clear()
    task = asyncio.create_task(player.async_play_media("onkyo_net", "service/0A"))
    await asyncio.sleep(0)
    assert writes[-1].raw == b"SLI2B"
    await receive_messages(read_queue, status.InputSource.parse(Code.SLI, b"2B"))
    await asyncio.sleep(0)
    assert writes[-1].raw == b"NSV0A0"
    await receive_messages(read_queue, status.NetMenu.parse(Code.NMS, b"xxxxxx10a"))
    await task


async def test_url_only_plays_after_confirmed_service(
    player, read_queue, writes, aioclient_mock
):
    await receive_messages(
        read_queue,
        status.InputSource.parse(Code.SLI, b"2B"),
        status.NetMenu.parse(Code.NMS, b"xxxxxx10a"),
    )
    aioclient_mock.get(DESC, content=descriptor("/Control/oap/AVTransport"))
    aioclient_mock.post(CONTROL, content=b"<response/>")
    writes.clear()
    task = asyncio.create_task(
        player.async_play_media("music", "https://media.example/test.mp3")
    )
    for _ in range(30):
        await asyncio.sleep(0)
        if any(w.raw == b"NSV000" for w in writes):
            break
    assert any(w.raw == b"NSV000" for w in writes)
    assert len(aioclient_mock.mock_calls) == 1
    await receive_messages(read_queue, status.NetMenu.parse(Code.NMS, b"xxxxxS200"))
    await task
    assert [call[0] for call in aioclient_mock.mock_calls] == ["GET", "POST", "POST"]
    with pytest.raises(HomeAssistantError):
        await player.async_play_media("url", "file:///etc/hosts")


async def test_standby_cancels_source_confirmation(player, read_queue, writes):
    """Going into standby while selecting NET must not dispatch a service choice."""
    writes.clear()
    task = asyncio.create_task(player.async_play_media("onkyo_net", "service/00"))
    await asyncio.sleep(0)
    assert [item.raw for item in writes] == [b"SLI2B"]
    await receive_messages(read_queue, status.Power.parse(Code.PWR, b"00"))
    with pytest.raises(HomeAssistantError):
        await task
    assert b"NSV000" not in [item.raw for item in writes]


async def test_switch_during_descriptor_fetch_aborts_url(
    player, read_queue, writes, monkeypatch
):
    """A pending URL load must not switch back after someone selects TV."""
    from unittest.mock import AsyncMock

    from custom_components.onkyo.dlna import ReceiverRenderer

    await receive_messages(read_queue, status.InputSource.parse(Code.SLI, b"2B"))
    started, finish = asyncio.Event(), asyncio.Event()

    async def discover(*args):
        started.set()
        await finish.wait()
        return AsyncMock()

    monkeypatch.setattr(ReceiverRenderer, "discover", discover)
    task = asyncio.create_task(
        player.async_play_media("url", "https://media.example/song.mp3")
    )
    await started.wait()
    await receive_messages(read_queue, status.InputSource.parse(Code.SLI, b"12"))
    writes.clear()
    finish.set()
    with pytest.raises(HomeAssistantError):
        await task
    assert not writes


async def test_enqueue_never_replaces_playback(player, writes):
    writes.clear()
    with pytest.raises(HomeAssistantError):
        await player.async_play_media("onkyo_preset", "10", enqueue="next")
    assert not writes
