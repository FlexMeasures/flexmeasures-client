"""The safe limits devices fall back on."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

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
            limit = self.host.failsafe_limit(key, now, now + self.failsafe_span)
            await self.host.apply(key, [limit])
            state.failsafe = reason
            state.following = False
