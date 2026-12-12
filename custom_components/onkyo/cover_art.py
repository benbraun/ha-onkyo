"""Fetch receiver-hosted album art for the media-player proxy."""

import asyncio
import logging

import aiohttp
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ._vendor.aioonkyo import ReceiverInfo
from .net_metadata import strip_cgi_preamble

_LOGGER = logging.getLogger(__name__)
MAX_COVER_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 3


def _image_type(data: bytes) -> str | None:
    """Identify the raster content, including on firmware with no HTTP type."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return None


async def fetch_cover(
    hass: HomeAssistant, address: str, receiver: ReceiverInfo
) -> tuple[bytes | None, str | None]:
    """Read a bounded image from the receiver, following same-origin redirects."""
    try:
        url = URL(address)
        origin = url.origin()
        receiver_hosts = {receiver.host.lower(), receiver.ip}
        session = async_get_clientsession(hass)
        async with asyncio.timeout(15):
            for _ in range(MAX_REDIRECTS + 1):
                if (
                    url.scheme not in {"http", "https"}
                    or url.user is not None
                    or url.password is not None
                    or url.origin() != origin
                    or (
                        url.host not in receiver_hosts
                        and not hass.config.is_allowed_external_url(str(url))
                    )
                ):
                    return None, None
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        if not (location := response.headers.get("Location")):
                            return None, None
                        url = url.join(URL(location))
                        continue
                    if response.status != 200:
                        return None, None
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(body) + len(chunk) > MAX_COVER_BYTES:
                            return None, None
                        body.extend(chunk)
                    data, _ = strip_cgi_preamble(bytes(body))
                    if content_type := _image_type(data):
                        return data, content_type
                    return None, None
    except (TimeoutError, ValueError, aiohttp.ClientError) as err:
        _LOGGER.debug("Cover art unavailable (%s)", type(err).__name__)
    return None, None
