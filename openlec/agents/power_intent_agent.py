"""UPF intent consistency gate (checks the UPF file; the netlist is not inspected)."""
from __future__ import annotations

from openlec.agents import BaseAgent
from openlec.engine.upf_checker import UPFChecker
from openlec.models.schemas import VerificationContext


class PowerIntentAgent(BaseAgent):
    name = "power_intent"

    def execute(self, ctx: VerificationContext) -> VerificationContext:
        if ctx.halted or ctx.upf_intent is None:
            return ctx
        # Checks the UPF file for consistency only. No netlist data is passed:
        # building it from the UPF's own strategies (as before) made the
        # ISO_NOT_IMPLEMENTED check compare the UPF with itself, so it could
        # never fail. A real netlist isolation check is future work.
        checker = UPFChecker(ctx.upf_intent)
        ctx.upf_checks = checker.run_all_checks()
        for family, result in ctx.upf_checks.items():
            if result.passed:
                self.log(ctx, f"UPF {family}: PASS")
            elif family == "isolation":
                ctx.halt(f"UPF isolation violations: {result.violations}")
            else:
                self.log(ctx, f"UPF {family} warnings: {result.violations}")
        return ctx
