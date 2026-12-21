"""Choosing the SystemVerilog reader: Yosys's built-in one or slang."""
from __future__ import annotations

import os
import shutil

import pytest

from openlec.cli import main
from openlec.engine.design_source import DesignSource, DesignSourceError, SlangReader
from openlec.engine.frontend import find_slang, select_reader
from openlec.engine.lec_engine import LECEngine
from openlec.engine.yosys_runner import YosysError, YosysRunner
from openlec.models.lec_result import LECVerdict

HAS_SLANG = shutil.which("yosys") is not None and find_slang(YosysRunner()) is not None
requires_slang = pytest.mark.skipif(
    not HAS_SLANG and not os.environ.get("OPENLEC_REQUIRE_SLANG"),
    reason="This Yosys has no slang reader (read_slang).",
)


class _Runner:
    """A Yosys whose readers accept or refuse the design."""

    def __init__(self, builtin_reads=True, slang="plugin", slang_reads=True):
        self.builtin_reads = builtin_reads
        self.slang = slang
        self.slang_reads = slang_reads
        self.scripts = []

    def run_script(self, script):
        self.scripts.append(script)
        plugin = "plugin -i slang" in script
        if plugin and self.slang != "plugin":
            raise YosysError("ERROR: Can't load module `slang'", log="ERROR: Can't load")
        if "help read_slang" in script:
            known = plugin or self.slang == "builtin"
            return "read_slang [options]" if known else "No such command or cell type: read_slang"
        if "read_slang" in script and not self.slang_reads:
            raise YosysError("ERROR: Bad command", log="a.sv:3:1: error: unknown module 'x'\n")
        if "read_verilog" in script and not self.builtin_reads:
            raise YosysError("a.sv:1: ERROR: syntax error", log="a.sv:1: ERROR: syntax error")
        return ""


SV = DesignSource.from_paths(["a.sv", "b.v"], include_dirs=["inc"], defines={"W": "8", "X": None})
VERILOG = DesignSource.from_paths(["net.v"])


def test_auto_keeps_the_builtin_reader_when_it_works():
    assert select_reader(SV, "top", "auto", _Runner()) == (SV, None)


@pytest.mark.parametrize("kind, load_plugin", [("plugin", True), ("builtin", False)])
def test_auto_uses_slang_when_the_builtin_reader_fails(kind, load_plugin):
    source, warning = select_reader(SV, "top", "auto", _Runner(builtin_reads=False, slang=kind))

    assert source.slang == SlangReader("top", load_plugin)
    assert warning is None


def test_auto_without_slang_warns_and_keeps_the_builtin_reader():
    source, warning = select_reader(SV, "top", "auto", _Runner(builtin_reads=False, slang=""))

    assert source is SV
    assert "OSS CAD Suite" in warning


def test_auto_does_not_blame_slang_when_yosys_is_missing():
    class Missing:
        def run_script(self, script):
            raise YosysError("Yosys binary 'yosys' not found in PATH.")

    assert select_reader(SV, "top", "auto", Missing()) == (SV, None)


@pytest.mark.parametrize("frontend", ["auto", "yosys", "slang"])
def test_plain_verilog_always_uses_the_builtin_reader(frontend):
    runner = _Runner()

    assert select_reader(VERILOG, "top", frontend, runner) == (VERILOG, None)
    assert runner.scripts == []


def test_slang_missing_or_failing_is_an_error():
    with pytest.raises(DesignSourceError, match="OSS CAD Suite"):
        select_reader(SV, "top", "slang", _Runner(slang=""))
    with pytest.raises(DesignSourceError, match="unknown module 'x'"):
        select_reader(SV, "top", "slang", _Runner(slang_reads=False))


def test_slang_script_reads_all_files_together():
    source, _ = select_reader(SV, "top", "slang", _Runner())
    lines = source.read_script().splitlines()

    assert lines[:2] == ["design -reset-vlog", "plugin -i slang"]
    assert lines[2].startswith("read_slang ")
    assert lines[2].endswith("--top top -Iinc -DW=8 -DX a.sv b.v")
    assert len(lines) == 3


def test_slang_refuses_a_file_name_with_a_space(tmp_path):
    source = DesignSource((tmp_path / "my file.sv",), slang=SlangReader("top"))

    with pytest.raises(DesignSourceError, match="contains a space"):
        source.read_script()


def test_cli_rejects_an_unknown_frontend_in_the_config(tmp_path, capsys):
    config = tmp_path / "c.yaml"
    config.write_text("openlec: {frontend: verific}\n")
    rtl = tmp_path / "a.sv"
    rtl.write_text("module top; endmodule\n")

    assert main([str(rtl), "--top", "top", "--config", str(config)]) == 2
    assert "frontend must be" in capsys.readouterr().err


# An interface, a package function and a cast: beyond Yosys's built-in reader.
MODERN = """\
package p;
    typedef enum logic [1:0] {IDLE, RUN, DONE} state_e;
    function automatic state_e next(state_e s);
        return s == DONE ? IDLE : state_e'(s + 2'd1);
    endfunction
endpackage

interface bus_if (input logic clk);
    logic go;
    p::state_e state;
    modport ctl (input clk, go, output state);
endinterface

module ctl (bus_if.ctl bus, input logic rst);
    always_ff @(posedge bus.clk)
        if (rst) bus.state <= p::IDLE;
        else if (bus.go) bus.state <= p::next(bus.state);
endmodule

module top (input logic clk, rst, go, output logic [1:0] state);
    bus_if bus (.clk);
    assign bus.go = go;
    assign state = bus.state;
    ctl u_ctl (.bus(bus.ctl), .rst);
endmodule
"""


@requires_slang
def test_modern_systemverilog_against_its_netlist(tmp_path):
    runner = YosysRunner()
    rtl = tmp_path / "top.sv"
    rtl.write_text(MODERN)
    golden, warning = select_reader(DesignSource((rtl,)), "top", "auto", runner)
    assert golden.slang is not None and warning is None

    def netlist(text, name):
        src = tmp_path / f"{name}.sv"
        src.write_text(text)
        out = tmp_path / f"{name}_syn.v"
        source = DesignSource((src,), slang=golden.slang)
        runner.run_script(source.read_script()
                          + f'synth -flatten -top top\nwrite_verilog -noattr "{out}"\n')
        return out

    engine = LECEngine(runner)
    good = netlist(MODERN, "good")
    wrong = netlist(MODERN.replace("s == DONE ? IDLE", "s == DONE ? RUN"), "wrong")

    assert engine.run_equivalence_check(golden, good, "top").verdict is LECVerdict.EQUIVALENT
    assert engine.run_equivalence_check(golden, wrong, "top").verdict is LECVerdict.NONEQUIVALENT
