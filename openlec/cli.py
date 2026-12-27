"""OpenLEC CLI entrypoint (argparse, stdlib-only)."""
from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from openlec import __version__
from openlec.agents.orchestrator import AgenticOrchestrator
from openlec.agents.reporting_agent import ReportingAgent
from openlec.config import (
    DEFAULT_TIMEOUT_SECONDS,
    ConfigFileError,
    OpenLECConfig,
    load_config_file,
)
from openlec.engine.design_source import (
    FRONTENDS,
    DesignSource,
    DesignSourceError,
    collect_source,
    is_plain,
)
from openlec.engine.ollama import DEFAULT_MODEL, DEFAULT_URL, OllamaClient
from openlec.engine.proof_steps import DEFAULT_PART_TIMEOUT_SECONDS
from openlec.engine.sta import PORT_NAME_RE
from openlec.engine.yosys_runner import YosysRunner

EPILOG = """\
file lists:
  -f/--revised-f lists resolve relative paths from the current directory;
  -F/--revised-F lists resolve them from the list's own folder. Lists may use
  +incdir+DIR, +define+NAME=VAL, -I, -D, -v FILE and nested -f/-F.
  Files ending in .sv/.svh are read as SystemVerilog; --sv applies it to all.
"""


class _UsageError(Exception):
    """Bad command-line input: printed as `openlec: error: ...`, exit code 2."""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openlec",
        description="OpenLEC: Yosys-based logic equivalence checking with UPF intent checks",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"OpenLEC {__version__}")
    parser.add_argument(
        "rtl_files", nargs="*", metavar="rtl_file", help="Golden RTL/netlist file(s)"
    )
    golden = parser.add_argument_group("golden design inputs")
    golden.add_argument("-f", dest="filelists", action="append", default=[], metavar="LIST",
                        help="Golden file list (paths relative to the current directory)")
    golden.add_argument("-F", dest="filelists_rel", action="append", default=[],
                        metavar="LIST",
                        help="Golden file list (paths relative to the list's folder)")
    revised = parser.add_argument_group("revised design inputs")
    revised.add_argument(
        "--revised", action="append", default=[], metavar="FILE",
        help="Revised netlist file to check against the golden design, e.g. a synthesized "
        "netlist; repeat for several files (default: the golden design itself)",
    )
    revised.add_argument("--revised-f", dest="revised_filelists", action="append", default=[],
                         metavar="LIST",
                         help="Revised file list (paths relative to the current directory)")
    revised.add_argument("--revised-F", dest="revised_filelists_rel", action="append",
                         default=[], metavar="LIST",
                         help="Revised file list (paths relative to the list's folder)")
    shared = parser.add_argument_group("options for both designs")
    shared.add_argument("-I", "--include-dir", dest="include_dirs", action="append",
                        default=[], metavar="DIR", help="Add an `include search directory")
    shared.add_argument("-D", "--define", dest="defines", action="append", default=[],
                        metavar="NAME[=VALUE]", help="Define a Verilog macro")
    shared.add_argument("--sv", action="store_true",
                        help="Read every file as SystemVerilog (.sv/.svh always are)")
    shared.add_argument(
        "--frontend", choices=FRONTENDS, default=None,
        help="SystemVerilog reader. auto (default): Yosys's built-in one, then slang when "
        "that fails and Yosys has it; yosys: built-in only; slang: slang only. Designs "
        "without SystemVerilog files always use the built-in one",
    )

    parser.add_argument("--upf", default=None, help="IEEE 1801 UPF file")
    parser.add_argument("--top", required=True, help="Top module name")
    lec = parser.add_argument_group("equivalence check")
    lec.add_argument(
        "--reset", default=None, metavar="PORT",
        help="Top-level reset input. The bounded check asserts it in cycle 1, so it "
        "explores states reachable from reset and also checks the designs agree "
        "right after reset (e.g. reset values)",
    )
    lec.add_argument("--reset-active-low", action="store_true", default=None,
                     help="The --reset port is asserted at 0 (default: 1)")
    lec.add_argument("--bmc-depth", type=int, default=None, metavar="N",
                     help="Cycles the counterexample search explores (default: 10)")
    lec.add_argument(
        "--engine", choices=("auto", "native", "eqy"), default=None,
        help="auto (default): built-in Yosys flow, then EQY when it is installed and the "
        "built-in flow is inconclusive; native: built-in flow only; eqy: EQY only",
    )
    lec.add_argument("--eqy", default=None, metavar="PATH",
                     help="EQY executable (default: eqy on PATH)")
    lec.add_argument(
        "--timeout", type=float, default=None, metavar="SECONDS",
        help=f"Limit for each Yosys run (default: {DEFAULT_TIMEOUT_SECONDS:g}; 0 = no limit)",
    )
    lec.add_argument(
        "--part-timeout", type=float, default=None, metavar="SECONDS",
        help="Limit for each proof step after setup, and for the counterexample search "
        f"(default: {DEFAULT_PART_TIMEOUT_SECONDS:g}; 0 = no limit). Signals that run out "
        "of time are listed as unproven",
    )
    lec.add_argument("--jobs", type=int, default=None, metavar="N",
                     help="Proof steps to run at the same time (default: up to 4)")
    explain = parser.add_argument_group(
        "explain a failed equivalence check",
        "Shows one concrete case, and searches for the golden line that the revised design "
        "implements differently. A local AI model (Ollama) helps to find it; only a change "
        "that Yosys proves is reported. PASS/FAIL never depends on the model.",
    )
    explain.add_argument("--explain", action="store_true", default=None,
                         help="Explain why the designs do not match")
    explain.add_argument("--ai-model", default=None, metavar="NAME",
                         help=f"Ollama model (default: {DEFAULT_MODEL}; none = without AI)")
    explain.add_argument("--ai-url", default=None, metavar="URL",
                         help=f"Ollama address (default: {DEFAULT_URL}). RTL lines of the "
                         "design are sent there")
    sta = parser.add_argument_group(
        "standard cells, timing and power",
        "With --liberty, gate-level netlists that use these cells can be checked, "
        "and delay and power come from OpenSTA instead of the built-in estimates.",
    )
    sta.add_argument("--liberty", action="append", default=[], metavar="LIB",
                     help="Liberty (.lib) file of the standard cells; repeat for more. "
                     "Logic is mapped to the first one for timing")
    sta.add_argument("--sdc", default=None, metavar="FILE",
                     help="SDC constraints for OpenSTA (default: one clock on the clock "
                     "port, zero input/output delays)")
    sta.add_argument("--clock", default=None, metavar="PORT",
                     help="Clock port when no SDC is given (default: a port named "
                     "clk, clock, clk_i, ...; a virtual clock if there is none)")
    sta.add_argument("--clock-period", type=float, default=None, metavar="NS",
                     help="Clock period when no SDC is given (default: the delay budget)")
    sta.add_argument("--input-activity", type=float, default=None, metavar="A",
                     help="Toggle rate of inputs per clock for power (default: 0.1)")
    sta.add_argument("--sta", default=None, metavar="PATH",
                     help="OpenSTA executable (default: sta on PATH)")
    parser.add_argument("--iterations", type=int, default=None,
                        help="Optimization passes to try after the check (default: 0)")
    parser.add_argument("--delay-budget", type=float, default=None,
                        help="Delay budget (ns); over budget is a warning (default: 10)")
    parser.add_argument("--power-budget", type=float, default=None,
                        help="Power budget (uW); over budget is a warning (default: 1000)")
    parser.add_argument("--config", type=Path, default=None,
                        help="YAML config file; command-line options override it")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")
    return parser


