"""Evidence for a failed check: one concrete case, and the RTL lines behind it.

Everything here is computed by Yosys or read from the sources; no AI is involved.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from openlec.engine.design_source import DesignSource
from openlec.engine.proof_steps import PAIRED, Points, signal_name
from openlec.engine.yosys_runner import YosysRunner, quote_path

MAX_SOURCE_LINES = 60
MAX_LINE_LENGTH = 200

_ROW_RE = re.compile(r"^\s+(\d+) \\(\S+)\s.*?\s([01x]+)\s*$", re.MULTILINE)
_GENERATED_RE = re.compile(r"^_\w*\d+_|^cmp_|\$")
_SRC_RE = re.compile(
    r'^\s*attribute \\src "([^"]*)"\n(?:\s*attribute [^\n]*\n)*\s*cell ', re.MULTILINE
)
_LOCATION_RE = re.compile(r"([^|]+?):(\d+)\.\d+-(\d+)\.\d+")
_COPY_RE = re.compile(r"\s*assign\s+[\w.\[\]:]+\s*=\s*[\w.\[\]:]+\s*;")  # makes no cell
_GUARD_RE = re.compile(r":\s*(begin\s*)?$|\b(if|else|case[xz]?|for|while)\b")
_NAME_RE = re.compile(r"[A-Za-z_]\w*")


@dataclass(frozen=True)
class Example:
    """One case where a signal of the revised design differs from the golden one.

    The state it starts from is chosen freely, so it may not be reachable.
    """

    signal: str  # the differing bit, e.g. "alu_out[0]"
    golden: str
    revised: str
    registered: bool  # the values are from the clock cycle before the difference
    inputs: dict[str, str]  # values that are the same in both designs
    internal: dict[str, str]  # golden signals between those and ``signal``

    @property
    def name(self) -> str:
        return signal_name(self.signal)


@dataclass(frozen=True)
class SourceLine:
    file: Path
    number: int
    text: str


def find_example(
    runner: YosysRunner, workdir: Path, points: Points, signal: str,
    registers: Iterable[str], limit_seconds: float | None = None,
) -> Example | None:
    """A case where ``signal``, one bit, differs, or None if Yosys finds none.

    ``points``: all compare points of the pairing.
    """
    name = signal_name(signal)
    # All bits of the signal, or the others would have no value.
    cells = " ".join(f"equiv/c:{p}" for p, bit in points.items() if signal_name(bit) == name)
    miter = quote_path(workdir / "miter.il")
    # Not "-trigger", which crashes Yosys 0.72.
    log = runner.run_script(
        f"read_rtlil {quote_path(workdir / PAIRED)}\n"
        f"select -set points {cells}\n"
        "equiv_miter -cmp -undef miter @points\n"
        "hierarchy -top miter\n"
        "opt_clean\n"
        f"write_rtlil {miter}\n"
        "select -list miter/o:cmp_*\n",
        limit_seconds,
    )
    # One output per signal, 1 if both designs agree. The miter may contain further
    # open signals that this one depends on: those are kept equal.
    outputs = dict.fromkeys(re.findall(r"^miter/(cmp_\S+)\s*$", log, re.MULTILINE))
    if f"cmp_{signal}" not in outputs:
        return None
    others = [o for o in outputs if signal_name(o) != f"cmp_{name}"]
    selections = [f"select -set same miter/o:{_pattern('cmp_' + signal)}\n"]
    selections += [
        f"select -set other{i} miter/o:{_pattern(o)}\n" for i, o in enumerate(others)
    ]
    equal = "".join(f"-set @other{i} 1 " for i in range(len(others)))
    registered = name in set(registers)
    # A register starts equal in both designs; the second cycle shows the difference.
    start = "-set-at 1 @same 1 " if registered else ""
    log = runner.run_script(
        f"read_rtlil {miter}\n" + "".join(selections)
        + f"sat -seq 2 -prove-skip 1 {start}{equal}-prove @same 1 -enable_undef "
        "-set-def-inputs -show-inputs -show-outputs -show-public miter\n",
        limit_seconds,
    )
    return _read_example(log, signal, name, registered)


def _pattern(name: str) -> str:
    """A selection pattern for the name; "[" is special in Yosys patterns."""
    return re.sub(r"[^\w.$]", "?", name)


def _read_example(log: str, signal: str, name: str, registered: bool) -> Example | None:
    values: dict[str, dict[int, str]] = {}
    for cycle, row, bits in _ROW_RE.findall(log):
        values.setdefault(row, {})[int(cycle)] = bits
    golden, revised = (values.get(name + side, {}).get(2) for side in ("_gold", "_gate"))
    if golden is None or revised is None:
        return None
    inputs: dict[str, str] = {}
    internal: dict[str, str] = {}
    for row, cycles in values.items():
        value = cycles.get(1 if registered else 2)
        base = row.removesuffix("_gold")
        if value is None or base == name or row.endswith("_gate") or _GENERATED_RE.search(row):
            continue
        if base == row:
            inputs[row] = _show(value)
        elif base not in values:
            internal[base] = _show(value)
    return Example(signal, _show(golden), _show(revised), registered, inputs, internal)


def _show(bits: str) -> str:
    if len(bits) == 1:
        return bits
    return f"{len(bits)}'b{bits}" if "x" in bits else f"{len(bits)}'h{int(bits, 2):x}"


def active_lines(
    runner: YosysRunner, golden: DesignSource, top: str, workdir: Path,
    limit_seconds: float | None = None,
) -> dict[str, set[int]]:
    """Source lines that Yosys builds golden logic from: {file: line numbers}.

    Read from the golden design alone: pairing merges equal cells of both sides.
    """
    saved = workdir / "golden.il"
    runner.run_script(
        golden.read_script()
        + f"hierarchy -check -top {top}\nproc\nflatten\nwrite_rtlil {quote_path(saved)}\n",
        limit_seconds,
    )
    lines: dict[str, set[int]] = {}
    for src in _SRC_RE.findall(saved.read_text(encoding="utf-8", errors="replace")):
        for file, first, last in _LOCATION_RE.findall(src):
            lines.setdefault(file, set()).update(range(int(first), int(last) + 1))
    return lines


def source_lines(
    files: Iterable[Path], example: Example, active: dict[str, set[int]]
) -> list[SourceLine]:
    """Golden lines that compute the signal, nearest first, back to the example's inputs.

    A text search over the active lines, so it can miss assignments in unusual
    styles. A case label or condition on the line before an assignment is included.
    """
    texts = {f: f.read_text(encoding="utf-8", errors="replace").splitlines() for f in files}
    found: dict[tuple[Path, int], SourceLine] = {}
    todo, seen = [example.name.rsplit(".", 1)[-1]], set[str]()
    internal = {name.rsplit(".", 1)[-1] for name in example.internal}
    while todo and len(found) < MAX_SOURCE_LINES:
        name = todo.pop(0)
        if name in seen:
            continue
        seen.add(name)
        assigns = re.compile(rf"(?<![\w.$]){re.escape(name)}\s*(\[[^\]]*\]\s*)*(<=|=)(?!=)")
        for file, text in texts.items():
            used = active.get(file.as_posix(), set())
            for i, raw in enumerate(text):
                code = raw.split("//")[0]
                near = {i, i + 1, i + 2} & used  # this line or a neighbour, from 1
                if not (near or _COPY_RE.match(code)) or not assigns.search(code) or _is_condition(code):
                    continue
                for j in (i, i - 1):
                    if j == i or (j >= 0 and _GUARD_RE.search(text[j].split("//")[0])):
                        line = text[j].split("//")[0].strip()[:MAX_LINE_LENGTH]
                        found.setdefault((file, j), SourceLine(file, j + 1, line))
                words = _NAME_RE.findall(code)
                todo += [w for w in words if w in internal and w not in seen]
    return [line for line in found.values() if line.text][:MAX_SOURCE_LINES]


def _is_condition(code: str) -> bool:
    return re.match(r"\s*(end\s+)?(else\s+)?(if|while|for)\b", code) is not None and ";" not in code
