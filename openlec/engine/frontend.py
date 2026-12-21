"""Chooses how SystemVerilog is read: Yosys's built-in reader or slang.

Yosys's ``read_verilog -sv`` covers part of SystemVerilog. slang
(https://github.com/povik/sv-elab, ``read_slang`` in Yosys) covers nearly all
synthesizable code. It is built into some Yosys builds and a plugin in others,
such as the OSS CAD Suite; Ubuntu's Yosys package has neither.
"""
from __future__ import annotations

import logging
from dataclasses import replace

from openlec.engine.design_source import (
    FRONTENDS,
    DesignSource,
    DesignSourceError,
    SlangReader,
)
from openlec.engine.yosys_runner import YosysCancelled, YosysError, YosysRunner

logger = logging.getLogger(__name__)

NO_SLANG = (
    "this Yosys has no slang SystemVerilog reader (it is included in the OSS CAD Suite: "
    "https://github.com/YosysHQ/oss-cad-suite-build/releases)"
)


def find_slang(runner: YosysRunner) -> SlangReader | None:
    """How this Yosys provides ``read_slang`` (with an empty top), or None."""
    for load_plugin in (False, True):
        load = "plugin -i slang\n" if load_plugin else ""
        try:
            log = runner.run_script(f"{load}help read_slang\n")
        except YosysCancelled:
            raise
        except YosysError:
            continue
        if "No such command" not in log:
            return SlangReader(top="", load_plugin=load_plugin)
    return None


def _try_read(source: DesignSource, top: str, runner: YosysRunner) -> YosysError | None:
    """Read and elaborate the design; the error if that fails."""
    try:
        runner.run_script(source.read_script() + f"hierarchy -check -top {top}\n")
    except YosysCancelled:
        raise
    except YosysError as exc:
        return exc
    return None


def select_reader(
    source: DesignSource, top: str, frontend: str, runner: YosysRunner
) -> tuple[DesignSource, str | None]:
    """The source with its reader set, and a warning when a better reader is missing.

    ``yosys`` keeps the built-in reader. ``slang`` uses slang for a side that has
    SystemVerilog files. ``auto`` does that only when the built-in reader fails,
    so designs it can read behave as before. Plain Verilog, such as a netlist,
    always uses the built-in reader. Raises DesignSourceError when slang was
    asked for but is missing, or cannot read the design either.
    """
    if frontend not in FRONTENDS:
        raise DesignSourceError(
            f"Unknown frontend '{frontend}' (expected one of: {', '.join(FRONTENDS)})"
        )
    if frontend == "yosys" or not source.has_sv():
        return source, None
    if frontend == "auto":
        error = _try_read(source, top, runner)
        if error is None or not error.log:  # fine, or Yosys itself did not run
            return source, None
    slang = find_slang(runner)
    if slang is None:
        if frontend == "slang":
            raise DesignSourceError(f"Cannot use --frontend slang: {NO_SLANG}")
        return source, f"The built-in reader cannot read {source}, and {NO_SLANG}"
    chosen = replace(source, slang=replace(slang, top=top))
    error = _try_read(chosen, top, runner)
    if error is not None:
        raise DesignSourceError(f"slang cannot read {source}: {_slang_errors(error)}")
    logger.info("Reading %s with slang", source)
    return chosen, None


def _slang_errors(error: YosysError) -> str:
    """slang prints `file:line:col: error: ...`; Yosys only adds "Bad command"."""
    lines = [ln.strip() for ln in error.log.splitlines() if ": error:" in ln]
    if not lines:
        return str(error)
    more = f" (+{len(lines) - 3} more)" if len(lines) > 3 else ""
    return "; ".join(lines[:3]) + more
