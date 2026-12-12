"""Tests for the receiver session and its loopback TCP transport."""

import asyncio
import contextlib
from datetime import timedelta
import logging
import socket
import struct
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.onkyo._vendor.aioonkyo import (
    Code,
    Kind,
    ReceiverInfo,
    Zone,
    command,
    query,
    status,
)
from custom_components.onkyo._vendor.aioonkyo.protocol import OnkyoConnectionError
from homeassistant.components.onkyo import async_setup_entry
from homeassistant.components.onkyo.receiver import (
    KEEPALIVE_COUNT,
    KEEPALIVE_IDLE,
    KEEPALIVE_INTERVAL,
    ReceiverManager,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_MEDIA_NEXT_TRACK,
    STATE_PLAYING,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from . import receive_messages, setup_integration

ON = command.Power(Zone.MAIN, command.Power.Param.ON)
ENTITY_ID = "media_player.tx_nr7100"
NET = status.InputSource(
    Code.from_kind_zone(Kind.INPUT_SOURCE, Zone.MAIN),
    None,
    status.InputSource.Param("2B"),
)
POWER = status.Power(
    Code.from_kind_zone(Kind.POWER, Zone.MAIN), None, status.Power.Param.ON
)
PLAY = status.NetPlayStatus.parse(Code.NST, b"Pxx1")
POSITION = query.NetTime()


@pytest.fixture
def ignore_missing_translations() -> list[str]:
    """These tests never register the legacy HDMI service."""
    return []


async def test_keepalive_options_are_set(socket_enabled: None) -> None:
    """Every connection probes a receiver that may have forgotten it."""
    server = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        manager = ReceiverManager(None, None, None)
        manager.receiver = AsyncMock(_writer=writer)
        manager._enable_keepalive()
        sock = writer.get_extra_info("socket")
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        assert sock.getsockopt(socket.IPPROTO_TCP, idle) == KEEPALIVE_IDLE
        assert (
            sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)
            == KEEPALIVE_INTERVAL
        )
        assert (
            sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == KEEPALIVE_COUNT
        )
    finally:
        writer.close()
        await writer.wait_closed()
        server.close()
        await server.wait_closed()


def _iscp(payload: bytes) -> bytes:
    return struct.pack("!4sIIB3x", b"ISCP", 16, len(payload), 1) + payload