def _build_source(
    label: str,
    files: list[str],
    filelists: list[str],
    filelists_rel: list[str],
    args: argparse.Namespace,
) -> DesignSource | None:
    """Merge direct files and file lists for one side, plus the shared -I/-D/--sv."""
    source, warnings = collect_source(
        label, files, filelists, filelists_rel, args.include_dirs, args.defines, args.sv
    )
    for warning in warnings:
        print(f"openlec: warning: {warning}", file=sys.stderr)
    return source


def _pick(cli_value: Any, cfg: dict[str, Any], key: str, default: Any) -> Any:
    """Command line first, then the config file, then the built-in default."""
    if cli_value is not None:
        return cli_value
    value = cfg.get(key)
    return default if value is None else value


def _as_list(value: Any) -> list[str]:
    """A config value that may be one path or a list of paths."""
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _check_sta_options(config: OpenLECConfig) -> None:
    for lib in config.liberty_files:
        if not Path(lib).is_file():
            raise _UsageError(f"Liberty file not found: {lib}")
    uses_sta = (config.sdc_file, config.clock_port, config.clock_period_ns)
    if any(v is not None for v in uses_sta) and not config.liberty_files:
        raise _UsageError("--sdc, --clock and --clock-period need --liberty")
    if config.sdc_file and not Path(config.sdc_file).is_file():
        raise _UsageError(f"SDC file not found: {config.sdc_file}")
    if config.sdc_file and (config.clock_port or config.clock_period_ns is not None):
        raise _UsageError("--clock and --clock-period are ignored with --sdc; set the "
                          "clock in the SDC file instead")
    if config.clock_port and not PORT_NAME_RE.match(config.clock_port):
        raise _UsageError(f"invalid clock port name: {config.clock_port}")
    if config.clock_period_ns is not None and config.clock_period_ns <= 0:
        raise _UsageError("--clock-period must be more than 0")
    if not 0 <= config.input_activity <= 1:
        raise _UsageError("--input-activity must be between 0 and 1")


