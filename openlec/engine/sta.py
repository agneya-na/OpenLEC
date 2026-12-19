"""Static timing and power analysis with OpenSTA on a Liberty-mapped netlist.

The design is first mapped to the cells of the Liberty library with Yosys
(``synth``, ``dfflibmap``, ``abc -liberty``). Cells already present in a
gate-level netlist are read as black boxes and kept as they are, so a
synthesized netlist is timed as written and only leftover generic logic (for
example ``assign`` statements) is mapped. OpenSTA then reads the mapped
netlist and the same Liberty files and reports:

* the worst setup slack, and the delay it implies (clock period minus slack,
  i.e. the shortest clock period the worst path would meet),
* total negative slack,
* total power with a fixed input switching activity (no VCD/SAIF yet).

Without an SDC file OpenLEC writes a simple one: a clock on the clock port
(``--clock``, or the first port named like ``clk``), or a virtual clock for a
purely combinational design, with zero input and output delays.

Delays are in ns and power in uW. Liberty files with other units are
converted by OpenSTA.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from openlec.engine.design_source import NetlistLike, as_source
from openlec.engine.yosys_runner import (
    YosysCancelled,
    YosysError,
    YosysRunner,
    quote_path,
    run_tool,
)

logger = logging.getLogger(__name__)

DEFAULT_INPUT_ACTIVITY = 0.1
# Ports tried, in order, when no clock port is given.
CLOCK_PORT_NAMES = (
    "clk", "clock", "clk_i", "i_clk", "clk_in", "sys_clk", "aclk", "hclk", "pclk", "CLK",
)
VIRTUAL_CLOCK = "openlec_virtual_clk"

PORT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_AREA_RE = re.compile(r"Chip area for (?:top )?module '\\?(\S+?)':\s*([0-9.eE+-]+)")
_CELLS_RE = re.compile(r"^\s*Number of cells:\s*(\d+)", re.MULTILINE)
_TCL_UNSAFE = re.compile(r"[{}\\\n\r]")


class StaError(RuntimeError):
    """Mapping or OpenSTA failed. ``log`` holds the tool output."""

    def __init__(self, message: str, log: str = "") -> None:
        super().__init__(message)
        self.log = log


@dataclass(frozen=True)
class StaResult:
    """What OpenSTA measured on the mapped netlist."""

    delay_ns: float | None  # clock period - worst slack; None when nothing is constrained
    slack_ns: float | None  # worst setup slack (negative = violated)
    tns_ns: float  # total negative slack (0 or negative)
    power_uw: float
    cells: int
    area: float | None  # from the first Liberty file, in its area unit
    clock: str  # the clock port, the virtual clock name, or "sdc"
    period_ns: float | None
    critical_path: str = ""  # "start -> end" of the worst path

    def describe(self) -> str:
        parts = []
        if self.slack_ns is not None:
            state = "met" if self.slack_ns >= 0 else "VIOLATED"
            parts.append(f"worst slack {self.slack_ns:g}ns ({state})")
        if self.period_ns is not None:
            parts.append(f"clock {self.clock} @ {self.period_ns:g}ns")
        if self.critical_path:
            parts.append(f"critical path {self.critical_path}")
        return ", ".join(parts)


def find_sta(sta_bin: str = "sta") -> str | None:
    """Path of the OpenSTA executable, or None when it is not installed."""
    return shutil.which(sta_bin)


def _tcl_path(path: Path) -> str:
    text = Path(path).resolve().as_posix()
    if _TCL_UNSAFE.search(text):
        raise StaError(f"Unsupported character in path for OpenSTA: {text}")
    return "{" + text + "}"


class StaEngine:
    """Maps a design to Liberty cells and runs OpenSTA on it.

    Results are cached per design (files and their modification times), top
    module and settings, so the timing and power gates share one run.
    """

    _cache: ClassVar[OrderedDict[tuple[object, ...], StaResult]] = OrderedDict()
    _CACHE_SIZE = 32

    def __init__(
        self,
        liberty: Sequence[str | Path],
        *,
        sta_bin: str = "sta",
        runner: YosysRunner | None = None,
        sdc: str | Path | None = None,
        clock: str | None = None,
        clock_period_ns: float = 10.0,
        input_activity: float = DEFAULT_INPUT_ACTIVITY,
        timeout_seconds: float | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        if not liberty:
            raise ValueError("StaEngine needs at least one Liberty file.")
        if clock is not None and not PORT_NAME_RE.match(clock):
            raise ValueError(f"Invalid clock port name: {clock!r}")
        if clock_period_ns <= 0:
            raise ValueError("Clock period must be positive.")
        if not 0 <= input_activity <= 1:
            raise ValueError("Input activity must be between 0 and 1.")
        self.liberty = tuple(Path(f) for f in liberty)
        self.sta_bin = sta_bin
        self.runner = runner or YosysRunner()
        self.sdc = Path(sdc) if sdc else None
        self.clock = clock
        self.clock_period_ns = clock_period_ns
        self.input_activity = input_activity
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else self.runner.timeout_seconds
        )
        self.cancel = cancel if cancel is not None else self.runner.cancel

    # ------------------------------------------------------------------ public
    def analyze(self, netlist: NetlistLike, top: str) -> StaResult:
        source = as_source(netlist)
        key = self._key(source.cache_key(), top)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        with tempfile.TemporaryDirectory(prefix="openlec_sta_") as work:
            mapped = Path(work) / "mapped.v"
            cells, area = self.map(netlist, top, mapped)
            result = self.time(mapped, top, cells, area, Path(work))
        self._cache[key] = result
        if len(self._cache) > self._CACHE_SIZE:
            self._cache.popitem(last=False)
        return result

    def map(self, netlist: NetlistLike, top: str, out: Path) -> tuple[int, float | None]:
        """Write ``netlist`` mapped to the Liberty cells; return (cells, area)."""
        try:
            stdout = self.runner.run_script(self.map_script(netlist, top, out))
        except YosysCancelled:
            raise
        except YosysError as exc:
            raise StaError(f"Mapping to Liberty cells failed: {exc}", exc.log) from None
        except ValueError as exc:  # bad path or design option
            raise StaError(str(exc)) from None
        if not out.exists():
            raise StaError("Yosys did not write the mapped netlist.", stdout)
        return self.parse_stat(stdout, top)

    def map_script(self, netlist: NetlistLike, top: str, out: Path) -> str:
        source = as_source(netlist)
        lib = quote_path(self.liberty[0])  # logic is mapped to the first library
        read = source.read_script(cells="blackbox")
        known = {Path(f) for f in source.liberty}
        read += "".join(
            f"read_liberty -lib {quote_path(f)}\n" for f in self.liberty if f not in known
        )
        return (
            read
            + f"hierarchy -check -top {top}\n"
            + f"synth -flatten -top {top}\n"
            + f"dfflibmap -liberty {lib}\n"
            + f"abc -liberty {lib}\n"
            + "opt_clean -purge\n"
            + f"stat -liberty {lib}\n"
            + f"write_verilog -noattr -noexpr -nohex -nodec {quote_path(out)}\n"
        )

    def time(
        self, mapped: Path, top: str, cells: int, area: float | None, work: Path
    ) -> StaResult:
        """Run OpenSTA on a mapped netlist."""
        script = work / "sta.tcl"
        script.write_text(self.sta_script(mapped, top), encoding="utf-8")
        try:
            rc, stdout, stderr = run_tool(
                [self.sta_bin, "-no_init", "-no_splash", "-exit", str(script)],
                name="OpenSTA",
                timeout_seconds=self.timeout_seconds,
                cancel=self.cancel,
                cwd=work,
            )
        except YosysCancelled:
            raise
        except YosysError as exc:
            raise StaError(str(exc).replace("Yosys", "OpenSTA"), exc.log) from None
        log = stdout + stderr
        errors = [ln.strip() for ln in log.splitlines() if ln.startswith("Error")]
        if rc != 0 or errors or "OPENLEC_DONE" not in stdout:
            detail = "; ".join(errors) or stderr.strip() or f"exit code {rc}"
            raise StaError(f"OpenSTA failed: {detail}", log)
        return self.parse(stdout, cells, area)

    def sta_script(self, mapped: Path, top: str) -> str:
        if not PORT_NAME_RE.match(top):
            raise StaError(f"Unsupported top module name for OpenSTA: {top!r}")
        lines = [f"read_liberty {_tcl_path(lib)}" for lib in self.liberty]
        lines += [f"read_verilog {_tcl_path(mapped)}", f"link_design {top}"]
        if self.sdc is not None:
            # An SDC uses the library's units, so read it before changing them.
            lines += [f"read_sdc {_tcl_path(self.sdc)}", "set_cmd_units -time 1ns -power 1w"]
            lines.append('puts "OPENLEC_CLOCK sdc"')
        else:
            lines += ["set_cmd_units -time 1ns -power 1w", *self._default_constraints()]
        lines += [
            f"set_power_activity -input -activity {self.input_activity}",
            "foreach path [find_timing_paths -path_delay max -group_path_count 1 -sort_by_slack] {",
            "  set clk [get_property $path endpoint_clock]",
            '  set period [expr {$clk eq "" ? "-" : [get_property $clk period]}]',
            "  set start [get_full_name [get_property $path startpoint]]",
            "  set end [get_full_name [get_property $path endpoint]]",
            '  puts "OPENLEC_PATH [get_property $path slack] $period $start $end"',
            "}",
            "report_tns -digits 6",
            'puts "OPENLEC_POWER_BEGIN"',
            "report_power -format json -digits 6",
            'puts "OPENLEC_POWER_END"',
            'puts "OPENLEC_DONE"',
        ]
        return "\n".join(lines) + "\n"

    def _default_constraints(self) -> list[str]:
        period = f"{self.clock_period_ns:g}"
        if self.clock is not None:
            candidates = f"{{{self.clock}}}"
            missing = (
                f'  puts "Error: clock port {self.clock} is not a port of the design"\n'
                "  exit 1\n"
            )
        else:
            candidates = "{" + " ".join(CLOCK_PORT_NAMES) + "}"
            missing = ""
        return [
            "set clk_port {}",
            f"foreach name {candidates} {{",
            "  if {[llength [get_ports -quiet $name]] > 0} { set clk_port $name; break }",
            "}",
            "if {$clk_port eq {}} {",
            missing
            + f"  create_clock -name {VIRTUAL_CLOCK} -period {period}\n"
            + f"  set clk {VIRTUAL_CLOCK}\n"
            + "  set data_in [all_inputs]",
            "} else {",
            f"  create_clock -name $clk_port -period {period} [get_ports $clk_port]",
            "  set clk $clk_port",
            "  set data_in [delete_from_list [all_inputs] [get_ports $clk_port]]",
            "}",
            "if {[llength $data_in] > 0} { set_input_delay 0 -clock $clk $data_in }",
            "if {[llength [all_outputs]] > 0} { set_output_delay 0 -clock $clk [all_outputs] }",
            'puts "OPENLEC_CLOCK $clk"',
        ]

    # ----------------------------------------------------------------- parsing
    @staticmethod
    def parse_stat(stdout: str, top: str) -> tuple[int, float | None]:
        """(cells, area) of the top module from ``stat -liberty`` output."""
        cells = [int(m) for m in _CELLS_RE.findall(stdout)]
        area = None
        for module, value in _AREA_RE.findall(stdout):
            if module == top or area is None:
                area = float(value)
        return (cells[-1] if cells else 0), area

    @staticmethod
    def parse(stdout: str, cells: int = 0, area: float | None = None) -> StaResult:
        """Build a StaResult from the ``OPENLEC_*`` lines of the OpenSTA script."""
        clock = "sdc"
        worst: tuple[float, float | None, str] | None = None
        tns = 0.0
        for line in stdout.splitlines():
            if line.startswith("OPENLEC_CLOCK "):
                clock = line.split(None, 1)[1].strip()
            elif line.startswith("OPENLEC_PATH "):
                fields = line.split()
                if len(fields) < 5:
                    continue
                try:
                    path_slack = float(fields[1])
                    path_period = None if fields[2] == "-" else float(fields[2])
                except ValueError:
                    continue
                if worst is None or path_slack < worst[0]:
                    worst = (path_slack, path_period, f"{fields[3]} -> {fields[4]}")
            elif line.startswith("tns max"):
                tns = float(line.split()[-1])
        total_w = 0.0
        if "OPENLEC_POWER_BEGIN" in stdout:
            body = stdout.split("OPENLEC_POWER_BEGIN", 1)[1].split("OPENLEC_POWER_END", 1)[0]
            body = body[body.find("{"):body.rfind("}") + 1]  # skip warnings around it
            try:
                total_w = float(json.loads(body)["Total"]["total"])
            except (ValueError, KeyError, TypeError) as exc:
                raise StaError(f"Could not read the OpenSTA power report: {exc}", stdout) from None
        slack: float | None = None
        period: float | None = None
        delay: float | None = None
        path = ""
        if worst is not None:
            slack, period, path = worst
            delay = None if period is None else round(period - slack, 6)
        return StaResult(
            delay_ns=delay,
            slack_ns=None if slack is None else round(slack, 6),
            tns_ns=round(tns, 6),
            power_uw=round(total_w * 1e6, 6),
            cells=cells,
            area=area,
            clock=clock,
            period_ns=period,
            critical_path=path,
        )

    def _key(self, design_key: tuple[object, ...], top: str) -> tuple[object, ...]:
        def stamp(paths: Iterable[Path | None]) -> tuple[tuple[str, int], ...]:
            out = []
            for p in paths:
                if p is None:
                    continue
                try:
                    out.append((str(p.resolve()), p.stat().st_mtime_ns))
                except OSError:
                    out.append((str(p), -1))
            return tuple(out)

        return (
            design_key, top, stamp(self.liberty), stamp([self.sdc]), self.clock,
            self.clock_period_ns, self.input_activity, self.sta_bin, self.runner.yosys_bin,
        )
