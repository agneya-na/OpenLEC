"""Desktop app tests.

Model tests need neither Yosys nor a display. Window tests skip when Tk cannot
open a window (e.g. Linux CI without a display); real runs need Yosys.
"""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

import pytest

import openlec.desktop.app as app_mod
from openlec.desktop import model
from openlec.desktop.model import DesignInputs, InputError, RunRequest, RunResult
from openlec.models.lec_result import LECResult, LECVerdict
from openlec.models.optimization_step import OptimizationStep, StepVerdict
from openlec.models.schemas import VerificationReport

requires_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="Yosys not installed; skipping desktop runs."
)
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "designs"

LEAF = "module leaf(input a, output y); assign y = ~a; endmodule\n"
TOP = "module top(input a, output y);\n  leaf u_leaf (.a(a), .y(y));\nendmodule\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


# ---------------------------------------------------------------- model
def test_split_defines():
    assert model.split_defines(" A=1, B;C  D=x ") == ["A=1", "B", "C", "D=x"]
    assert model.split_defines("") == []


def test_guess_top_finds_the_uninstantiated_module(tmp_path):
    files = [_write(tmp_path / "leaf.v", LEAF), _write(tmp_path / "top.v", TOP)]

    assert model.guess_top(files) == "top"


def test_guess_top_on_sv_example():
    rtl = EXAMPLES / "sv" / "rtl"

    assert model.guess_top([rtl / "accum_core.sv", rtl / "accum_top.sv"]) == "accum_top"


def test_guess_top_ignores_comments_and_gives_up_when_ambiguous(tmp_path):
    a = _write(tmp_path / "a.v", "// module fake;\nmodule a; endmodule\n")
    b = _write(tmp_path / "b.v", "module b; endmodule\n")

    assert model.guess_top([a]) == "a"
    assert model.guess_top([a, b]) is None


def test_find_yosys_uses_first_existing_candidate(tmp_path, monkeypatch):
    real = _write(tmp_path / "suite" / "bin" / "yosys.exe", "")
    monkeypatch.setattr(model, "yosys_candidates", lambda: [tmp_path / "nope", real])

    assert model.find_yosys() == real


def test_yosys_environment_adds_oss_cad_suite_lib(tmp_path):
    yosys = _write(tmp_path / "suite" / "bin" / "yosys.exe", "")
    (tmp_path / "suite" / "lib").mkdir()

    path = model.yosys_environment(yosys)["PATH"].split(model.os.pathsep)

    assert path[:2] == [str(yosys.parent), str(tmp_path / "suite" / "lib")]


def test_missing_yosys_is_a_clear_input_error(tmp_path, monkeypatch):
    monkeypatch.setattr(model, "find_yosys", lambda: None)

    with pytest.raises(InputError, match="Yosys was not found"):
        model.resolve_yosys("")
    with pytest.raises(InputError, match="not found at"):
        model.resolve_yosys(str(tmp_path / "missing.exe"))


def test_input_errors(tmp_path):
    with pytest.raises(InputError, match="at least one golden"):
        model.build_sources(RunRequest())
    with pytest.raises(InputError, match="Golden file not found"):
        model.build_sources(RunRequest(golden=DesignInputs(files=[str(tmp_path / "x.v")])))
    rtl = _write(tmp_path / "top.v", TOP)
    golden, revised, _ = model.build_sources(RunRequest(golden=DesignInputs(files=[str(rtl)])))
    with pytest.raises(InputError, match="top module"):
        model.make_context(RunRequest(), golden, revised)


def test_build_sources_from_filelist_with_options(tmp_path):
    _write(tmp_path / "rtl" / "top.sv", TOP)
    (tmp_path / "inc").mkdir()
    lst = _write(tmp_path / "golden.f", "+incdir+inc\nrtl/top.sv\n")
    req = RunRequest(golden=DesignInputs(filelists=[str(lst)]), defines="W=8", top_module="top")

    golden, revised, warnings = model.build_sources(req)
    ctx = model.make_context(req, golden, revised)

    assert golden.files == (tmp_path / "rtl" / "top.sv",)
    assert golden.include_dirs == (tmp_path / "inc",)
    assert golden.defines == (("W", "8"),)
    assert revised is None and warnings == []
    assert ctx.golden_source is golden


def test_settings_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    req = RunRequest(golden=DesignInputs(files=["a.v"], filelists=["g.f"]), top_module="top",
                     defines="A=1", sv=True, iterations=2, yosys_path="C:/y/yosys.exe")

    model.save_settings(req, path)

    assert model.load_settings(path) == req
    assert model.load_settings(tmp_path / "missing.json") == RunRequest()
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())  # BOM, as Windows PowerShell writes
    assert model.load_settings(path) == req
    path.write_text("not json")
    assert model.load_settings(path) == RunRequest()


