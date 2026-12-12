"""Test profile-gated amplifier settings on the manager's shared connection."""

import pytest

from custom_components.onkyo._vendor.aioonkyo import Code, Zone, query, status
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from . import DISCONNECT, RECEIVER_INFO, receive_messages, setup_integration

pytestmark = pytest.mark.usefixtures("mock_receiver")

PROFILE = status.Raw(
    b"NRI",
    b'<response status="ok"><device id="1"><controllist>'
    b'<control id="Vocal/Dialog" value="1" min="0" max="5" step="1"/>'
    b'<control id="Center Level" value="1" zone="1" min="-12" max="12" step="0"/>'
    b'<control id="Subwoofer Level" value="1" zone="1" min="-15" max="12" step="0"/>'
    b'<control id="Dimmer" value="1"/>'
    b'<control id="Music Optimizer" value="1"/>'
    b"</controllist></device></response>",
)


def entity_id(hass, platform, key):
    return er.async_get(hass).async_get_entity_id(
        platform, "onkyo", f"{RECEIVER_INFO.identifier}-main-{key}"
    )


async def push(hass, queue, *messages):
    await receive_messages(queue, *messages)
    await hass.async_block_till_done()


async def test_trim_discovery_and_wire_format(
    hass, mock_config_entry, read_queue, writes
):
    """Check each level against the advertised profile and observed wire format."""
    await setup_integration(hass, mock_config_entry)
    await push(hass, read_queue, status.Raw(b"CTL", b"000"))
    assert entity_id(hass, "number", "center_level") is None
    await push(hass, read_queue, PROFILE, status.Raw(b"CTL", b"00"))
    assert entity_id(hass, "number", "center_level") is None
    assert {b"CTLQSTN", b"SWLQSTN", b"VOCQSTN"} <= {w.raw for w in writes}
    for key, code, reported, target, wire, minimum, maximum, step in (
        ("center_level", b"CTL", b"000", -0.5, b"-01", -12, 12, 0.5),
        ("subwoofer_level", b"SWL", b"000", -15, b"-1E", -15, 12, 0.5),
        ("vocal_level", b"VOC", b"00", 5, b"05", 0, 5, 1),
    ):
        await push(hass, read_queue, status.Raw(code, reported))
        eid = entity_id(hass, "number", key)
        assert eid is not None
        state = hass.states.get(eid)
        assert float(state.state) == 0
        assert tuple(state.attributes[k] for k in ("min", "max", "step")) == (
            minimum,
            maximum,
            step,
        )
        writes.clear()
        await hass.services.async_call(
            "number", "set_value", {"entity_id": eid, "value": target}, blocking=True
        )
        assert [w.raw for w in writes] == [code + wire]
        assert float(hass.states.get(eid).state) == 0
        await push(hass, read_queue, status.Raw(code, wire + b"\x1a\r\n"))
        assert float(hass.states.get(eid).state) == target
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "number", "set_value", {"entity_id": eid, "value": 0.25}, blocking=True
            )
        await push(hass, read_queue, status.Raw(code, b"N/A"))
        assert hass.states.get(eid).state == "unavailable"


async def test_select_feedback(hass, mock_config_entry, read_queue, writes):
    """Dimmer options and sleep timer presets wait for valid receiver feedback."""
    await setup_integration(hass, mock_config_entry)
    await push(
        hass, read_queue, PROFILE, status.Raw(b"DIM", b"08"), status.Raw(b"SLP", b"N/A")
    )
    assert hass.states.async_entity_ids("select") == []
    await push(hass, read_queue, status.Raw(b"DIM", b"00"), status.Raw(b"SLP", b"OFF"))
    dimmer = entity_id(hass, "select", "display_dimmer")
    timer = entity_id(hass, "select", "sleep_timer")
    assert hass.states.get(dimmer).attributes["options"] == ["bright", "dim", "dark"]
    assert hass.states.get(timer).attributes["options"] == [
        "off",
        "30_minutes",
        "60_minutes",
        "90_minutes",
    ]
    for eid, option, raw, before in (
        (dimmer, "dark", b"DIM02", "bright"),
        (timer, "90_minutes", b"SLP5A", "off"),
    ):
        writes.clear()
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": eid, "option": option},
            blocking=True,
        )
        assert [w.raw for w in writes] == [raw]
        assert hass.states.get(eid).state == before
        await push(hass, read_queue, status.Raw(raw[:3], raw[3:]))
        assert hass.states.get(eid).state == option
    await push(hass, read_queue, status.Raw(b"SLP", b"59"))
    assert hass.states.get(timer).state == "unknown"
    assert hass.states.get(timer).attributes["remaining_minutes"] == 89


