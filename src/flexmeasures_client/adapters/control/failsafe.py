"""The safe limits devices fall back on."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from flexmeasures_client.adapters.base import Limit
from flexmeasures_client.adapters.control.base import _LoopBase


class _Failsafe(_LoopBase):
    """The safe limits devices fall back on."""

    async def _apply_failsafes(self, now: datetime, failing: Mapping[str, str]) -> None:
        """Give each device in ``failing`` its safe limit, for the failsafe span; ``failing`` says why, per device key."""
        for key, reason in failing.items():
            state = self._devices[key]
            self.logger.warning(
                f"Device {key!r} falls back on its safe limit: {reason}."
            )
            until = now + self.failsafe_span
            if not await self._apply(
                key, lambda: [self.host.failsafe_limit(key, now, until)]
            ):
                continue
            state.failsafe = reason
            state.failsafe_until = until
            state.following = False

    async def _apply(self, key: str, limits: Callable[[], Sequence[Limit]]) -> bool:
        """Give a device its limits, and return whether that worked.

        One device that cannot be reached must not keep the others from getting their limits, nor end the loop; it is tried again on the next tick.
        """
        try:
            await self.host.apply(key, limits())
        except Exception as exc:  # noqa: B902 - an adapter may raise anything
            self.logger.warning(
                f"Could not give device {key!r} its limits: {exc!r}; trying again on the next tick."
            )
            return False
        return True
