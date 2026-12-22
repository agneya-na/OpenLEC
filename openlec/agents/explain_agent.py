"""Explains a failed equivalence check (``--explain``), with an optional local AI model.

The model never decides anything. It reads one concrete case and the RTL lines
behind it, and suggests which line the revised design implements differently.
Each suggestion is applied to a copy of the golden design and checked by Yosys;
only one that makes the designs match is reported as confirmed. The verdict of
the run is fixed before this agent starts.
"""
from __future__ import annotations

import logging
import re
import tempfile
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path
from typing import Any

from openlec.agents import BaseAgent
from openlec.engine.design_source import DesignSource, DesignSourceError, as_source
from openlec.engine.difference import (
    Example,
    SourceLine,
    active_lines,
    find_example,
    source_lines,
)
from openlec.engine.lec_engine import LECEngine, make_lec_engine
from openlec.engine.ollama import OllamaClient, OllamaError
from openlec.engine.proof_steps import (
    Points,
    ProofSteps,
    golden_registers,
    internal_signals,
    signal_name,
    signal_ranges,
    unproven_points,
)
from openlec.engine.rtl_edits import (
    Edit,
    apply_edit,
    constant_edits,
    operator_edits,
    signal_edits,
    suggested_edit,
)
from openlec.engine.yosys_runner import YosysCancelled, YosysRunner
from openlec.models.lec_result import LECVerdict
from openlec.models.schemas import VerificationContext

logger = logging.getLogger(__name__)

MAX_SIGNALS = 3  # signals to look for a concrete case in
MODEL_ROUNDS = 2
QUICK_SECONDS = 20.0  # simple changes are tried this long before asking the model

FIND_SYSTEM = """\
A formal tool proved that a revised hardware design differs from its golden Verilog in one \
signal. You get the golden source lines behind that signal and up to 3 cases with the values. The \
revised source is not available. Find out what the revised design computes instead.
"analysis": at most 80 words. Start at the signal. Name the source line that is active in the \
first case, then the line that computes its operand, and so on down to the inputs. Then say what is \
probably different there.
"guesses": 4 different one-line changes to the golden source that turn the golden value into the \
revised value in every case. Simple operator changes were tried already. Give changes such as: \
an extra or missing constant (+ 1, - 1), a missing or extra operand, \
other bits of a signal, swapped branches. "line" is the number shown, "code" is the full new text \
of that line. Never repeat the golden line."""
FIND_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string", "maxLength": 600},
        "guesses": {
            "type": "array", "minItems": 1, "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {"line": {"type": "integer"}, "code": {"type": "string", "maxLength": 200}},
                "required": ["line", "code"],
            },
        },
    },
    "required": ["analysis", "guesses"],
}
SUMMARY_SYSTEM = """\
A revised hardware design has a bug. A formal tool proved that it behaves exactly as if one line \
of the golden Verilog were changed as shown. In one sentence, tell a hardware engineer what \
the change does and in which situation the result is wrong. Use only the facts given."""
SUMMARY_SCHEMA = {
    "type": "object", "properties": {"summary": {"type": "string", "maxLength": 500}}, "required": ["summary"],
}


class ExplainAgent(BaseAgent):
    name = "explain"
    runs_after_halt = True  # a counterexample halts the flow

    def __init__(self, runner: YosysRunner | None = None) -> None:
        self.runner = runner or YosysRunner()

    def execute(self, ctx: VerificationContext) -> VerificationContext:
        result = ctx.lec_result
        if not ctx.explain or result is None or result.verdict is LECVerdict.EQUIVALENT:
            return ctx
        if not result.unproven_signals:
            ctx.explanation = ["No single signal to explain: see the message above."]
            return ctx
        try:
            with tempfile.TemporaryDirectory(prefix="openlec_explain_") as tmp:
                ctx.explanation = _Explainer(ctx, self.runner, Path(tmp)).run()
        except YosysCancelled:
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            ctx.explanation = [f"Not available: {exc}"]
        return ctx


