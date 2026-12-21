"""Thin subprocess wrapper around the Yosys binary."""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from openlec.engine.pip_yosys import INSTALL_HINT, is_pip_yosys, resolve_yosys

logger = logging.getLogger(__name__)


class YosysError(RuntimeError):
    """Yosys could not be run, failed, or timed out. ``log`` holds its output."""

    def __init__(self, message: str, log: str = "") -> None:
        super().__init__(message)
        self.log = log


class YosysCancelled(YosysError):
    """The run was cancelled (the ``cancel`` event was set)."""


class YosysTimeout(YosysError):
    """The run took longer than its time limit."""


# How often a running Yosys checks the cancel event and the timeout.
_POLL_SECONDS = 0.2


def quote_path(path: str | Path) -> str:
    """Render a file path as a quoted Yosys script argument (spaces, Windows)."""
    text = Path(path).as_posix()
    if '"' in text:
        raise ValueError(f"Unsupported character '\"' in path: {text}")
    return f'"{text}"'


def _as_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    return data.decode(errors="replace") if isinstance(data, bytes) else data


class YosysRunner:
    """
    Interface to execute Yosys scripts for SAT-based synthesis and LEC.
    Acts as the underlying execution fabric for the Python EDA flow.
    """

    def __init__(
        self,
        yosys_bin: str = "yosys",
        timeout_seconds: float | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        self.yosys_bin = resolve_yosys(yosys_bin)
        self.timeout_seconds = timeout_seconds
        # When set (e.g. by a Cancel button), the running Yosys is killed and
        # every later call raises YosysCancelled right away.
        self.cancel = cancel

    def run_script(self, script_content: str, limit_seconds: float | None = None) -> str:
        """Write the script to a temp file, run it, and return Yosys stdout.

        ``limit_seconds`` can shorten this run's time limit, never extend it.
        """
        limits = [t for t in (self.timeout_seconds, limit_seconds) if t is not None]
        if self.cancel is not None and self.cancel.is_set():
            raise YosysCancelled("Run cancelled.")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".ys", delete=False) as f:
            f.write(script_content)
            script_path = f.name

        try:
            logger.debug("Executing Yosys script: %s", script_path)
            returncode, stdout, stderr = run_tool(
                # Forward slashes: yowasp-yosys does not take Windows separators.
                [self.yosys_bin, "-s", Path(script_path).as_posix()],
                name="Yosys",
                timeout_seconds=min(limits, default=None),
                cancel=self.cancel,
            )
        finally:
            Path(script_path).unlink(missing_ok=True)

        if returncode != 0:
            # Yosys reports errors on stdout (its log), not only on stderr.
            log = stdout + stderr
            errors = [ln.strip() for ln in log.splitlines() if "ERROR:" in ln]
            if errors and is_pip_yosys(self.yosys_bin) and "/tmp/" in errors[0]:
                errors.append("yowasp-yosys cannot read files in /tmp; move them elsewhere")
            detail = "; ".join(errors) or stderr.strip() or f"exit code {returncode}"
            logger.debug("Yosys execution failed: %s", detail)  # callers report it
            raise YosysError(f"Yosys execution failed: {detail}", log=log)
        return stdout


def run_tool(
    cmd: list[str],
    *,
    name: str,
    timeout_seconds: float | None = None,
    cancel: threading.Event | None = None,
    cwd: str | Path | None = None,
) -> tuple[int, str, str]:
    """Run an external tool and return (returncode, stdout, stderr).

    The tool and every process it starts (EQY runs make, Yosys and solvers) are
    killed on timeout or when ``cancel`` is set; that raises YosysError or
    YosysCancelled with the output so far.
    """
    if cancel is not None and cancel.is_set():
        raise YosysCancelled("Run cancelled.")
    new_group: dict[str, object] = (
        {"start_new_session": True}
        if os.name != "nt"
        # No console window per call when run from the desktop app.
        else {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    )
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd,
            **new_group,  # type: ignore[call-overload]
        )
    except FileNotFoundError:
        hint = f" To fix this, {INSTALL_HINT}" if name == "Yosys" else ""
        raise YosysError(f"{name} binary '{cmd[0]}' not found in PATH.{hint}") from None

    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    while True:
        step = _POLL_SECONDS if cancel is not None else None
        if deadline is not None:
            remaining = max(0.0, deadline - time.monotonic())
            step = remaining if step is None else min(step, remaining)
        try:
            stdout, stderr = proc.communicate(timeout=step)
            return proc.returncode, _as_text(stdout), _as_text(stderr)
        except subprocess.TimeoutExpired:
            pass
        except KeyboardInterrupt:  # its own session: Ctrl+C would not reach it
            _kill_tree(proc)
            raise
        cancelled = cancel is not None and cancel.is_set()
        timed_out = deadline is not None and time.monotonic() >= deadline
        if not (cancelled or timed_out):
            continue
        _kill_tree(proc)
        stdout, stderr = proc.communicate()
        log = _as_text(stdout) + _as_text(stderr)
        if cancelled:
            raise YosysCancelled("Run cancelled.", log=log)
        raise YosysTimeout(f"{name} timed out after {timeout_seconds}s.", log=log)


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()
