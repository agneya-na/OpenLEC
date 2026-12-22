"""Multi-agent orchestration loop (replaces manual Conformal dofile scripting)."""
from __future__ import annotations

import logging

from openlec.agents import BaseAgent
from openlec.agents.equivalence_agent import EquivalenceAgent
from openlec.agents.explain_agent import ExplainAgent
from openlec.agents.optimization_agent import OptimizationAgent
from openlec.agents.parsing_agent import ParsingAgent
from openlec.agents.power_agent import PowerAgent
from openlec.agents.power_intent_agent import PowerIntentAgent
from openlec.agents.power_netlist_agent import PowerNetlistAgent
from openlec.agents.reporting_agent import ReportingAgent
from openlec.agents.timing_agent import TimingAgent
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.schemas import VerificationContext, VerificationReport

logger = logging.getLogger(__name__)


class AgenticOrchestrator:
    def __init__(self, ctx: VerificationContext, runner: YosysRunner | None = None) -> None:
        self.ctx = ctx
        self.runner = runner or YosysRunner()
        self.agents: list[BaseAgent] = [
            ParsingAgent(self.runner),
            PowerIntentAgent(),
            PowerNetlistAgent(self.runner),
            EquivalenceAgent(self.runner),
            ExplainAgent(self.runner),
            TimingAgent(self.runner),
            PowerAgent(self.runner),
            OptimizationAgent(self.runner),
            ReportingAgent(),
        ]

    def run_verification_flow(self) -> VerificationReport:
        for agent in self.agents:
            if self.ctx.halted and not agent.runs_after_halt:
                continue
            logger.info("Running agent: %s", agent.name)
            self.ctx = agent.execute(self.ctx)
        assert self.ctx.report is not None
        return self.ctx.report
