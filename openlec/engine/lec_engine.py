"""SAT-based Logic Equivalence Checking on top of Yosys.

The check runs in two phases (Conformal analogue in brackets):

1. Prove   [READ DESIGN / ANALYZE SETUP / COMPARE]
   Each design is read into its own Yosys design (``design -stash``), so
   designs that share submodule names never collide, then flattened.
   ``equiv_make`` pairs signals by name; every pair is a compare point and also
   cuts the logic, so each proof only spans the logic between compare points.
   Cells that are the same on both sides are merged, and the rest is lowered to
   simple gates. Open points go through ``proof_steps``: ABC merges logic that
   is equal on both sides, which settles most of them; then induction over the
   whole design, an X-aware check, and, when the design is too big for that,
   separate proofs per signal. Each step has a time limit.
2. Refute  [ANALYZE ABORT]
   Only when compare points stay unproven: a miter of the two designs is
   bounded-model-checked from an all-zero initial state. A model is a real
   counterexample (NONEQUIVALENT). No model within the bound means the
   result is inconclusive (ABORT), and the unproven signals are listed.

With a reset (``ResetSpec``) the bounded check starts from unknown registers and
asserts the reset for the first cycle, so it explores states reachable from reset, and it also
runs after a successful proof. ``equiv_induct`` proves only the induction
step (the designs never diverge once their outputs agree); the reset-based
bounded check supplies the missing base case, so two designs that differ
right after reset (for example in a reset value) are reported NONEQUIVALENT.

A proven point means "equal now if every point was equal before", so points
proven by different steps can be combined, but only a run where *all* points
are proven is EQUIVALENT.

The verdict comes from the counts that ``equiv_status`` prints and from the
SAT result line, not from searching the log for keywords.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

from openlec.engine.design_source import NetlistLike, as_source
from openlec.engine.eqy_engine import EqyEngine
from openlec.engine.proof_steps import (
    DEFAULT_PART_TIMEOUT_SECONDS,
    END_MARK,
    OUTPUTS_MARK,
    PAIRED,
    REGISTERS_MARK,
    WIRES_MARK,
    Points,
    ProofSteps,
    internal_signals,
    signal_ranges,
    unmatched_registers,
    unproven_points,
)
from openlec.engine.yosys_runner import YosysError, YosysRunner, YosysTimeout, quote_path
from openlec.models.lec_result import LECResult, LECVerdict, ResetSpec
from openlec.models.schemas import VerificationContext

logger = logging.getLogger(__name__)

DEFAULT_BMC_DEPTH = 10
MAX_PAIRINGS = 4  # times to pair the designs, each time without more internal signals
SHORT_BMC_DEPTH = 3  # searched first
BACKENDS = ("auto", "native", "eqy")

_FOUND_RE = re.compile(r"Found (\d+) \$equiv cells in")
_STATUS_RE = re.compile(r"Of those cells (\d+) are proven and (\d+) are unproven")
_CEX_FOUND = "SAT proof finished - model found: FAIL!"
_CEX_TABLE_RE = re.compile(r"^[ \t]*Time[ \t]+Signal Name", re.MULTILINE)

# Public names of the wires that registers drive, and of the outputs.
_LIST_REGISTERS = (
    f"log {REGISTERS_MARK}\n"
    "select -list t:$*dff* t:$_*DFF* %u %co1:+[Q] w:* %i\n"
    f"log {END_MARK}\n"
    f"log {OUTPUTS_MARK}\n"
    "select -list o:*\n"
    f"log {END_MARK}\n"
)
# Plain flip-flops: the Yosys SAT passes do not model enable and reset pins.
_PLAIN_REGISTERS = "opt_expr\nopt_clean\nopt -nodffe -nosdff\ndffunmap\n"


def _free_start_cell(name: str, clock: str = "") -> str:
    """Techmap rule: a flip-flop without an initial value starts with a free 0 or 1."""
    port, pin = (f"{clock}, ", f".{clock}({clock}), ") if clock else ("", "")
    return (
        f"module \\{name} ({port}D, Q);\n"
        f"input {port}D; output Q;\n"
        "parameter _TECHMAP_WIREINIT_Q_ = 1'bx;\n"
        "wire _TECHMAP_FAIL_ = _TECHMAP_WIREINIT_Q_ !== 1'bx;\n"
        "wire openlec_start, q;\n"
        "(* init = 1'b0 *) wire started;\n"
        "\\$anyseq #(.WIDTH(1)) start (.Y(openlec_start));\n"
        f"\\{name} state ({pin}.D(D), .Q(q));\n"
        f"\\{name} flag ({pin}.D(1'b1), .Q(started));\n"
        "assign Q = started ? q : openlec_start;\n"
        "endmodule\n"
    )


_FREE_START_RULES = (
    "read_verilog -icells <<OPENLEC_RULES\n"
    + _free_start_cell("$_DFF_P_", "C")
    + _free_start_cell("$_DFF_N_", "C")
    + _free_start_cell("$_FF_")
    + "OPENLEC_RULES\ndesign -stash free_start\n"
)
_FREE_START = (
    "dffunmap\nsimplemap t:$dff t:$ff\ntechmap -max_iter 1 -map %free_start\n"
)


class LECEngine:
    """
    SAT-based Logic Equivalence Checking using Yosys.
    Maps to Conformal's `READ DESIGN`, `ANALYZE SETUP`, `COMPARE`, and `ANALYZE ABORT`.
    """

    def __init__(
        self,
        runner: YosysRunner | None = None,
        bmc_depth: int = DEFAULT_BMC_DEPTH,
        reset: ResetSpec | None = None,
        backend: str = "native",
        eqy: EqyEngine | None = None,
        part_timeout_seconds: float | None = DEFAULT_PART_TIMEOUT_SECONDS,
        jobs: int | None = None,
    ):
        if backend not in BACKENDS:
            raise ValueError(f"Unknown LEC engine '{backend}' (expected one of: "
                             f"{', '.join(BACKENDS)})")
        if bmc_depth < 1:
            raise ValueError("bmc_depth must be at least 1")
        if reset is not None and bmc_depth < 2:
            raise ValueError("bmc_depth must be at least 2 when a reset is given")
        if jobs is not None and jobs < 1:
            raise ValueError("jobs must be at least 1")
        self.runner = runner or YosysRunner()
        self.part_timeout_seconds = part_timeout_seconds
        self.jobs = jobs or min(4, os.cpu_count() or 1)
        self.bmc_depth = bmc_depth
        self.reset = reset
        self.backend = backend
        self.eqy = eqy

    # ------------------------------------------------------------------ scripts
    @staticmethod
    def _load_pair_script(
        golden: NetlistLike, revised: NetlistLike, top: str, for_proof: bool = False,
        free_start: bool = False,
    ) -> str:
        """READ DESIGN + ANALYZE SETUP: load each side in isolation as `gold` / `gate`.

        ``for_proof`` also lists the golden registers and simplifies the flip-flops.
        ``free_start`` lets the registers of the revised design start with any 0 or 1.
        """

        def prepare(design: NetlistLike, stash: str) -> str:
            return (
                as_source(design).read_script()
                + f"hierarchy -check -top {top}\n"
                "proc\n"
                "flatten\n"
                "memory\n"
                + (_LIST_REGISTERS if for_proof and stash == "gold" else "")
                + "async2sync\n"
                + (_PLAIN_REGISTERS if for_proof else "")
                + "opt_clean\n"
                + (_FREE_START if free_start and stash == "gate" else "")
                + f"design -stash {stash}\n"
            )

        return (
            (_FREE_START_RULES if free_start else "")
            + prepare(golden, "gold")
            + prepare(revised, "gate")
            + f"design -copy-from gold -as gold {top}\n"
            + f"design -copy-from gate -as gate {top}\n"
        )

    def _prove_script(
        self, golden: NetlistLike, revised: NetlistLike, top: str, workdir: Path,
        skip: Iterable[str] = (),
    ) -> str:
        """Pair up compare points, lower the logic to gates, and save the result.

        ``skip``: signals that are not paired, although both designs have the name.
        """
        # Signals are paired by name, so a private name leaves them out. "[" is
        # special in Yosys patterns; "?" stands for any character.
        patterns = [re.sub(r"[^\w.$]", "?", name) for name in sorted(skip)]
        hidden = " ".join(f"gate/w:{pattern}" for pattern in patterns)
        return self._load_pair_script(golden, revised, top, for_proof=True) + (
            (f"rename -hide {hidden}\n" if hidden else "") +
            "equiv_make gold gate equiv\n"
            "hierarchy -top equiv\n"
            "opt_clean\n"
            # Before lowering, which can order equal operators differently per side.
            "opt_merge -share_all\n"
            "opt_clean\n"
            "alumacc\n"
            "techmap\n"
            "opt_expr\n"
            "opt_merge -share_all\n"
            "opt_clean\n"
            "dffunmap\n"
            # Short, stable names, so that later steps can select single points.
            "rename -enumerate -pattern EQ_% t:$equiv\n"
            f"write_rtlil {quote_path(workdir / PAIRED)}\n"
            f"log {WIRES_MARK}\n"
            "select -list equiv/w:*\n"
            f"log {END_MARK}\n"
            "equiv_status\n"
        )

    def _refute_script(
        self, golden: NetlistLike, revised: NetlistLike, top: str, depth: int | None = None
    ) -> str:
        # After a reset, registers it does not set are unknown, as in a real start-up.
        # In the golden design they are X, which matches anything. In the revised
        # design they are any 0 or 1: X would spread through gates such as
        # (q & a) | (q & ~a), which always equals q, and cause a false alarm.
        free = self.reset is not None
        start = "-set-init-undef -set-def @starts" if free else "-set-init-zero"
        return self._load_pair_script(golden, revised, top, free_start=free) + (
            "miter -equiv -flatten -make_assert -make_outputs -ignore_gold_x gold gate miter\n"
            "hierarchy -top miter\n"
            + ("select -set starts w:*openlec_start*\n" if free else "") +
            # -enable_undef is required by -ignore_gold_x: without it the SAT model
            # is 2-valued, every golden 0 bit matches the X mask, and mismatches
            # where the golden output is 0 are silently ignored.
            # -set-def-inputs keeps the primary inputs defined (no X stimulus).
            f"sat -prove-asserts {start} -enable_undef -set-def-inputs "
            f"{self._reset_options()}"
            f"-seq {depth or self.bmc_depth} -show-inputs -show-outputs miter\n"
        )

    def _reset_options(self) -> str:
        """Assert the reset in cycle 1 and compare outputs from cycle 2 on."""
        if self.reset is None:
            return ""
        return f"-set-at 1 in_{self.reset.signal} {self.reset.asserted} -prove-skip 1 "

    def _start_description(self) -> str:
        if self.reset is None:
            return "from an all-zero initial state"
        level = "high" if self.reset.active_high else "low"
        return f"after asserting reset '{self.reset.signal}' (active {level}) in cycle 1"

    # ------------------------------------------------------------------ flow
    def run_equivalence_check(
        self, golden_rtl: NetlistLike, revised_rtl: NetlistLike, top_module: str
    ) -> LECResult:
        """Executes the complete LEC flow and returns a verdict.

        ``native``: the built-in Yosys flow only. ``eqy``: EQY only. ``auto``:
        the built-in flow, then EQY when it is installed and the built-in flow
        is inconclusive (ABORT / INCONCLUSIVE).
        """
        if self.backend == "eqy":
            return self._eqy_check(golden_rtl, revised_rtl, top_module)
        result = self._native_check(golden_rtl, revised_rtl, top_module)
        if (
            self.backend == "auto"
            and result.verdict in (LECVerdict.ABORT, LECVerdict.INCONCLUSIVE)
            and self.eqy is not None
            and self.eqy.available()
        ):
            logger.info("Built-in LEC inconclusive (%s); trying EQY.", result.message)
            fallback = self.eqy.run_equivalence_check(golden_rtl, revised_rtl, top_module)
            return fallback.model_copy(update={
                "message": f"{fallback.message} (built-in flow: {result.message})",
                "yosys_log": result.yosys_log + fallback.yosys_log,
            })
        return result

    def _eqy_check(self, golden: NetlistLike, revised: NetlistLike, top: str) -> LECResult:
        if self.eqy is None or not self.eqy.available():
            name = self.eqy.eqy_bin if self.eqy is not None else "eqy"
            return LECResult(
                verdict=LECVerdict.ABORT,
                message=f"EQY executable '{name}' not found (install it, e.g. from the "
                "OSS CAD Suite, or use --engine native).",
                abort_points=1,
            )
        return self.eqy.run_equivalence_check(golden, revised, top)

    def pair(self, golden: NetlistLike, revised: NetlistLike, top: str, workdir: Path,
             limit_seconds: float | None = None, skip: Iterable[str] = ()) -> str:
        """Save the paired designs in ``workdir`` for ``ProofSteps``; returns the log."""
        return self.runner.run_script(
            self._prove_script(golden, revised, top, workdir, skip), limit_seconds
        )

    def _native_check(
        self, golden_rtl: NetlistLike, revised_rtl: NetlistLike, top_module: str
    ) -> LECResult:
        with tempfile.TemporaryDirectory(prefix="openlec_lec_") as tmp:
            workdir = Path(tmp)
            try:
                prove_log = self.pair(golden_rtl, revised_rtl, top_module, workdir)
            except (RuntimeError, ValueError) as exc:  # Yosys failure or bad design source
                return self._failure("LEC setup failed", exc)

            total, unproven = self._parse_status(prove_log)
            points = unproven_points(prove_log)
            if total is None or unproven is None or points is None:
                return LECResult(
                    verdict=LECVerdict.ABORT,
                    message="Could not read the equiv_status summary from the Yosys log.",
                    yosys_log=prove_log,
                )
            if total == 0:
                return LECResult(
                    verdict=LECVerdict.INCONCLUSIVE,
                    message="No compare points: no matching outputs/registers to compare.",
                    yosys_log=prove_log,
                )
            if unproven:
                steps = ProofSteps(self.runner, workdir, total, self.part_timeout_seconds,
                                   self.jobs)
                points = steps.run(points)
                unproven = len(points)
                proven_total = self._prove_without_internal(
                    golden_rtl, revised_rtl, top_module, workdir, prove_log, points
                )
                prove_log += steps.log
                if proven_total is not None:
                    total, unproven, points = proven_total, 0, {}

        signals = signal_ranges(points.values())
        unmatched = unmatched_registers(prove_log) if unproven else []
        if unproven == 0 and self.reset is None:
            return LECResult(
                verdict=LECVerdict.EQUIVALENT,
                message=f"Designs are equivalent: all {total} compare points proven by SAT.",
                compare_points=total,
                yosys_log=prove_log,
            )

        # Points are unproven, or a reset was given and the base case still needs
        # checking: look for a concrete counterexample.
        try:
            bmc_log, depth = self._refute(golden_rtl, revised_rtl, top_module)
        except RuntimeError as exc:
            if self.reset is not None and f"in_{self.reset.signal}" in str(exc):
                prefix = f"Reset port '{self.reset.signal}' not found on top module '{top_module}'"
            else:
                prefix = (
                    f"{unproven} of {total} compare points unproven; "
                    "counterexample search failed"
                )
            result = self._failure(prefix, exc)
            return result.model_copy(update={
                "compare_points": total, "abort_points": max(unproven, 1),
                "unproven_signals": signals, "unmatched_registers": unmatched,
            })

        log = prove_log + bmc_log
        if _CEX_FOUND in bmc_log:
            detail = (
                f"{unproven} of {total} compare points unproven"
                if unproven
                else f"all {total} compare points passed induction, but the designs "
                "differ after reset"
            )
            return LECResult(
                verdict=LECVerdict.NONEQUIVALENT,
                message=(
                    f"Designs are NOT equivalent: counterexample found within "
                    f"{depth} cycles {self._start_description()} ({detail})."
                    + ("" if self.reset else " If the design cannot start from all zeros, "
                       "give its reset (--reset) and check again.")
                ),
                compare_points=total,
                nonequivalent_points=unproven,
                counterexample=self._extract_counterexample(bmc_log),
                unproven_signals=signals,
                unmatched_registers=unmatched,
                yosys_log=log,
            )
        if unproven == 0:  # induction step proven + base case checked from reset
            return LECResult(
                verdict=LECVerdict.EQUIVALENT,
                message=(
                    f"Designs are equivalent: all {total} compare points proven by SAT, "
                    f"no difference within {depth} cycles after reset."
                ),
                compare_points=total,
                yosys_log=log,
            )
        return LECResult(
            verdict=LECVerdict.ABORT,
            message=(
                f"Inconclusive: {unproven} of {total} compare points unproven and no "
                f"counterexample within {depth} cycles {self._start_description()}."
            ),
            compare_points=total,
            abort_points=unproven,
            unproven_signals=signals,
            unmatched_registers=unmatched,
            yosys_log=log,
        )

    def _prove_without_internal(
        self, golden: NetlistLike, revised: NetlistLike, top: str, workdir: Path,
        log: str, points: Points,
    ) -> int | None:
        """Prove the designs without the internal signals that are not equal.

        Synthesis may change an internal signal in cases where its value does not
        matter, for example while a reset is active. Such a signal must not be a
        compare point: the outputs and registers decide. Returns the number of
        compare points when all are proven, else None.
        """
        skip: set[str] = set()
        for _ in range(MAX_PAIRINGS - 1):
            internal = internal_signals(log, points) - skip
            if not internal:
                return None
            skip |= internal
            logger.info("LEC: comparing again without internal signals: %s",
                        ", ".join(sorted(skip)[:10]))
            try:
                log = self.pair(golden, revised, top, workdir, skip=skip)
            except YosysTimeout:
                return None
            total, unproven = self._parse_status(log)
            still = unproven_points(log)
            if not total or unproven is None or still is None:
                return None
            steps = ProofSteps(self.runner, workdir, total, self.part_timeout_seconds, self.jobs)
            points = steps.run(still) if still else still
            if not points:
                return total
        return None

    def _refute(self, golden: NetlistLike, revised: NetlistLike, top: str) -> tuple[str, int]:
        """Search for a counterexample; returns the log and the depth searched.

        A short search runs first: it finds most bugs quickly, and its result
        still counts when the full depth does not finish within the limit.
        """
        def search(depth: int) -> str:
            logger.info("LEC: searching for a counterexample (%d cycles)", depth)
            script = self._refute_script(golden, revised, top, depth)
            return self.runner.run_script(script, self.part_timeout_seconds)

        if self.bmc_depth <= SHORT_BMC_DEPTH:
            return search(self.bmc_depth), self.bmc_depth
        log = search(SHORT_BMC_DEPTH)
        if _CEX_FOUND in log:
            return log, SHORT_BMC_DEPTH
        try:
            return log + search(self.bmc_depth), self.bmc_depth
        except YosysTimeout:
            logger.info("LEC: the %d-cycle search did not finish in time", self.bmc_depth)
            return log, SHORT_BMC_DEPTH

    # ------------------------------------------------------------------ parsing
    @staticmethod
    def _parse_status(log: str) -> tuple[int | None, int | None]:
        """Return (total, unproven) from the last `equiv_status` summary."""
        found = _FOUND_RE.findall(log)
        if not found:
            return None, None
        total = int(found[-1])
        if total == 0:
            return 0, 0
        status = _STATUS_RE.findall(log)
        if not status:
            return total, None
        return total, int(status[-1][1])

    @staticmethod
    def _extract_counterexample(log: str) -> str:
        """Return the signal/value table that `sat -show-*` prints for a model."""
        match = _CEX_TABLE_RE.search(log)
        if not match:
            return ""
        lines: list[str] = []
        for line in log[match.start():].splitlines():
            # The table is indented and ends at the first blank/unindented line.
            if not line.strip() or not line.startswith(" ") or len(lines) >= 200:
                break
            # Start values: always the same (see _start_description), one row per
            # register bit, so they would push the interesting cycles out.
            if not line.lstrip().startswith("init "):
                lines.append(line.rstrip())
        return "\n".join(lines)

    @staticmethod
    def _failure(prefix: str, exc: Exception) -> LECResult:
        logger.error("%s: %s", prefix, exc)
        return LECResult(
            verdict=LECVerdict.ABORT,
            message=f"{prefix}: {exc}",
            abort_points=1,
            yosys_log=exc.log if isinstance(exc, YosysError) else "",
        )


def make_lec_engine(ctx: VerificationContext, runner: YosysRunner) -> LECEngine:
    """The LEC engine a verification run asks for (backend, reset, depth, EQY)."""
    eqy = EqyEngine(
        eqy_bin=ctx.eqy_exec,
        yosys_bin=runner.yosys_bin,
        engine=ctx.eqy_engine,
        timeout_seconds=runner.timeout_seconds,
        cancel=runner.cancel,
    )
    return LECEngine(
        runner, bmc_depth=ctx.bmc_depth, reset=ctx.reset_spec(),
        backend=ctx.lec_backend, eqy=eqy,
        part_timeout_seconds=ctx.part_timeout_seconds, jobs=ctx.jobs,
    )
