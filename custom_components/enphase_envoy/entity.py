"""Shared entity behaviour for the Enphase Envoy integration."""

from __future__ import annotations

from typing import Any

from .helpers import async_set_dpel


class EnvoyDpelEntityMixin:
    """Behaviour shared by the DPEL switch, number and select.

    The entities stay available when the Envoy does not report the DPEL
    settings. They then show the last known settings as an assumed state.
    """

    @property
    def assumed_state(self) -> bool:
        """Return True when the Envoy does not confirm the DPEL state."""
        return self.reader.dpel_is_assumed

    async def _async_set_dpel(self, **settings: Any) -> None:
        """Send a DPEL change to the Envoy."""
        await async_set_dpel(self.coordinator, self.reader, **settings)
