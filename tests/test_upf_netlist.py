"""Checking isolation and retention in a netlist against the UPF."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from openlec.cli import main
from openlec.engine.design_source import DesignSource
from openlec.engine.upf_netlist import NetlistPowerChecker
from openlec.engine.upf_parser import UPFParser
from openlec.engine.yosys_runner import YosysError, YosysRunner

requires_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="Yosys not installed; skipping netlist UPF tests."
)
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

DOMAINS = "create_power_domain PD_TOP -include_scope\ncreate_power_domain PD -elements {u_core}\n"
ISO = "set_isolation iso -domain PD -clamp_value 0 -isolation_signal iso_en "
RET = "set_retention ret -domain PD -save_signal save -restore_signal restore\n"

CORE = """\
module core(input clk, input d, input save, input restore, output reg q, output [1:0] w);
    reg shadow;
    always @(posedge clk) if (save) shadow <= q;
    always @(posedge clk) if (restore) q <= shadow; else q <= d;
    assign w = {q, ~q};
endmodule
"""


def _top(body, core=CORE):
    return core + f"""\
module top(input clk, input d, input iso_en, input save, input restore,
           output q, output [1:0] w);
    wire cq; wire [1:0] cw;
    core u_core(.clk(clk), .d(d), .save(save), .restore(restore), .q(cq), .w(cw));
{body}
endmodule
"""


GOOD = "    assign q = cq & ~iso_en; assign w = cw & {2{~iso_en}};"


def _check(tmp_path, verilog, upf, liberty=()):
    path = tmp_path / "net.v"
    path.write_text(verilog)
    source = DesignSource((path,), liberty=tuple(liberty))
    return NetlistPowerChecker(YosysRunner(), UPFParser("x").parse_text(DOMAINS + upf)).run(
        source, "top"
    )


def _isolation(tmp_path, body, upf=ISO, core=CORE):
    result = _check(tmp_path, _top(body, core), upf + "\n").results["isolation cells"]
    assert result.passed is not bool(result.violations)
    return result.violations


@requires_yosys
@pytest.mark.parametrize("body", [
    GOOD,
    # Clamps after an inverter, in a mux, and behind more logic.
    "    assign q = ~(~cq | iso_en); assign w = iso_en ? 2'b00 : cw;",
    "    wire on = ~iso_en; assign q = cq & on & d; assign w = {2{on}} & cw;",
], ids=["and", "or-of-inverted-and-mux", "shared-inverter"])
def test_isolated_outputs_pass(tmp_path, body):
    assert _isolation(tmp_path, body) == []


@requires_yosys
def test_missing_isolation_names_the_port(tmp_path):
    [violation] = _isolation(tmp_path, "    assign q = cq & ~iso_en; assign w = cw ^ {d, d};")

    assert violation.startswith("ISO_LEAK")
    assert "u_core/w (2 bits)" in violation
    assert "u_core/q" not in violation


@requires_yosys
def test_leak_into_a_register_is_found(tmp_path):
    body = "    reg r; always @(posedge clk) r <= cq; assign q = r & ~iso_en; assign w = 0;"

    [violation] = _isolation(tmp_path, body)

    assert "u_core/q" in violation


@requires_yosys
def test_wrong_sense_is_a_leak(tmp_path):
    [violation] = _isolation(tmp_path, GOOD, ISO + "-isolation_sense low")

    assert violation.startswith("ISO_LEAK")


@requires_yosys
@pytest.mark.parametrize("body", [
    "    assign q = cq | iso_en; assign w = cw & {2{~iso_en}};",
    "    assign q = ~(~cq & ~iso_en); assign w = cw & {2{~iso_en}};",
])
def test_wrong_clamp_value(tmp_path, body):
    [violation] = _isolation(tmp_path, body)

    assert violation.startswith("ISO_CLAMP")
    assert violation.endswith(": u_core/q")


@requires_yosys
def test_isolation_signal_missing_or_from_inside_the_domain(tmp_path):
    missing = _isolation(tmp_path, GOOD, ISO.replace("iso_en", "pmu/iso"))
    inside = _isolation(tmp_path, "    assign q = cq & ~cw[0]; assign w = 0;",
                        ISO.replace("iso_en", "cw[0]"))

    assert "'pmu/iso' of 'iso' is not in the netlist" in missing[0]
    assert "comes from inside domain" in inside[0]


@requires_yosys
def test_location_self_looks_inside_the_domain(tmp_path):
    core = CORE.replace("input restore,", "input restore, input iso,").replace(
        "assign w = {q, ~q}", "assign w = {q, ~q} & {2{~iso}}").replace("output reg q", "output q0")
    core = core.replace("reg shadow;", "reg shadow, q; assign q0 = q & ~iso;")
    text = _top("    assign q = cq; assign w = cw;", core).replace(
        ".q(cq)", ".q0(cq), .iso(iso_en)")

    inside = _check(tmp_path, text, ISO + "-location self\n").results["isolation cells"]
    parent = _check(tmp_path, text, ISO + "-location parent\n").results["isolation cells"]

    assert inside.passed, inside.violations
    assert not parent.passed


@requires_yosys
def test_inputs_must_be_constant_while_off(tmp_path):
    upf = ISO + "-applies_to inputs -elements {u_core/d}"

    assert "inputs of domain" in _isolation(tmp_path, GOOD, upf)[0]
    held = _top(GOOD).replace(".d(d)", ".d(d & ~iso_en)")
    assert _check(tmp_path, held, upf + "\n").results["isolation cells"].passed


@requires_yosys
def test_ports_without_isolation_are_not_checked(tmp_path):
    body = "    assign q = cq & ~iso_en; assign w = cw;"
    skip = ISO + "\nset_isolation none -domain PD -no_isolation -elements {u_core/w}"

    assert _isolation(tmp_path, body, skip) == []
    assert _isolation(tmp_path, body, ISO + "-exclude_elements {u_core/w}") == []


@requires_yosys
def test_unsupported_options_and_flat_netlists_are_reported_not_passed(tmp_path):
    source = _check(tmp_path, _top(GOOD), ISO + "-source PD_supply\n")
    flat = _check(tmp_path, "module top(input a, output b); assign b = a; endmodule\n", ISO + "\n")

    assert source.results == {} and "-source is not supported" in source.notes[0]
    assert flat.results == {} and "no instance 'u_core'" in flat.notes[0]


@requires_yosys
def test_retention(tmp_path):
    upf = ISO + "\n" + RET
    extra = CORE.replace("reg shadow;", "reg shadow; reg lost; always @(posedge clk) lost <= d;"
                         ).replace("{q, ~q}", "{q, lost}")

    good = _check(tmp_path, _top(GOOD), upf).results["retention cells"]
    bad = _check(tmp_path, _top(GOOD, extra), upf).results["retention cells"]
    no_signal = _check(tmp_path, _top(GOOD), upf.replace("-save_signal save", "-save_signal sv"))

    assert good.passed, good.violations
    assert bad.violations == [
        "RET_REGISTER: registers of domain 'PD' without retention (ret): u_core/lost"
    ]
    assert "'sv' of 'ret' is not in the netlist" in (
        no_signal.results["retention cells"].violations[0])


@requires_yosys
def test_plain_registers_are_not_retention(tmp_path):
    core = CORE.replace("if (save) shadow <= q", "shadow <= d").replace(
        "if (restore) q <= shadow; else q <= d", "q <= shadow")

    result = _check(tmp_path, _top(GOOD, core), RET).results["retention cells"]

    assert "u_core/q, u_core/shadow" in result.violations[0]


# An isolation cell and a retention flip-flop as libraries describe them: the
# save and restore pins are not part of the cell's function.
LIBRARY = """\
library (lp) {
  cell (ISO_LO) { area : 1; is_isolation_cell : true;
    pin (A) { direction : input; } pin (EN) { direction : input; }
    pin (Y) { direction : output; function : "A !EN"; } }
  cell (RDFF) { area : 4; retention_cell : "rdff"; ff (IQ, IQN) { next_state : "D"; clocked_on : "CK"; }
    pin (D) { direction : input; } pin (CK) { direction : input; clock : true; }
    pin (SAVE) { direction : input; } pin (NRES) { direction : input; }
    pin (Q) { direction : output; function : "IQ"; } }
  cell (DFF) { area : 2; ff (IQ, IQN) { next_state : "D"; clocked_on : "CK"; }
    pin (D) { direction : input; } pin (CK) { direction : input; clock : true; }
    pin (Q) { direction : output; function : "IQ"; } }
}
"""
CELLS = """\
module core(input clk, input d, input save, input restore, output q, output [1:0] w);
    wire nres = ~restore;
    RDFF r0(.D(d), .CK(clk), .SAVE(save), .NRES(nres), .Q(q));
    RDFF r1(.D(q), .CK(clk), .SAVE(save), .NRES(nres), .Q(w[0]));
    assign w[1] = d;
