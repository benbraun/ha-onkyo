"""Exercise the fork's reduced volume limit through Home Assistant services."""

import asyncio

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.onkyo._vendor.aioonkyo import (
    Code,
    Instruction,
    Kind,
    Zone,
    command,
    query,
    status,
)
from homeassistant.components.media_player import ATTR_MEDIA_VOLUME_LEVEL
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_VOLUME_DOWN,
    SERVICE_VOLUME_SET,
    SERVICE_VOLUME_UP,
)
from homeassistant.core import HomeAssistant

from . import DISCONNECT, receive_messages

ENTITY_ID = "media_player.tx_nr7100"


@pytest.fixture(autouse=True)
async def setup_capped_receiver(
    hass, mock_config_entry: MockConfigEntry, mock_receiver, request
):
    """Use an 80-step receiver with a configurable cap (42% gives 33.6)."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={
            **mock_config_entry.options,
            "max_volume": getattr(request, "param", 42),
        },
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def _call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call(
        "media_player", service, {ATTR_ENTITY_ID: ENTITY_ID, **data}, blocking=True
    )


def _volume_writes(writes: list[Instruction]):
    return [message.param for message in writes if isinstance(message, command.Volume)]


def _report(value: int) -> status.Volume:
    return status.Volume(Code.from_kind_zone(Kind.VOLUME, Zone.MAIN), None, value)


async def test_rapid_steps_cannot_exceed_fractional_ceiling(hass, read_queue, writes):
    """Delayed status replies cannot turn repeated increases into unbounded UPs."""
    await receive_messages(read_queue, _report(32))
    await asyncio.gather(*(_call(hass, SERVICE_VOLUME_UP) for _ in range(4)))
    sent = _volume_writes(writes)
    assert sent and all(target == 33 for target in sent)

    await receive_messages(read_queue, _report(33))
    assert hass.states.get(ENTITY_ID).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 1.0
    writes.clear()
    await _call(hass, SERVICE_VOLUME_UP)
    assert not _volume_writes(writes)

    await _call(hass, SERVICE_VOLUME_SET, **{ATTR_MEDIA_VOLUME_LEVEL: 1.0})
    assert _volume_writes(writes) == [33]


async def test_receiver_volume_above_cap_can_be_lowered(hass, read_queue, writes):
    """Leave changes by the remote alone, including an above-limit volume."""
    await receive_messages(read_queue, _report(45))
    await _call(hass, SERVICE_VOLUME_UP)
    assert not _volume_writes(writes)
    await _call(hass, SERVICE_VOLUME_DOWN)
    assert _volume_writes(writes) == [command.Volume.Param.DOWN]

    await receive_messages(read_queue, _report(6))
    await _call(hass, SERVICE_VOLUME_UP)
    assert _volume_writes(writes)[-1] == 7


async def test_capped_step_waits_for_known_volume(hass, read_queue, writes):
    """Startup, N/A and standby must not base a step on an obsolete volume."""
    writes.clear()
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes == [query.Volume(Zone.MAIN)]
    for unavailable in (
        status.NotAvailable(
            Code.from_kind_zone(Kind.VOLUME, Zone.MAIN), None, Kind.VOLUME
        ),
        status.Power(
            Code.from_kind_zone(Kind.POWER, Zone.MAIN), None, status.Power.Param.STANDBY
        ),
    ):
        await receive_messages(read_queue, _report(20), unavailable)
        writes.clear()
        await _call(hass, SERVICE_VOLUME_UP)
        assert writes == [query.Volume(Zone.MAIN)]


async def test_reconnect_waits_for_new_volume(hass, read_queue, writes, monkeypatch):
    """A prior session's level cannot provide the baseline for a capped step."""
    monkeypatch.setattr("custom_components.onkyo.receiver.MIN_SESSION_INTERVAL", 0)
    await receive_messages(read_queue, _report(12), DISCONNECT)
    await receive_messages(
        read_queue,
        status.Power(
            Code.from_kind_zone(Kind.POWER, Zone.MAIN), None, status.Power.Param.ON
        ),
    )
    writes.clear()
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes == [query.Volume(Zone.MAIN)]

    await receive_messages(read_queue, _report(4))
    await _call(hass, SERVICE_VOLUME_UP)
    assert _volume_writes(writes) == [5]


