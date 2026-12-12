"""Set NET repeat and shuffle using feedback from the receiver's toggle keys."""

import asyncio
from collections.abc import Awaitable, Callable

from homeassistant.components.media_player import RepeatMode
from homeassistant.exceptions import HomeAssistantError

from ._vendor.aioonkyo import Instruction, command, query
from ._vendor.aioonkyo.protocol import OnkyoConnectionError
from .const import DOMAIN
from .net_metadata import NetMetadata

REPORT_GRACE = 1
CONTROL_TIMEOUT = 8


class NetControl:
    """Serialize requests for a single toggle in one playback context."""

    def __init__(
        self,
        key: command.NetOperation.Param,
        net: NetMetadata,
        write: Callable[[Instruction], Awaitable[None]],
    ) -> None:
        self._key = key
        self._net = net
        self._write = write
        self._lock = asyncio.Lock()
        self._report = asyncio.Event()
        self._generation = 0
        self._needs_report = False

    def notify(self, *, context_changed: bool = False) -> None:
        """Wake waiters on feedback, fencing calls that lost their playback context."""
        if context_changed or self._state()[1] is None:
            self._generation += 1
        self._needs_report = False
        self._report.set()

    def _state(self) -> tuple[str | None, bool | RepeatMode | None]:
        if self._key == command.NetOperation.Param.RANDOM:
            return self._net.shuffle_code, self._net.shuffle
        return self._net.repeat_code, self._net.repeat

    async def set(self, target: bool | RepeatMode, entity_id: str) -> None:
        """Send at most one key per observed mode, with one query for missing feedback."""
        generation = self._generation
        error = HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="net_control_unconfirmed",
            translation_placeholders={"entity_id": entity_id},
        )

        def check_context() -> None:
            if generation != self._generation or self._state()[1] is None:
                raise error

        async def wait_for_change(before: str | None) -> None:
            check_context()
            while self._state()[0] == before:
                await self._report.wait()
                self._report.clear()
                check_context()

        request = query.NetPlayStatus()
        async with self._lock:
            check_context()
            outstanding = False
            try:
                async with asyncio.timeout(CONTROL_TIMEOUT):
                    if self._needs_report:
                        # A previous send failed or timed out. Establish a new
                        # baseline before deciding whether this request needs a key.
                        self._report.clear()
                        await self._write(request)
                        await self._report.wait()
                        check_context()

                    seen = set()
                    while (state := self._state())[1] != target:
                        before = state[0]
                        if before in seen or (
                            seen and self._key == command.NetOperation.Param.RANDOM
                        ):
                            raise error
                        seen.add(before)
                        self._report.clear()
                        outstanding = True
                        await self._write(command.NetOperation(self._key))
                        try:
                            async with asyncio.timeout(REPORT_GRACE):
                                await wait_for_change(before)
                        except TimeoutError:
                            check_context()
                            await self._write(request)
                            await wait_for_change(before)
                        outstanding = False
            except (TimeoutError, OSError, OnkyoConnectionError, RuntimeError) as exc:
                raise error from exc
            finally:
                if outstanding and self._generation == generation:
                    # Also fence calls queued behind an interrupted key press.
                    self._generation += 1
                    self._needs_report = True
