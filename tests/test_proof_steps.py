"""Proof steps for compare points that are left after equal logic is merged."""
from __future__ import annotations

import threading
import time

import pytest

from openlec.engine.proof_steps import (
    ProofSteps,
    signal_ranges,
    split_parts,
    unmatched_registers,
    unproven_points,
)
from openlec.engine.yosys_runner import YosysCancelled, YosysTimeout


def _status(*names):
    lines = [f"  Unproven $equiv \\{n}: \\{sig}_gold{bit} \\{sig}_gate{bit}"
             for n, (sig, bit) in names]
    return (
        "5. Executing EQUIV_STATUS pass.\n"
        "Found 9 $equiv cells in equiv:\n"
        f"  Of those cells {9 - len(names)} are proven and {len(names)} are unproven.\n"
        + "\n".join(lines) + "\n"
    )


A0 = ("EQ_1", ("a", " [0]"))
A1 = ("EQ_2", ("a", " [1]"))
B = ("EQ_3", ("b", ""))


def test_unproven_points_reads_only_the_last_summary():
    log = _status(A0, A1, B) + _status(A1, B)

    assert unproven_points(log) == {"EQ_2": "a[1]", "EQ_3": "b"}


def test_signal_ranges():
    bits = ["a[0]", "a[1]", "a[3]", "b", "mem[2][5]", "mem[2][4]"]

    assert signal_ranges(bits) == ["a[3]", "a[1:0]", "b", "mem[2][5:4]"]


def test_split_parts_by_signal_and_width():
    points = {f"EQ_{i}": f"a[{i}]" for i in range(5)} | {"EQ_9": "b"}

    parts = split_parts(points, max_points=3)

    assert [list(p.values()) for p in parts] == [["a[0]", "a[1]", "a[2]"], ["a[3]", "a[4]"], ["b"]]


def test_unmatched_registers():
    log = (
        "OPENLEC-GOLDEN-REGISTERS\ntop/count\ntop/state\ntop/$auto$1\nOPENLEC-END\n"
        "OPENLEC-WIRES\nequiv/count\nequiv/count_gold\nequiv/count_gate\n"
        "equiv/state_gold\nOPENLEC-END\n"
    )

    assert unmatched_registers(log) == ["state"]


class _Runner:
    """Answers each script with ``answer(script)``; raises if it is an exception."""

    timeout_seconds = None

    def __init__(self, answer):
        self.answer = answer
        self.scripts = []

    def run_script(self, script, limit_seconds=None):
        self.scripts.append(script)
        out = self.answer(script)
        if isinstance(out, Exception):
            raise out
        return out


POINTS = {"EQ_1": "a[0]", "EQ_2": "a[1]", "EQ_3": "b"}


def test_steps_stop_when_everything_is_proven(tmp_path):
    runner = _Runner(lambda script: _status())

    assert ProofSteps(runner, tmp_path, 9).run(POINTS) == {}
    assert len(runner.scripts) == 1


def test_results_of_different_steps_are_combined(tmp_path):
    def answer(script):
        if "abc " in script:
            return _status(A0, A1, B)
        return _status(A0) if "-undef" in script else _status(A1, B)

    # Induction leaves a[1] and b; the X-aware check proves both of them.
    assert ProofSteps(_Runner(answer), tmp_path, 9).run(POINTS) == {}


def test_a_step_that_times_out_proves_nothing_and_parts_run(tmp_path):
    def answer(script):
        if "select -set part" not in script:
            return YosysTimeout("too slow")
        # Other parts' points always show as unproven in a part's own summary.
        return YosysTimeout("too slow") if "c:EQ_1" in script else _status(A0, A1)

    runner = _Runner(answer)
    left = ProofSteps(runner, tmp_path, 9, part_timeout_seconds=1, jobs=2).run(POINTS)

    assert left == {"EQ_1": "a[0]", "EQ_2": "a[1]"}
    assert len(runner.scripts) == 5  # merge, whole, X-aware, one part per signal
    assert all("paired.il" in s for s in runner.scripts)  # there is no merged design


def test_a_step_without_a_summary_proves_nothing(tmp_path):
    assert ProofSteps(_Runner(lambda script: ""), tmp_path, 9).run(POINTS) == POINTS


def test_overall_timeout_skips_the_remaining_parts(tmp_path):
    def answer(script):
        time.sleep(0.02)
        return YosysTimeout("too slow")

    runner = _Runner(answer)
    runner.timeout_seconds = 0.01
    left = ProofSteps(runner, tmp_path, 9, jobs=1).run(POINTS)

    assert left == POINTS
    assert len(runner.scripts) == 4  # merge, whole, X-aware, first part


def test_cancel_is_not_swallowed(tmp_path):
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(YosysCancelled):
        ProofSteps(_Runner(lambda s: YosysCancelled("Run cancelled.")), tmp_path, 9).run(POINTS)
