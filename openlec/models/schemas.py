"""Flow-level schemas: verification context and final report."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from openlec.models.lec_result import LECResult, ResetSpec
from openlec.models.metrics import DesignMetrics
from openlec.models.optimization_step import OptimizationStep, StepVerdict
from openlec.models.upf_models import UPFCheckResult, UPFIntent

if TYPE_CHECKING:  # engine imports models, so only import for type checking
    from openlec.engine.design_source import DesignSource

MAX_NAMES = 20  # signal names listed per line in the text report


@dataclass
class VerificationContext:
    """Mutable state shared by all agents during one verification run."""

    rtl_file: Path  # golden design (first file when golden_source is given)
    top_module: str
    revised_file: Path | None = None  # design under check; None = the golden file
    upf_file: Path | None = None
    # Multi-file / SystemVerilog / include-dir / define inputs. When set, these
    # replace rtl_file / revised_file as what is read into Yosys.
    golden_source: DesignSource | None = None
    revised_source: DesignSource | None = None
    # SystemVerilog reader: "auto" (built-in, then slang if that fails), "yosys", "slang".
    frontend: str = "auto"
    iterations: int = 3
    delay_budget_ns: float = 10.0
    power_budget_uw: float = 1000.0
    verbose: bool = False
    # LEC options: bounded-check depth, and the reset that starts it.
    bmc_depth: int = 10
    reset_signal: str | None = None
    reset_active_low: bool = False
    # Limit for each proof step after setup (None = only the Yosys timeout), and
    # how many of them run at the same time (None = up to 4, by CPU count).
    part_timeout_seconds: float | None = 60.0
    jobs: int | None = None
    # "auto" (built-in flow, then EQY if installed and needed), "native" or "eqy".
    lec_backend: str = "auto"
    eqy_exec: str = "eqy"
    eqy_engine: str = "abc pdr"
    # Standard cells and OpenSTA: with Liberty files, gate-level netlists are
    # read with cell models, and delay/power come from OpenSTA.
    liberty_files: tuple[Path, ...] = ()
    sdc_file: Path | None = None
    clock_port: str | None = None
    clock_period_ns: float | None = None  # None = delay_budget_ns
    input_activity: float = 0.1
    sta_exec: str = "sta"

    # Explain a failed equivalence check, with a local model unless ai_model is empty.
    explain: bool = False
    explain_seconds: float = 600.0
    ai_model: str = ""
    ai_url: str = "http://localhost:11434"

    # Produced along the flow
    upf_intent: UPFIntent | None = None
    golden_netlist: DesignSource | Path | str | None = None
    revised_netlist: DesignSource | Path | str | None = None
    lec_result: LECResult | None = None
    upf_checks: dict[str, UPFCheckResult] = field(default_factory=dict)
    baseline_metrics: DesignMetrics | None = None
    metrics: DesignMetrics | None = None
    steps: list[OptimizationStep] = field(default_factory=list)
    halted: bool = False
    halt_reason: str = ""
    warnings: list[str] = field(default_factory=list)  # shown in the report
    explanation: list[str] = field(default_factory=list)
    report: VerificationReport | None = None

    def reset_spec(self) -> ResetSpec | None:
        if not self.reset_signal:
            return None
        return ResetSpec(self.reset_signal, active_high=not self.reset_active_low)

    def halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason


@dataclass
class VerificationReport:
    """Final report emitted by the ReportingAgent."""

    passed: bool
    summary: str
    # Non-blocking notes, e.g. heuristic delay/power estimates over budget.
    warnings: list[str] = field(default_factory=list)
    lec_result: LECResult | None = None
    explanation: list[str] = field(default_factory=list)
    upf_checks: dict[str, UPFCheckResult] = field(default_factory=dict)
    metrics: DesignMetrics | None = None
    steps: list[OptimizationStep] = field(default_factory=list)
    golden_file: str = ""
    revised_file: str = ""
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def accepted_steps(self) -> list[OptimizationStep]:
        return [s for s in self.steps if s.verdict is StepVerdict.ACCEPT]

    @staticmethod
    def _unproven_lines(result: LECResult) -> list[str]:
        lines: list[str] = []
        for title, names in (("Unproven signals", result.unproven_signals),
                             ("Golden registers with no match in the revised design",
                              result.unmatched_registers)):
            if names:
                more = f" (+{len(names) - MAX_NAMES} more)" if len(names) > MAX_NAMES else ""
                lines.append(f"{title}: {', '.join(names[:MAX_NAMES])}{more}")
        if result.unmatched_registers:
            lines.append(
                "  Renamed or re-encoded registers (for example state machines) keep the logic "
                "around them from being proven. With Yosys, `synth -nofsm` keeps the encoding."
            )
        return lines

    def to_text(self) -> str:
        bar = "=" * 62
        lines = [
            bar,
            "OpenLEC Verification Report",
            bar,
            f"Status : {'PASS' if self.passed else 'FAIL'}",
            f"Summary: {self.summary}",
        ]
        lines += [f"Warning: {w}" for w in self.warnings]
        if self.golden_file:
            lines.append(f"Golden : {self.golden_file}")
            lines.append(f"Revised: {self.revised_file or self.golden_file}")
        if self.lec_result:
            lines.append(f"LEC    : {self.lec_result.verdict.value} - {self.lec_result.message}")
            lines += self._unproven_lines(self.lec_result)
            if self.explanation:
                lines += ["Explanation:", *(f"  {text}" for text in self.explanation)]
            if self.lec_result.counterexample:
                lines.append("Counterexample:")
                lines.append(self.lec_result.counterexample)
        if self.upf_checks:
            if not any(family.endswith(" cells") for family in self.upf_checks):
                lines.append("UPF checks cover the UPF file only; no netlist was inspected.")
            for family, res in self.upf_checks.items():
                lines.append(
                    f"UPF {family:<15}: {'PASS' if res.passed else 'FAIL'}"
                    + (f" - {res.violations}" if res.violations else "")
                )
        if self.metrics:
            lines.append(f"Metrics: {self.metrics.describe()}")
        if self.steps:
            lines.append("-" * 62)
            for step in self.steps:
                tag = "ACCEPT" if step.verdict is StepVerdict.ACCEPT else "REJECT"
                extra = step.reject_reason if step.verdict is StepVerdict.REJECT else step.pass_name
                lines.append(f"[{tag}] iter {step.iteration}: {extra}")
            lines.append(f"Accepted optimization steps: {len(self.accepted_steps)}")
        lines += [bar, f"Generated at: {self.generated_at}", bar]
        return "\n".join(lines)
