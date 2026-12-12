"""Start a media URL on the receiver's advertised UPnP AVTransport service."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import mimetypes
from pathlib import PurePosixPath
import re
from xml.etree import ElementTree as ET

from aiohttp import ClientError, ClientSession
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ._vendor.aioonkyo import ReceiverInfo
from .const import DOMAIN


@dataclass(frozen=True)
class ReceiverRenderer:
    session: ClientSession
    endpoint: URL
    service: str

    @classmethod
    async def discover(
        cls, hass: HomeAssistant, receiver: ReceiverInfo
    ) -> ReceiverRenderer:
        """Read the Onkyo renderer descriptor on the interviewed receiver."""
        location = URL.build(
            scheme="http", host=receiver.ip, port=8888, path="/upnp_descriptor_0"
        )
        session = async_get_clientsession(hass)
        try:
            async with (
                asyncio.timeout(6),
                session.get(location, allow_redirects=False) as response,
            ):
                if response.status == 200:
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        data.extend(chunk)
                        if len(data) > 256 * 1024:
                            raise ValueError("Oversize device descriptor")
                    root = ET.fromstring(data)
                    for node in root.findall(".//{*}service"):
                        service = node.findtext("{*}serviceType", "")
                        path = node.findtext("{*}controlURL", "")
                        if path and re.fullmatch(
                            r"urn:schemas-upnp-org:service:AVTransport:[1-9][0-9]*",
                            service,
                        ):
                            endpoint = location.join(URL(path))
                            if (
                                endpoint.origin() == location.origin()
                                and endpoint.user is None
                            ):
                                return cls(session, endpoint, service)
        except (ClientError, TimeoutError, ValueError, ET.ParseError) as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="renderer_unavailable"
            ) from exc
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="renderer_unavailable"
        )

    async def _action(self, action: str, **params: str) -> None:
        envelope = ET.Element(
            "s:Envelope",
            {
                "xmlns:s": "http://schemas.xmlsoap.org/soap/envelope/",
                "s:encodingStyle": "http://schemas.xmlsoap.org/soap/encoding/",
            },
        )
        body = ET.SubElement(envelope, "s:Body")
        call = ET.SubElement(body, "u:" + action, {"xmlns:u": self.service})
        ET.SubElement(call, "InstanceID").text = "0"
        for key, value in params.items():
            ET.SubElement(call, key).text = value
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{self.service}#{action}"',
        }
        try:
            async with (
                asyncio.timeout(12),
                self.session.post(
                    self.endpoint,
                    data=ET.tostring(envelope, encoding="utf-8"),
                    headers=headers,
                    allow_redirects=False,
                ) as response,
            ):
                if response.status == 200:
                    return
        except (ClientError, TimeoutError) as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="renderer_action_failed",
                translation_placeholders={"action": action},
            ) from exc
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="renderer_action_failed",
            translation_placeholders={"action": action},
        )

    async def play(
        self,
        url: str,
        *,
        media_type: str = "",
        check_context: Callable[[], None] | None = None,
    ) -> None:
        """Load the URI before issuing Play so a failed load cannot resume an old track."""
        name = URL(url).name or "Audio"
        if not re.fullmatch(r"audio/[a-zA-Z0-9.+_-]+", media_type):
            media_type = mimetypes.types_map.get(
                PurePosixPath(name).suffix.lower(), "*"
            )
        didl = ET.Element(
            "DIDL-Lite",
            {
                "xmlns": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
                "xmlns:dc": "http://purl.org/dc/elements/1.1/",
                "xmlns:upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
            },
        )
        item = ET.SubElement(
            didl, "item", {"id": "1", "parentID": "0", "restricted": "1"}
        )
        ET.SubElement(item, "dc:title").text = name
        ET.SubElement(item, "upnp:class").text = "object.item.audioItem.musicTrack"
        ET.SubElement(
            item, "res", {"protocolInfo": f"http-get:*:{media_type}:*"}
        ).text = url
        await self._action(
            "SetAVTransportURI",
            CurrentURI=url,
            CurrentURIMetaData=ET.tostring(didl, encoding="unicode"),
        )
        if check_context is not None:
            check_context()
        await self._action("Play", Speed="1")
