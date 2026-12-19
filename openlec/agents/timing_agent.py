"""Timing gate: OpenSTA with Liberty files, else the heuristic estimate."""
from __future__ import annotations

from openlec.agents import BaseAgent
from openlec.engine.ppa import sta_metrics
from openlec.engine.timing_estimator import TimingEstimator
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.metrics import DesignMetrics
from openlec.models.schemas import VerificationContext


class TimingAgent(BaseAgent):
    name = "timing"

    def __init__(self, runner: YosysRunner | None = None) -> None:
        self.runner = runner or YosysRunner()
        self.estimator = TimingEstimator(self.runner)

    def execute(self, ctx: VerificationContext) -> VerificationContext:
        if ctx.halted:
            return ctx
        netlist = ctx.revised_netlist or ""
        measured = sta_metrics(ctx, self.runner, netlist) if ctx.liberty_files else None
        if measured is not None:  # OpenSTA gives delay, power and area together
            ctx.metrics = measured
        else:
            prev = ctx.metrics
            ctx.metrics = DesignMetrics(
                delay_ns=self.estimator.estimate(netlist, ctx.top_module),
                power_uw=prev.power_uw if prev else 0.0,
                area_cells=self.estimator.cell_count(netlist, ctx.top_module),
            )
        delay = ctx.metrics.delay_ns
        if delay > ctx.delay_budget_ns:
            self.log(ctx, f"Delay {delay}ns exceeds budget {ctx.delay_budget_ns}ns (warning)")
        else:
            self.log(ctx, f"Timing gate: {delay}ns within budget {ctx.delay_budget_ns}ns")
        return ctx