def test_run_request_wires_everything_together(tmp_path, monkeypatch):
    rtl = _write(tmp_path / "top.v", TOP)
    leaf = _write(tmp_path / "leaf.v", LEAF)
    seen = {}

    class _Orchestrator:
        def __init__(self, ctx, runner):
            seen["ctx"], seen["runner"] = ctx, runner

        def run_verification_flow(self):
            model.logging.getLogger("openlec.test").info("hello from the flow")
            return VerificationReport(passed=True, summary="ok")

    monkeypatch.setattr(model, "AgenticOrchestrator", _Orchestrator)
    monkeypatch.setattr(model, "resolve_yosys", lambda path: Path("C:/tools/yosys.exe"))
    monkeypatch.setattr(model, "yosys_version", lambda path: "Yosys 0.71")
    req = RunRequest(golden=DesignInputs(files=[str(leaf), str(rtl)]), top_module="top",
                     timeout_seconds=12)

    result = model.run_request(req)

    assert result.report.passed is True
    assert "hello from the flow" in result.log
    assert seen["runner"].yosys_bin == str(Path("C:/tools/yosys.exe"))
    assert seen["runner"].timeout_seconds == 12
    assert seen["ctx"].golden_source.files == (leaf, rtl)


@requires_yosys
def test_run_request_on_sv_example_passes():
    req = RunRequest(golden=DesignInputs(filelists=[str(EXAMPLES / "sv" / "accum_top.f")]),
                     top_module="accum_top", iterations=1)

    result = model.run_request(req)

    assert result.report.passed is True, result.report.to_text()


# ---------------------------------------------------------------- window
@pytest.fixture(scope="session")
def _tk_session():
    # One Tk interpreter for all window tests: creating a second Tk() right
    # after destroying one sometimes fails to find tk.tcl on Windows.
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"no display for Tk: {exc}")
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def tk_root(_tk_session, monkeypatch):
    import tkinter

    root = tkinter.Toplevel(_tk_session)
    root.withdraw()
    monkeypatch.setattr(app_mod, "load_settings", lambda: RunRequest())
    monkeypatch.setattr(app_mod, "save_settings", lambda req: None)
    monkeypatch.setattr(app_mod, "find_yosys", lambda: None)
    errors: list[str] = []
    monkeypatch.setattr(app_mod.messagebox, "showerror", lambda title, msg, **kw: errors.append(msg))
    root.errors = errors
    yield root
    root.destroy()


def _wait(app, timeout=120.0):
    deadline = time.monotonic() + timeout
    while app.running and time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.02)
    app.root.update()
    assert not app.running, "run did not finish"


def _fake_result(passed: bool, counterexample: str = "") -> RunResult:
    verdict = LECVerdict.EQUIVALENT if passed else LECVerdict.NONEQUIVALENT
    report = VerificationReport(
        passed=passed, summary="stub summary",
        lec_result=LECResult(verdict=verdict, message="stub", counterexample=counterexample),
        steps=[OptimizationStep(iteration=1, pass_name="opt", verdict=StepVerdict.ACCEPT)],
        golden_file="g.v", revised_file="r.v",
    )
    return RunResult(report=report, warnings=["list.f: ignoring unsupported option '-y d'"],
                     log="INFO openlec: done", yosys="yosys")


def test_window_runs_and_shows_a_pass(tk_root):
    requests = []

    def fake_run(req):
        requests.append(req)
        return _fake_result(True)

    app = app_mod.OpenLECApp(tk_root, run=fake_run)
    app.golden.set(DesignInputs(files=["g.v"], filelists=["g.f"]))
    app.top_var.set("top")
    app.defines_var.set("A=1")
    app.iter_var.set(2)

    app.start_run()
    _wait(app)

    assert requests[0].golden == DesignInputs(files=["g.v"], filelists=["g.f"])
    assert requests[0].defines == "A=1" and requests[0].iterations == 2
    assert app.verdict.cget("text") == "PASS"
    rows = [app.checks.item(i, "text") for i in app.checks.get_children()]
    assert rows[:3] == ["Golden", "Revised", "Equivalence"] and "Warning" in rows
    assert len(app.steps.get_children()) == 1
    assert "OpenLEC Verification Report" in app.report_text.get("1.0", "end")


