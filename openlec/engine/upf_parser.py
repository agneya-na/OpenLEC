"""IEEE 1801 UPF parser (open-source counterpart of READ POWER INTENT).

Order-independent option parsing: UPF options may appear in any order and
may span lines via backslash continuation.
"""
from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import TypeVar

from openlec.models.upf_models import (
    AppliesTo,
    IsolationSense,
    IsolationStrategy,
    PowerDomain,
    RetentionStrategy,
    SupplyNet,
    UPFIntent,
)

logger = __import__("logging").getLogger(__name__)

_COMMANDS = frozenset({
    "set_design_top", "create_power_domain", "create_supply_net",
    "set_isolation", "set_retention",
    "set_isolation_control", "set_retention_control",
})
_COMMAND_NAME_RE = re.compile(r"[A-Za-z_][\w:]*")
# IEEE 1801 -clamp_value: 0 | 1 | any | Z | latch, or a literal value; a braced
# list gives one per port.
_CLAMP_WORDS = frozenset({"0", "1", "any", "z", "latch"})
_CLAMP_LITERAL_RE = re.compile(r"^(\d+|\d*'[bdhoBDHO][0-9a-fA-FxXzZ_]+)$")
_LOCATIONS = frozenset({"self", "parent", "fanout", "automatic", "other"})


def _split_statements(text: str) -> list[str]:
    """Split Tcl-style UPF text into commands.

    A command ends at a newline or ``;`` outside braces/brackets, so a braced
    option list may span lines. Comments and ``\\`` continuations are removed first.
    """
    statements: list[str] = []
    depth = 0
    current: list[str] = []
    for char in text:
        if char in "{[":
            depth += 1
        elif char in "}]" and depth > 0:
            depth -= 1
        if char in "\n;" and depth == 0:
            statements.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    statements.append("".join(current).strip())
    return [stmt for stmt in statements if stmt]


def _option(chunk: str, name: str) -> str | None:
    m = re.search(rf"-{name}\s+(\{{[^}}]*\}}|\S+)", chunk)
    if not m:
        return None
    value = m.group(1)
    return value[1:-1] if value.startswith("{") and value.endswith("}") else value


def _flag(chunk: str, name: str) -> bool:
    return re.search(rf"-{name}\b", chunk) is not None


def _paths(chunk: str, name: str) -> list[str]:
    return [p.strip("/") for p in (_option(chunk, name) or "").split()]


def _present(chunk: str, *names: str) -> list[str]:
    return [f"-{name}" for name in names if _flag(chunk, name)]


class UPFParseError(ValueError):
    """The UPF file contains a value the parser cannot accept."""


_E = TypeVar("_E", bound=Enum)


def _enum_option(enum_cls: type[_E], value: str, command: str, option: str) -> _E:
    try:
        return enum_cls(value.lower())
    except ValueError:
        allowed = ", ".join(str(e.value) for e in enum_cls)
        raise UPFParseError(
            f"{command}: invalid -{option} '{value}' (expected one of: {allowed})"
        ) from None


def _checked(value: str, allowed: frozenset[str], command: str, option: str) -> str:
    if value.lower() not in allowed:
        raise UPFParseError(
            f"{command}: invalid -{option} '{value}' (expected one of: "
            f"{', '.join(sorted(allowed))})"
        )
    return value


def _checked_clamp(value: str, command: str) -> str:
    for token in value.split() or [value]:
        if token.lower() not in _CLAMP_WORDS and not _CLAMP_LITERAL_RE.match(token):
            raise UPFParseError(
                f"{command}: invalid -clamp_value '{value}' "
                "(expected 0, 1, any, Z, latch or a literal value)"
            )
    return value


