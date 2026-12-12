"""Onkyo receiver."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import contextlib
from dataclasses import dataclass, field
import logging
import socket
from typing import TYPE_CHECKING

from homeassistant.components import network
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ._vendor import aioonkyo
from ._vendor.aioonkyo import (
    Instruction,
    Receiver,
    ReceiverInfo,
    Status,
    Zone,
    command,
    connect,
    instruction,
    query,
    status,
)
from ._vendor.aioonkyo.protocol import OnkyoConnectionError
from .const import DEVICE_DISCOVERY_TIMEOUT, DEVICE_INTERVIEW_TIMEOUT, DOMAIN, ZONES
from .profile import ReceiverProfile

if TYPE_CHECKING:
    from . import OnkyoConfigEntry

_LOGGER = logging.getLogger(__name__)

# FORK: a standby connection can reset on its first write. Require a receiver
# acknowledgement, and replay only the idempotent power-on command.
POWER_ON_TIMEOUT = 15
POWER_ON_RETRY_INTERVAL = 3

# FORK: in standby the receiver can forget the connection without a FIN or RST.
# Nothing is written unprompted, so the reader would wait on the dead socket
# indefinitely. A keepalive probe draws a RST instead, and the loop reconnects.
KEEPALIVE_IDLE = 30
KEEPALIVE_INTERVAL = 10
KEEPALIVE_COUNT = 3

# FORK: aioonkyo backs off refused connections. Also pace accepted sessions
# that end before they can deliver status.
MIN_SESSION_INTERVAL = 1
MAX_SESSION_INTERVAL = 30


@dataclass
class Callbacks:
    """Receiver callbacks."""

    connect: list[Callable[[bool], Awaitable[None]]] = field(default_factory=list)
    disconnect: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    update: list[Callable[[Status], Awaitable[None]]] = field(default_factory=list)

    def clear(self) -> None:
        """Clear all callbacks."""
        self.connect.clear()
        self.disconnect.clear()
        self.update.clear()


class ReceiverManager:
    """Receiver manager."""

    hass: HomeAssistant
    entry: OnkyoConfigEntry
    info: ReceiverInfo
    receiver: Receiver | None = None
    connected: bool = False
    callbacks: Callbacks

    _started: asyncio.Event

    def __init__(
        self, hass: HomeAssistant, entry: OnkyoConfigEntry, info: ReceiverInfo
    ) -> None:
        """Init receiver manager."""
        self.hass = hass
        self.entry = entry
        self.info = info
        self.profile = ReceiverProfile()
        self.callbacks = Callbacks()
        self._started = asyncio.Event()
        self._unloading = False
        self._power_requests: dict[Zone, Instruction] = {}
        self._power_wakes: set[asyncio.Event] = set()

    async def start(self) -> Awaitable[None] | None:
        """Start the receiver manager run.

        Returns `None`, if everything went fine.
        Returns an awaitable with exception set, if something went wrong.
        """
        manager_task = self.entry.async_create_background_task(
            self.hass, self._run(), "run_connection"
        )
        wait_for_started_task = asyncio.create_task(self._started.wait())
        done, _ = await asyncio.wait(
            (manager_task, wait_for_started_task), return_when=asyncio.FIRST_COMPLETED
        )
        if manager_task in done:
            # Something went wrong, so let's return the manager task,
            # so that it can be awaited to error out
            wait_for_started_task.cancel()
            await asyncio.wait((wait_for_started_task,))
            return manager_task

        return None

    async def _run(self) -> None:
        """Run the connection to the receiver."""
        # FORK: recover from failures inside an established session. Leave
        # initial connect errors to start() and Home Assistant's setup retry.
        reconnect = False
        interval = MIN_SESSION_INTERVAL
        loop = asyncio.get_running_loop()
        while True:
            try:
                async with connect(self.info, retry=reconnect) as self.receiver:
                    opened = loop.time()
                    received_status = False
                    self.connected = True
                    if not reconnect:
                        self._started.set()
                    else:
                        _LOGGER.info("Reconnected: %s", self.info)

                    try:
                        self._enable_keepalive()
                        await self.on_connect(reconnect=reconnect)
                        while message := await self.receiver.read():
                            received_status = True
                            await self.on_update(message)
                    except (OnkyoConnectionError, OSError) as exc:
                        _LOGGER.debug("Receiver session interrupted: %s", exc)
                    except Exception:
                        _LOGGER.exception("Receiver session failed: %s", self.info)
            finally:
                self.connected = False
                _LOGGER.info("Disconnected: %s", self.info)
                await self.on_disconnect()

            reconnect = True
            if received_status:
                interval = MIN_SESSION_INTERVAL
            # A long-lived session has already satisfied the minimum interval.
            if (remaining := opened + interval - loop.time()) > 0:
                await asyncio.sleep(remaining)
            if not received_status:
                interval = min(interval * 2, MAX_SESSION_INTERVAL)

    def _enable_keepalive(self) -> None:
        """Probe an idle connection so a silently dropped one fails the read."""
        assert self.receiver is not None
        # aioonkyo does not expose the socket; its writer is private. If a
        # later aioonkyo moves it, run without keepalive rather than fail setup.
        writer = getattr(self.receiver, "_writer", None)
        sock = (
            writer.get_extra_info("socket")
            if isinstance(writer, asyncio.StreamWriter)
            else None
        )
        if sock is None:
            _LOGGER.warning(
                "Cannot reach the aioonkyo socket; a connection the receiver "
                "drops silently in standby will not be detected"
            )
            return
        # TCP_KEEPALIVE is the macOS name, for the tests.
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.IPPROTO_TCP, idle, KEEPALIVE_IDLE)
            sock.setsockopt(
                socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTERVAL
            )
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_COUNT)
        except OSError as err:
            _LOGGER.warning("Could not enable TCP keepalive: %s", err)

    async def on_connect(self, reconnect: bool) -> None:
        """Receiver (re)connected."""

        # Discover what zones are available for the receiver by querying the power.
        # If we get a response for the specific zone, it means it is available.
        for zone in ZONES:
            await self.write(query.Power(zone))

        await self.write(instruction.Raw(b"NRI", b"QSTN"))
        for callback in self.callbacks.connect:
            await callback(reconnect)

    async def on_disconnect(self) -> None:
        """Receiver disconnected."""
        # FORK: a failed cleanup must not strand later callbacks or replace
        # the original connection refusal or cancellation.
        self.profile = ReceiverProfile()
        for callback in tuple(self.callbacks.disconnect):
            try:
                await callback()
            except Exception:
                _LOGGER.exception("Receiver disconnect callback failed: %s", self.info)

    async def on_update(self, message: Status) -> None:
        """New message from the receiver."""
        if isinstance(message, status.Raw) and message.raw_code == b"NRI":
            if (profile := ReceiverProfile.parse(message.parameter)) is not None:
                self.profile = profile
        for callback in self.callbacks.update:
            await callback(message)

    async def write(self, message: Instruction) -> None:
        """Write message to the receiver."""
        if isinstance(message, command.Power):
            self._power_requests[message.zone] = message
            self._wake_power_on()  # a pending power-on is now superseded
            if message.param == command.Power.Param.ON:
                await self._write_power_on(message)
                return
        assert self.receiver is not None
        await self.receiver.write(message)

    async def _write_power_on(self, message: command.Power) -> None:
        """Keep a power-on request alive through a stale standby connection."""
        wake = asyncio.Event()
        confirmed = False

        async def update(reply: Status) -> None:
            nonlocal confirmed
            if (
                isinstance(reply, status.Power)
                and reply.zone == message.zone
                and reply.param == status.Power.Param.ON
            ):
                confirmed = True
                wake.set()

        async def connected(_reconnect: bool) -> None:
            wake.set()

        async def disconnected() -> None:
            wake.set()

        self.callbacks.update.append(update)
        self.callbacks.connect.append(connected)
        self.callbacks.disconnect.append(disconnected)
        self._power_wakes.add(wake)
        try:
            async with asyncio.timeout(POWER_ON_TIMEOUT):
                while not confirmed:
                    if self._unloading:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN, translation_key="unloading"
                        )
                    if self._power_requests.get(message.zone) is not message:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="power_on_superseded",
                        )
                    wake.clear()
                    if self.connected and self.receiver is not None:
                        try:
                            await self.receiver.write(message)
                        except OnkyoConnectionError, OSError, RuntimeError:
                            # FORK: aioonkyo also raises RuntimeError if a
                            # concurrent write has already closed the receiver.
                            # The manager's reader owns reconnecting. Never open
                            # a second connection: this receiver evicts the first.
                            _LOGGER.debug(
                                "Power-on write failed; waiting for reconnect"
                            )
                    if not confirmed:
                        with contextlib.suppress(TimeoutError):
                            async with asyncio.timeout(POWER_ON_RETRY_INTERVAL):
                                await wake.wait()
        except TimeoutError as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="power_on_timeout",
                translation_placeholders={"timeout": str(POWER_ON_TIMEOUT)},
            ) from exc
        finally:
            self._power_wakes.discard(wake)
            # Unload clears the callback lists while service calls may be waiting.
            for callbacks, callback in (
                (self.callbacks.update, update),
                (self.callbacks.connect, connected),
                (self.callbacks.disconnect, disconnected),
            ):
                with contextlib.suppress(ValueError):
                    callbacks.remove(callback)

    def start_unloading(self) -> None:
        """Start unloading."""
        self._unloading = True
        self.callbacks.clear()
        self._wake_power_on()

    def _wake_power_on(self) -> None:
        """Make pending power-on waits re-check whether to continue."""
        for wake in self._power_wakes:
            wake.set()


async def async_interview(host: str) -> ReceiverInfo:
    """Interview the receiver."""
    async with asyncio.timeout(DEVICE_INTERVIEW_TIMEOUT):
        return await aioonkyo.interview(host)


async def async_discover(hass: HomeAssistant) -> Iterable[ReceiverInfo]:
    """Discover receivers."""
    all_infos: dict[str, ReceiverInfo] = {}

    async def collect_infos(address: str) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            async with asyncio.timeout(DEVICE_DISCOVERY_TIMEOUT):
                async for info in aioonkyo.discover(address):
                    all_infos.setdefault(info.identifier, info)

    broadcast_addrs = await network.async_get_ipv4_broadcast_addresses(hass)
    tasks = [collect_infos(str(address)) for address in broadcast_addrs]

    await asyncio.gather(*tasks)

    return all_infos.values()
