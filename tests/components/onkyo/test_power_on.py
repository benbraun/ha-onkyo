"""Tests for the fork's confirmed power-on and TCP keepalive (receiver.py)."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.onkyo._vendor.aioonkyo import (
    Code,
    Instruction,
    Kind,
    Zone,
    command,
    status,
)
from custom_components.onkyo._vendor.aioonkyo.protocol import OnkyoConnectionError
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.components.onkyo.media_player import (
    QUERY_AV_INFO_DELAY,
    QUERY_STATE_DELAY,
)
from homeassistant.components.onkyo.receiver import (
    POWER_ON_RETRY_INTERVAL,
    POWER_ON_TIMEOUT,
    ReceiverManager,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import DISCONNECT, setup_integration

ENTITY_ID = "media_player.tx_nr7100"
ON = command.Power(Zone.MAIN, command.Power.Param.ON)


def _power_status(zone: Zone, param: status.Power.Param) -> status.Power:
    return status.Power(Code.from_kind_zone(Kind.POWER, zone), None, param)


@pytest.fixture(autouse=True)
async def auto_setup_integration(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_config_entry: MockConfigEntry,
    mock_receiver: AsyncMock,
    writes: list[Instruction],
) -> AsyncGenerator[None]:
    """Set up the integration with the media player only."""
    with patch("homeassistant.components.onkyo.PLATFORMS", [Platform.MEDIA_PLAYER]):
        await setup_integration(hass, mock_config_entry)
        await _tick(hass, freezer, max(QUERY_STATE_DELAY, QUERY_AV_INFO_DELAY))
        writes.clear()
        yield


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _start(hass: HomeAssistant, service: str) -> asyncio.Task[None]:
    """Start a blocking media player action without waiting for it."""
    return asyncio.create_task(
        hass.services.async_call(
            MEDIA_PLAYER_DOMAIN, service, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    )


async def _settle() -> None:
    """Let a pending power-on run.

    Not hass.async_block_till_done(): that also waits for the blocking
    service call, which with frozen time never finishes on its own.
    """
    for _ in range(10):
        await asyncio.sleep(0)


async def _advance(freezer: FrozenDateTimeFactory, hass: HomeAssistant, seconds: float):
    """Move frozen time on and fire what is due, without blocking."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await _settle()


def _manager(mock_config_entry: MockConfigEntry) -> ReceiverManager:
    return mock_config_entry.runtime_data.manager


def _on_writes(writes: list[Instruction]) -> list[Instruction]:
    return [w for w in writes if w == ON]


async def test_lost_first_power_on_is_retried_after_reconnect(
    hass: HomeAssistant,
    mock_receiver: AsyncMock,
    read_queue: asyncio.Queue,
    writes: list[Instruction],
    mock_config_entry: MockConfigEntry,
) -> None:
    """One turn_on survives the receiver resetting the connection on it."""

    async def write(message: Instruction) -> None:
        writes.append(message)
        if message != ON:
            return
        if len(_on_writes(writes)) == 1:
            read_queue.put_nowait(DISCONNECT)  # the receiver reset the socket
        else:
            read_queue.put_nowait(_power_status(Zone.MAIN, status.Power.Param.ON))

    mock_receiver.write = write
    await _start(hass, SERVICE_TURN_ON)

    assert len(_on_writes(writes)) == 2
    assert _manager(mock_config_entry).connected
    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert not _manager(mock_config_entry)._power_wakes


@pytest.mark.parametrize("error", [OnkyoConnectionError, RuntimeError])
async def test_connection_error_on_write_is_retried(
    error: type[Exception],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_receiver: AsyncMock,
    read_queue: asyncio.Queue,
    writes: list[Instruction],
) -> None:
    """A failed drain or an already-closed writer can still confirm power-on."""

    async def write(message: Instruction) -> None:
        writes.append(message)
        if message == ON and len(_on_writes(writes)) == 1:
            raise error("stale connection")
        if message == ON:
            read_queue.put_nowait(_power_status(Zone.MAIN, status.Power.Param.ON))

    mock_receiver.write = write
    task = _start(hass, SERVICE_TURN_ON)
    await _settle()
    await _advance(freezer, hass, POWER_ON_RETRY_INTERVAL)
    await task
    assert len(_on_writes(writes)) == 2


async def test_unconfirmed_power_on_times_out(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_receiver: AsyncMock,
    read_queue: asyncio.Queue,
    writes: list[Instruction],
    mock_config_entry: MockConfigEntry,
) -> None:
    """A receiver that never confirms gets a few retries, then an error."""

    async def write(message: Instruction) -> None:
        writes.append(message)
        # Another zone powering on does not confirm the main zone.
        if message == ON:
            read_queue.put_nowait(_power_status(Zone.ZONE2, status.Power.Param.ON))

    mock_receiver.write = write
    task = _start(hass, SERVICE_TURN_ON)
    await _settle()
    for _ in range(int(POWER_ON_TIMEOUT / POWER_ON_RETRY_INTERVAL)):
        await _advance(freezer, hass, POWER_ON_RETRY_INTERVAL)

    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "power_on_timeout"
    assert len(_on_writes(writes)) == POWER_ON_TIMEOUT // POWER_ON_RETRY_INTERVAL
    assert not _manager(mock_config_entry)._power_wakes


async def test_turn_off_supersedes_pending_power_on(
    hass: HomeAssistant,
    mock_receiver: AsyncMock,
    writes: list[Instruction],
) -> None:
    """A newer power request stops the retries at once, and is sent once."""

    async def write(message: Instruction) -> None:
        writes.append(message)

    mock_receiver.write = write
    turn_on = _start(hass, SERVICE_TURN_ON)
    await _settle()
    await _start(hass, SERVICE_TURN_OFF)

    with pytest.raises(HomeAssistantError) as err:
        await turn_on
    assert err.value.translation_key == "power_on_superseded"
    power = [w for w in writes if isinstance(w, command.Power)]
    assert power == [ON, command.Power(Zone.MAIN, command.Power.Param.STANDBY)]


async def test_unload_stops_pending_power_on(
    hass: HomeAssistant,
    mock_receiver: AsyncMock,
    writes: list[Instruction],
    mock_config_entry: MockConfigEntry,
) -> None:
    """Unloading ends a pending power-on without waiting for a retry."""

    async def write(message: Instruction) -> None:
        writes.append(message)

    mock_receiver.write = write
    turn_on = _start(hass, SERVICE_TURN_ON)
    await _settle()
    _manager(mock_config_entry).start_unloading()

    with pytest.raises(HomeAssistantError) as err:
        await turn_on
    assert err.value.translation_key == "unloading"
    assert len(_on_writes(writes)) == 1


async def test_keepalive_is_skipped_without_a_socket(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The mocked receiver has no stream writer, so keepalive warns and moves on."""
    assert any(
        "Cannot reach the aioonkyo socket" in record.getMessage()
        for record in caplog.get_records("setup")
    )
    assert _manager(mock_config_entry).connected
