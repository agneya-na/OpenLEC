"""Delay, power and area from OpenSTA when Liberty files are given.

Used by the timing, power and optimization agents. Without Liberty files, or
when OpenSTA is missing or fails, they fall back to the built-in heuristic
estimators and the report says why.
"""
from __future__ import annotations

from openlec.engine.design_source import NetlistLike
from openlec.engine.sta import StaEngine, StaError, find_sta
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.metrics import DesignMetrics
from openlec.models.schemas import VerificationContext


def make_sta_engine(ctx: VerificationContext, runner: YosysRunner) -> StaEngine | None:
    """The OpenSTA engine for this run, or None without Liberty files."""
    if not ctx.liberty_files:
        return None
    return StaEngine(
        ctx.liberty_files,
        sta_bin=ctx.sta_exec,
        runner=runner,
        sdc=ctx.sdc_file,
        clock=ctx.clock_port,
        clock_period_ns=ctx.clock_period_ns or ctx.delay_budget_ns,
        input_activity=ctx.input_activity,
    )


def _warn_once(ctx: VerificationContext, message: str) -> None:
    if message not in ctx.warnings:
        ctx.warnings.append(message)


def sta_metrics(
    ctx: VerificationContext, runner: YosysRunner, netlist: NetlistLike
) -> DesignMetrics | None:
    """OpenSTA metrics for ``netlist``, or None to use the heuristic estimates."""
    engine = make_sta_engine(ctx, runner)
    if engine is None:
        return None
    if find_sta(engine.sta_bin) is None:
        _warn_once(
            ctx,
            f"OpenSTA ('{engine.sta_bin}') not found, so delay and power are heuristic "
            "estimates. Install OpenSTA or pass --sta PATH.",
        )
        return None
    try:
        result = engine.analyze(netlist, ctx.top_module)
    except StaError as exc:
        _warn_once(ctx, f"OpenSTA timing failed, so delay and power are heuristic estimates: {exc}")
        return None
    detail = result.describe() or "no constrained timing paths"
    return DesignMetrics(
        delay_ns=result.delay_ns if result.delay_ns is not None else 0.0,
        power_uw=result.power_uw,
        area_cells=result.cells,
        slack_ns=result.slack_ns,
        area=result.area,
        source="OpenSTA",
        detail=detail,
    )
