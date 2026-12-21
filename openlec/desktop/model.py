"""Everything the desktop app does that does not need a window (and is unit-tested).

The app collects a `RunRequest`, `run_request()` turns it into the same
verification flow the CLI runs, and returns a `RunResult`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from openlec.agents.orchestrator import AgenticOrchestrator
from openlec.engine.design_source import DesignSource, collect_source, is_plain
from openlec.engine.pip_yosys import find_pip_yosys
from openlec.engine.yosys_runner import YosysRunner
from openlec.models.schemas import VerificationContext, VerificationReport

SETTINGS_VERSION = 1


@dataclass
class DesignInputs:
    """One side of the comparison: direct HDL files plus .f file lists."""

    files: list[str] = field(default_factory=list)
    # File lists use -F rules: relative paths resolve from the list's own folder.
    filelists: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.files or self.filelists)


@dataclass
class RunRequest:
    golden: DesignInputs = field(default_factory=DesignInputs)
    revised: DesignInputs = field(default_factory=DesignInputs)  # empty = golden vs itself
    top_module: str = ""
    include_dirs: list[str] = field(default_factory=list)
    defines: str = ""  # "WIDTH=8 FAST", separated by spaces, commas or semicolons
    sv: bool = False
    upf_file: str = ""
    iterations: int = 0
    delay_budget_ns: float = 10.0
    power_budget_uw: float = 1000.0
    yosys_path: str = ""  # empty = find it automatically
    timeout_seconds: float | None = None


@dataclass
class RunResult:
    report: VerificationReport
    warnings: list[str]
    log: str
    yosys: str  # the Yosys executable that was used


class InputError(ValueError):
    """The request cannot be run; the message is shown to the user as-is."""


class RunCancelled(Exception):
    """The user cancelled the run."""


# ---------------------------------------------------------------- defines
def split_defines(text: str) -> list[str]:
    """'A=1, B; C' -> ['A=1', 'B', 'C']."""
    return [item for item in re.split(r"[\s,;]+", text.strip()) if item]


# ---------------------------------------------------------------- Yosys
def yosys_candidates() -> list[Path]:
    """Places to look for Yosys, most likely first."""
    found = shutil.which("yosys")
    candidates = [Path(found)] if found else []
    home = Path.home()
    names = ("yosys.exe", "yosys") if os.name == "nt" else ("yosys",)
    roots = [home / "oss-cad-suite", Path("C:/oss-cad-suite"), Path("/opt/oss-cad-suite")]
    for local in (os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles")):
        if local:
            roots.append(Path(local) / "oss-cad-suite")
    for root in roots:
        candidates += [root / "bin" / name for name in names]
    pip_yosys = find_pip_yosys()
    if pip_yosys:
        candidates.append(Path(pip_yosys))
    return candidates


def find_yosys() -> Path | None:
    for candidate in yosys_candidates():
        if candidate.is_file():
            return candidate
    return None


def yosys_environment(yosys: Path) -> dict[str, str]:
    """Environment for running this Yosys.

    OSS CAD Suite keeps the DLLs Yosys needs in ``lib`` next to ``bin``; its own
    environment script puts both on PATH, so do the same for the child process.
    """
    env = dict(os.environ)
    extra = [str(yosys.parent)]
    lib = yosys.parent.parent / "lib"
    if yosys.parent.name.lower() == "bin" and lib.is_dir():
        extra.append(str(lib))
    env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
    return env


def yosys_version(yosys: Path) -> str:
    """'Yosys 0.71 (...)', or raise InputError if it cannot be run."""
    try:
        out = subprocess.run(
            [str(yosys), "-V"], capture_output=True, text=True,
            timeout=300,  # yowasp-yosys compiles itself on its first run
            env=yosys_environment(yosys), check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InputError(f"Cannot run Yosys at {yosys}: {exc}") from None
    text = (out.stdout or out.stderr).strip()
    if out.returncode != 0 or not text.startswith("Yosys"):
        raise InputError(f"{yosys} did not report a Yosys version: {text[:200]}")
    return text.splitlines()[0]


def resolve_yosys(path: str) -> Path:
    if path.strip():
        yosys = Path(path.strip())
        if not yosys.is_file():
            raise InputError(f"Yosys not found at {yosys}")
        return yosys
    found = find_yosys()
    if found is None:
        raise InputError(
            "Yosys was not found. Install it (e.g. the OSS CAD Suite from "
            "https://github.com/YosysHQ/oss-cad-suite-build/releases) and pick yosys.exe "
            "under 'Yosys' in the Settings section, or run: pip install \"openlec[yosys]\"."
        )
    return found


# ---------------------------------------------------------------- top module
_MODULE_RE = re.compile(r"^\s*module\s+([A-Za-z_][\w$]*)", re.MULTILINE)
_INSTANCE_RE = re.compile(r"^\s*([A-Za-z_][\w$]*)\s*(?:#\s*\([^;]*?\))?\s+[A-Za-z_][\w$]*\s*\(",
                          re.MULTILINE)
_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


def guess_top(files: list[Path]) -> str | None:
    """The module that no other module instantiates (None if not exactly one)."""
    modules: list[str] = []
    used: set[str] = set()
    for path in files:
        try:
            text = _COMMENT_RE.sub("", path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        modules += _MODULE_RE.findall(text)
        used.update(_INSTANCE_RE.findall(text))
    tops = [m for m in dict.fromkeys(modules) if m not in used]
    return tops[0] if len(tops) == 1 else None


# ---------------------------------------------------------------- running
def build_sources(req: RunRequest) -> tuple[DesignSource, DesignSource | None, list[str]]:
    defines = split_defines(req.defines)
    if req.golden.is_empty():
        raise InputError("Add at least one golden design file or file list.")
    try:
        golden, warnings = collect_source(
            "Golden", req.golden.files, (), req.golden.filelists,
            req.include_dirs, defines, req.sv,
        )
        revised, more = collect_source(
            "Revised", req.revised.files, (), req.revised.filelists,
            req.include_dirs, defines, req.sv,
        )
    except ValueError as exc:  # DesignSourceError and its parse errors
        raise InputError(str(exc)) from None
    if golden is None:
        raise InputError("The golden file lists contain no design files.")
    return golden, revised, warnings + more


def make_context(req: RunRequest, golden: DesignSource,
                 revised: DesignSource | None) -> VerificationContext:
    if not req.top_module.strip():
        raise InputError("Enter the top module name (or click Detect).")
    if req.upf_file and not Path(req.upf_file).is_file():
        raise InputError(f"UPF file not found: {req.upf_file}")
    ctx = VerificationContext(
        rtl_file=golden.files[0],
        top_module=req.top_module.strip(),
        revised_file=revised.files[0] if revised else None,
        upf_file=Path(req.upf_file) if req.upf_file else None,
        iterations=req.iterations,
        delay_budget_ns=req.delay_budget_ns,
        power_budget_uw=req.power_budget_uw,
    )
    if not is_plain(golden):
        ctx.golden_source = golden
    if revised is not None and not is_plain(revised):
        ctx.revised_source = revised
    return ctx


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def run_request(req: RunRequest, cancel: threading.Event | None = None) -> RunResult:
    """Validate the request and run the full verification flow (blocking).

    Setting ``cancel`` kills the running Yosys and stops the flow; the call then
    raises RunCancelled.
    """
    golden, revised, warnings = build_sources(req)
    ctx = make_context(req, golden, revised)
    yosys = resolve_yosys(req.yosys_path)
    yosys_version(yosys)  # fail early with a clear message

    handler = _ListHandler()
    root = logging.getLogger("openlec")
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = yosys_environment(yosys)["PATH"]  # DLLs for OSS CAD Suite Yosys
    try:
        runner = YosysRunner(str(yosys), timeout_seconds=req.timeout_seconds, cancel=cancel)
        report = AgenticOrchestrator(ctx, runner).run_verification_flow()
    finally:
        os.environ["PATH"] = old_path
        root.removeHandler(handler)
        root.setLevel(previous_level)
    if cancel is not None and cancel.is_set():
        raise RunCancelled("Run cancelled.")
    return RunResult(report=report, warnings=warnings, log="\n".join(handler.lines),
                     yosys=str(yosys))


# ---------------------------------------------------------------- settings
def settings_path() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "OpenLEC" / "desktop-settings.json"


def save_settings(req: RunRequest, path: Path | None = None) -> None:
    target = path or settings_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"version": SETTINGS_VERSION, "request": asdict(req)},
                                     indent=2), encoding="utf-8")
    except OSError:
        pass  # settings are a convenience; never block a run on them


def load_settings(path: Path | None = None) -> RunRequest:
    try:
        # utf-8-sig: also accept a file saved with a BOM (e.g. by Windows PowerShell).
        data = json.loads((path or settings_path()).read_text(encoding="utf-8-sig"))
        raw = data["request"]
        req = RunRequest(**{k: v for k, v in raw.items()
                            if k in RunRequest.__dataclass_fields__ and k not in ("golden", "revised")})
        req.golden = DesignInputs(**raw.get("golden", {}))
        req.revised = DesignInputs(**raw.get("revised", {}))
        return req
    except (OSError, ValueError, KeyError, TypeError):
        return RunRequest()
