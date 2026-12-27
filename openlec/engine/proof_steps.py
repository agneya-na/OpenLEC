"""Proof steps for the compare points that are open after setup.

``LECEngine`` pairs the two designs into one module of ``$equiv`` cells (the
compare points), lowered to gates, and saves it as ``PAIRED``. The steps here
work on saved files, so a step that runs out of time loses only its own work:

1. ABC merges logic that is equal on both sides (saved as ``MERGED``),
2. induction over the whole merged design,
3. a check of the paired design that treats golden X as don't-care,
4. if step 2 ran out of time: one small proof per signal, several at a time.

Every ``$equiv`` output drives both designs, so a point left out of a proof is a
free input there. That can only make a proof fail, never succeed wrongly.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openlec.engine.yosys_runner import YosysCancelled, YosysError, YosysRunner, quote_path

logger = logging.getLogger(__name__)

DEFAULT_PART_TIMEOUT_SECONDS = 60.0
MAX_PART_POINTS = 32

PAIRED = "paired.il"
MERGED = "merged.il"

# ABC's default script has an exact proof step that can run for hours on
# multipliers. These commands give up on hard logic instead.
_MERGE = (
    "abc -g AND,XOR,MUX -script +strash;ifraig;scorr;map\n"
    "opt_clean\n"
    "opt_merge -share_all\n"
    "opt_clean\n"
)

REGISTERS_MARK = "OPENLEC-GOLDEN-REGISTERS"
OUTPUTS_MARK = "OPENLEC-OUTPUTS"
WIRES_MARK = "OPENLEC-WIRES"
END_MARK = "OPENLEC-END"

_UNPROVEN_RE = re.compile(r"^\s*Unproven \$equiv (\S+): (\S+(?: \[\d+\])?)", re.MULTILINE)
_COUNT_RE = re.compile(r"Of those cells \d+ are proven and (\d+) are unproven")
_BIT_RE = re.compile(r"^(.*?)(?: ?\[(\d+)\])?$")

Points = dict[str, str]  # compare point id -> golden signal bit, e.g. "acc[3]"


# ---------------------------------------------------------------- log parsing
def unproven_points(log: str) -> Points | None:
    """The points the last ``equiv_status`` in the log lists as unproven.

    None when the log has no summary, or when the list does not match its
    count: a point that cannot be read must never be taken for a proven one.
    """
    tail = log[max(log.rfind("Executing EQUIV_STATUS pass"), 0):]
    if re.search(r"Found 0 \$equiv cells in", tail):
        return {}
    count = _COUNT_RE.search(tail)
    points = {name.lstrip("\\"): _bit_name(sig) for name, sig in _UNPROVEN_RE.findall(tail)}
    if count is None or int(count.group(1)) != len(points):
        return None
    return points


def _bit_name(sig: str) -> str:
    base, _, index = sig.lstrip("\\").partition(" ")
    return base.removesuffix("_gold") + index


def signal_name(bit: str) -> str:
    """"acc[3]" -> "acc"."""
    match = _BIT_RE.match(bit)
    assert match is not None
    return match.group(1)


def signal_ranges(bits: Iterable[str]) -> list[str]:
    """["a[0]", "a[1]", "b"] -> ["a[1:0]", "b"], sorted by name."""
    indexes: dict[str, set[int]] = {}
    for bit in bits:
        match = _BIT_RE.match(bit)
        assert match is not None
        found = indexes.setdefault(match.group(1), set())
        if match.group(2) is not None:
            found.add(int(match.group(2)))
    names: list[str] = []
    for base in sorted(indexes):
        todo = sorted(indexes[base], reverse=True)
        if not todo:
            names.append(base)
        while todo:
            high = low = todo.pop(0)
            while todo and todo[0] == low - 1:
                low = todo.pop(0)
            names.append(f"{base}[{high}]" if high == low else f"{base}[{high}:{low}]")
    return names


def _marked_names(log: str, mark: str) -> set[str]:
    """Object names that ``select -list`` printed between a mark and END_MARK."""
    match = re.search(rf"^{mark}\s*$(.*?)^{END_MARK}\s*$", log, re.MULTILINE | re.DOTALL)
    lines = match.group(1).splitlines() if match else []
    return {ln.strip().split("/", 1)[1] for ln in lines if "/" in ln and "$" not in ln}


def golden_registers(log: str) -> set[str]:
    """Names of the golden registers that the setup script lists."""
    return _marked_names(log, REGISTERS_MARK)


def internal_signals(log: str, points: Points) -> set[str]:
    """Names among the points that are neither a register nor an output of the golden design."""
    outputs = _marked_names(log, OUTPUTS_MARK)
    if not outputs:  # the list is missing, so nothing is known to be internal
        return set()
    return {signal_name(bit) for bit in points.values()} - outputs - golden_registers(log)


def unmatched_registers(log: str) -> list[str]:
    """Golden registers that ``equiv_make`` found no equally named partner for.

    A paired signal ``x`` leaves a wire ``x`` next to ``x_gold``; an unpaired
    one only leaves ``x_gold``.
    """
    wires = _marked_names(log, WIRES_MARK)
    registers = golden_registers(log)
    return sorted(r for r in registers if f"{r}_gold" in wires and r not in wires)


# ---------------------------------------------------------------- steps
class ProofSteps:
    """Runs the steps on one saved pair of designs."""

    def __init__(
        self,
        runner: YosysRunner,
        workdir: Path,
        total: int,
        part_timeout_seconds: float | None = DEFAULT_PART_TIMEOUT_SECONDS,
        jobs: int = 1,
    ) -> None:
        self.runner = runner
        self.workdir = workdir
        self.total = total
        self.part_timeout_seconds = part_timeout_seconds
        self.jobs = jobs
        self.log = ""

    def merge(self, points: Points) -> Points | None:
        """Step 1 alone: points still open, or None when it did not finish."""
        save = f"write_rtlil {quote_path(self.workdir / MERGED)}\n"
        return self._step(points, PAIRED, _MERGE + save, "merging equal logic")

    def run(self, points: Points) -> Points:
        """Try to prove the points; returns those that are still open."""
        self._progress(points)
        merged = self.merge(points)
        design = PAIRED if merged is None else MERGED
        left = points if merged is None else merged
        if not left:
            return left
        whole = self._step(left, design, "equiv_simple\nequiv_induct\n", "whole design")
        left = left if whole is None else whole
        if left:
            aware = self._step(left, PAIRED, "equiv_simple -undef -short -seq 3\n", "X-aware check")
            left = left if aware is None else aware
        if left and whole is None:
            left = self._run_parts(left, design)
        return left

    def _progress(self, points: Points) -> None:
        logger.info("LEC: %d of %d compare points proven", self.total - len(points), self.total)

    def _step(self, points: Points, design: str, commands: str, label: str) -> Points | None:
        """Points still open after a step, or None when it did not finish."""
        script = f"read_rtlil {quote_path(self.workdir / design)}\n{commands}equiv_status\n"
        try:
            log = self.runner.run_script(script, self.part_timeout_seconds)
        except YosysCancelled:
            raise
        except YosysError as exc:
            logger.info("LEC: %s not finished: %s", label, exc)
            self.log += exc.log
            return None
        self.log += log
        still = unproven_points(log)
        if still is None:
            logger.info("LEC: %s: could not read the result", label)
            return None
        left = {k: v for k, v in points.items() if k in still}
        self._progress(left)
        return left

    # ------------------------------------------------------------ parts
    def _part_script(self, part: Points, design: str) -> str:
        cells = " ".join(f"equiv/c:{name}" for name in part)
        return (
            f"read_rtlil {quote_path(self.workdir / design)}\n"
            f"select -set part {cells}\n"
            # The part's points plus the logic that feeds them, up to the next points.
            "select @part @part %ci1 %ci*:-$equiv\n"
            "equiv_induct -seq 1\n"
            "select -clear\n"
            "equiv_status\n"
        )

    def _run_parts(self, points: Points, design: str) -> Points:
        parts = split_parts(points)
        limit = self.part_timeout_seconds
        total_limit = self.runner.timeout_seconds
        deadline = None if total_limit is None else time.monotonic() + total_limit
        logger.info("LEC: checking %d parts, %d at a time%s", len(parts), self.jobs,
                    f", up to {limit:g}s each" if limit else "")

        def prove(part: Points) -> tuple[Points, str, str]:
            if deadline is not None and time.monotonic() >= deadline:
                return part, "not checked, time ran out", ""
            start = time.monotonic()
            try:
                log = self.runner.run_script(self._part_script(part, design), limit)
            except YosysCancelled:
                raise
            except YosysError as exc:
                return part, f"not finished: {exc}", exc.log
            still = unproven_points(log)
            if still is None:
                return part, "could not read the result", log
            left = {k: v for k, v in part.items() if k in still}
            state = f"{len(left)} of {len(part)} points unproven" if left else "proven"
            return left, f"{state} ({time.monotonic() - start:.1f}s)", log

        open_points: Points = {}
        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            for i, (part, result) in enumerate(zip(parts, pool.map(prove, parts)), 1):
                left, state, log = result
                name = ", ".join(signal_ranges(part.values()))
                logger.info("LEC: part %d/%d %s: %s", i, len(parts), name, state)
                self.log += log
                open_points.update(left)
        self._progress(open_points)
        return open_points


def split_parts(points: Points, max_points: int = MAX_PART_POINTS) -> list[Points]:
    """One part per signal; wide signals become several parts."""
    by_signal: dict[str, list[tuple[int, str, str]]] = {}
    for name, bit in points.items():
        match = _BIT_RE.match(bit)
        assert match is not None
        by_signal.setdefault(match.group(1), []).append((int(match.group(2) or 0), name, bit))
    parts: list[Points] = []
    for base in sorted(by_signal):
        bits = sorted(by_signal[base])
        for i in range(0, len(bits), max_points):
            parts.append({name: bit for _, name, bit in bits[i:i + max_points]})
    return parts