class _Explainer:
    def __init__(self, ctx: VerificationContext, runner: YosysRunner, folder: Path) -> None:
        self.ctx = ctx
        self.folder = folder
        self.runner = runner
        self.golden = as_source(ctx.golden_netlist or ctx.rtl_file)
        self.revised = ctx.revised_netlist or ctx.rtl_file
        self.engine: LECEngine = make_lec_engine(ctx, runner)
        self.deadline = time.monotonic() + ctx.explain_seconds
        self.model = OllamaClient(ctx.ai_url, ctx.ai_model) if ctx.ai_model else None
        self.notes: list[str] = []
        self.tried: set[tuple[SourceLine, str]] = set()
        self.skip: set[str] = set()  # internal signals that are not compared
        self.unequal: set[str] = set()  # signals that are open without any edit
        self.all_points: Points = {}  # of the current pairing
        self.more_cases: list[Example] = []  # for the model
        self.confirmed = False

    def left(self) -> float:
        return max(self.deadline - time.monotonic(), 1.0)

    def run(self) -> list[str]:
        result = self.ctx.lec_result
        assert result is not None
        wanted = self.unequal = {
            re.sub(r"\[[\d:]+\]$", "", s) for s in result.unproven_signals
        }
        logger.info("Explain: looking for a concrete case")
        log, points = self._pair(self.golden, self.folder)
        self.all_points = points
        points = {k: v for k, v in points.items() if signal_name(v) in wanted}
        points = self._steps(self.folder, len(points)).merge(points) or points
        internal = internal_signals(log, points)
        decisive = {k: v for k, v in points.items() if signal_name(v) not in internal}
        end = self.deadline
        if not decisive:  # leave time for the second try below
            self.deadline -= self.left() / 3
        text = self._explain(log, decisive or points)
        self.deadline = end
        if decisive or not internal or self.confirmed:
            return text
        # Synthesis may change an internal signal where its value does not matter, so
        # its difference may not be the bug. Look at the outputs and registers instead.
        logger.info("Explain: trying again without %s", ", ".join(sorted(internal)[:10]))
        self.skip = internal
        self.tried.clear()
        log, points = self._pair(self.golden, self.folder)
        self.all_points = points
        points = self._steps(self.folder, len(points)).run(points)
        self.unequal = {signal_name(bit) for bit in points.values()}
        again = self._explain(log, points)
        return again if self.confirmed else text

    def _explain(self, log: str, points: Points) -> list[str]:
        example = self._example(points, golden_registers(log))
        if example is None:
            return ["Yosys found no concrete difference in the unproven signals.",
                    "They may be equal but too hard to prove, or depend on registers that have "
                    + "no match."]
        lines = source_lines(self.golden.files, example, active_lines(
            self.runner, self.golden, self.ctx.top_module, self.folder, self.left()))
        text = _describe(example)
        if not lines:
            return [*text, "The golden lines behind this signal were not found."]
        found = self._search(example, lines)
        if found is None:
            text += ["No one-line change explains the difference. Golden lines to look at:"]
            text += [f"  {_place(line)}: {line.text}" for line in lines[:8]]
            return text + self.notes
        self.confirmed = True
        edit, open_signals = found
        text += [
            "Confirmed by Yosys: the revised design behaves as if the golden line",
            f"  {_place(edit.line)}: {edit.line.text}", "were", f"  {edit.code}",
            "With that change all outputs and registers match." if not open_signals else
            f"That explains {example.name}; still different: {', '.join(open_signals[:10])}.",
        ]
        return text + self._summary(example, edit) + self.notes

    # -------------------------------------------------------------- evidence
    def _pair(self, golden: DesignSource, folder: Path, skip: Iterable[str] = ()
              ) -> tuple[str, Points]:
        log = self.engine.pair(golden, self.revised, self.ctx.top_module, folder,
                               self.left(), self.skip.union(skip))
        points = unproven_points(log)
        if points is None:  # must not look like "nothing is unproven"
            raise RuntimeError("could not read the equiv_status summary from the Yosys log")
        return log, points

    def _steps(self, folder: Path, total: int) -> ProofSteps:
        limit = min(self.ctx.part_timeout_seconds or self.left(), self.left())
        return ProofSteps(self.runner, folder, total, limit, 1)

    def _example(self, points: Points, registers: set[str]) -> Example | None:
        """The case with the fewest inputs among the first bits of a few signals."""
        first: dict[str, str] = {}
        for bit in points.values():
            first.setdefault(signal_name(bit), bit)
        found = self._examples(islice(first.values(), MAX_SIGNALS), registers)
        best = min(found, key=lambda e: len(e.inputs), default=None)
        self.more_cases = []
        if best and self.model:  # one case fits many explanations
            bits = [b for b in points.values()
                    if signal_name(b) == best.name and b != best.signal]
            self.more_cases = self._examples(dict.fromkeys([*bits[:1], *bits[-1:]]), registers)
        return best

    def _examples(self, bits: Iterable[str], registers: set[str]) -> list[Example]:
        examples = []
        for bit in bits:
            limit = min(self.ctx.part_timeout_seconds or self.left(), self.left())
            try:
                example = find_example(
                    self.runner, self.folder, self.all_points, bit, registers, limit)
            except YosysCancelled:
                raise
            except RuntimeError as exc:
                logger.info("Explain: no case for %s: %s", bit, exc)
                continue
            if example:
                examples.append(example)
        return examples

    # -------------------------------------------------------------- search
    def _search(self, example: Example, lines: list[SourceLine]
                ) -> tuple[Edit, list[str]] | None:
        """Try simple changes for a short time, then those the model suggests, then the rest."""
        if self.model:
            found = self._check(_variants(lines, example), example, QUICK_SECONDS)
            if found or time.monotonic() >= self.deadline:
                return found
        numbers = _numbered(lines)
        wrong: list[Edit] = []
        for _ in range(MODEL_ROUNDS if self.model else 0):
            edits, places = self._ask(example, numbers, wrong)
            if self.model is None or not (edits or places):
                break
            found = self._check([*edits, *_variants(places, example)], example)
            if found:
                return found
            wrong += edits
        return self._check(_variants(lines, example), example)

    def _ask(self, example: Example, numbers: dict[int, SourceLine], wrong: list[Edit]
             ) -> tuple[list[Edit], list[SourceLine]]:
        assert self.model is not None
        logger.info("Explain: asking %s", self.model.model)
        cases = "\n".join(_case(case) for case in (example, *self.more_cases))
        prompt = cases + "\nGolden source lines:\n" + "\n".join(
            f"{number}: {line.text}" for number, line in sorted(numbers.items())
        )
        if wrong:
            prompt += "\n\nThese changes were checked and are wrong, give others:\n" + "\n".join(
                f"{_place(e.line)}: {e.code}" for e in wrong
            )
        try:
            answer = self.model.ask(FIND_SYSTEM, prompt, FIND_SCHEMA, self.left())
        except OllamaError as exc:
            self.notes = [f"AI model not used: {exc}"]
            self.model = None
            return [], []
        return _read_guesses(answer, numbers)

    def _check(self, edits: Iterable[Edit], example: Example, seconds: float = float("inf")
               ) -> tuple[Edit, list[str]] | None:
        """The first edit with which the example's signal matches, checked by Yosys."""
        todo = self._new(edits)
        end = min(self.deadline, time.monotonic() + seconds)
        jobs = self.engine.jobs
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            while time.monotonic() < end and (batch := list(islice(todo, jobs))):
                logger.info("Explain: checking %d changes to the golden design", len(batch))
                for edit, left in zip(batch, pool.map(lambda e: self._try(e, example), batch)):
                    if left is not None:
                        return edit, left
        return None

    def _new(self, edits: Iterable[Edit]) -> Iterator[Edit]:
        for edit in edits:
            key = (edit.line, re.sub(r"\s+", "", edit.code))
            if key not in self.tried:
                self.tried.add(key)
                yield edit

    def _try(self, edit: Edit, example: Example) -> list[str] | None:
        """Signals that still differ after the edit, or None if it does not fix the example."""
        with tempfile.TemporaryDirectory(prefix="edit_", dir=self.folder) as tmp:
            folder = Path(tmp)
            try:
                design: DesignSource = apply_edit(self.golden, edit, folder)
                log, points = self._pair(design, folder)
                steps = self._steps(folder, len(points))
                merged = steps.merge(points)
                if merged is None or example.name in map(signal_name, merged.values()):
                    return None
                left = steps.run(points) if merged else merged
                # An edit like "assign y = b" can move the open point of y to the name b.
                if not self.unequal.issuperset(map(signal_name, left.values())):
                    return None
                internal = internal_signals(log, left)
                if internal:  # these may differ although the designs are equal
                    log, points = self._pair(design, folder, internal)
                    left = self._steps(folder, len(points)).run(points)
                return signal_ranges(left.values())
            except YosysCancelled:
                raise
            except (RuntimeError, DesignSourceError):  # for example a syntax error
                return None

    def _summary(self, example: Example, edit: Edit) -> list[str]:
        if self.model is None:
            return []
        prompt = (
            f"Golden line:  {edit.line.text}\nBehaves like: {edit.code}\n\n"
            f"One case where the result is wrong:\n{_case(example)}"
        )
        try:
            answer = self.model.ask(SUMMARY_SYSTEM, prompt, SUMMARY_SCHEMA, self.left())
        except OllamaError as exc:
            self.notes = [f"AI model not used: {exc}"]
            return []
        # Small models are least reliable after the first sentence.
        text = _plain(str(answer.get("summary", "")).split("{")[0])
        text = re.split(r"(?<=[.!?])\s+", text)[0]
        return [f"AI summary ({self.model.model}, may contain mistakes): {text}"] if text else []


