"""Design metrics (single source of truth)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DesignMetrics:
    delay_ns: float = 0.0
    power_uw: float = 0.0
    area_cells: int = 0
    # Set when OpenSTA measured the design (source "OpenSTA"); the defaults
    # mean the built-in heuristic estimates.
    slack_ns: float | None = None
    area: float | None = None
    source: str = "heuristic"
    detail: str = ""

    @property
    def from_sta(self) -> bool:
        return self.source == "OpenSTA"

    def describe(self) -> str:
        """One line for reports."""
        text = f"delay={self.delay_ns}ns power={self.power_uw}uW cells={self.area_cells}"
        if self.area is not None:
            text += f" area={self.area:g}"
        if self.from_sta:
            return text + " (OpenSTA" + (f": {self.detail}" if self.detail else "") + ")"
        return text + " (heuristic estimates)"

    def within_budget(self, delay_budget_ns: float, power_budget_uw: float) -> bool:
        return self.delay_ns <= delay_budget_ns and self.power_uw <= power_budget_uw


Metrics = DesignMetrics  # backward-compatible alias
