"""The receiver profile drives discovery without a model-name list."""

import pytest

from custom_components.onkyo._vendor.aioonkyo import instruction, status

from . import DISCONNECT, receive_messages, setup_integration

PROFILE = b"""<response><device>
<netservicelist>
<netservice id="00" name="Music Server" value="1"/>
<netservice id="0a" name="Spotify" value="1"/>
<netservice id="40" name="Chromecast built-in" value="2"/>
<netservice id="1d" name="Play Queue" value="1"/>
<netservice id="xy" name="Malformed" value="1"/>
</netservicelist><presetlist>
<preset id="01" band="0" freq="0" name=""/>
<preset id="0a" band="1" freq="99500" name="Jazz"/>
</presetlist><controllist><control id="Vocal/Dialog" value="1" min="0" max="5" step="1"/>
<control id="Dirac" value="0"/></controllist></device></response>"""


@pytest.mark.usefixtures("mock_receiver")
async def test_receiver_profile(hass, mock_config_entry, read_queue, writes):
    await setup_integration(hass, mock_config_entry)
    manager = mock_config_entry.runtime_data.manager
    assert instruction.Raw(b"NRI", b"QSTN") in writes
    await receive_messages(read_queue, status.Raw(b"NRI", PROFILE + b"\x1a\r\n"))
    assert manager.profile.services == {
        "00": "Music Server",
        "0A": "Spotify",
        "1D": "Play Queue",
    }
    assert manager.profile.presets == {10: "Jazz"}
    assert set(manager.profile.controls) == {"Vocal/Dialog"}
    await receive_messages(read_queue, status.Raw(b"NRI", b"<response>"))
    assert "00" in manager.profile.services
    await receive_messages(read_queue, DISCONNECT)
    assert not manager.profile.services
