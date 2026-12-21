"""Checks that the revised netlist implements the isolation and retention in the UPF."""
from __future__ import annotations

from openlec.agents import BaseAgent
from openlec.engine.upf_netlist import NetlistPowerChecker
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.schemas import VerificationContext


class PowerNetlistAgent(BaseAgent):
    name = "power_netlist"

    def __init__(self, runner: YosysRunner | None = None) -> None:
        self.runner = runner or YosysRunner()

    def execute(self, ctx: VerificationContext) -> VerificationContext:
        """A violation fails the run but does not halt it, so LEC still reports."""
        # Only for a separate revised design: RTL normally has no isolation yet.
        netlist = ctx.revised_netlist or ctx.revised_source or ctx.revised_file
        has_revised = ctx.revised_file or ctx.revised_source
        if ctx.halted or ctx.upf_intent is None or netlist is None or not has_revised:
            return ctx
        check = NetlistPowerChecker(self.runner, ctx.upf_intent).run(netlist, ctx.top_module)
        ctx.upf_checks.update(check.results)
        ctx.warnings += check.notes
        for family, result in check.results.items():
            self.log(ctx, f"UPF {family}: "
                     + ("PASS" if result.passed else f"FAIL {result.violations}"))
        return ctx