endmodule
"""


@requires_yosys
def test_library_cells(tmp_path):
    lib = tmp_path / "lp.lib"
    lib.write_text(LIBRARY)
    body = ("    ISO_LO i0(.A(cq), .EN(iso_en), .Y(q)); ISO_LO i1(.A(cw[0]), .EN(iso_en), .Y(w[0]));"
            "\n    ISO_LO i2(.A(cw[1]), .EN(iso_en), .Y(w[1]));")
    plain = CELLS.replace("RDFF r1(.D(q), .CK(clk), .SAVE(save), .NRES(nres),",
                          "DFF r1(.D(q), .CK(clk),")

    good = _check(tmp_path, _top(body, CELLS), ISO + "\n" + RET, [lib])
    bad = _check(tmp_path, _top(body.replace("ISO_LO i1(.A(cw[0]), .EN(iso_en), .Y(w[0]));",
                                             "assign w[0] = cw[0];"), plain),
                 ISO + "\n" + RET, [lib])

    assert all(r.passed for r in good.results.values()), good.results
    assert "u_core/w[0]" in bad.results["isolation cells"].violations[0]
    assert "u_core/w" in bad.results["retention cells"].violations[0]


def test_a_yosys_failure_is_a_note_not_a_pass():
    class Broken:
        def run_script(self, script):
            raise YosysError("Yosys execution failed: ERROR: boom")

    intent = UPFParser("x").parse_text(DOMAINS + ISO + "\n")
    check = NetlistPowerChecker(Broken(), intent).run("net.v", "top")

    assert check.results == {}
    assert "was not checked against the UPF" in check.notes[0]


@requires_yosys
def test_example_through_the_cli(tmp_path, capsys):
    rtl = EXAMPLES / "designs" / "power_gated.v"
    args = ["--top", "power_gated", "--upf", str(EXAMPLES / "upf" / "power_gated.upf")]
    leaky = tmp_path / "leaky.v"
    leaky.write_text(rtl.read_text().replace("core_wrap & ~iso_en", "core_wrap"))
    for src, name in ((rtl, "good_syn.v"), (leaky, "leaky_syn.v")):
        YosysRunner().run_script(f'read_verilog "{src}"\nsynth -top power_gated\n'
                                 f'write_verilog -noattr "{tmp_path / name}"\n')

    assert main([str(rtl), "--revised", str(tmp_path / "good_syn.v"), *args]) == 0
    assert "UPF isolation cells: PASS" in capsys.readouterr().out
    assert main([str(leaky), "--revised", str(tmp_path / "leaky_syn.v"), *args]) == 1
    out = capsys.readouterr().out
    assert "LEC    : Equivalent" in out  # only the UPF check sees this bug
    assert "UPF isolation cells: FAIL" in out and "u_core/wrap" in out
