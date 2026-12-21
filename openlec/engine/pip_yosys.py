"""Finding Yosys, including the pip-installed one (`pip install "openlec[yosys]"`).

The ``yowasp-yosys`` package is a complete Yosys compiled to WebAssembly, so it
needs no system package. It is slower than a native Yosys, which is preferred.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

PIP_YOSYS = "yowasp-yosys"
INSTALL_HINT = (
    'install Yosys (for example the OSS CAD Suite) or run: pip install "openlec[yosys]"'
)


def find_pip_yosys() -> str | None:
    """The yowasp-yosys command: on PATH, or next to the running Python."""
    found = shutil.which(PIP_YOSYS)
    if found:
        return found
    # A virtual environment that is used without being activated is not on PATH.
    return shutil.which(PIP_YOSYS, path=str(Path(sys.executable).parent))


def is_pip_yosys(command: str) -> bool:
    return Path(command).stem == PIP_YOSYS


def resolve_yosys(command: str) -> str:
    """The Yosys to run: ``command``, or the pip one if plain ``yosys`` is not installed."""
    if command == "yosys" and shutil.which(command) is None:
        command = find_pip_yosys() or command
    if is_pip_yosys(command):
        _use_visible_tempdir()
    return command


def _use_visible_tempdir() -> None:
    """Keep this process's temporary files out of /tmp.

    yowasp-yosys shows Yosys a private, empty /tmp, so Yosys could not read the
    scripts and netlists OpenLEC writes there.
    """
    if not is_hidden(tempfile.gettempdir()):
        return
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    folder = cache / "openlec" / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(folder)


def is_hidden(path: str | Path) -> bool:
    """Whether yowasp-yosys cannot see this path."""
    if os.name == "nt":
        return False
    parts = Path(os.path.abspath(path)).parts
    return len(parts) > 1 and parts[1] == "tmp"
