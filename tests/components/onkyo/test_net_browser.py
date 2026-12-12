"""Receiver NET tree, with immediate and out-of-order reports on the same connection."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.components.media_player import BrowseError
from homeassistant.components.onkyo.net_browser import MEDIA_TYPE, NetBrowser

SERVICES = {"00": "Music Server", "1D": "Play Queue", "0A": "Spotify"}
SERVER = "0001000000010100040000Music Server"
QUEUE = "1D01000000000100FF1D00Play Queue"


@pytest.fixture
def ignore_missing_translations() -> list[str]:
    return []


class Menu:
    def __init__(self):
        self.header = SERVER
        self.rows = [("N", "1", "Library")]
        self.calls = []
        self.limit = 32
        self.extra = None
        self.browser = NetBrowser(self.write)

    async def write(self, msg):
        code, value = msg.raw_code, msg.parameter.decode()
        self.calls.append((code, value))
        if self.extra and self.extra(code, value):
            return
        if code == b"NLT":
            self.feed(code, self.header)
        if code == b"NLA" and value.startswith("L"):
            offset, size = int(value[7:11], 16), int(value[11:], 16)
            rows = self.rows[offset : offset + min(size, self.limit)]
            items = "".join(
                f'<item icontype="{kind}" selectable="{sel}" title="{name}" />'
                for kind, sel, name in rows
            )
            self.feed(
                code,
                f'X{value[1:5]}S000<response status="ok"><items offset="{offset}" totalitems="{len(self.rows)}">{items}</items></response>',
            )
        if code == b"NSV":
            self.browser.service_changed(value[:2])

    def feed(self, code, value):
        self.browser.feed(code, value.encode())

    def browse(self, ident=None, active="00"):
        return self.browser.browse(
            MEDIA_TYPE if ident else None,
            ident,
            services=SERVICES,
            active_service=active,
        )

    def play(self, ident, active="00"):
        return self.browser.play(
            MEDIA_TYPE, ident, services=SERVICES, active_service=active
        )


async def test_root_and_inactive_service_never_change_playback():
    m = Menu()
    root = await m.browse(active="0A")
    assert [i.title for i in root.children] == list(SERVICES.values())
    server, queue, spotify = root.children
    assert all(i.can_play for i in root.children)
    assert not any(i.can_expand for i in root.children)
    assert [i.can_expand for i in (await m.browse(active="00")).children] == [
        True,
        False,
        False,
    ]
    assert [i.can_expand for i in (await m.browse(active="1D")).children] == [
        False,
        True,
        False,
    ]
    with pytest.raises(BrowseError, match="Select Music Server"):
        await m.browse(server.media_content_id, active="0A")
    assert not m.calls
    await m.play(server.media_content_id, active="0A")
    assert m.calls == [(b"NSV", "000")]
    await m.play(server.media_content_id, active="00")
    assert len(m.calls) == 1


async def test_partial_page_and_play_revalidate_the_index():
    m = Menu()
    m.header = "1D01000000030100FF1D00Play Queue"
    m.rows = [("M", "1", "Song"), ("S", "1", "Search"), ("T", "0", "Disabled")]
    m.limit = 2
    queue = (await m.browse()).children[1]
    page = await m.browse(queue.media_content_id, "1D")
    song, search, more = page.children
    assert song.can_play and not search.can_play and not search.can_expand
    assert more.can_expand and not more.can_play
    assert (await m.browse(more.media_content_id, "1D")).children[0].title == "Disabled"
    await m.play(song.media_content_id, "1D")
    assert m.calls[-1][0] == b"NLA" and m.calls[-1][1][5:] == "010000----"
    assert m.calls[-1][1][0] == "I"
    m.rows[0] = ("M", "1", "Replacement")
    with pytest.raises(BrowseError):
        await m.play(song.media_content_id, "1D")
    assert sum(c == b"NLA" and v.startswith("I") for c, v in m.calls) == 1
    with pytest.raises(BrowseError):
        await m.play(search.media_content_id, "1D")


async def test_enter_folder_requires_fresh_matching_layer():
    m = Menu()
    server = (await m.browse()).children[0]
    entry = (await m.browse(server.media_content_id)).children[0]
    assert entry.can_expand and not entry.can_play

    def enter(code, value):
        if code == b"NLA" and value.startswith("I"):
            m.header = "0002000000010200040000Library"
            m.rows = [("M", "1", "Recording")]
            m.feed(b"NLT", m.header)
            return True

    m.extra = enter
    result = await m.browse(entry.media_content_id)
    assert any(i.title == "Recording" and i.can_play for i in result.children)
    assert result.title == "Library"


async def test_empty_queue_wrong_service_and_unsolicited_replies():
    m = Menu()
    root = await m.browse()
    server, queue, _ = root.children
    m.header = QUEUE
    assert (await m.browse(queue.media_content_id, "1D")).children == []
    with pytest.raises(BrowseError):
        await m.browse(server.media_content_id)
    m.header = SERVER

    def before_reply(code, value):
        if code == b"NLA":
            m.feed(code, "X7777E000")

    m.extra = before_reply
    assert (await m.browse(server.media_content_id)).children[0].title == "Library"


@pytest.mark.parametrize(
    "reply",
    [
        "E000",
        "S200",
        "S000<bad/>",
        'S000<response><items offset="2"/></response>',
        "S000<response><items/></response>",
    ],
)
async def test_invalid_list_replies(reply):
    m = Menu()
    server = (await m.browse()).children[0]

    def bad(code, value):
        if code == b"NLA":
            m.feed(code, "X" + value[1:5] + reply)
            return True

    m.extra = bad
    with pytest.raises(BrowseError):
        await m.browse(server.media_content_id)


async def test_context_change_aborts_wait_and_invalidates_old_item():
    m = Menu()
    server = (await m.browse()).children[0]
    entry = (await m.browse(server.media_content_id)).children[0]

    def change(code, value):
        if code == b"NLA":
            m.feed(b"NLT", "0002000000010200040000Library")
            return True

    m.extra = change
    with pytest.raises(BrowseError):
        await m.browse(server.media_content_id)
    m.browser.reset()
    m.extra = None
    with pytest.raises(BrowseError):
        await m.browse(entry.media_content_id)
    assert all(not value.startswith("I") for _, value in m.calls)


async def test_timeout_and_reset_wake_service_selection():
    write = AsyncMock()
    browser = NetBrowser(write)

    async def select():
        return await browser.select_service(
            "00", services=SERVICES, active_service="0A"
        )

    with (
        patch("custom_components.onkyo.net_browser.MENU_TIMEOUT", 0.01),
        pytest.raises(BrowseError),
    ):
        await select()
    task = asyncio.create_task(select())
    await asyncio.sleep(0)
    browser.reset()
    with pytest.raises(BrowseError):
        await task
    assert write.await_count == 2


async def test_selection_confirmation_expires_when_another_service_follows():
    m = Menu()

    def competing(code, value):
        if code == b"NSV":
            m.feed(b"NLT", SERVER)
            m.browser.service_changed("0A")
            return True

    m.extra = competing
    with pytest.raises(BrowseError):
        await m.browser.select_service("00", services=SERVICES, active_service="0A")


async def test_header_followed_by_a_reset_does_not_request_rows():
    m = Menu()
    server = (await m.browse()).children[0]

    def disconnect(code, value):
        if code == b"NLT":
            m.feed(code, SERVER)
            m.browser.reset()
            return True

    m.extra = disconnect
    with pytest.raises(BrowseError):
        await m.browse(server.media_content_id)
    assert m.calls == [(b"NLT", "QSTN")]


async def test_stale_active_service_snapshot_after_nlt_selection():
    m = Menu()

    def header_only(code, value):
        if code == b"NSV":
            m.feed(
                b"NLT", SERVER if value == "000" else "0A01000000000100FF0A00Spotify"
            )
            return True

    m.extra = header_only
    await m.browser.select_service("00", services=SERVICES, active_service="0A")
    await m.browser.select_service("0A", services=SERVICES, active_service="0A")
    assert m.calls == [(b"NSV", "000"), (b"NSV", "0A0")]


async def test_current_service_follows_nms_and_requested_nlt_only():
    m = Menu()
    assert m.browser.current_service is None
    m.browser.service_changed("0A")
    m.feed(b"NLT", SERVER)
    assert m.browser.current_service == "0A"

    def select(code, value):
        if code == b"NSV":
            m.feed(b"NLT", SERVER)
            return True

    m.extra = select
    await m.browser.select_service("00", services=SERVICES, active_service="0A")
    assert m.browser.current_service == "00"
    m.browser.reset()
    assert m.browser.current_service is None