async def test_standby_and_profile_changes(hass, mock_config_entry, read_queue, writes):
    """A fresh enabled profile and a powered report govern writes after reconnect."""
    await setup_integration(hass, mock_config_entry)
    await push(hass, read_queue, PROFILE, status.Raw(b"CTL", b"+18"))
    eid = entity_id(hass, "number", "center_level")
    assert float(hass.states.get(eid).state) == 12
    await push(
        hass,
        read_queue,
        status.Power.parse(Code.PWR, b"00"),
        status.Raw(b"CTL", b"000"),
    )
    assert hass.states.get(eid).state == "unavailable"
    await push(
        hass,
        read_queue,
        status.Power.parse(Code.PWR, b"01"),
        status.Raw(b"CTL", b"000"),
    )
    assert float(hass.states.get(eid).state) == 0
    await push(hass, read_queue, DISCONNECT)
    assert hass.states.get(eid).state == "unavailable"
    await push(
        hass,
        read_queue,
        status.Power.parse(Code.PWR, b"01"),
        status.Raw(b"NRI", PROFILE.parameter.replace(b'zone="1"', b'zone="2"')),
        status.Raw(b"CTL", b"000"),
    )
    assert hass.states.get(eid).state == "unavailable"
    assert query.Power(Zone.MAIN) in writes


async def test_music_optimizer_follows_input_and_mode(
    hass, mock_config_entry, read_queue, writes
):
    """Only enabled, current feedback permits writes to this per-input setting."""
    await setup_integration(hass, mock_config_entry)
    await push(hass, read_queue, status.Raw(b"MOT", b"01"))
    assert entity_id(hass, "switch", "music_optimizer") is None
    await push(hass, read_queue, PROFILE, status.Raw(b"MOT", b"00"))
    assert b"MOTQSTN" in [w.raw for w in writes]
    eid = entity_id(hass, "switch", "music_optimizer")
    assert eid is not None
    assert hass.states.get(eid).state == "off"
    for action, wire, before, after in (
        ("turn_on", b"01", "off", "on"),
        ("turn_off", b"00", "on", "off"),
    ):
        writes.clear()
        await hass.services.async_call(
            "switch", action, {"entity_id": eid}, blocking=True
        )
        assert [w.raw for w in writes] == [b"MOT" + wire]
        assert hass.states.get(eid).state == before
        await push(hass, read_queue, status.Raw(b"MOT", wire))
        assert hass.states.get(eid).state == after

    for change in (
        status.InputSource.parse(Code.SLI, b"12"),
        status.ListeningMode.parse(Code.LMD, b"04"),
    ):
        writes.clear()
        await push(hass, read_queue, change)
        assert hass.states.get(eid).state == "unavailable"
        assert b"MOTQSTN" in [w.raw for w in writes]
        await push(hass, read_queue, status.Raw(b"MOT", b"01"))
        assert hass.states.get(eid).state == "on"

    writes.clear()
    await push(
        hass, read_queue, status.Power.parse(Code.PWR, b"00"), status.Raw(b"MOT", b"01")
    )
    assert hass.states.get(eid).state == "unavailable"
    assert not [w.raw for w in writes if w.raw.startswith(b"MOT")]


@pytest.mark.parametrize("mask", ["3", "7", "129"])
async def test_multi_zone_controls_include_main(
    hass, mock_config_entry, read_queue, mask
):
    """Zone flags containing the main-zone bit can control the main receiver."""
    await setup_integration(hass, mock_config_entry)
    profile = status.Raw(
        b"NRI", PROFILE.parameter.replace(b'zone="1"', f'zone="{mask}"'.encode())
    )
    await push(hass, read_queue, profile, status.Raw(b"SWL", b"-0A"))
    eid = entity_id(hass, "number", "subwoofer_level")
    assert eid is not None
    assert float(hass.states.get(eid).state) == -5
