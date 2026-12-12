"""Test main-zone tone discovery, control and receiver feedback."""

import pytest

from custom_components.onkyo._vendor.aioonkyo import Code, Kind, Zone, query, status
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component

from . import DISCONNECT, receive_messages, setup_integration

BASS = "number.tx_nr7100_bass"
TREBLE = "number.tx_nr7100_treble"
NEUTRAL = status.Tone.parse(Code.TFR, b"B00T00")
UNSUPPORTED = status.NotAvailable(Code.TFR, b"N/A", Kind.TONE)


@pytest.mark.usefixtures("mock_receiver")
async def test_discover_main_zone_tone(hass, mock_config_entry, read_queue, writes):
    """Only a valid main-zone report establishes support for both controls."""
    await setup_integration(hass, mock_config_entry)
    assert query.Tone(Zone.MAIN) in writes
    await receive_messages(
        read_queue, UNSUPPORTED, status.Tone.parse(Code.ZTN, b"B+4T-2")
    )
    await hass.async_block_till_done()
    assert hass.states.async_entity_ids("number") == []

    await receive_messages(read_queue, NEUTRAL)
    await hass.async_block_till_done()
    assert set(hass.states.async_entity_ids("number")) == {BASS, TREBLE}
    for entity_id in (BASS, TREBLE):
        state = hass.states.get(entity_id)
        assert float(state.state) == 0
        assert (
            state.attributes["min"],
            state.attributes["max"],
            state.attributes["step"],
        ) == (-10, 10, 1)
        assert state.attributes["unit_of_measurement"] == "dB"

    await receive_messages(read_queue, status.Tone.parse(Code.ZTN, b"B+4T-2"))
    assert (
        float(hass.states.get(BASS).state) == float(hass.states.get(TREBLE).state) == 0
    )


@pytest.mark.usefixtures("mock_receiver")
async def test_set_tone(hass, mock_config_entry, read_queue, writes):
    """Each slider changes just its own band and waits for receiver feedback."""
    read_queue.put_nowait(NEUTRAL)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(BASS) is not None
    writes.clear()
    for entity_id, value in [(BASS, -10), (TREBLE, 10)]:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": value},
            blocking=True,
        )
        assert float(hass.states.get(entity_id).state) == 0
    assert [w.raw for w in writes if w.raw != b"TFRQSTN"] == [b"TFRB-A", b"TFRT+A"]
    await receive_messages(read_queue, status.Tone.parse(Code.TFR, b"B-AT+A"))
    assert float(hass.states.get(BASS).state) == -10
    assert float(hass.states.get(TREBLE).state) == 10
    writes.clear()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": BASS, "value": 0.5}, blocking=True
        )
    assert not writes


@pytest.mark.usefixtures("mock_receiver")
async def test_tone_availability(hass, mock_config_entry, read_queue, writes):
    """Standby, unavailable replies and disconnects invalidate tone controls."""
    read_queue.put_nowait(NEUTRAL)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(BASS) is not None
    standby = status.Power.parse(Code.PWR, b"00")
    on = status.Power.parse(Code.PWR, b"01")
    await receive_messages(read_queue, standby, NEUTRAL)
    assert hass.states.get(BASS).state == "unavailable"
    writes.clear()
    await receive_messages(read_queue, on)
    assert query.Tone(Zone.MAIN) in writes
    assert hass.states.get(BASS).state == "unavailable"
    await receive_messages(read_queue, NEUTRAL, UNSUPPORTED)
    assert hass.states.get(TREBLE).state == "unavailable"
    await receive_messages(read_queue, NEUTRAL)
    assert float(hass.states.get(TREBLE).state) == 0

    await receive_messages(read_queue, DISCONNECT)
    assert hass.states.get(BASS).state == "unavailable"
    await receive_messages(read_queue, on, status.Tone.parse(Code.TFR, b"B-2T+3"))
    assert float(hass.states.get(BASS).state) == -2
    assert float(hass.states.get(TREBLE).state) == 3


@pytest.mark.usefixtures("mock_receiver")
async def test_tone_refresh(hass, mock_config_entry, read_queue, writes):
    """Refresh both bands on demand and when a listening mode changes tone availability."""
    read_queue.put_nowait(NEUTRAL)
    await setup_integration(hass, mock_config_entry)
    writes.clear()
    await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": BASS}, blocking=True
    )
    assert query.Tone(Zone.MAIN) in writes
    await receive_messages(read_queue, UNSUPPORTED)
    writes.clear()
    await receive_messages(read_queue, status.ListeningMode.parse(Code.LMD, b"00"))
    assert query.Tone(Zone.MAIN) in writes
    await receive_messages(read_queue, NEUTRAL)
    assert float(hass.states.get(BASS).state) == 0
