"""
LEC Result Models.
Maps to Conformal's `COMPARE` and `REPORT COMPARE DATA` outputs.
"""
import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel


class LECVerdict(str, Enum):
    EQUIVALENT = "Equivalent"       # Conformal: EQ - every compare point proven
    NONEQUIVALENT = "Nonequivalent" # Conformal: NEQ - a concrete counterexample was found
    ABORT = "Abort"                 # Conformal: Abort - setup error, timeout, or unproven
                                    # points with no counterexample within the bound
    INCONCLUSIVE = "Inconclusive"   # nothing to compare (no matching compare points)

class LECResult(BaseModel):
    verdict: LECVerdict
    message: str = ""
    compare_points: int = 0
    unmapped_points: int = 0
    abort_points: int = 0
    nonequivalent_points: int = 0
    counterexample: str = ""
    # Signals whose compare points are not proven, e.g. "acc[15:0]", and golden
    # registers that no register in the revised design matches by name.
    unproven_signals: list[str] = []
    unmatched_registers: list[str] = []
    yosys_log: str = ""


_PORT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


@dataclass(frozen=True)
class ResetSpec:
    """A top-level reset input and the level that asserts it."""

    signal: str
    active_high: bool = True

    def __post_init__(self) -> None:
        if not _PORT_NAME_RE.match(self.signal):
            raise ValueError(f"Invalid reset port name '{self.signal}'.")

    @property
    def asserted(self) -> int:
        return 1 if self.active_high else 0
