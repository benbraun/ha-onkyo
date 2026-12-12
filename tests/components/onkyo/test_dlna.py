"""Receiver-side URL playback uses the advertised AVTransport endpoint."""

import pytest

from homeassistant.exceptions import HomeAssistantError

from . import RECEIVER_INFO

DESC = "http://192.168.0.101:8888/upnp_descriptor_0"
CONTROL = "http://192.168.0.101:8888/Control/oap/AVTransport"
SERVICE = "urn:schemas-upnp-org:service:AVTransport:2"


def descriptor(path):
    return f'<root xmlns="urn:schemas-upnp-org:device-1-0"><device><serviceList><service><serviceType>{SERVICE}</serviceType><controlURL>{path}</controlURL></service></serviceList></device></root>'.encode()


async def test_renderer_plays_only_after_loading_uri(hass, aioclient_mock):
    from custom_components.onkyo.dlna import ReceiverRenderer

    aioclient_mock.get(DESC, content=descriptor("/Control/oap/AVTransport"))
    aioclient_mock.post(CONTROL, status=200, content=b"<response/>")
    renderer = await ReceiverRenderer.discover(hass, RECEIVER_INFO)
    await renderer.play("https://media.example/song.mp3?a=1&b=2")
    calls = aioclient_mock.mock_calls
    assert len(calls) == 3
    assert b"SetAVTransportURI" in calls[1][2]
    assert b"a=1&amp;b=2" in calls[1][2]
    from xml.etree import ElementTree as ET

    metadata = ET.fromstring(calls[1][2]).findtext(".//CurrentURIMetaData")
    resource = ET.fromstring(metadata).find(".//{*}res")
    assert resource.get("protocolInfo") == "http-get:*:audio/mpeg:*"
    assert resource.text == "https://media.example/song.mp3?a=1&b=2"
    assert b"<Speed>1</Speed>" in calls[2][2]


async def test_failed_load_does_not_start_previous_media(hass, aioclient_mock):
    from custom_components.onkyo.dlna import ReceiverRenderer

    aioclient_mock.get(DESC, content=descriptor("/Control/oap/AVTransport"))
    aioclient_mock.post(CONTROL, status=500)
    renderer = await ReceiverRenderer.discover(hass, RECEIVER_INFO)
    with pytest.raises(HomeAssistantError):
        await renderer.play("https://media.example/song.mp3")
    assert len(aioclient_mock.mock_calls) == 2


async def test_controller_must_belong_to_receiver(hass, aioclient_mock):
    from custom_components.onkyo.dlna import ReceiverRenderer

    aioclient_mock.get(DESC, content=descriptor("http://other.invalid/control"))
    with pytest.raises(HomeAssistantError):
        await ReceiverRenderer.discover(hass, RECEIVER_INFO)
    assert len(aioclient_mock.mock_calls) == 1


@pytest.fixture
def ignore_missing_translations():
    """These protocol tests do not register any integration services."""
    return []