# ------------------------------------------------------------------ text
def _describe(example: Example) -> list[str]:
    when = " one clock later" if example.registered else ""
    shown = [f"{k}={v}" for k, v in example.inputs.items() if v != "0"]
    return [
        f"{example.signal} differs: golden {example.name} = {example.golden}, revised = "
        + f"{example.revised}{when}, for example with",
        f"  {', '.join(shown) or 'all inputs 0'}",
        "  (other signals 0; the case starts from any state, so it may not be reachable)",
    ]


def _case(example: Example) -> str:
    groups: dict[str, list[str]] = {"1": [], "0": []}
    other = []
    for name, value in example.inputs.items():
        if value in groups:
            groups[value].append(name)
        else:
            other.append(f"{name} = {value}")
    when = " after the next clock edge" if example.registered else ""
    internal = [f"{k} = {v}" for k, v in example.internal.items()]
    return (
        f"Signal {example.signal} differs{when}.\n"
        f"golden {example.name} = {example.golden}\nrevised {example.name} = {example.revised}\n"
        f"Signals that are 1: {', '.join(groups['1'][:40])}\n"
        f"Signals that are 0: {', '.join(groups['0'][:40])}\n"
        f"Other values: {', '.join(other[:40])}\n"
        f"Internal golden values: {', '.join(internal[:40])}\n"
    )


