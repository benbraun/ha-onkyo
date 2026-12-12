"""Browse the receiver's current NET menu over its existing eISCP connection."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
import re
from uuid import uuid4
from xml.etree import ElementTree

from homeassistant.components.media_player import BrowseError, BrowseMedia, MediaClass

from ._vendor.aioonkyo import Instruction, instruction
from ._vendor.aioonkyo.protocol import OnkyoConnectionError

MEDIA_TYPE = "onkyo_net"
MENU_TIMEOUT = 5
PAGE_SIZE = 32
_LIST_SERVICES = {"00", "1D"}  # Music Server and Play Queue
_CHANGED = "The receiver menu changed. Open the service again."
type Report = Callable[[bytes, bytes], bool]


@dataclass(frozen=True)
class _Menu:
    service: str
    layer: int
    count: int
    title: str
    is_list: bool

    @classmethod
    def parse(cls, value: bytes):
        if not re.fullmatch(rb"[0-9a-fA-F]{22}", value[:22]):
            return None
        return cls(
            value[:2].decode().upper(),
            int(value[12:14], 16),
            int(value[8:12], 16),
            value[22:].decode("utf-8", "replace"),
            value[2:3] == b"0",
        )


@dataclass(frozen=True)
class _Row:
    title: str
    kind: str
    selectable: bool

    def folder(self, service: str) -> bool:
        return service == "00" and self.selectable and self.kind in {"F", "N"}

    @property
    def track(self) -> bool:
        return self.selectable and self.kind in {"M", "T"}


def _node(ident: str, title: str, *, play=False, expand=False, children=None):
    return BrowseMedia(
        title=title,
        media_content_type=MEDIA_TYPE,
        media_content_id=ident,
        media_class=MediaClass.DIRECTORY if expand or not play else MediaClass.MUSIC,
        can_play=play,
        can_expand=expand,
        children=children,
    )


def _parse_rows(value: bytes, offset: int, size: int, count: int) -> list[_Row]:
    if value[5:9] != b"S000":
        raise BrowseError("The receiver declined the list request.")
    xml = value[9:]
    if len(xml) > 256 * 1024 or b"<!DOCTYPE" in xml.upper() or b"\x00" in xml:
        raise BrowseError("Invalid receiver list XML.")
    try:
        response = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:
        raise BrowseError("Invalid receiver list XML.") from exc
    items = response.find("items")
    if (
        response.tag != "response"
        or response.get("status", "ok") != "ok"
        or items is None
    ):
        raise BrowseError("The receiver did not return a list.")

    # Firmware uses unpadded decimal values as well as the specified hexadecimal.
    for name, expected in (("offset", offset), ("totalitems", count)):
        raw = items.get(name)
        if raw is not None and (
            not re.fullmatch(r"[0-9A-Fa-f]{1,5}", raw)
            or (raw.lstrip("0").upper() or "0") not in {str(expected), f"{expected:X}"}
        ):
            raise BrowseError(_CHANGED)
    rows = [
        _Row(
            item.get("title", ""),
            item.get("icontype", ""),
            item.get("selectable") == "1",
        )
        for item in items
        if item.tag == "item"
    ]
    if (
        not 0 < len(rows) <= size
        or len(rows) != len(items)
        or any(not r.title for r in rows)
    ):
        raise BrowseError("The receiver returned an incomplete list.")
    return rows


class NetBrowser:
    """Serialize reads and selections on the receiver's single physical menu."""

    def __init__(self, write: Callable[[Instruction], Awaitable[None]]) -> None:
        self._write = write
        self._lock = asyncio.Lock()
        self._sequence = 0
        self._epoch = 0
        self._revision = uuid4().hex
        self._service: str | None = None
        self._menu: _Menu | None = None
        self._folder_id: str | None = None
        self._waiter: asyncio.Future[bytes] | None = None
        self._accept: Report | None = None

    def _set_menu(self, menu: _Menu | None) -> None:
        self._menu = menu
        self._revision = uuid4().hex
        self._folder_id = None

    def _deliver(self, code: bytes, value: bytes) -> None:
        if not self._waiter or self._waiter.done() or not self._accept:
            return
        try:
            if self._accept(code, value):
                self._waiter.set_result(value)
        except BrowseError as exc:
            self._waiter.set_exception(exc)

    def reset(self) -> None:
        """Invalidate every item and wake outstanding requests after context loss."""
        self._epoch += 1
        self._service = None
        self._set_menu(None)
        if self._waiter and not self._waiter.done():
            self._waiter.set_exception(BrowseError(_CHANGED))

    @property
    def current_service(self) -> str | None:
        """Playback service confirmed by NMS or a requested selection's NLT."""
        return self._service

    def _record_service(self, new_service: str | None) -> None:
        if self._service != new_service:
            self._epoch += 1
            self._service = new_service
            if self._menu and self._menu.service != new_service:
                self._set_menu(None)

    def service_changed(self, new_service: str | None) -> None:
        """Invalidate old lists and notify a selection awaiting this report."""
        self._record_service(new_service)
        self._deliver(b"service", (new_service or "").encode())

    def feed(self, raw_code: bytes, parameter: bytes) -> None:
        """Receive raw NLT/NLA reports, including synchronous write feedback."""
        value = parameter.rstrip(b"\x1a\x00\r\n")
        if raw_code == b"NLT":
            menu = _Menu.parse(value)
            if menu != self._menu:
                self._set_menu(menu)
        elif raw_code != b"NLA":
            return
        self._deliver(raw_code, value)

    def _seq(self) -> str:
        self._sequence = (self._sequence + 1) % 65536
        return f"{self._sequence:04X}"

    async def _send(self, code: bytes, value: str) -> None:
        await self._write(instruction.Raw(raw_code=code, parameter=value.encode()))

    async def _request(
        self, code: bytes, value: str, accept: Report, *, query_header=False
    ) -> bytes:
        self._waiter = future = asyncio.get_running_loop().create_future()
        self._accept = accept
        try:
            async with asyncio.timeout(MENU_TIMEOUT):
                await self._send(code, value)
                if query_header and not future.done():
                    await self._send(b"NLT", "QSTN")
                return await future
        except (TimeoutError, OSError, OnkyoConnectionError, RuntimeError) as exc:
            raise BrowseError(
                "The receiver did not confirm the NET menu request."
            ) from exc
        finally:
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()
            self._waiter = self._accept = None

    async def select_service(
        self, service: str, *, services: dict[str, str], active_service: str | None
    ) -> None:
        """Explicitly select an advertised service and wait for receiver feedback."""
        self._check_service(service, services)
        epoch = self._epoch
        async with self._lock:
            if epoch != self._epoch:
                raise BrowseError(_CHANGED)
            if active_service == service and self._service in (None, service):
                return

            def selected(code, value):
                if code == b"service":
                    return value == service.encode()
                if code == b"NLT" and self._menu and self._menu.service == service:
                    self._record_service(service)
                    return True
                return False

            await self._request(b"NSV", service + "0", selected)
            if self._service != service:
                raise BrowseError(_CHANGED)

    @staticmethod
    def _check_service(service, services):
        if not re.fullmatch("[A-F0-9]{2}", service) or service not in services:
            raise BrowseError("Unknown receiver network service.")

    async def _header(self, service: str) -> _Menu:
        def current(code, value):
            if code == b"service" and value != service.encode():
                raise BrowseError(_CHANGED)
            if code != b"NLT":
                return False
            if (
                not self._menu
                or self._menu.service != service
                or not self._menu.is_list
            ):
                raise BrowseError("The receiver is not showing this service's list.")
            return True

        value = await self._request(b"NLT", "QSTN", current)
        return self._confirmed_menu(value)

    async def _rows(self, menu: _Menu, offset: int, size: int) -> list[_Row]:
        seq = self._seq()
        revision = self._revision

        def listed(code, value):
            if self._revision != revision or (
                code == b"service" and value != menu.service.encode()
            ):
                raise BrowseError(_CHANGED)
            return code == b"NLA" and value.startswith(b"X" + seq.encode())

        result = await self._request(
            b"NLA", f"L{seq}{menu.layer:02X}{offset:04X}{size:04X}", listed
        )
        if self._revision != revision:
            raise BrowseError(_CHANGED)
        return _parse_rows(result, offset, size, menu.count)

    def _id(self, kind: str, menu: _Menu, offset: int, row: _Row | None = None):
        digest = sha256(repr((self._revision, kind, offset, row)).encode()).hexdigest()[
            :24
        ]
        return f"{kind}/{menu.service}/{offset:04X}/{digest}"

    async def _page(self, ident: str, menu: _Menu, offset: int, fallback: str):
        children = []
        if menu.service == "00" and menu.layer > 1:
            children.append(_node(self._id("up", menu, 0), "Up one level", expand=True))
        if menu.count:
            rows = await self._rows(menu, offset, min(menu.count - offset, PAGE_SIZE))
            for index, row in enumerate(rows, offset):
                children.append(
                    _node(
                        self._id("row", menu, index, row),
                        row.title,
                        play=row.track,
                        expand=row.folder(menu.service),
                    )
                )
            next_offset = offset + len(rows)
            if next_offset < menu.count:
                children.append(
                    _node(self._id("page", menu, next_offset), "More…", expand=True)
                )
        return _node(ident, menu.title or fallback, expand=True, children=children)

    async def _navigate(self, menu: _Menu, offset: int, *, up=False) -> _Menu:
        seq = self._seq()
        depth = menu.layer + (-1 if up else 1)

        def changed(code, value):
            if code == b"NLA" and value.startswith(f"X{seq}E".encode()):
                raise BrowseError("The receiver declined the menu selection.")
            if code == b"service" and value != menu.service.encode():
                raise BrowseError(_CHANGED)
            if code != b"NLT" or self._menu == menu:
                return False
            if (
                not self._menu
                or not self._menu.is_list
                or self._menu.service != menu.service
                or self._menu.layer != depth
            ):
                raise BrowseError(_CHANGED)
            return True

        code, value = (
            (b"NTC", "RETURN")
            if up
            else (b"NLA", f"I{seq}{menu.layer:02X}{offset:04X}----")
        )
        header = await self._request(code, value, changed, query_header=True)
        return self._confirmed_menu(header)

    def _confirmed_menu(self, value: bytes) -> _Menu:
        if self._menu is None or self._menu != _Menu.parse(value):
            raise BrowseError(_CHANGED)
        return self._menu

    async def browse(
        self, media_content_type, media_content_id, *, services, active_service
    ):
        """Browse the service catalogue or the currently selected service's menu."""
        if (media_content_type, media_content_id) in (
            (None, None),
            (MEDIA_TYPE, "root"),
        ):
            return _node(
                "root",
                "Network services",
                expand=True,
                children=[
                    _node(
                        "service/" + service,
                        name,
                        play=True,
                        expand=service == active_service and service in _LIST_SERVICES,
                    )
                    for service, name in services.items()
                    if re.fullmatch("[A-F0-9]{2}", service)
                ],
            )
        return await self._dispatch(
            media_content_type, media_content_id, services, active_service, play=False
        )

    async def play(
        self, media_content_type, media_content_id, *, services, active_service
    ):
        """Select an advertised service or a freshly validated playable row."""
        await self._dispatch(
            media_content_type, media_content_id, services, active_service, play=True
        )

    async def _dispatch(self, media_type, ident, services, active_service, *, play):
        if media_type != MEDIA_TYPE or not isinstance(ident, str):
            raise BrowseError("Unknown receiver media item.")
        if not re.fullmatch(
            r"service/[A-F0-9]{2}|(?:row|page|up)/[A-F0-9]{2}/[A-F0-9]{4}/[a-f0-9]{24}",
            ident,
        ):
            raise BrowseError("Unknown receiver media item.")
        parts = ident.split("/")
        kind, service = parts[:2]
        self._check_service(service, services)
        if play and kind == "service":
            return await self.select_service(
                service, services=services, active_service=active_service
            )
        if service not in _LIST_SERVICES or service != active_service:
            raise BrowseError(
                f"Select {services[service]} with its play button before browsing it."
            )
        epoch = self._epoch
        async with self._lock:
            if self._epoch != epoch:
                raise BrowseError(_CHANGED)
            menu = await self._header(service)
            if not play and (kind == "service" or ident == self._folder_id):
                return await self._page(ident, menu, 0, services[service])
            offset = int(parts[2], 16)
            if (
                not play
                and kind == "up"
                and menu.layer > 1
                and ident == self._id("up", menu, 0)
            ):
                parent = await self._navigate(menu, 0, up=True)
                return await self._page(
                    "service/" + service, parent, 0, services[service]
                )
            if offset >= menu.count:
                raise BrowseError(_CHANGED)
            if not play and kind == "page" and ident == self._id("page", menu, offset):
                return await self._page(ident, menu, offset, services[service])
            if kind != "row":
                raise BrowseError(_CHANGED)
            (row,) = await self._rows(menu, offset, 1)
            if ident != self._id("row", menu, offset, row):
                raise BrowseError(_CHANGED)
            if not play and row.folder(service):
                child = await self._navigate(menu, offset)
                self._folder_id = ident
                return await self._page(ident, child, 0, row.title)
            if play and row.track:
                await self._send(
                    b"NLA", f"I{self._seq()}{menu.layer:02X}{offset:04X}----"
                )
                return None
            raise BrowseError("This receiver menu item does not support that action.")