@pytest.mark.parametrize("fail_on", ["reset", "write_error"])
async def test_power_on_over_tcp_with_real_aioonkyo(
    socket_enabled: None,
    caplog: pytest.LogCaptureFixture,
    fail_on: str,
) -> None:
    """A loopback receiver drops the first ON; one call still powers it on.

    This drives the production reconnect loop and real aioonkyo framing,
    rather than the mocked receiver the other tests use.
    """
    caplog.set_level(logging.DEBUG)
    connections = on_requests = 0
    powered = False

    async def receiver(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal connections, on_requests, powered
        connections += 1
        try:
            while True:
                magic, header, size, version = struct.unpack(
                    "!4sIIB3x", await reader.readexactly(16)
                )
                assert (magic, header, version) == (b"ISCP", 16, 1)
                payload = (await reader.readexactly(size)).rstrip(b"\r\n\x1a")
                if payload == b"!1PWR01":
                    on_requests += 1
                    if on_requests == 1 and fail_on == "reset":
                        writer.transport.abort()
                        return
                    powered = True
                if payload in (b"!1PWR01", b"!1PWRQSTN"):
                    state = b"01" if powered else b"00"
                    writer.write(_iscp(b"!1PWR" + state + b"\x1a\r\n"))
                    await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(receiver, "127.0.0.1", 0)
    info = ReceiverInfo(
        host="127.0.0.1",
        port=server.sockets[0].getsockname()[1],
        ip="127.0.0.1",
        model_name="Test",
        identifier="test",
    )
    manager = ReceiverManager(None, None, info)
    run = asyncio.create_task(manager._run())
    try:
        async with asyncio.timeout(10):
            await manager._started.wait()
            if fail_on == "write_error":
                # aioonkyo wraps a failed drain in OnkyoConnectionError.
                drain = manager.receiver._writer.drain
                calls = 0

                async def failing_drain() -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise ConnectionResetError("stale TCP write")
                    await drain()

                manager.receiver._writer.drain = failing_drain
                # The failed write is retried after the retry interval.
                with patch(
                    "homeassistant.components.onkyo.receiver.POWER_ON_RETRY_INTERVAL",
                    0.01,
                ):
                    await manager.write(ON)
            else:
                await manager.write(ON)
        assert powered
        # A failed drain has usually still put the bytes on the wire, so the
        # receiver sees the retry as a second, harmless, ON.
        assert on_requests == 2
        # Either failure ends that connection; the manager's loop reconnects.
        assert connections == 2
        assert not manager.callbacks.update
        assert "Cannot reach the aioonkyo socket" not in caplog.text
    finally:
        run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run
        server.close()
        await server.wait_closed()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_accepted_sessions_back_off_and_reset_after_status(
    freezer: FrozenDateTimeFactory,
) -> None:
    """An accepting peer that immediately closes cannot spin the manager."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    opened = []
    active = 0

    @contextlib.asynccontextmanager
    async def connect(info, *, retry):
        nonlocal active
        assert active == 0
        active += 1
        opened.append(round(loop.time() - start))
        receiver = AsyncMock()
        if len(opened) == 8:
            receiver.read.side_effect = [
                status.NetTitle.parse(Code.NTI, b"track"),
                None,
            ]
        elif len(opened) >= 10:
            receiver.read.side_effect = asyncio.Event().wait
        else:
            receiver.read.return_value = None
        try:
            yield receiver
        finally:
            active -= 1

    manager = ReceiverManager(None, None, None)
    with patch("homeassistant.components.onkyo.receiver.connect", connect):
        run = asyncio.create_task(manager._run())
        try:
            for _ in range(93):
                await _settle()
                freezer.tick(timedelta(seconds=1.001))
            assert opened == [0, 1, 3, 7, 15, 31, 61, 91, 92]
        finally:
            manager.start_unloading()
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        assert active == 0
        freezer.tick(timedelta(minutes=5))
        await _settle()
        assert not manager.connected
        assert len(opened) == 9


async def test_initial_connection_refusal(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_connect: AsyncMock
) -> None:
    """The first refused connection still belongs to HA setup retry."""
    mock_connect.side_effect = ConnectionRefusedError
    mock_config_entry.add_to_hass(hass)
    with (
        patch.object(hass.config_entries, "async_forward_entry_setups"),
        pytest.raises(ConfigEntryNotReady) as err,
    ):
        await async_setup_entry(hass, mock_config_entry)
    assert err.value.translation_key == "cannot_connect"
    assert mock_connect.await_count == 1


@pytest.mark.usefixtures("mock_receiver")
class TestSessionRecovery:
    """Exercise failed session writes and callbacks through real HA entities."""

    @pytest.fixture
    def ignore_missing_translations(self) -> list[str]:
        """Loading the integration registers the legacy HDMI service."""
        return ["component.media_player.services.onkyo_select_hdmi_output."]

    @pytest.fixture(autouse=True)
    def media_player_only(self):
        with patch("homeassistant.components.onkyo.PLATFORMS", [Platform.MEDIA_PLAYER]):
            yield

    @pytest.fixture
    def check_recovery(self, hass, mock_config_entry, mock_connect, read_queue):
        """Check recovery and unload through the original loaded entry."""

        async def check(manager):
            await _settle()
            assert mock_connect.await_count == 2
            await receive_messages(
                read_queue,
                POWER,
                NET,
                PLAY,
                status.NetTitle.parse(Code.NTI, b"restored"),
            )
            await hass.async_block_till_done()
            state = hass.states.get(ENTITY_ID)
            assert state.state == STATE_PLAYING
            assert state.attributes["media_title"] == "restored"
            assert mock_config_entry.runtime_data.manager is manager
            assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
            assert mock_config_entry.state is ConfigEntryState.NOT_LOADED
            assert not manager.connected
            assert mock_connect.await_count == 2

        return check

    @pytest.mark.parametrize(
        ("target", "error"),
        [
            (query.Power(Zone.MAIN), OnkyoConnectionError("priming write failed")),
            (POSITION, OSError("position write failed")),
            (POSITION, RuntimeError("Write called on receiver in CLOSED state")),
        ],
        ids=["priming", "position", "closed"],
    )
    async def test_failed_session_write(
        self,
        target,
        error,
        hass,
        mock_config_entry,
        mock_receiver,
        read_queue,
        caplog,
        check_recovery,
    ):
        """Fail a priming write or the position query issued on a transport change."""
        send = mock_receiver.write
        failed = False

        async def write(message):
            nonlocal failed
            if message == target and not failed:
                failed = True
                raise error
            await send(message)

        if target != POSITION:
            mock_receiver.write = write
        await setup_integration(hass, mock_config_entry)
        manager = mock_config_entry.runtime_data.manager
        if target == POSITION:
            await receive_messages(read_queue, NET)
            mock_receiver.write = write
            await receive_messages(read_queue, PLAY)
        assert failed
        await check_recovery(manager)
        if isinstance(error, RuntimeError):
            assert any(r.exc_info and r.exc_info[1] is error for r in caplog.records)

    @pytest.mark.parametrize("callback", ["update", "disconnect"])
    async def test_failed_callback(
        self, callback, hass, mock_config_entry, read_queue, caplog, check_recovery
    ):
        """An unexpected callback error has a traceback and permits recovery."""
        error = ValueError("broken callback")

        async def fail_once(*_args):
            callbacks.remove(fail_once)
            raise error

        await setup_integration(hass, mock_config_entry)
        manager = mock_config_entry.runtime_data.manager
        callbacks = getattr(manager.callbacks, callback)
        callbacks.append(fail_once)
        cleanup = asyncio.Event()

        async def notify():
            cleanup.set()

        manager.callbacks.disconnect.append(notify)
        await receive_messages(read_queue, PLAY if callback == "update" else None)
        assert cleanup.is_set()
        await check_recovery(manager)
        assert any(r.exc_info and r.exc_info[1] is error for r in caplog.records)

    async def test_unconfirmed_next_track_is_sent_once(
        self, hass, mock_config_entry, mock_receiver, read_queue, check_recovery
    ):
        """A key that may already have reached the receiver is never replayed."""
        await setup_integration(hass, mock_config_entry)
        manager = mock_config_entry.runtime_data.manager
        await receive_messages(read_queue, NET, PLAY)
        send = mock_receiver.write
        keys = []

        async def fail_drain(message):
            if message == command.NetOperation(command.NetOperation.Param.NEXT):
                keys.append(message)
                read_queue.put_nowait(None)
                raise OnkyoConnectionError("transport write failed")
            await send(message)

        mock_receiver.write = fail_drain
        with pytest.raises(OnkyoConnectionError):
            await hass.services.async_call(
                "media_player",
                SERVICE_MEDIA_NEXT_TRACK,
                {ATTR_ENTITY_ID: ENTITY_ID},
                blocking=True,
            )
        await check_recovery(manager)
        assert len(keys) == 1

    async def test_disconnect_during_entity_registration(
        self, hass, mock_config_entry, mock_receiver, mock_connect, read_queue, writes
    ):
        """A failed first entity query keeps the player registered for recovery."""
        send = mock_receiver.write
        failed = False

        async def fail_first_volume_query(message):
            nonlocal failed
            if message == query.Volume(Zone.MAIN) and not failed:
                failed = True
                read_queue.put_nowait(None)
                raise OnkyoConnectionError("first entity query failed")
            await send(message)

        mock_receiver.write = fail_first_volume_query
        await setup_integration(hass, mock_config_entry)
        await _settle()
        assert failed and mock_connect.await_count == 2
        await receive_messages(read_queue, POWER, NET, PLAY)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY_ID).state == STATE_PLAYING
        writes.clear()
        await hass.services.async_call(
            "media_player",
            SERVICE_MEDIA_NEXT_TRACK,
            {ATTR_ENTITY_ID: ENTITY_ID},
            blocking=True,
        )
        assert writes == [command.NetOperation(command.NetOperation.Param.NEXT)]
