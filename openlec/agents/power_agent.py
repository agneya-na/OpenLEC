"""Power gate: OpenSTA with Liberty files (measured by the timing agent),
else the heuristic estimate."""
from __future__ import annotations

from dataclasses import replace

from openlec.agents import BaseAgent
from openlec.engine.power_estimator import PowerEstimator
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.metrics import DesignMetrics
from openlec.models.schemas import VerificationContext


class PowerAgent(BaseAgent):
    name = "power"

    def __init__(self, runner: YosysRunner | None = None) -> None:
        self.estimator = PowerEstimator(runner)

    def execute(self, ctx: VerificationContext) -> VerificationContext:
        if ctx.halted:
            return ctx
        prev = ctx.metrics or DesignMetrics()
        if not prev.from_sta:
            power = self.estimator.estimate(ctx.revised_netlist or "", ctx.top_module)
            ctx.metrics = replace(prev, power_uw=power)
        assert ctx.metrics is not None
        power = ctx.metrics.power_uw
        if ctx.baseline_metrics is None:  # timing ran first, so delay+power+area are all set
            ctx.baseline_metrics = ctx.metrics
        if power > ctx.power_budget_uw:
            self.log(ctx, f"Power {power}uW exceeds budget {ctx.power_budget_uw}uW (warning)")
        else:
            self.log(ctx, f"Power gate: {power}uW within budget {ctx.power_budget_uw}uW")
        return ctx
