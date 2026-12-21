# UPF (IEEE 1801) Support Matrix

OpenLEC parses and checks a **structural subset** of IEEE 1801 (UPF 1.0 /
1801-2009 / 1801-2013). The parser is order-independent, strips `#` comments and
backslash line continuations, and accepts brace lists (`-elements {a b}`), which
may span lines. Commands end at a newline or `;` outside braces.

Commands outside the table below are skipped, listed in
`UPFIntent.unsupported_commands`, logged, and shown as a `Warning:` line in the
report, so you can see how much of a UPF file was understood. Their options are
never read as options of another command.

## Supported commands

| Command | Parsed options | Notes |
|---|---|---|
| `set_design_top` | `<name>` | sets `UPFIntent.design_top` |
| `create_power_domain` | `-elements {…}`, `-include_scope` | multiple domains supported |
| `create_supply_net` | `-domain` | nets without domain allowed |
| `set_isolation` | `-domain`, `-applies_to` (`inputs`/`outputs`/`both`), `-clamp_value` (`0`/`1`/`any`/`Z`/`latch`/literal), `-isolation_signal`, `-isolation_sense` (`high`/`low`), `-location` (`self`/`parent`/`fanout`/`automatic`/`other`), `-elements`, `-exclude_elements`, `-no_isolation` | any option order; an invalid value raises `UPFParseError` and halts the flow |
| `set_isolation_control` | `-domain`, `-isolation_signal`, `-isolation_sense`, `-location` | fills in the `set_isolation` strategy of the same name |
| `set_retention` | `-domain`, `-retention_power_net`, `-retention_ground_net`, `-save_signal`, `-restore_signal` | any option order |
| `set_retention_control` | `-domain`, `-save_signal`, `-restore_signal` | fills in the `set_retention` strategy of the same name |

## Structural rule checks (`UPFChecker`)

These rules check the UPF file for consistency. They do not inspect a netlist;
the netlist checks below do.

| Rule | Severity | Meaning |
|---|---|---|
| `ISO_MISSING` | **halt** | a power domain with elements has no `set_isolation` strategy |
| `ISO_NOT_IMPLEMENTED` | **halt** | only for library users who pass their own data to `UPFChecker(netlist_ast=...)`; the CLI uses the netlist checks below |
| `RET_CONTROL` | **fail** | retention strategy missing save/restore control signals |
| `RET_DOMAIN` | **fail** | retention strategy references an unknown power domain |
| `SUPPLY_CLASH` | **fail** | an isolation control signal collides with a supply net name |

`run_all_checks()` returns one `UPFCheckResult` per family:
`isolation`, `retention`, `supply`.

## Netlist checks (`NetlistPowerChecker`)

With `--upf` and a revised design (`--revised`), OpenLEC also checks that the
netlist implements the UPF. A violation fails the run; LEC still runs.

| Rule | Meaning |
|---|---|
| `ISO_LEAK` | with the isolation signals active and the domain off, a port of the domain is not clamped: its corrupted value reaches a register, another block or an output |
| `ISO_CLAMP` | the port is clamped, but not to `-clamp_value` (0, 1 and binary literals are compared) |
| `ISO_SIGNAL` | the isolation signal is not in the netlist, or is driven from inside the domain |
| `RET_REGISTER` | a register of the domain is not connected to the save and restore signals, on its library cell or through a shadow register |
| `RET_SIGNAL` | the save or restore signal is not in the netlist |

The checks evaluate the logic, so library isolation cells, generic gates and
isolation written in RTL all count. Pass library files with `--liberty`.

What they need, and what they do not cover:

* The instances named in `create_power_domain -elements` must still exist: do
  not flatten them in synthesis. A domain that cannot be checked is reported as
  a `Warning:` line and does not fail the run.
* `ISO_LEAK` also applies to a port that only feeds another switched domain.
* The retention check finds registers without retention. It does not prove that
  the right value is saved and restored, or that the supplies are connected.
* Strategies with `-source`, `-sink` or `-diff_supply_only`, and retention with
  `-elements`, are reported as not checked.
* LEC compares the designs as they are. If only the netlist has isolation, the
  extra control ports and gates make it differ from the RTL.

## Examples

See `examples/upf/power_gated.upf` with `examples/designs/power_gated.v`
(isolation and retention that the netlist checks accept),
`examples/upf/counter.upf` (minimal) and `examples/upf/mac_unit.upf`
(switchable domain with isolation + retention).

## Not yet supported (roadmap)

* `create_power_switch`, `add_power_state`, `create_pst` (power state tables)
* `set_level_shifter`, `set_repeater`
* `map_retention_cell`, `map_isolation_cell`
* supply sets (`create_supply_set`), `-diff_supply_only`
* `set_power_state` transitions and simstate/standby semantics
* UPF 1801-2015/2018 refinement constructs

These map to the roadmap item "Expand UPF command coverage". OpenSTA timing and power with Liberty
files are available (`--liberty`); simulation activity (VCD/SAIF) is not yet.

## Conformal cross-reference

| OpenLEC | Conformal |
|---|---|
| `UPFParser` | `READ POWER INTENT` |
| `UPFChecker.check_isolation_clamps` | `CHECK LOWPOWER CELLS` (isolation) |
| `UPFChecker.check_retention_registers` | `ADD RETENTION_REGISTER MAPPING` + `CHECK LOWPOWER CELLS` |
| `UPFChecker.check_supply_network` | `COMPARE POWER GRID` (light structural subset) |
| `NetlistPowerChecker` | `CHECK LOWPOWER CELLS` on the netlist (isolation, retention) |
| `run_all_checks` summary | `REPORT LOWPOWER VERIFICATION` |