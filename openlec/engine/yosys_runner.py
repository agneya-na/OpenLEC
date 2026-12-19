"""Thin subprocess wrapper around the Yosys binary."""
from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class YosysError(RuntimeError):
    """Yosys could not be run, failed, or timed out. ``log`` holds its output."""

    def __init__(self, message: str, log: str = "") -> None:
        super().__init__(message)
        self.log = log


class YosysCancelled(YosysError):
    """The run was cancelled (the ``cancel`` event was set)."""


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
        self.yosys_bin = yosys_bin
        self.timeout_seconds = timeout_seconds
        # When set (e.g. by a Cancel button), the running Yosys is killed and
        # every later call raises YosysCancelled right away.
        self.cancel = cancel

    def run_script(self, script_content: str) -> str:
        """Write the script to a temp file, run it, and return Yosys stdout."""
        if self.cancel is not None and self.cancel.is_set():
            raise YosysCancelled("Run cancelled.")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".ys", delete=False) as f:
            f.write(script_content)
            script_path = f.name

        try:
            logger.debug("Executing Yosys script: %s", script_path)
            try:
                proc = subprocess.Popen(
                    [self.yosys_bin, "-s", script_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    # No console window per Yosys call when run from the desktop app.
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    text=True,
                )
            except FileNotFoundError:
                raise YosysError(f"Yosys binary '{self.yosys_bin}' not found in PATH.") from None
            stdout, stderr = self._wait(proc)
        finally:
            Path(script_path).unlink(missing_ok=True)

        if proc.returncode != 0:
            # Yosys reports errors on stdout (its log), not only on stderr.
            log = stdout + stderr
            errors = [ln.strip() for ln in log.splitlines() if "ERROR:" in ln]
            detail = "; ".join(errors) or stderr.strip() or f"exit code {proc.returncode}"
            logger.error("Yosys execution failed: %s", detail)
            raise YosysError(f"Yosys execution failed: {detail}", log=log)
        return stdout

    def _wait(self, proc: subprocess.Popen[str]) -> tuple[str, str]:
        """Wait for Yosys, killing it on timeout or cancel."""
        deadline = (
            time.monotonic() + self.timeout_seconds if self.timeout_seconds is not None else None
        )
        while True:
            step = _POLL_SECONDS if self.cancel is not None else None
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                step = remaining if step is None else min(step, remaining)
            try:
                stdout, stderr = proc.communicate(timeout=step)
                return _as_text(stdout), _as_text(stderr)
            except subprocess.TimeoutExpired:
                pass
            cancelled = self.cancel is not None and self.cancel.is_set()
            timed_out = deadline is not None and time.monotonic() >= deadline
            if not (cancelled or timed_out):
                continue
            proc.kill()
            stdout, stderr = proc.communicate()
            log = _as_text(stdout) + _as_text(stderr)
            if cancelled:
                raise YosysCancelled("Run cancelled.", log=log)
            raise YosysError(f"Yosys timed out after {self.timeout_seconds}s.", log=log)