class UPFParser:
    def __init__(self, upf_file: str | Path) -> None:
        self.upf_file = Path(upf_file)

    def parse(self) -> UPFIntent:
        return self.parse_text(self.upf_file.read_text())

    def parse_file(self, upf_file: str | Path) -> UPFIntent:
        """Backward-compatible alias."""
        self.upf_file = Path(upf_file)
        return self.parse()

    def parse_text(self, content: str) -> UPFIntent:
        cleaned = re.sub(r"#[^\n]*", "", content)
        cleaned = re.sub(r"\\\s*\n", " ", cleaned)
        intent = UPFIntent(raw_content=content)
        for statement in _split_statements(cleaned):
            match = _COMMAND_NAME_RE.match(statement)
            name = match.group(0) if match else statement.split()[0]
            if name in _COMMANDS:
                getattr(self, f"_parse_{name}")(statement, intent)
            elif name not in intent.unsupported_commands:
                intent.unsupported_commands.append(name)
        if intent.unsupported_commands:
            logger.warning(
                "UPF commands not supported (ignored): %s",
                ", ".join(intent.unsupported_commands),
            )
        logger.info(
            "Parsed UPF: %d domain(s), %d isolation, %d retention",
            len(intent.power_domains), len(intent.isolation_strategies),
            len(intent.retention_strategies),
        )
        return intent

    @staticmethod
    def _parse_set_design_top(chunk: str, intent: UPFIntent) -> None:
        m = re.match(r"set_design_top\s+([^\s-]\S*)", chunk)
        if m:
            intent.design_top = m.group(1).strip("/")

    @staticmethod
    def _parse_create_power_domain(chunk: str, intent: UPFIntent) -> None:
        m = re.match(r"create_power_domain\s+([A-Za-z_][\w]*)", chunk)
        if not m:
            return
        elements = (_option(chunk, "elements") or "").split()
        intent.power_domains.append(PowerDomain(
            name=m.group(1), elements=elements, include_scope=_flag(chunk, "include_scope"),
        ))

    @staticmethod
    def _parse_create_supply_net(chunk: str, intent: UPFIntent) -> None:
        m = re.match(r"create_supply_net\s+([A-Za-z_][\w]*)", chunk)
        if m:
            intent.supply_nets.append(SupplyNet(name=m.group(1), domain=_option(chunk, "domain")))

    @staticmethod
    def _parse_set_isolation(chunk: str, intent: UPFIntent) -> None:
        m = re.match(r"set_isolation\s+([A-Za-z_][\w]*)", chunk)
        if not m or not _option(chunk, "domain"):
            return
        command = f"set_isolation {m.group(1)}"
        applies_to = _option(chunk, "applies_to") or "outputs"
        sense = _option(chunk, "isolation_sense") or "high"
        clamp = _option(chunk, "clamp_value") or "0"
        location = _option(chunk, "location") or "parent"
        intent.isolation_strategies.append(IsolationStrategy(
            name=m.group(1),
            domain=_option(chunk, "domain") or "",
            applies_to=_enum_option(AppliesTo, applies_to, command, "applies_to"),
            clamp_value=_checked_clamp(clamp, command),
            isolation_signal=_option(chunk, "isolation_signal"),
            isolation_sense=_enum_option(IsolationSense, sense, command, "isolation_sense"),
            location=_checked(location, _LOCATIONS, command, "location"),
            elements=_paths(chunk, "elements"),
            excluded=_paths(chunk, "exclude_elements"),
            no_isolation=_flag(chunk, "no_isolation"),
            unchecked_options=_present(chunk, "source", "sink", "diff_supply_only"),
        ))

    @staticmethod
    def _parse_set_isolation_control(chunk: str, intent: UPFIntent) -> None:
        """UPF 1.0/2.0 form: control signals given apart from set_isolation."""
        m = re.match(r"set_isolation_control\s+([A-Za-z_][\w]*)", chunk)
        if not m:
            return
        command = f"set_isolation_control {m.group(1)}"
        domain = _option(chunk, "domain")
        for iso in intent.isolation_strategies:
            if iso.name != m.group(1) or (domain and iso.domain != domain):
                continue
            iso.isolation_signal = _option(chunk, "isolation_signal") or iso.isolation_signal
            sense = _option(chunk, "isolation_sense")
            if sense:
                iso.isolation_sense = _enum_option(
                    IsolationSense, sense, command, "isolation_sense"
                )
            location = _option(chunk, "location")
            if location:
                iso.location = _checked(location, _LOCATIONS, command, "location")
            return
        logger.warning("%s: no set_isolation strategy with that name; ignored", command)

    @staticmethod
    def _parse_set_retention_control(chunk: str, intent: UPFIntent) -> None:
        """UPF 1.0/2.0 form: save/restore signals given apart from set_retention."""
        m = re.match(r"set_retention_control\s+([A-Za-z_][\w]*)", chunk)
        if not m:
            return
        domain = _option(chunk, "domain")
        for ret in intent.retention_strategies:
            if ret.name != m.group(1) or (domain and ret.domain != domain):
                continue
            ret.save_signal = _option(chunk, "save_signal") or ret.save_signal
            ret.restore_signal = _option(chunk, "restore_signal") or ret.restore_signal
            return
        logger.warning(
            "set_retention_control %s: no set_retention strategy with that name; ignored",
            m.group(1),
        )

    @staticmethod
    def _parse_set_retention(chunk: str, intent: UPFIntent) -> None:
        m = re.match(r"set_retention\s+([A-Za-z_][\w]*)", chunk)
        if not m or not _option(chunk, "domain"):
            return
        intent.retention_strategies.append(RetentionStrategy(
            name=m.group(1),
            domain=_option(chunk, "domain") or "",
            retention_power_net=_option(chunk, "retention_power_net"),
            retention_ground_net=_option(chunk, "retention_ground_net"),
            save_signal=_option(chunk, "save_signal"),
            restore_signal=_option(chunk, "restore_signal"),
            unchecked_options=_present(chunk, "elements", "exclude_elements", "no_retention"),
        ))
