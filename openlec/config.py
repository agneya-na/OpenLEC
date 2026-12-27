"""Configuration loading (YAML file + CLI overrides)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel

from openlec.engine.ollama import DEFAULT_MODEL, DEFAULT_URL
from openlec.engine.proof_steps import DEFAULT_PART_TIMEOUT_SECONDS
from openlec.models.schemas import VerificationContext

DEFAULT_TIMEOUT_SECONDS = 3600.0


class ConfigFileError(ValueError):
    """The --config file is missing or not valid."""


class OpenLECConfig(BaseModel):
    rtl_file: str
    top_module: str
    revised_file: str | None = None  # None = check the golden file against itself
    upf_file: str | None = None
    frontend: str = "auto"
    iterations: int = 0
    delay_budget_ns: float = 10.0
    power_budget_uw: float = 1000.0
    verbose: bool = False
    yosys_exec: str = "yosys"
    timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS  # per Yosys call; None = no limit
    part_timeout_seconds: float | None = DEFAULT_PART_TIMEOUT_SECONDS  # None = no limit
    jobs: int | None = None  # None = up to 4, by CPU count
    bmc_depth: int = 10
    reset_signal: str | None = None
    reset_active_low: bool = False
    lec_backend: str = "auto"
    eqy_exec: str = "eqy"
    liberty_files: list[str] = []
    sdc_file: str | None = None
    clock_port: str | None = None
    clock_period_ns: float | None = None  # None = the delay budget
    input_activity: float = 0.1
    sta_exec: str = "sta"
    explain: bool = False
    ai_model: str = DEFAULT_MODEL  # empty or "none" = without a model
    ai_url: str = DEFAULT_URL

    def to_context(self) -> VerificationContext:
        return VerificationContext(
            rtl_file=Path(self.rtl_file),
            revised_file=Path(self.revised_file) if self.revised_file else None,
            top_module=self.top_module,
            upf_file=Path(self.upf_file) if self.upf_file else None,
            frontend=self.frontend,
            iterations=self.iterations,
            delay_budget_ns=self.delay_budget_ns,
            power_budget_uw=self.power_budget_uw,
            verbose=self.verbose,
            part_timeout_seconds=self.part_timeout_seconds,
            jobs=self.jobs,
            bmc_depth=self.bmc_depth,
            reset_signal=self.reset_signal,
            reset_active_low=self.reset_active_low,
            lec_backend=self.lec_backend,
            eqy_exec=self.eqy_exec,
            liberty_files=tuple(Path(f) for f in self.liberty_files),
            sdc_file=Path(self.sdc_file) if self.sdc_file else None,
            clock_port=self.clock_port,
            clock_period_ns=self.clock_period_ns,
            input_activity=self.input_activity,
            sta_exec=self.sta_exec,
            explain=self.explain,
            ai_model="" if self.ai_model == "none" else self.ai_model,
            ai_url=self.ai_url,
        )


def load_config_file(path: Path | None) -> dict[str, Any]:
    """Return the ``openlec:`` section of a YAML config file ({} without a path).

    A path that does not exist, or a file that is not a YAML mapping, raises
    ConfigFileError instead of being silently ignored.
    """
    if path is None:
        return {}
    path = Path(path)
    if not path.is_file():
        raise ConfigFileError(f"config file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigFileError(f"config file {path} is not valid YAML: {exc}") from None
    section = data.get("openlec", {}) if isinstance(data, dict) else None
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigFileError(f"config file {path}: 'openlec' must be a mapping")
    return section
