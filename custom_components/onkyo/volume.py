"""Translate capped volume increases into absolute, receiver-safe steps."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from time import monotonic

from ._vendor.aioonkyo import Instruction, Zone, command, query

# A new button press after a burst with no feedback must ask where the
# receiver ended up. A full ramp takes at most 200 receiver steps.
VOLUME_REPORT_TIMEOUT = 4
MAX_PENDING_VOLUMES = 201


class CappedVolume:
    """Track sent targets until acknowledged on one zone of one connection."""

    def __init__(
        self, zone: Zone, ceiling: int, write: Callable[[Instruction], Awaitable[None]]
    ) -> None:
        self._zone = zone
        self._ceiling = ceiling
        self._write = write
        self._lock = asyncio.Lock()
        self._reported: int | None = None
        # None marks a relative DOWN or an uncertain write. Its result must
        # come from the receiver before another UP can use it as a baseline.
        self._pending: deque[int | None] = deque(maxlen=MAX_PENDING_VOLUMES)
        self._last_write = 0.0

    def invalidate(self) -> None:
        """Forget the old session or power cycle."""
        self._reported = None
        self._pending.clear()

    def reported(self, value: int) -> None:
        """Consume echoes in wire order and accept independent remote changes."""
        if self._pending and self._pending[0] is None:
            self._pending.popleft()
        elif value in self._pending:
            # Some models report only the final value of a burst.
            while self._pending.popleft() != value:
                pass
        elif value != self._reported:
            self._pending.clear()
        self._reported = value

    async def send(self, param: int | command.Volume.Param) -> bool:
        """Return whether a volume command was sent (it can also unmute the amp)."""
        async with self._lock:
            if (
                self._pending
                and monotonic() - self._last_write >= VOLUME_REPORT_TIMEOUT
            ):
                self.invalidate()
            if param is command.Volume.Param.UP:
                base = self._pending[-1] if self._pending else self._reported
                if base is None:
                    await self._write(query.Volume(self._zone))
                    return False
                if base >= self._ceiling:
                    return False
                param = base + 1
            target = param if isinstance(param, int) else None
            self._pending.append(target)
            self._last_write = monotonic()
            sent = False
            try:
                await self._write(command.Volume(self._zone, param))
                sent = True
            finally:
                if not sent:
                    self._reported = None
                    if self._pending and self._pending[-1] == target:
                        self._pending[-1] = None
                    else:
                        self._pending.append(None)
            return True
