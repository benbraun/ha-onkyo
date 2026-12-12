"""Exercise the fork's options validation with real persisted aliases."""

import pytest

from homeassistant.data_entry_flow import FlowResultType

LEGACY_NET = "NETWORK ··· NET"

# The individual field labels in these sections come from the receiver protocol.
pytestmark = [
    pytest.mark.usefixtures("mock_setup_entry"),
    pytest.mark.parametrize(
        "ignore_missing_translations",
        [
            [
                "component.media_player.services.onkyo_select_hdmi_output.",
                "component.onkyo.options.step.names.sections.input_sources.data.",
                "component.onkyo.options.step.names.sections.input_sources.data_description.",
                "component.onkyo.options.step.names.sections.listening_modes.data.",
                "component.onkyo.options.step.names.sections.listening_modes.data_description.",
            ]
        ],
    ),
]


async def _name_form(hass, entry, *, legacy_duplicate=False):
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "input_sources": {
                "12": LEGACY_NET if legacy_duplicate else "TV",
                "2B": LEGACY_NET,
            },
            "listening_modes": {"00": "Stereo", "01": "Direct"},
        },
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "max_volume": 75,
            "input_sources": ["TV", "NETWORK"],
            "listening_modes": ["STEREO", "DIRECT"],
        },
    )


@pytest.mark.parametrize("section", ["input_sources", "listening_modes"])
async def test_repair_new_duplicate_without_losing_other_edits(
    hass, mock_config_entry, section
):
    flow = await _name_form(hass, mock_config_entry)
    names = {
        "input_sources": {"TV": "Theater", "NETWORK": LEGACY_NET},
        "listening_modes": {"STEREO": "Theater", "DIRECT": "Direct"},
    }
    duplicate = {field: "Theater" for field in names[section]}
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {**names, section: duplicate}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "names"
    assert result["errors"]
    assert result["data_schema"]({"input_sources": {}, "listening_modes": {}}) == {
        **names,
        section: duplicate,
    }

    result = await hass.config_entries.options.async_configure(flow["flow_id"], names)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["input_sources"] == {"12": "Theater", "2B": LEGACY_NET}
    assert result["data"]["listening_modes"] == {"00": "Theater", "01": "Direct"}


@pytest.mark.parametrize("repair", [True, False])
async def test_edit_entry_with_legacy_duplicate(hass, mock_config_entry, repair):
    flow = await _name_form(hass, mock_config_entry, legacy_duplicate=True)
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"input_sources": {"TV": "TV"} if repair else {}, "listening_modes": {}},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["max_volume"] == 75
    assert result["data"]["input_sources"] == {
        "12": "TV" if repair else LEGACY_NET,
        "2B": LEGACY_NET,
    }
