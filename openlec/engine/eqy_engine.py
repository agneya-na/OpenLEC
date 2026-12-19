"""Equivalence checking with Yosys EQY (partitioned, unbounded proofs).

EQY splits the two designs into partitions at matched nets and proves each one
with SymbiYosys (default engine: ``abc pdr``, an unbounded PDR/IC3 proof). It
complements the built-in flow in ``lec_engine``: it proves designs the
induction-based flow leaves unproven, finds counterexamples deeper than the
bounded search, and treats X in the golden design as don't-care.

Verdicts:

* every partition proven              -> EQUIVALENT
* an engine returned FAIL (a model)   -> NONEQUIVALENT
* anything else (error, timeout, ...) -> ABORT
"""
from __future__ import annotations

import logging
import re
import shutil
import tempfile
import threading
from pathlib import Path

from openlec.engine.design_source import NetlistLike, as_source
from openlec.engine.yosys_runner import YosysError, run_tool
from openlec.models.lec_result import LECResult, LECVerdict

logger = logging.getLogger(__name__)

DEFAULT_EQY_ENGINE = "abc pdr"

_PROVED_PART_RE = re.compile(r"Successfully proved equivalence of partition (\S+)")
_FAILED_PART_RE = re.compile(r"Failed to prove equivalence of partition (\S+)")
_ENGINE_FAIL_RE = re.compile(r"Execution of strategy '[^']+' on partition '([^']+)'|returned FAIL")
# Newer EQY (2024+) reports a disproved partition with this line.
_NOT_EQUIV_RE = re.compile(
    r"Could not prove equivalence of partition '([^']+)' using strategy '[^']+': "
    r"partitions not equivalent"
)
_ALL_PROVED = "Successfully proved designs equivalent"


def find_eqy(eqy_bin: str = "eqy") -> str | None:
    """Path of the EQY executable, or None when it is not installed."""
    return shutil.which(eqy_bin)


class EqyEngine:
    """Runs EQY on a golden/revised pair and maps its result to an LECResult."""

    def __init__(
        self,
        eqy_bin: str = "eqy",
        yosys_bin: str = "yosys",
        engine: str = DEFAULT_EQY_ENGINE,
        jobs: int = 4,
        timeout_seconds: float | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        self.eqy_bin = eqy_bin
        self.yosys_bin = yosys_bin
        self.engine = engine
        self.jobs = jobs
        self.timeout_seconds = timeout_seconds
        self.cancel = cancel

    def available(self) -> bool:
        return find_eqy(self.eqy_bin) is not None

    def config(self, golden: NetlistLike, revised: NetlistLike, top: str) -> str:
        """The .eqy file: both designs flattened, async resets made synchronous."""

        def design(source: NetlistLike) -> str:
            return as_source(source).read_script() + f"prep -flatten -top {top}\nasync2sync\n"

        return (
            "[gold]\n" + design(golden) + "\n"
            "[gate]\n" + design(revised) + "\n"
            "[strategy sby]\n"
            "use sby\n"
            f"engine {self.engine}\n"
        )

    def run_equivalence_check(
        self, golden: NetlistLike, revised: NetlistLike, top_module: str
    ) -> LECResult:
        try:
            config = self.config(golden, revised, top_module)
        except ValueError as exc:
            return _abort(f"EQY setup failed: {exc}")

        workroot = Path(tempfile.mkdtemp(prefix="openlec_eqy_"))
        config_path = workroot / "lec.eqy"
        config_path.write_text(config)
        cmd = [
            self.eqy_bin, "-f", "-k", "-j", str(self.jobs),
            "--yosys", self.yosys_bin,
            "-d", str(workroot / "run"), str(config_path),
        ]
        try:
            returncode, stdout, stderr = run_tool(
                cmd, name="EQY", timeout_seconds=self.timeout_seconds, cancel=self.cancel,
            )
        except YosysError as exc:
            return _abort(f"EQY failed: {exc}", exc.log)
        log = stdout + stderr
        result = self.parse(returncode, log, workroot)
        if result.verdict is LECVerdict.EQUIVALENT:
            shutil.rmtree(workroot, ignore_errors=True)
        return result

    @staticmethod
    def parse(returncode: int, log: str, workdir: Path | None = None) -> LECResult:
        proved = sorted(set(_PROVED_PART_RE.findall(log)))
        failed = sorted(set(_FAILED_PART_RE.findall(log)) | _failing_partitions(log))
        where = f" EQY work directory: {workdir}" if workdir else ""
        if returncode == 0 and _ALL_PROVED in log and not failed:
            return LECResult(
                verdict=LECVerdict.EQUIVALENT,
                message=f"Designs are equivalent: all {len(proved)} EQY partitions proven.",
                compare_points=len(proved),
                yosys_log=log,
            )
        disproved = _disproved_partitions(log, workdir)
        failed = sorted(set(failed) | disproved)
        if disproved or "returned FAIL" in log:
            return LECResult(
                verdict=LECVerdict.NONEQUIVALENT,
                message=(
                    "Designs are NOT equivalent: EQY found a counterexample in partition(s) "
                    f"{', '.join(failed) or '(unknown)'}.{where}"
                ),
                compare_points=len(proved) + len(failed),
                nonequivalent_points=max(len(failed), 1),
                counterexample="Failing EQY partitions: " + ", ".join(failed),
                yosys_log=log,
            )
        errors = [ln.strip() for ln in log.splitlines() if "ERROR" in ln][:5]
        return _abort(
            "Inconclusive: EQY could not prove "
            f"{', '.join(failed) or 'the designs'} equivalent"
            + (f" ({'; '.join(errors)})" if errors else "")
            + f".{where}",
            log,
            compare_points=len(proved) + len(failed),
            abort_points=max(len(failed), 1),
        )


def _disproved_partitions(log: str, workdir: Path | None) -> set[str]:
    """Partitions a solver showed to differ (FAIL), from the log and status files.

    Each strategy writes ``strategies/<partition>/<strategy>/status``. When
    SBY finds a counterexample but cannot write the trace (no Yices), that
    file says ERROR while SBY's own ``<partition>/status`` still says FAIL.
    """
    names = set(_NOT_EQUIV_RE.findall(log))
    if workdir is None:
        return names
    for status in Path(workdir).glob("run/strategies/*/*/status"):
        partition = status.parent.parent.name
        inner = status.parent / partition / "status"
        for path in (status, inner):
            try:
                words = path.read_text(errors="replace").split()
            except OSError:
                continue
            if words and words[0] == "FAIL":
                names.add(partition)
                break
    return names


def _failing_partitions(log: str) -> set[str]:
    names: set[str] = set()
    for line in log.splitlines():
        match = _ENGINE_FAIL_RE.search(line)
        if match and match.group(1):
            names.add(match.group(1))
    return names


def _abort(
    message: str, log: str = "", compare_points: int = 0, abort_points: int = 1
) -> LECResult:
    logger.error("%s", message)
    return LECResult(
        verdict=LECVerdict.ABORT, message=message, yosys_log=log,
        compare_points=compare_points, abort_points=abort_points,
    )