def test_window_shows_failure_and_counterexample(tk_root):
    app = app_mod.OpenLECApp(tk_root, run=lambda req: _fake_result(False, "  Time Signal"))
    app.golden.set(DesignInputs(files=["g.v"]))
    app.top_var.set("top")

    assert {"<Key-F5>", "<Control-Key-Return>"} <= set(app.root.bind())  # Run shortcuts
    app.start_run()
    _wait(app)

    assert app.verdict.cget("text") == "FAIL"
    assert "Time Signal" in app.cex.get("1.0", "end")
    assert app.tabs.index("current") == 2  # jumps to the Counterexample tab


def test_window_reports_input_errors(tk_root):
    def bad_run(req):
        raise InputError("Enter the top module name (or click Detect).")

    app = app_mod.OpenLECApp(tk_root, run=bad_run)
    app.start_run()
    _wait(app)

    assert app.verdict.cget("text") == "Not run"
    assert tk_root.errors == ["Enter the top module name (or click Detect)."]


def test_window_rejects_non_numeric_budget(tk_root):
    app = app_mod.OpenLECApp(tk_root, run=lambda req: pytest.fail("must not run"))
    app.delay_var.set("fast")

    app.start_run()

    assert not app.running
    assert "Budgets must be numbers" in tk_root.errors[0]


def test_window_detects_top_module(tk_root, tmp_path):
    app = app_mod.OpenLECApp(tk_root, run=lambda req: pytest.fail("must not run"))
    app.golden.set(DesignInputs(files=[str(_write(tmp_path / "leaf.v", LEAF)),
                                       str(_write(tmp_path / "top.v", TOP))]))

    app.detect_top()

    assert app.top_var.get() == "top"


def test_window_cancel_stops_a_run(tk_root):
    started = threading.Event()

    def slow_run(req):
        started.set()
        app._cancel.wait(30)  # a real run would see Yosys killed here
        return _fake_result(True)

    app = app_mod.OpenLECApp(tk_root, run=slow_run)
    app.golden.set(DesignInputs(files=["g.v"]))
    app.top_var.set("top")

    app.start_run()
    assert started.wait(10)
    assert "disabled" not in app.cancel_button.state()
    app.cancel_run()
    _wait(app)

    assert app.verdict.cget("text") == "Cancelled"
    assert "disabled" in app.cancel_button.state()
    assert "disabled" not in app.run_button.state()


def test_run_request_raises_when_cancelled(tmp_path, monkeypatch):
    rtl = _write(tmp_path / "top.v", TOP)
    cancel = threading.Event()

    class _Orchestrator:
        def __init__(self, ctx, runner):
            assert runner.cancel is cancel

        def run_verification_flow(self):
            cancel.set()  # as if Cancel was pressed mid-run
            return VerificationReport(passed=False, summary="partial")

    monkeypatch.setattr(model, "AgenticOrchestrator", _Orchestrator)
    monkeypatch.setattr(model, "resolve_yosys", lambda path: Path("yosys"))
    monkeypatch.setattr(model, "yosys_version", lambda path: "Yosys 0.33")
    req = RunRequest(golden=DesignInputs(files=[str(rtl)]), top_module="top")

    with pytest.raises(model.RunCancelled):
        model.run_request(req, cancel=cancel)


@requires_yosys
def test_window_real_run_finds_a_bug(tk_root, tmp_path):
    counter = (EXAMPLES / "counter.v").read_text()
    bug = _write(tmp_path / "counter_bug.v", counter.replace("out + 1'b1", "out + 2'd2"))
    app = app_mod.OpenLECApp(tk_root)  # the real run_request
    app.yosys_var.set(shutil.which("yosys"))
    app.golden.set(DesignInputs(files=[str(EXAMPLES / "counter.v")]))
    app.revised.set(DesignInputs(files=[str(bug)]))
    app.top_var.set("counter")

    app.start_run()
    _wait(app)

    assert app.verdict.cget("text") == "FAIL", app.report_text.get("1.0", "end")
    assert "Nonequivalent" in app.report_text.get("1.0", "end")


def test_main_run_last_starts_a_run(tk_root, monkeypatch):
    started = []
    monkeypatch.setattr(app_mod.tk, "Tk", lambda: tk_root)
    monkeypatch.setattr(app_mod.OpenLECApp, "start_run", lambda self: started.append(True))
    monkeypatch.setattr(tk_root, "mainloop", lambda: None)
    real_after = tk_root.after
    monkeypatch.setattr(tk_root, "after", lambda ms, fn=None: fn() if fn else real_after(ms))

    assert app_mod.main(["--run-last"]) == 0
    assert started == [True]
