"""EQY backend tests. Unit tests use recorded logs; integration tests need EQY."""
from __future__ import annotations

import shutil

import pytest

from openlec.engine.eqy_engine import EqyEngine
from openlec.engine.lec_engine import LECEngine
from openlec.models.lec_result import LECResult, LECVerdict

requires_eqy = pytest.mark.skipif(
    shutil.which("eqy") is None or shutil.which("yosys") is None,
    reason="EQY not installed; skipping EQY integration tests.",
)

# Excerpts of real EQY output.
PASS_LOG = """\
EQY 11:41:00 [c] Successfully proved equivalence of partition counter.out
EQY 11:41:00 [c] Successfully proved designs equivalent
EQY 11:41:00 [c] DONE (PASS, rc=0)
"""

CEX_LOG = """\
EQY 11:41:45 [b] run: engine_0 (abc pdr) returned FAIL
EQY 11:41:45 [b] run: Execution of strategy 'sby' on partition 'counter.out' encountered an error.
EQY 11:41:45 [b] Failed to prove equivalence of partition counter.out
ERROR: A problem occurred during equivalence check.
"""

ERROR_LOG = """\
EQY 11:40:11 [c] run: engine_0 (smtbmc z3) did not return a status
EQY 11:40:11 [c] run: Execution of strategy 'sby' on partition 'top.y' encountered an error.
ERROR: A problem occurred during equivalence check.
"""

# Newer EQY (OSS CAD Suite 2024+) words a disproved partition differently.
NEW_CEX_LOG = """\
EQY 11:54:36 [run] run: Could not prove equivalence of partition 'top.f' using strategy 'sby': partitions not equivalent
EQY 11:54:36 [run] Failed to prove equivalence for 1/1 partitions:
EQY 11:54:36 [run] Failed to prove equivalence of partition top.f
EQY 11:54:36 [run] DONE (FAIL, rc=2)
"""


class TestParse:
    def test_all_partitions_proven_is_equivalent(self):
        result = EqyEngine.parse(0, PASS_LOG)

        assert result.verdict is LECVerdict.EQUIVALENT
        assert result.compare_points == 1

    def test_engine_fail_is_nonequivalent(self):
        result = EqyEngine.parse(1, CEX_LOG)

        assert result.verdict is LECVerdict.NONEQUIVALENT
        assert "counter.out" in result.message

    def test_new_eqy_not_equivalent_message_is_nonequivalent(self):
        result = EqyEngine.parse(2, NEW_CEX_LOG)

        assert result.verdict is LECVerdict.NONEQUIVALENT
        assert "top.f" in result.message

    def test_fail_status_file_is_nonequivalent(self, tmp_path):
        # SBY found a model but could not write the trace: the strategy status
        # says ERROR, SBY's own status says FAIL.
        strategy = tmp_path / "run" / "strategies" / "top.f" / "sby"
        (strategy / "top.f").mkdir(parents=True)
        (strategy / "status").write_text("ERROR\n")
        (strategy / "top.f" / "status").write_text("FAIL 3 0\n")
        log = "EQY [run] Failed to prove equivalence of partition top.f\nDONE (FAIL, rc=2)\n"

        result = EqyEngine.parse(2, log, tmp_path)

        assert result.verdict is LECVerdict.NONEQUIVALENT

    def test_unknown_status_file_is_abort(self, tmp_path):
        strategy = tmp_path / "run" / "strategies" / "top.f" / "sby"
        strategy.mkdir(parents=True)
        (strategy / "status").write_text("UNKNOWN\n")
        log = "EQY [run] Failed to prove equivalence of partition top.f\n"

        assert EqyEngine.parse(2, log, tmp_path).verdict is LECVerdict.ABORT

    def test_error_without_model_is_abort(self):
        result = EqyEngine.parse(1, ERROR_LOG)

        assert result.verdict is LECVerdict.ABORT
        assert "top.y" in result.message

    def test_pass_return_code_without_summary_is_not_equivalent(self):
        assert EqyEngine.parse(0, "").verdict is LECVerdict.ABORT


def test_config_flattens_both_designs():
    config = EqyEngine(engine="abc pdr").config("g.v", "r.v", "top")

    assert config.index("[gold]") < config.index('read_verilog "g.v"') < config.index("[gate]")
    assert config.count("prep -flatten -top top") == 2
    assert config.count("async2sync") == 2
    assert config.rstrip().endswith("engine abc pdr")