def _variants(lines: list[SourceLine], example: Example) -> Iterator[Edit]:
    for line in lines:
        yield from operator_edits(line)
        yield from constant_edits(line, example.revised)
    for line in lines:
        yield from signal_edits(line, {**example.inputs, **example.internal})


def _place(line: SourceLine) -> str:
    return f"{line.file}:{line.number}"


def _numbered(lines: list[SourceLine]) -> dict[int, SourceLine]:
    """Line numbers as the model sees them; lines of further files get an offset."""
    files = list(dict.fromkeys(line.file for line in lines))
    return {files.index(line.file) * 1_000_000 + line.number: line for line in lines}


def _read_guesses(answer: dict[str, Any], numbers: dict[int, SourceLine]
                  ) -> tuple[list[Edit], list[SourceLine]]:
    """Usable edits, and the lines the model points to (also in its analysis)."""
    edits: list[Edit] = []
    places: list[SourceLine] = []
    guesses = answer.get("guesses")
    for guess in guesses if isinstance(guesses, list) else []:
        line = numbers.get(guess.get("line", -1)) if isinstance(guess, dict) else None
        if line is None:
            continue
        places.append(line)
        edit = suggested_edit(line, str(guess.get("code", "")))
        if edit is not None:
            edits.append(edit)
    named = [numbers.get(int(n)) for n in re.findall(r"\b\d{1,9}\b", str(answer.get("analysis")))]
    return edits, list(dict.fromkeys([*places, *(line for line in named if line)]))


def _plain(text: str) -> str:
    """Model text on one line, without control characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:600]
