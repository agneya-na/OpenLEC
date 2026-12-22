"""The bundled third-party cores: RTL against a netlist synthesized from it."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from openlec import cli
from openlec.engine.yosys_runner import YosysRunner, quote_path

requires_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None,
    reason="Yosys not installed; skipping Yosys integration tests.",
)

CORES = Path(__file__).resolve().parents[1] / "examples" / "cores"
UART = CORES / "picorv32" / "picosoc" / "simpleuart.v"


def _synthesize(rtl: Path, top: str, netlist: Path) -> None:
    YosysRunner().run_script(
        f"read_verilog {quote_path(rtl)}\n"
        f"hierarchy -check -top {top}\n"
        + (CORES / "synth_keep_names.ys").read_text(encoding="utf-8")
        + f"write_verilog -noattr {quote_path(netlist)}\n"
    )


def _check_uart(netlist: Path) -> int:
    return cli.main([str(UART), "--revised", str(netlist), "--top", "simpleuart",
                     "--reset", "resetn", "--reset-active-low", "--iterations", "0"])


@requires_yosys
def test_uart_netlist_is_equivalent(tmp_path, capsys):
    netlist = tmp_path / "uart_syn.v"
    _synthesize(UART, "simpleuart", netlist)

    rc = _check_uart(netlist)

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "LEC    : Equivalent" in out


@requires_yosys
def test_uart_netlist_with_a_bug_is_caught(tmp_path, capsys):
    # The buggy UART no longer makes writes wait during its start-up frame.
    source = UART.read_text(encoding="utf-8")
    buggy = source.replace("(send_bitcnt || send_dummy)", "(send_bitcnt)")
    assert buggy != source
    buggy_rtl = tmp_path / "uart_bug.v"
    buggy_rtl.write_text(buggy, encoding="utf-8")
    netlist = tmp_path / "uart_bug_syn.v"
    _synthesize(buggy_rtl, "simpleuart", netlist)

    rc = _check_uart(netlist)

    out = capsys.readouterr().out
    assert rc == 1
    assert "LEC    : Nonequivalent" in out
