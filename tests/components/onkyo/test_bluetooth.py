"""Receiver Bluetooth settings through the Home Assistant switch platform."""

from datetime import timedelta

import pytest
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.onkyo._vendor.aioonkyo import Code, Kind, Zone, status
from homeassistant.setup import async_setup_component

from . import DISCONNECT, setup_integration
from .test_amp_settings import entity_id, push

pytestmark = pytest.mark.usefixtures("mock_receiver")

ENABLED = "bluetooth_receiver"
INPUT = "bluetooth_auto_input_change"
RECONNECT = "bluetooth_auto_reconnect"
FIELDS = [(ENABLED, b"BR"), (INPUT, b"DC"), (RECONNECT, b"AR")]
REPORT = b"CBR001DC001AR001BT000UA000LL000OL001"


async def test_settings_feedback(hass, mock_config_entry, read_queue, writes):
    """Discover from a full reply, change one field, then read all settings back."""
    await setup_integration(hass, mock_config_entry)
    assert sum(w.raw == b"sBTCQSTN" for w in writes) == 1
    await push(hass, read_queue, status.Raw(b"sBT", b"CBR001"))
    assert entity_id(hass, "switch", ENABLED) is None
    await push(hass, read_queue, status.Raw(b"sBT", REPORT + b"\x1a\r\n"))
    for name, field in FIELDS:
        eid = entity_id(hass, "switch", name)
        assert hass.states.get(eid).state == "on"
        for action, wire, expected in [
            ("turn_off", b"000", "off"),
            ("turn_on", b"001", "on"),
        ]:
            writes.clear()
            await hass.services.async_call(
                "switch", action, {"entity_id": eid}, blocking=True
            )
            assert [w.raw for w in writes] == [b"sBTC" + field + wire, b"sBTCQSTN"]
            assert hass.states.get(eid).state != expected
            await push(
                hass,
                read_queue,
                status.Raw(b"sBT", REPORT.replace(field + b"001", field + wire)),
            )
            assert hass.states.get(eid).state == expected


async def test_receiver_off_and_stale_feedback(
    hass, mock_config_entry, read_queue, writes
):
    """Power, invalid feedback and reconnect cannot leave editable stale preferences."""
    await setup_integration(hass, mock_config_entry)
    await push(hass, read_queue, status.Raw(b"sBT", REPORT.replace(b"BR001", b"BR000")))
    master, auto_input, reconnect = (
        entity_id(hass, "switch", name) for name, _ in FIELDS
    )
    assert hass.states.get(master).state == "off"
    assert all(
        hass.states.get(e).state == "unavailable" for e in [auto_input, reconnect]
    )
    await push(hass, read_queue, status.Raw(b"sBT", b"CAR000BR001DC001"))
    assert hass.states.get(reconnect).state == "off"
    await push(hass, read_queue, status.Raw(b"sBT", b"N/A"))
    assert all(
        hass.states.get(e).state == "unavailable"
        for e in [master, auto_input, reconnect]
    )
    await push(hass, read_queue, status.Raw(b"sBT", REPORT))
    power = Code.from_kind_zone(Kind.POWER, Zone.MAIN)
    await push(
        hass,
        read_queue,
        status.Power(power, None, status.Power.Param.STANDBY),
        status.Raw(b"sBT", REPORT),
    )
    assert hass.states.get(master).state == "unavailable"
    writes.clear()
    await push(hass, read_queue, status.Power(power, None, status.Power.Param.ON))
    assert [w.raw for w in writes].count(b"sBTCQSTN") == 1
    assert hass.states.get(master).state == "unavailable"
    await push(hass, read_queue, status.Raw(b"sBT", REPORT), DISCONNECT)
    assert hass.states.get(master).state == "unavailable"


async def test_late_discovery_refresh_and_timeout(
    hass, mock_config_entry, read_queue, writes, freezer
):
    """Retry discovery once, refresh on demand or by timer, and expire unanswered reads."""
    await setup_integration(hass, mock_config_entry)

    assert await async_setup_component(hass, "homeassistant", {})

    async def advance(seconds):
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    writes.clear()
    await advance(6)
    assert [w.raw for w in writes].count(b"sBTCQSTN") == 1
    writes.clear()
    await advance(65)
    assert b"sBTCQSTN" not in [w.raw for w in writes]
    await push(hass, read_queue, status.Raw(b"sBT", REPORT))
    eid = entity_id(hass, "switch", ENABLED)
    writes.clear()
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": eid}, blocking=True
    )
    assert [w.raw for w in writes] == [b"sBTCQSTN"]
    await push(
        hass,
        read_queue,
        status.Raw(b"sBT", b"CBR001"),
        status.Raw(b"sBT", b"CBR000DC001BR001AR001"),
    )
    await advance(6)
    assert hass.states.get(eid).state == "unavailable"
    writes.clear()
    await advance(65)
    assert [w.raw for w in writes].count(b"sBTCQSTN") == 1
    await push(hass, read_queue, status.Raw(b"sBT", REPORT))
    assert hass.states.get(eid).state == "on"