def _check_ai_options(config: OpenLECConfig) -> None:
    if not config.explain or config.ai_model in ("", "none"):
        return
    try:
        client = OllamaClient(config.ai_url, config.ai_model)
    except ValueError as exc:
        raise _UsageError(str(exc)) from None
    if not client.is_local:
        where = "Ollama's cloud" if "cloud" in config.ai_model else client.host
        print(f"openlec: warning: RTL lines of the design will be sent to {where}",
              file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        file_cfg = load_config_file(args.config)
    except ConfigFileError as exc:
        print(f"openlec: error: {exc}", file=sys.stderr)
        return 2
    revised_files = list(args.revised)
    no_revised_args = not (revised_files or args.revised_filelists or args.revised_filelists_rel)
    if no_revised_args and file_cfg.get("revised_file"):
        revised_files = [file_cfg["revised_file"]]
    try:
        golden = _build_source("RTL", args.rtl_files, args.filelists, args.filelists_rel, args)
        if golden is None:
            raise _UsageError("no golden design files given (pass rtl_file(s), -f or -F)")
        revised = _build_source(
            "revised", revised_files, args.revised_filelists, args.revised_filelists_rel, args
        )
        timeout = float(_pick(args.timeout, file_cfg, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
        part_timeout = float(_pick(args.part_timeout, file_cfg, "part_timeout_seconds",
                                   DEFAULT_PART_TIMEOUT_SECONDS))
        config = OpenLECConfig(
            rtl_file=str(golden.files[0]),
            revised_file=str(revised.files[0]) if revised else None,
            top_module=args.top,
            upf_file=args.upf or file_cfg.get("upf_file"),
            frontend=_pick(args.frontend, file_cfg, "frontend", "auto"),
            iterations=_pick(args.iterations, file_cfg, "iterations", 0),
            delay_budget_ns=_pick(args.delay_budget, file_cfg, "delay_budget_ns", 10.0),
            power_budget_uw=_pick(args.power_budget, file_cfg, "power_budget_uw", 1000.0),
            verbose=args.verbose,
            yosys_exec=file_cfg.get("yosys_path") or "yosys",
            timeout_seconds=timeout if timeout > 0 else None,
            part_timeout_seconds=part_timeout if part_timeout > 0 else None,
            jobs=_pick(args.jobs, file_cfg, "jobs", None),
            bmc_depth=_pick(args.bmc_depth, file_cfg, "bmc_depth", 10),
            reset_signal=_pick(args.reset, file_cfg, "reset", None),
            reset_active_low=_pick(args.reset_active_low, file_cfg, "reset_active_low", False),
            lec_backend=_pick(args.engine, file_cfg, "engine", "auto"),
            eqy_exec=_pick(args.eqy, file_cfg, "eqy_path", "eqy"),
            liberty_files=args.liberty or _as_list(file_cfg.get("liberty")),
            sdc_file=_pick(args.sdc, file_cfg, "sdc", None),
            clock_port=_pick(args.clock, file_cfg, "clock", None),
            clock_period_ns=_pick(args.clock_period, file_cfg, "clock_period_ns", None),
            input_activity=_pick(args.input_activity, file_cfg, "input_activity", 0.1),
            sta_exec=_pick(args.sta, file_cfg, "sta_path", "sta"),
            explain=_pick(args.explain, file_cfg, "explain", False),
            ai_model=_pick(args.ai_model, file_cfg, "ai_model", DEFAULT_MODEL),
            ai_url=_pick(args.ai_url, file_cfg, "ai_url", DEFAULT_URL),
        )
        if config.lec_backend not in ("auto", "native", "eqy"):
            raise _UsageError(f"engine must be auto, native or eqy (got '{config.lec_backend}')")
        if config.frontend not in FRONTENDS:
            raise _UsageError(f"frontend must be auto, yosys or slang (got '{config.frontend}')")
        if config.iterations < 0:
            raise _UsageError("--iterations must be 0 or more")
        if config.bmc_depth < 1 or (config.reset_signal and config.bmc_depth < 2):
            raise _UsageError("--bmc-depth must be at least 1 (at least 2 with --reset)")
        if config.reset_active_low and not config.reset_signal:
            raise _UsageError("--reset-active-low needs --reset")
        if timeout < 0:
            raise _UsageError("--timeout must be 0 (no limit) or more")
        if part_timeout < 0:
            raise _UsageError("--part-timeout must be 0 (no limit) or more")
        if config.jobs is not None and config.jobs < 1:
            raise _UsageError("--jobs must be 1 or more")
        if args.upf and not Path(args.upf).exists():
            raise _UsageError(f"UPF file not found: {args.upf}")
        _check_sta_options(config)
        _check_ai_options(config)
    except (_UsageError, DesignSourceError) as exc:
        print(f"openlec: error: {exc}", file=sys.stderr)
        return 2
    except ValidationError as exc:
        print(f"openlec: error: invalid value in --config file: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    ctx = config.to_context()
    if not is_plain(golden):
        ctx.golden_source = golden
    if revised is not None and not is_plain(revised):
        ctx.revised_source = revised
    runner = YosysRunner(config.yosys_exec, timeout_seconds=config.timeout_seconds)
    report = AgenticOrchestrator(ctx, runner).run_verification_flow()
    print(ReportingAgent.render(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
