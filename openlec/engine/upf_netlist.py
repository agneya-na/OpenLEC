"""Checks a netlist against the UPF: are isolation and retention really there?

The checks work on what the logic does, not on cell names, so library cells,
generic gates and isolation written in RTL all count.

Isolation: the design is evaluated with every isolation signal of a domain
active and every output of the domain corrupted (X), as when the domain is off.
A corrupted value that reaches a register, another block or an output port is a
missing clamp. Values are 0, 1, V (valid, unknown) and X (corrupted).

Retention: each register of a domain must be connected to the save and restore
signals: on the pins of its library cell, or through the logic that feeds it
and its shadow register. This finds registers without retention; it does not
prove that the saved value is right.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openlec.engine.design_source import DesignSource, NetlistLike, as_source
from openlec.engine.yosys_runner import YosysCancelled, YosysError, YosysRunner, quote_path
from openlec.models.upf_models import (
    AppliesTo,
    IsolationSense,
    IsolationStrategy,
    PowerDomain,
    RetentionStrategy,
    UPFCheckResult,
    UPFIntent,
)

logger = logging.getLogger(__name__)

Bit = int | str  # a net number, or a constant "0", "1", "x", "z"
Json = dict[str, Any]

LIB_ATTR = "openlec_lib"  # marks modules that came from a Liberty file
MAX_NAMES = 8


# ---------------------------------------------------------------- 4-valued gates
def _not(a: str) -> str:
    return {"0": "1", "1": "0"}.get(a, a)


def _and(a: str, b: str) -> str:
    if "0" in (a, b):
        return "0"
    return "X" if "X" in (a, b) else "V" if "V" in (a, b) else "1"


def _or(a: str, b: str) -> str:
    return _not(_and(_not(a), _not(b)))


def _xor(a: str, b: str) -> str:
    if "X" in (a, b):
        return "X"
    return "V" if "V" in (a, b) else str(int(a != b))


def _mux(a: str, b: str, s: str) -> str:
    if s in "01":
        return b if s == "1" else a
    if a == b and a in "01":
        return a
    return "X" if "X" in (a, b, s) else "V"


@dataclass(frozen=True)
class _Gate:
    inputs: str
    evaluate: Callable[..., str]
    # Sign of the path from each input to the output; "?" when it has none (XOR).
    signs: str


_GATES = {
    "$_BUF_": _Gate("A", lambda a: a, "+"),
    "$_NOT_": _Gate("A", _not, "-"),
    "$_AND_": _Gate("AB", _and, "++"),
    "$_NAND_": _Gate("AB", lambda a, b: _not(_and(a, b)), "--"),
    "$_OR_": _Gate("AB", _or, "++"),
    "$_NOR_": _Gate("AB", lambda a, b: _not(_or(a, b)), "--"),
    "$_XOR_": _Gate("AB", _xor, "??"),
    "$_XNOR_": _Gate("AB", lambda a, b: _not(_xor(a, b)), "??"),
    "$_ANDNOT_": _Gate("AB", lambda a, b: _and(a, _not(b)), "+-"),
    "$_ORNOT_": _Gate("AB", lambda a, b: _or(a, _not(b)), "+-"),
    "$_MUX_": _Gate("ABS", _mux, "++?"),
    "$_NMUX_": _Gate("ABS", lambda a, b, s: _not(_mux(a, b, s)), "--?"),
    "$_AOI3_": _Gate("ABC", lambda a, b, c: _not(_or(_and(a, b), c)), "---"),
    "$_OAI3_": _Gate("ABC", lambda a, b, c: _not(_and(_or(a, b), c)), "---"),
    "$_AOI4_": _Gate("ABCD", lambda a, b, c, d: _not(_or(_and(a, b), _and(c, d))), "----"),
    "$_OAI4_": _Gate("ABCD", lambda a, b, c, d: _not(_and(_or(a, b), _or(c, d))), "----"),
}
_REGISTER_RE = re.compile(r"dff|latch|^\$_?(ff|sr)(_|$)", re.IGNORECASE)


# ---------------------------------------------------------------- netlist model
class _Module:
    """One module of a Yosys JSON netlist with the lookups the checks need."""

    def __init__(self, data: Json) -> None:
        self.ports: Json = data.get("ports", {})
        self.cells: Json = data.get("cells", {})
        self.nets: Json = data.get("netnames", {})
        self.driver: dict[Bit, str] = {}
        self.readers: dict[Bit, list[str]] = {}
        for name, cell in self.cells.items():
            for port, bits in cell["connections"].items():
                if cell.get("port_directions", {}).get(port) == "output":
                    self.driver.update((b, name) for b in bits)
                else:
                    for b in bits:
                        self.readers.setdefault(b, []).append(name)

    def find_net(self, name: str) -> Bit | None:
        """The bit of a one-bit net or port, or of ``name[3]``."""
        dotted = name.strip("/").replace("/", ".")
        if dotted in self.nets and len(self.nets[dotted]["bits"]) == 1:
            bit: Bit = self.nets[dotted]["bits"][0]
            return bit
        match = re.match(r"^(.*)\[(\d+)\]$", dotted)
        if match and match.group(1) in self.nets:
            net = self.nets[match.group(1)]
            index = int(match.group(2)) - int(net.get("offset", 0))
            if 0 <= index < len(net["bits"]):
                found: Bit = net["bits"][index]
                return found
        return None

    def inputs(self, cell: str) -> list[tuple[str, Bit]]:
        data = self.cells[cell]
        directions = data.get("port_directions", {})
        return [(p, b) for p, bits in data["connections"].items()
                if directions.get(p) != "output" for b in bits]

    def evaluate(self, forced: dict[Bit, str], default: str = "V") -> dict[Bit, str]:
        """Values of all nets; nets that no gate drives have the default value."""
        values: dict[Bit, str] = {"0": "0", "1": "1", "x": default, "z": default}

        def value(bit: Bit) -> str:
            return forced.get(bit) or values.get(bit, default)

        waiting = {n: 0 for n, c in self.cells.items() if c["type"] in _GATES}
        for name in waiting:
            waiting[name] = sum(self.driver.get(b) in waiting and b not in forced
                                for _, b in self.inputs(name))
        ready = deque(n for n, count in waiting.items() if count == 0)
        done: set[str] = set()
        while len(done) < len(waiting):
            if not ready:  # a combinational loop: go on with any gate in it
                ready.append(next(n for n in waiting if n not in done))
            name = ready.popleft()
            if name in done:
                continue
            done.add(name)
            cell = self.cells[name]
            gate = _GATES[cell["type"]]
            pins = [value(cell["connections"][p][0]) for p in gate.inputs]
            out: Bit = cell["connections"]["Y"][0]
            values[out] = gate.evaluate(*pins)
            if out in forced:
                continue  # its readers never waited for it
            for reader in self.readers.get(out, []):
                if reader in waiting:
                    waiting[reader] -= 1
                    if waiting[reader] == 0:
                        ready.append(reader)
        return {**values, **forced}


@dataclass
class _Outcome:
    violations: list[str] = field(default_factory=list)
    checked: bool = False


@dataclass
class NetlistCheck:
    """Results per family (only for families that could be checked) and notes."""

    results: dict[str, UPFCheckResult] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- the check
class NetlistPowerChecker:
    """Checks the isolation and retention strategies of a UPF in a netlist."""

    def __init__(self, runner: YosysRunner, intent: UPFIntent) -> None:
        self.runner = runner
        self.intent = intent
        self.notes: list[str] = []

    def run(self, netlist: NetlistLike, top: str) -> NetlistCheck:
        if not (self.intent.isolation_strategies or self.intent.retention_strategies):
            return NetlistCheck()
        try:
            with tempfile.TemporaryDirectory(prefix="openlec_upf_") as tmp:
                return self._run(as_source(netlist), top, Path(tmp))
        except YosysCancelled:
            raise
        except (YosysError, ValueError) as exc:
            return NetlistCheck(notes=[f"The netlist was not checked against the UPF: {exc}"])

    def _run(self, source: DesignSource, top: str, work: Path) -> NetlistCheck:
        read = self._read_script(source) + f"hierarchy -check -top {top}\nproc\n"
        tree = self._json(read, work / "tree.json")
        domains = {d.name: d for d in self.intent.power_domains}
        elements: dict[str, list[str]] = {}
        keep: list[str] = []
        for domain in domains.values():
            cells = [self._locate(tree, top, e, domain) for e in domain.elements]
            if cells and None not in cells:
                elements[domain.name] = [self._instance(e, top) for e in domain.elements]
                keep += [f"{module}/c:{cell}" for module, cell in filter(None, cells)]
        if not keep:
            return NetlistCheck(notes=self.notes)

        gates_path, cells_path = work / "gates.json", work / "cells.json"
        lib = f"A:{LIB_ATTR}" if source.liberty else ""
        self.runner.run_script(
            read
            + "".join(f"setattr -set keep_hierarchy 1 -set keep 1 {k}\n" for k in keep)
            + (f"setattr -mod -set keep_hierarchy 1 {lib}\n" if lib else "")
            + "flatten\nmemory\nopt_clean\n"
            + f"write_json {quote_path(cells_path)}\n"
            + (f"setattr -mod -unset keep_hierarchy {lib}\nflatten\n" if lib else "")
            + "techmap\nsimplemap\nopt_clean\n"
            + f"write_json {quote_path(gates_path)}\n"
        )
        gates = _load(gates_path)
        cells_netlist = _load(cells_path)

        isolation, retention = _Outcome(), _Outcome()
        for name, instances in elements.items():
            iso = [s for s in self.intent.isolation_strategies if s.domain == name]
            if iso:
                self._check_isolation(gates, top, domains[name], instances, iso, isolation)
            for ret in self.intent.retention_strategies:
                if ret.domain == name:
                    self._check_retention(cells_netlist, top, instances, ret, retention)
        results = {
            family: UPFCheckResult(rule_family=family, passed=not outcome.violations,
                                   violations=outcome.violations, checked_rules=rules)
            for family, outcome, rules in (
                ("isolation cells", isolation, ["ISO_SIGNAL", "ISO_LEAK", "ISO_CLAMP"]),
                ("retention cells", retention, ["RET_SIGNAL", "RET_REGISTER"]),
            ) if outcome.checked
        }
        return NetlistCheck(results, self.notes)

    # ------------------------------------------------------------ setup
    @staticmethod
    def _read_script(source: DesignSource) -> str:
        """Read the design; cells without a function stay as black boxes."""
        boxes = "".join(f"read_liberty -lib -setattr {LIB_ATTR} {quote_path(f)}\n"
                        for f in source.liberty)
        return boxes + source.read_script().replace(
            "read_liberty -ignore_miss_func", f"read_liberty -ignore_miss_func -setattr {LIB_ATTR}"
        )

    def _json(self, script: str, path: Path) -> Json:
        self.runner.run_script(f"{script}write_json {quote_path(path)}\n")
        return _load(path)

    def _instance(self, element: str, top: str) -> str:
        parts = [p for p in element.split("/") if p]
        if len(parts) > 1 and parts[0] == top:
            parts = parts[1:]
        return ".".join(parts)

    def _locate(
        self, modules: Json, top: str, element: str, domain: PowerDomain
    ) -> tuple[str, str] | None:
        """(module, cell) of an instance path, or None with a note."""
        path = self._instance(element, top).split(".")
        module, i = top, 0
        while i < len(path):
            cells = modules.get(module, {}).get("cells", {})
            # An instance name may itself contain dots (generate blocks).
            for j in range(len(path), i, -1):
                name = ".".join(path[i:j])
                if name in cells:
                    break
            else:
                break
            if j == len(path):
                return module, name
            module, i = cells[name]["type"], j
        self.notes.append(
            f"Domain {domain.name} was not checked in the netlist: there is no instance "
            f"'{element}' (synthesize without flattening it)"
        )
        return None

    # ------------------------------------------------------------ isolation
    def _check_isolation(
        self, modules: Json, top: str, domain: PowerDomain, instances: list[str],
        strategies: list[IsolationStrategy], outcome: _Outcome,
    ) -> None:
        usable = []
        for s in strategies:
            if s.unchecked_options:
                self.notes.append(f"Isolation strategy {s.name} was not checked in the netlist: "
                                  f"{', '.join(s.unchecked_options)} is not supported")
            elif not s.no_isolation:
                usable.append(s)
        if not usable or len(usable) + sum(s.no_isolation for s in strategies) < len(strategies):
            return
        module = _Module(modules[top])
        outcome.checked = True
        active: dict[Bit, str] = {}
        for s in usable:
            if s.isolation_signal is None:
                outcome.violations.append(f"ISO_SIGNAL: strategy '{s.name}' has no isolation signal")
                return
            net = module.find_net(s.isolation_signal)
            if net is None:
                outcome.violations.append(f"ISO_SIGNAL: isolation signal '{s.isolation_signal}' "
                                          f"of '{s.name}' is not in the netlist")
                return
            if module.driver.get(net) in instances:
                outcome.violations.append(f"ISO_SIGNAL: isolation signal '{s.isolation_signal}' "
                                          f"comes from inside domain '{domain.name}'")
                return
            active[net] = "1" if s.isolation_sense is IsolationSense.HIGH else "0"

        def strategy_for(instance: str, port: str, output: bool) -> IsolationStrategy | None:
            if any(s.no_isolation and _covers(s, instance, port, output) for s in strategies):
                return None
            named = [s for s in usable if _covers(s, instance, port, output)]
            return next((s for s in named if s.elements), named[0] if named else None)

        # Outputs, corrupted unless they are clamped inside the domain.
        source: dict[Bit, tuple[str, IsolationStrategy]] = {}
        forced = dict(active)
        wrong: dict[tuple[str, str], list[str]] = {}
        for instance in instances:
            cell = module.cells[instance]
            inner = self._inner_values(modules, cell, active)
            for port, bits in cell["connections"].items():
                if cell["port_directions"].get(port) != "output":
                    continue
                for i, bit in enumerate(bits):
                    chosen = strategy_for(instance, port, output=True)
                    if chosen is None or not isinstance(bit, int):
                        continue
                    name = f"{instance}/{port}" + (f"[{i}]" if len(bits) > 1 else "")
                    clamped = inner.get((port, i)) if chosen.location != "parent" else None
                    if clamped in ("0", "1"):
                        forced[bit] = str(clamped)
                        if _clamp_differs(chosen, i, len(bits), str(clamped)):
                            wrong.setdefault((chosen.name, chosen.clamp_value), []).append(name)
                    else:
                        forced[bit] = "X"
                        source[bit] = (name, chosen)
        values = module.evaluate(forced)

        leaks = self._leaks(module, values, set(instances), source)
        for s in usable:
            names = [n for n in leaks if source[leaks[n]][1] is s]
            if names:
                outcome.violations.append(
                    f"ISO_LEAK: with '{s.isolation_signal}' active, outputs of domain "
                    f"'{domain.name}' are not clamped ({s.name}): {_names(names)}"
                )
        for bit, (name, s) in source.items():
            width = len(module.cells[name.split("/")[0]]["connections"][_port(name)])
            if name not in leaks and any(
                _clamp_differs(s, _index(name), width, v)
                for v in self._clamp_values(module, values, bit)
            ):
                wrong.setdefault((s.name, s.clamp_value), []).append(name)

        # Inputs must be constant while the domain is off.
        for instance in instances:
            cell = module.cells[instance]
            for port, bits in cell["connections"].items():
                if cell["port_directions"].get(port) == "output":
                    continue
                chosen = strategy_for(instance, port, output=False)
                if chosen is None:
                    continue
                loose = []
                for i, bit in enumerate(bits):
                    if bit in active:
                        continue
                    name = f"{instance}/{port}" + (f"[{i}]" if len(bits) > 1 else "")
                    now = values.get(bit, "V")
                    if now not in ("0", "1"):
                        loose.append(name)
                    elif _clamp_differs(chosen, i, len(bits), now):
                        wrong.setdefault((chosen.name, chosen.clamp_value), []).append(name)
                if loose:
                    outcome.violations.append(
                        f"ISO_LEAK: with '{chosen.isolation_signal}' active, inputs of domain "
                        f"'{domain.name}' are not clamped ({chosen.name}): {_names(loose)}"
                    )
        for (strategy, clamp), names in wrong.items():
            outcome.violations.append(
                f"ISO_CLAMP: '{strategy}' asks for clamp value {clamp}, but the netlist "
                f"clamps to something else: {_names(names)}"
            )

    @staticmethod
    def _inner_values(
        modules: Json, cell: Json, active: dict[Bit, str]
    ) -> dict[tuple[str, int], str]:
        """Output values inside an instance that is off, except for the isolation signals."""
        if cell["type"] not in modules:
            return {}
        inner = _Module(modules[cell["type"]])
        forced: dict[Bit, str] = {}
        for port, data in inner.ports.items():
            if data["direction"] == "input":
                for own, outer in zip(data["bits"], cell["connections"].get(port, [])):
                    if outer in active:
                        forced[own] = active[outer]
        values = inner.evaluate(forced, default="X")
        return {(port, i): values.get(bit, "X")
                for port, data in inner.ports.items() if data["direction"] == "output"
                for i, bit in enumerate(data["bits"])}

    @staticmethod
    def _leaks(
        module: _Module, values: dict[Bit, str], instances: set[str],
        source: dict[Bit, tuple[str, IsolationStrategy]],
    ) -> dict[str, Bit]:
        """Domain outputs whose corrupted value reaches powered logic: name -> net."""
        ends: list[Bit] = [b for p in module.ports.values() if p["direction"] != "input"
                           for b in p["bits"]]
        for name, cell in module.cells.items():
            if cell["type"] not in _GATES and name not in instances:
                ends += [b for _, b in module.inputs(name)]
        found: dict[str, Bit] = {}
        todo = [b for b in ends if values.get(b) == "X"]
        seen = set(todo)
        while todo:
            bit = todo.pop()
            if bit in source:
                found[source[bit][0]] = bit
                continue
            driver = module.driver.get(bit)
            if driver is None or module.cells[driver]["type"] not in _GATES:
                continue
            for _, b in module.inputs(driver):
                if values.get(b) == "X" and b not in seen:
                    seen.add(b)
                    todo.append(b)
        return found

    @staticmethod
    def _clamp_values(module: _Module, values: dict[Bit, str], start: Bit) -> set[str]:
        """What the clamps on a net make of it, seen without any inverters on the way."""
        found: set[str] = set()
        todo: list[tuple[Bit, bool]] = [(start, False)]
        seen = set(todo)
        while todo:
            bit, inverted = todo.pop()
            for name in module.readers.get(bit, []):
                cell = module.cells[name]
                gate = _GATES.get(cell["type"])
                if gate is None:
                    continue
                out: Bit = cell["connections"]["Y"][0]
                for pin, sign in zip(gate.inputs, gate.signs):
                    if cell["connections"][pin][0] != bit or sign == "?":
                        continue
                    flipped = inverted != (sign == "-")
                    now = values.get(out, "V")
                    if now == "X":
                        if (out, flipped) not in seen:
                            seen.add((out, flipped))
                            todo.append((out, flipped))
                    elif now in "01":
                        found.add(_not(now) if flipped else now)
        return found

    # ------------------------------------------------------------ retention
    def _check_retention(
        self, modules: Json, top: str, instances: list[str], ret: RetentionStrategy,
        outcome: _Outcome,
    ) -> None:
        if ret.unchecked_options:
            self.notes.append(f"Retention strategy {ret.name} was not checked in the netlist: "
                              f"{', '.join(ret.unchecked_options)} is not supported")
            return
        if not ret.save_signal or not ret.restore_signal:
            return  # RET_CONTROL already reports this
        outcome.checked = True
        parent = _Module(modules[top])
        nets = {}
        for signal in (ret.save_signal, ret.restore_signal):
            nets[signal] = parent.find_net(signal)
            if nets[signal] is None:
                outcome.violations.append(f"RET_SIGNAL: control signal '{signal}' of "
                                          f"'{ret.name}' is not in the netlist")
        if None in nets.values():
            return
        missing: list[str] = []
        for instance in instances:
            cell = parent.cells[instance]
            data = modules.get(cell["type"])
            if data is None:
                continue
            inner = _Module(data)

            def port_bits(net: Bit | None, inner: _Module = inner, cell: Json = cell) -> set[Bit]:
                return {own for port, p in inner.ports.items() if p["direction"] == "input"
                        for own, outer in zip(p["bits"], cell["connections"].get(port, []))
                        if outer == net}

            missing += [
                f"{instance}/{name}" for name in _without_retention(
                    modules, inner, port_bits(nets[ret.save_signal]),
                    port_bits(nets[ret.restore_signal]),
                )
            ]
        if missing:
            outcome.violations.append(
                f"RET_REGISTER: registers of domain '{ret.domain}' without retention "
                f"({ret.name}): {_names(missing)}"
            )


def _without_retention(
    modules: Json, module: _Module, save: set[Bit], restore: set[Bit]
) -> list[str]:
    """Registers that the save and restore signals do not both reach."""

    def is_register(name: str) -> bool:
        kind = module.cells[name]["type"]
        if kind in modules:  # a library cell: does its model hold a register?
            return any(_REGISTER_RE.search(c["type"]) for c in modules[kind]["cells"].values())
        return _REGISTER_RE.search(kind) is not None

    registers = [n for n in module.cells if is_register(n)]
    known = set(registers)
    signals: dict[str, set[str]] = {}
    feeds: dict[str, set[str]] = {}  # register -> registers it reads
    for name in registers:
        signals[name], feeds[name] = set(), set()
        todo = [b for _, b in module.inputs(name)]
        seen = set(todo)
        while todo:
            bit = todo.pop()
            if bit in save:
                signals[name].add("save")
            if bit in restore:
                signals[name].add("restore")
            driver = module.driver.get(bit)
            if driver is None:
                continue
            if driver in known:
                feeds[name].add(driver)
                continue
            for _, b in module.inputs(driver):
                if b not in seen:
                    seen.add(b)
                    todo.append(b)

    retained = {n for n in registers if signals[n] == {"save", "restore"}}
    for name in registers:
        if "restore" in signals[name] and name not in retained:
            # A main register that restores from a shadow register, which saves it.
            shadows = {s for s in feeds[name] if "save" in signals[s] and name in feeds[s]}
            if shadows:
                retained |= {name, *shadows}
    return sorted(_register_name(module, n) for n in registers if n not in retained)


def _register_name(module: _Module, cell: str) -> str:
    """The signal a register drives, which means more than its cell name."""
    data = module.cells[cell]
    outputs = {b for p, bits in data["connections"].items()
               if data.get("port_directions", {}).get(p) == "output" for b in bits}
    for name, net in module.nets.items():
        if not net.get("hide_name") and outputs & set(net["bits"]):
            if len(net["bits"]) == 1 or outputs >= set(net["bits"]):
                return name
            return f"{name}[{next(i for i, b in enumerate(net['bits']) if b in outputs)}]"
    return cell


# ---------------------------------------------------------------- helpers
def _load(path: Path) -> Json:
    modules: Json = json.loads(path.read_text())["modules"]
    return modules


def _covers(s: IsolationStrategy, instance: str, port: str, output: bool) -> bool:
    direction = AppliesTo.OUTPUTS if output else AppliesTo.INPUTS
    if s.applies_to not in (direction, AppliesTo.BOTH, AppliesTo.ALL):
        return False
    names = {f"{instance}/{port}".replace(".", "/"), instance.replace(".", "/"), port}
    if names & set(s.excluded):
        return False
    return not s.elements or bool(names & set(s.elements))


def _port(name: str) -> str:
    return name.split("/")[1].split("[")[0]


def _index(name: str) -> int:
    match = re.search(r"\[(\d+)\]$", name)
    return int(match.group(1)) if match else 0


def _clamp_differs(s: IsolationStrategy, index: int, width: int, value: str) -> bool:
    """Whether a constant differs from the clamp value (only 0, 1 and N'b... are compared)."""
    clamp = s.clamp_value
    if clamp in ("0", "1"):
        return value != clamp
    match = re.match(r"^\d*'[bB]([01]+)$", clamp)
    if match and len(match.group(1)) == width:
        return value != match.group(1)[-1 - index]
    return False


def _names(names: Iterable[str]) -> str:
    """'u/a[3], u/a[2], u/b' -> 'u/a (2 bits), u/b', shortened when there are many."""
    counts: dict[str, list[str]] = {}
    for name in sorted(set(names)):
        counts.setdefault(re.sub(r"\[\d+\]$", "", name), []).append(name)
    shown = [n[0] if len(n) == 1 else f"{base} ({len(n)} bits)" for base, n in counts.items()]
    more = f" and {len(shown) - MAX_NAMES} more" if len(shown) > MAX_NAMES else ""
    return ", ".join(shown[:MAX_NAMES]) + more
