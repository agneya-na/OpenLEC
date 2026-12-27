"""One-line changes to the golden RTL that may reproduce what the revised design does."""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from openlec.engine.design_source import DesignSource
from openlec.engine.difference import SourceLine

_ASSIGN_RE = re.compile(r"^(\s*(?:assign\s+)?[^=<>?()]*?(?:<=|=)(?!=)\s*)(.*)$")
_TOKEN_RE = re.compile(
    r"\$signed|1'b[01]|>>>|<<<|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~\^|\^~|[<>^&|!~]|[+-](?!:)"
)
_CONSTANT_RE = re.compile(r"\d+'s?[bdhoBDHO][0-9a-fA-F_]+")
_OTHER = {
    "<": ("<=", ">", ">="), "<=": ("<", ">=", ">"),
    ">": (">=", "<", "<="), ">=": (">", "<=", "<"),
    "==": ("!=",), "!=": ("==",), "&&": ("||",), "||": ("&&",),
    "^": ("|", "&"), "|": ("&", "^"), "&": ("|", "^"), "+": ("-",), "-": ("+",),
    "<<": (">>",), ">>": ("<<", ">>>"), ">>>": (">>",), "!": ("",), "~": ("",),
    "1'b0": ("1'b1",), "1'b1": ("1'b0",), "$signed": ("$unsigned",),
}
_ALLOWED_CALLS = {"$signed", "$unsigned", "$clog2"}


@dataclass(frozen=True)
class Edit:
    line: SourceLine
    code: str  # the new text of the line


def operator_edits(line: SourceLine) -> Iterator[Edit]:
    """The line with one operator changed, e.g. ``<`` to ``<=`` or ``^`` to ``|``."""
    match = _ASSIGN_RE.match(line.text)
    head, body = match.groups() if match else ("", line.text)
    for token in _TOKEN_RE.finditer(body):
        for other in _OTHER.get(token.group(), ()):
            yield Edit(line, head + body[:token.start()] + other + body[token.end():])
    if match and re.fullmatch(r"[\w.]+(\[[^\]]*\])?;", body):
        yield Edit(line, f"{head}~{body}")


def constant_edits(line: SourceLine, value: str) -> Iterator[Edit]:
    """The line with one constant replaced by the value seen in the revised design."""
    if "x" in value:
        return
    for match in _CONSTANT_RE.finditer(line.text):
        yield Edit(line, line.text[:match.start()] + value + line.text[match.end():])


def signal_edits(line: SourceLine, values: dict[str, str]) -> Iterator[Edit]:
    """The line with one operand replaced by another signal of the same width.

    ``values``: signals near the line, e.g. {"a": "8'h1f", "en": "1"}.
    """
    match = _ASSIGN_RE.match(line.text)
    if not match:
        return
    head, body = match.groups()
    for name in re.finditer(r"(?<![\w.$'`])[A-Za-z_]\w*", body):
        if name.group() not in values:
            continue
        width = _width(values[name.group()])
        for other, value in values.items():
            if other != name.group() and other.isidentifier() and _width(value) == width:
                yield Edit(line, head + body[:name.start()] + other + body[name.end():])


def _width(value: str) -> str:
    return value.split("'")[0] if "'" in value else "1"


def suggested_edit(line: SourceLine, code: str) -> Edit | None:
    """An edit proposed by a model, or None if it is not a plain one-line change."""
    code = code.strip()
    match = _ASSIGN_RE.match(line.text)
    if match:
        head, given = match.group(1), _ASSIGN_RE.match(code)
        if given is None:  # only the right-hand side was given
            code = head + code.rstrip(";") + ";"
        elif _squeeze(head).endswith(_squeeze(given.group(1))):  # e.g. without the case label
            code = head + given.group(2)
    calls = set(re.findall(r"\$\w+", code))
    # No macros, file access or other system tasks: the text comes from a model.
    if "\n" in code or "`" in code or '"' in code or len(code) > 300 or calls - _ALLOWED_CALLS:
        return None
    return Edit(line, code) if _squeeze(code) != _squeeze(line.text) else None


def _squeeze(code: str) -> str:
    return re.sub(r"\s+", "", code)


def apply_edit(design: DesignSource, edit: Edit, folder: Path) -> DesignSource:
    """The design with the edit made in a copy of the file; the original is not touched."""
    source = edit.line.file
    text = source.read_text(encoding="utf-8", errors="replace").splitlines()
    text[edit.line.number - 1] = edit.code
    copy = folder / source.name
    copy.write_text("\n".join(text) + "\n", encoding="utf-8")
    include_dirs = design.include_dirs
    if any("`include" in ln for ln in text):  # files next to the original
        include_dirs = (*include_dirs, source.parent)
    files = tuple(copy if f == source else f for f in design.files)
    return replace(design, files=files, include_dirs=include_dirs)
