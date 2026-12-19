"""Liberty cells and OpenSTA. Unit tests use recorded output; integration
tests need Yosys (mapping, LEC) and OpenSTA (timing)."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from openlec import cli
from openlec.engine.design_source import DesignSource, with_liberty
from openlec.engine.lec_engine import LECEngine
from openlec.engine.ppa import sta_metrics
from openlec.engine.sta import VIRTUAL_CLOCK, StaEngine, StaError
from openlec.models.lec_result import LECVerdict
from openlec.models.schemas import VerificationContext

ROOT = Path(__file__).resolve().parents[1]
DEMO_LIB = ROOT / "examples" / "liberty" / "openlec_demo.lib"
COUNTER = ROOT / "examples" / "designs" / "counter.v"

requires_yosys = pytest.mark.skipif(shutil.which("yosys") is None, reason="Yosys not installed")
requires_sta = pytest.mark.skipif(
    shutil.which("yosys") is None or shutil.which("sta") is None,
    reason="OpenSTA not installed; skipping OpenSTA integration tests.",
)

# Output of the generated OpenSTA script (shape of OpenSTA 3.x output).
STA_OUT = """\
OPENLEC_CLOCK clk
OPENLEC_PATH 9.740000 10.0 _21_/Q _23_/D
OPENLEC_PATH 9.980000 10.0 rst _20_/RN
tns max 0.000000
OPENLEC_POWER_BEGIN
Warning 2402: power activity propagation through registers did not converge after 50 passes.
{
  "Sequential": {"internal": 2.4e-06, "switching": 0.0, "leakage": 2e-08, "total": 2.42e-06},
  "Total": {"internal": 2.42e-06, "switching": 4e-08, "leakage": 3.8e-08, "total": 2.498e-06}
}
OPENLEC_POWER_END
OPENLEC_DONE
"""


class TestParse:
    def test_worst_path_gives_delay_and_slack(self):
        result = StaEngine.parse(STA_OUT, cells=15, area=42.0)

        assert result.slack_ns == pytest.approx(9.74)
        assert result.delay_ns == pytest.approx(0.26)  # period - slack
        assert result.power_uw == pytest.approx(2.498)
        assert result.critical_path == "_21_/Q -> _23_/D"
        assert (result.cells, result.area, result.clock) == (15, 42.0, "clk")

    def test_violated_path(self):
        out = STA_OUT.replace("9.740000 10.0", "-0.060000 0.2").replace("9.980000 10.0", "0.1 0.2")
        out = out.replace("tns max 0.000000", "tns max -0.060000")

        result = StaEngine.parse(out)

        assert result.slack_ns == pytest.approx(-0.06)
        assert result.delay_ns == pytest.approx(0.26)
        assert result.tns_ns == pytest.approx(-0.06)
        assert "VIOLATED" in result.describe()

    def test_no_constrained_paths(self):
        result = StaEngine.parse("OPENLEC_CLOCK clk\nOPENLEC_DONE\n")

        assert result.delay_ns is None and result.slack_ns is None

    def test_bad_power_report_raises(self):
        with pytest.raises(StaError):
            StaEngine.parse("OPENLEC_POWER_BEGIN\n{oops}\nOPENLEC_POWER_END\n")

    def test_stat_area(self):
        stat = "   Number of cells:                 15\n   Chip area for module '\\counter': 42.000000\n"

        assert StaEngine.parse_stat(stat, "counter") == (15, 42.0)


class TestScripts:
    def test_map_script_keeps_cells_and_maps_to_first_library(self, tmp_path):
        other = tmp_path / "macros.lib"
        engine = StaEngine([DEMO_LIB, other])

        script = engine.map_script("net.v", "top", tmp_path / "out.v")

        assert f'read_liberty -lib "{DEMO_LIB.as_posix()}"' in script
        assert f'read_liberty -lib "{other.as_posix()}"' in script
        assert f'dfflibmap -liberty "{DEMO_LIB.as_posix()}"' in script
        assert f'abc -liberty "{DEMO_LIB.as_posix()}"' in script
        assert "-ignore_miss_func" not in script

    def test_default_constraints_find_clock_port(self, tmp_path):
        script = StaEngine([DEMO_LIB], clock_period_ns=2.5).sta_script(tmp_path / "m.v", "top")

        assert "-period 2.5" in script
        assert "clk clock" in script  # candidate clock ports
        assert VIRTUAL_CLOCK in script  # fallback for combinational designs
        assert "set_cmd_units -time 1ns" in script

    def test_given_clock_must_exist(self, tmp_path):
        script = StaEngine([DEMO_LIB], clock="sys_ck").sta_script(tmp_path / "m.v", "top")

        assert "foreach name {sys_ck}" in script
        assert "is not a port of the design" in script

    def test_sdc_is_read_before_units_change(self, tmp_path):
        sdc = tmp_path / "c.sdc"
        script = StaEngine([DEMO_LIB], sdc=sdc).sta_script(tmp_path / "m.v", "top")

        assert "read_sdc" in script
        assert script.index("read_sdc") < script.index("set_cmd_units")
        assert "create_clock" not in script

    @pytest.mark.parametrize("kwargs", [{"clock": "a b"}, {"clock_period_ns": 0},
                                        {"input_activity": 2.0}])
    def test_invalid_settings(self, kwargs):
        with pytest.raises(ValueError):
            StaEngine([DEMO_LIB], **kwargs)


def test_read_script_reads_cells_as_models_or_black_boxes():
    source = DesignSource.from_paths(["net.v"])
    source = with_liberty(source, [DEMO_LIB])
    assert isinstance(source, DesignSource)

    assert "read_liberty -ignore_miss_func" in source.read_script()
    assert "read_liberty -lib" in source.read_script(cells="blackbox")
    assert with_liberty("net.v", []) == "net.v"


def test_missing_sta_falls_back_with_a_warning(tmp_path):
    ctx = VerificationContext(rtl_file=COUNTER, top_module="counter",
                              liberty_files=(DEMO_LIB,), sta_exec="no-such-sta-binary")

    assert sta_metrics(ctx, None, COUNTER) is None  # type: ignore[arg-type]
    assert any("not found" in w for w in ctx.warnings)


class TestCliOptions:
    def test_sta_options_need_liberty(self):
        assert cli.main([str(COUNTER), "--top", "counter", "--clock", "clk"]) == 2

    def test_missing_liberty_file(self, tmp_path):
        assert cli.main([str(COUNTER), "--top", "counter",
                         "--liberty", str(tmp_path / "none.lib")]) == 2

    def test_clock_options_conflict_with_sdc(self, tmp_path):
        sdc = tmp_path / "c.sdc"
        sdc.write_text("create_clock -period 5 [get_ports clk]\n")
        assert cli.main([str(COUNTER), "--top", "counter", "--liberty", str(DEMO_LIB),
                         "--sdc", str(sdc), "--clock-period", "5"]) == 2

    def test_options_reach_context(self, monkeypatch):
        seen = {}

        class _Orch:
            def __init__(self, ctx, runner):
                seen["ctx"] = ctx

            def run_verification_flow(self):
                raise SystemExit(0)

        monkeypatch.setattr(cli, "AgenticOrchestrator", _Orch)
        with pytest.raises(SystemExit):
            cli.main([str(COUNTER), "--top", "counter", "--liberty", str(DEMO_LIB),
                      "--clock", "clk", "--clock-period", "4", "--input-activity", "0.2",
                      "--sta", "my-sta"])
        ctx = seen["ctx"]
        assert ctx.liberty_files == (DEMO_LIB,)
        assert (ctx.clock_port, ctx.clock_period_ns, ctx.input_activity, ctx.sta_exec) == (
            "clk", 4.0, 0.2, "my-sta")


# ------------------------------------------------------------- integration
def _mapped_counter(tmp_path: Path) -> Path:
    out = tmp_path / "counter_mapped.v"
    StaEngine([DEMO_LIB]).map(COUNTER, "counter", out)
    return out


@requires_yosys
def test_gate_level_netlist_is_checked_with_cell_models(tmp_path):
    mapped = _mapped_counter(tmp_path)
    text = mapped.read_text()
    assert "DFFR_X1" in text  # mapped to the library's flip-flops

    lec = LECEngine(backend="native")
    good = lec.run_equivalence_check(COUNTER, with_liberty(mapped, [DEMO_LIB]), "counter")
    assert good.verdict is LECVerdict.EQUIVALENT, good.message

    # Swap one XOR cell for an XNOR: the netlist is now wrong.
    buggy = tmp_path / "counter_buggy.v"
    buggy.write_text(text.replace("XOR2_X1 ", "XNOR2_X1 ", 1))
    bad = lec.run_equivalence_check(COUNTER, with_liberty(buggy, [DEMO_LIB]), "counter")
    assert bad.verdict is LECVerdict.NONEQUIVALENT, bad.message


@requires_yosys
def test_netlist_without_liberty_is_not_silently_passed(tmp_path):
    mapped = _mapped_counter(tmp_path)

    result = LECEngine(backend="native").run_equivalence_check(COUNTER, mapped, "counter")

    assert result.verdict is not LECVerdict.EQUIVALENT


@requires_sta
def test_sta_times_mapped_netlist(tmp_path):
    mapped = _mapped_counter(tmp_path)
    engine = StaEngine([DEMO_LIB], clock_period_ns=10.0)

    result = engine.analyze(with_liberty(mapped, [DEMO_LIB]), "counter")

    assert result.clock == "clk"
    assert result.slack_ns is not None and result.slack_ns > 0
    assert result.delay_ns is not None and 0 < result.delay_ns < 10
    assert result.power_uw > 0
    assert result.cells > 0 and result.area

    tight = StaEngine([DEMO_LIB], clock_period_ns=result.delay_ns / 2).analyze(mapped, "counter")
    assert tight.slack_ns is not None and tight.slack_ns < 0
    assert tight.delay_ns == pytest.approx(result.delay_ns, abs=1e-3)


@requires_sta
def test_sta_deeper_logic_is_slower(tmp_path):
    def adder(width: int) -> Path:
        path = tmp_path / f"add{width}.v"
        path.write_text(
            f"module add(input [{width - 1}:0] a, b, output [{width}:0] y);\n"
            "  assign y = a + b;\nendmodule\n"
        )
        return path

    small = StaEngine([DEMO_LIB]).analyze(adder(4), "add")
    big = StaEngine([DEMO_LIB]).analyze(adder(32), "add")

    assert small.clock == VIRTUAL_CLOCK
    assert small.delay_ns is not None and big.delay_ns is not None
    assert big.delay_ns > small.delay_ns


@requires_sta
def test_cli_reports_opensta_metrics(tmp_path, capsys):
    mapped = _mapped_counter(tmp_path)

    rc = cli.main([str(COUNTER), "--revised", str(mapped), "--top", "counter",
                   "--liberty", str(DEMO_LIB), "--clock-period", "5"])

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "(OpenSTA: worst slack" in out
    assert "clock clk @ 5ns" in out


@requires_sta
def test_sta_error_for_unknown_clock_port(tmp_path):
    with pytest.raises(StaError, match="not a port"):
        StaEngine([DEMO_LIB], clock="nope").analyze(COUNTER, "counter")
