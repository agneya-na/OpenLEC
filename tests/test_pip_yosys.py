"""Finding the pip-installed Yosys and working around its private /tmp."""
from __future__ import annotations

import os
import tempfile

import pytest

from openlec import __version__
from openlec.cli import main
from openlec.engine import pip_yosys
from openlec.engine.yosys_runner import YosysError, YosysRunner


@pytest.fixture(autouse=True)
def _restore_tempdir(monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", tempfile.gettempdir())


def _which(monkeypatch, **commands):
    monkeypatch.setattr(pip_yosys.shutil, "which", lambda name, path=None: commands.get(name))


def test_native_yosys_is_preferred(monkeypatch):
    _which(monkeypatch, **{"yosys": "/usr/bin/yosys", "yowasp-yosys": "/v/bin/yowasp-yosys"})

    assert pip_yosys.resolve_yosys("yosys") == "yosys"


def test_pip_yosys_is_used_when_there_is_no_native_one(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    _which(monkeypatch, **{"yowasp-yosys": "/v/bin/yowasp-yosys"})

    assert YosysRunner().yosys_bin == "/v/bin/yowasp-yosys"


def test_an_explicit_yosys_path_is_never_replaced(monkeypatch):
    _which(monkeypatch, **{"yowasp-yosys": "/v/bin/yowasp-yosys"})

    assert pip_yosys.resolve_yosys("/opt/yosys") == "/opt/yosys"


@pytest.mark.skipif(os.name == "nt", reason="only POSIX systems have /tmp")
def test_temporary_files_move_out_of_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")

    pip_yosys.resolve_yosys("/v/bin/yowasp-yosys")

    assert tempfile.gettempdir() == str(tmp_path / "openlec" / "tmp")


@pytest.mark.skipif(os.name == "nt", reason="only POSIX systems have /tmp")
def test_is_hidden():
    assert pip_yosys.is_hidden("/tmp/a/b.v")
    assert not pip_yosys.is_hidden("/home/me/tmp/b.v")


def test_missing_yosys_says_how_to_install_it(monkeypatch):
    _which(monkeypatch)

    with pytest.raises(YosysError, match=r"openlec\[yosys\]"):
        YosysRunner("no-such-yosys").run_script("help")


def test_version_option(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"OpenLEC {__version__}"