@pytest.mark.parametrize("setup_capped_receiver", [1], indirect=True)
async def test_limit_below_one_physical_step(hass, read_queue, writes):
    """Silence is the sole attainable level when even one step exceeds the limit."""
    await receive_messages(read_queue, _report(0))
    assert hass.states.get(ENTITY_ID).attributes[ATTR_MEDIA_VOLUME_LEVEL] == 0
    await _call(hass, SERVICE_VOLUME_UP)
    assert not _volume_writes(writes)
    await _call(hass, SERVICE_VOLUME_SET, **{ATTR_MEDIA_VOLUME_LEVEL: 1.0})
    assert _volume_writes(writes) == [0]


async def test_rapid_steps_reconcile_old_ack_and_remote_volume(
    hass, read_queue, writes
):
    """Four presses below the cap advance four steps before any replies arrive."""
    await receive_messages(read_queue, _report(5))
    await asyncio.gather(*(_call(hass, SERVICE_VOLUME_UP) for _ in range(4)))
    assert _volume_writes(writes) == [6, 7, 8, 9]

    await receive_messages(read_queue, _report(6))
    await _call(hass, SERVICE_VOLUME_UP)
    assert _volume_writes(writes)[-1] == 10

    await receive_messages(read_queue, _report(3))
    await _call(hass, SERVICE_VOLUME_UP)
    assert _volume_writes(writes)[-1] == 4


async def test_slider_and_relative_down_interrupt_steps(hass, read_queue, writes):
    """Use the slider target, then await the receiver's native DOWN result."""
    await receive_messages(read_queue, _report(5))
    await _call(hass, SERVICE_VOLUME_UP)
    await _call(hass, SERVICE_VOLUME_SET, **{ATTR_MEDIA_VOLUME_LEVEL: 0.5})
    await receive_messages(read_queue, _report(6))
    await _call(hass, SERVICE_VOLUME_UP)
    await _call(hass, SERVICE_VOLUME_DOWN)
    assert _volume_writes(writes) == [6, 16, 17, command.Volume.Param.DOWN]
    await receive_messages(read_queue, _report(16), _report(17))
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes[-1] == query.Volume(Zone.MAIN)
    await receive_messages(read_queue, _report(16))
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes[-1] == command.Volume(Zone.MAIN, 17)


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_failed_write_requires_new_volume(
    hass, read_queue, writes, mock_receiver, monkeypatch, failure
):
    """An uncertain volume write and its predecessors cannot be replayed."""
    await receive_messages(read_queue, _report(5))
    await _call(hass, SERVICE_VOLUME_UP)

    async def fail(message):
        raise failure("uncertain write")

    with monkeypatch.context() as patch:
        patch.setattr(mock_receiver, "write", fail)
        with pytest.raises(failure):
            await _call(hass, SERVICE_VOLUME_UP)
    await receive_messages(read_queue, _report(6))
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes[-1] == query.Volume(Zone.MAIN)
    await receive_messages(read_queue, _report(6))
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes[-1] == command.Volume(Zone.MAIN, 7)


async def test_unacknowledged_burst_expires(hass, read_queue, writes, monkeypatch):
    """A later press refreshes the physical volume if a prior burst went silent."""
    now = 100.0
    monkeypatch.setattr("custom_components.onkyo.volume.monotonic", lambda: now)
    await receive_messages(read_queue, _report(5))
    await _call(hass, SERVICE_VOLUME_UP)
    now += 30
    await _call(hass, SERVICE_VOLUME_UP)
    assert writes[-1] == query.Volume(Zone.MAIN)
    await receive_messages(read_queue, _report(5))
    await _call(hass, SERVICE_VOLUME_UP)
    assert _volume_writes(writes) == [6, 6]


@pytest.mark.parametrize("setup_capped_receiver", [42, 100], indirect=True)
async def test_volume_write_restores_reported_mute(hass, read_queue, writes):
    """The amplifier unmutes on MVL, even when setting a quieter level."""
    await receive_messages(read_queue, status.Muting.parse(Code.AMT, b"01"))
    writes.clear()
    await _call(hass, SERVICE_VOLUME_SET, **{ATTR_MEDIA_VOLUME_LEVEL: 0.2})
    assert isinstance(writes[0], command.Volume)
    assert writes[1:] == [command.Muting(Zone.MAIN, command.Muting.Param.ON)]
    await receive_messages(read_queue, status.Muting.parse(Code.AMT, b"00"))
    writes.clear()
    await _call(hass, SERVICE_VOLUME_DOWN)
    assert len(writes) == 1