class _FakeEqy:
    def __init__(self, verdict, available=True):
        self.verdict = verdict
        self._available = available
        self.eqy_bin = "eqy"
        self.calls = 0

    def available(self):
        return self._available

    def run_equivalence_check(self, golden, revised, top):
        self.calls += 1
        return LECResult(verdict=self.verdict, message="from eqy")


class _Runner:
    """Built-in flow that never proves anything (unproven, no counterexample)."""

    def __init__(self):
        self.outputs = [
            "Found 1 $equiv cells in equiv:\n  Of those cells 0 are proven and 1 are unproven.\n",
            "SAT proof finished - no model found: SUCCESS!\n",
        ]

    def run_script(self, script, limit_seconds=None):
        return self.outputs.pop(0)


def test_auto_falls_back_to_eqy_when_builtin_is_inconclusive():
    eqy = _FakeEqy(LECVerdict.EQUIVALENT)

    result = LECEngine(_Runner(), backend="auto", eqy=eqy).run_equivalence_check("g", "r", "t")

    assert eqy.calls == 1
    assert result.verdict is LECVerdict.EQUIVALENT
    assert "built-in flow" in result.message


def test_auto_without_eqy_keeps_builtin_result():
    eqy = _FakeEqy(LECVerdict.EQUIVALENT, available=False)

    result = LECEngine(_Runner(), backend="auto", eqy=eqy).run_equivalence_check("g", "r", "t")

    assert eqy.calls == 0
    assert result.verdict is LECVerdict.ABORT


def test_native_never_runs_eqy():
    eqy = _FakeEqy(LECVerdict.EQUIVALENT)

    LECEngine(_Runner(), backend="native", eqy=eqy).run_equivalence_check("g", "r", "t")

    assert eqy.calls == 0


def test_eqy_backend_without_eqy_is_clear_abort():
    eqy = _FakeEqy(LECVerdict.EQUIVALENT, available=False)

    result = LECEngine(_Runner(), backend="eqy", eqy=eqy).run_equivalence_check("g", "r", "t")

    assert result.verdict is LECVerdict.ABORT
    assert "not found" in result.message


def test_unknown_backend_is_rejected():
    with pytest.raises(ValueError, match="Unknown LEC engine"):
        LECEngine(backend="magic")


# ---------------------------------------------------------------- integration
COUNTER = """\
module top(input clk, input rst, output reg [7:0] c, output f);
    always @(posedge clk or posedge rst)
        if (rst) c <= 8'd0;
        else     c <= c + 8'd1;
    assign f = (c == 8'd250);
endmodule
"""


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return str(path)


@requires_eqy
def test_eqy_proves_equivalent_designs(tmp_path):
    golden = _write(tmp_path, "g.v", COUNTER)

    result = EqyEngine().run_equivalence_check(golden, golden, "top")

    assert result.verdict is LECVerdict.EQUIVALENT, result.message


@requires_eqy
def test_eqy_finds_bug_deeper_than_the_bounded_search(tmp_path):
    golden = _write(tmp_path, "g.v", COUNTER)
    # Differs only when the counter reaches 200: far past the 10-cycle bound.
    revised = _write(
        tmp_path, "r.v", COUNTER.replace("(c == 8'd250)", "(c == 8'd250) | (c == 8'd200)")
    )

    native = LECEngine(backend="native").run_equivalence_check(golden, revised, "top")
    eqy = EqyEngine().run_equivalence_check(golden, revised, "top")

    assert native.verdict is LECVerdict.ABORT
    assert eqy.verdict is LECVerdict.NONEQUIVALENT, eqy.yosys_log


@requires_eqy
def test_eqy_treats_golden_x_as_dont_care(tmp_path):
    golden = _write(
        tmp_path, "g.v", "module top(input s, a, output y); assign y = s ? a : 1'bx; endmodule\n"
    )
    revised = _write(tmp_path, "r.v", "module top(input s, a, output y); assign y = a; endmodule\n")

    result = EqyEngine().run_equivalence_check(golden, revised, "top")

    assert result.verdict is LECVerdict.EQUIVALENT, result.message

