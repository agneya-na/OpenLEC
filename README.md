<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/agneya-na/OpenLEC/main/docs/openlec_logo_dark.svg">
    <img src="https://raw.githubusercontent.com/agneya-na/OpenLEC/main/docs/openlec_logo.png" alt="OpenLEC" width="380">
  </picture>
</h1>

<p align="center">
  <b>Open-source Infrastructure for Low-Power LEC and UPF Verification</b><br>
  <i>A Python-native verification stack on top of Yosys: SAT-based equivalence checking, UPF (IEEE 1801) intent checks, and a pipeline of agents that verifies every optimization step.</i>
</p>

<p align="center">
  <a href="https://github.com/agneya-na/OpenLEC/actions/workflows/ci.yml"><img src="https://github.com/agneya-na/OpenLEC/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/agneya-na/OpenLEC/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.10+-blue.svg" alt="Python"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <a href="https://github.com/python/mypy"><img src="https://img.shields.io/badge/mypy-checked-green" alt="MyPy"></a>
  <a href="https://github.com/agneya-na/OpenLEC/issues"><img src="https://img.shields.io/github/issues/agneya-na/OpenLEC" alt="Issues"></a>
  <a href="https://github.com/agneya-na/OpenLEC/pulls"><img src="https://img.shields.io/badge/PRs-welcome-brightgreen.svg" alt="PRs Welcome"></a>
  <br>
  <a href="https://github.com/agneya-na/OpenLEC/stargazers"><img src="https://img.shields.io/github/stars/agneya-na/OpenLEC?style=social" alt="Stars"></a>
  <a href="https://github.com/agneya-na/OpenLEC/network/members"><img src="https://img.shields.io/github/forks/agneya-na/OpenLEC?style=social" alt="Forks"></a>
</p>

<p align="center"><i>"Open-source EDA is not just about replacing commercial tools, but building transparent verification flows."</i></p>

---

## 🌟 Overview

**OpenLEC** is an open-source EDA infrastructure and verification toolchain focused on **Low-Power Logic Equivalence Checking (LEC)** and **UPF (IEEE 1801) power-aware verification**.

OpenLEC is **Python-first and modular**: each step of the flow is a small agent with a clear input and output, which keeps the data flow transparent and each step testable on its own.

### ✨ Key Features
- **SAT-Based LEC Flow Integration:** Yosys `equiv_*` style flow integration for equivalence checking, with [EQY](https://github.com/YosysHQ/eqy) as a second engine for unbounded, partitioned proofs.
- **Standard-cell netlists and real timing:** Liberty cell models for gate-level LEC, and OpenSTA for slack, critical path and power.
- **IEEE 1801 UPF Support:** Structural parsing, consistency checks of the UPF file, and a check that the netlist really isolates and retains what the UPF asks for.
- **Agent pipeline:** a fixed sequence of Python agents (parse, UPF, LEC, timing, power, optimize, report) with acceptance gates. Decisions follow fixed rules; no AI model ever decides PASS or FAIL.
- **Explained failures:** `--explain` shows where the designs differ and which RTL line is behind it, with a free AI model that runs on your own computer. Yosys checks every suggestion.
- **Python-Native SDK:** Fast prototyping for EDA algorithms and verification flows.
- **Tapeout-Oriented Design:** Built to evolve toward real low-power signoff-style flows.

### 🎉 News
- **[2026-12]** 📦 **OpenLEC v0.2.0**: checks finish on larger designs and name what is not proven, SystemVerilog through slang, a netlist check against the UPF, and installation with one `pip` command.
- **[2026-12]** ⏱️ Added [EQY](https://github.com/YosysHQ/eqy) as a second equivalence engine, Liberty input for standard-cell netlists, and OpenSTA timing and power.
- **[2026-08]** 🚀 Released **OpenLEC v0.1.0** with Python agentic orchestrator and SAT-based LEC flow integration.
- **[2026-07]** 🛡️ Added initial UPF (IEEE 1801) structural parser and isolation checks.

---

## 🧭 Navigation
- [Architecture](#-architecture)
- [Project Structure](#-project-structure)
- [User Guide](#-user-guide)
- [Running OpenLEC](#-running-openlec)
- [Roadmap](#-roadmap)
- [Contribution Guide](#-contribution-guide)

---

## 🏗 Architecture

OpenLEC is designed as an SDK-like infrastructure for building verification flows on top of open-source EDA tools:

- **Infrastructure Layer:** Data models, configuration manager, and external tool interfaces.
- **Agent Layer:** Parsing, equivalence, power-intent, timing, power, optimization, and reporting agents.
- **Engine Layer:** LEC flows (built-in Yosys flow and EQY), UPF parser/checker, Liberty mapping and OpenSTA timing/power, and optimization components.

> **Why Python-first?** It enables rapid prototyping and transparent experimentation compared to legacy-heavy toolchains.

---

## 📂 Project Structure

```text
OpenLEC/
├── .github/workflows/  # ci.yml, release.yml
├── README.md
├── LICENSE
├── pyproject.toml
├── requirements.txt
├── Dockerfile
├── Makefile
├── config/
├── docs/               # ARCHITECTURE.md, UPF_SUPPORT.md, RELEASING.md, quickstart.md
├── openlec/
│   ├── __init__.py
│   ├── cli.py
│   ├── config.py
│   ├── models/
│   ├── engine/
│   ├── agents/
│   └── desktop/        # Tkinter desktop app (openlec-gui / OpenLEC.exe)
├── packaging/          # PyInstaller entry point + requirements for OpenLEC.exe
├── scripts/            # build_windows_exe.ps1
├── examples/
│   ├── cores/          # third-party cores (PicoRV32), each under its own licence
│   ├── designs/        # includes sv/: multi-file SystemVerilog example + file list
│   ├── liberty/        # small demo standard-cell library (not a real process)
│   ├── upf/
│   └── run_demo.py
└── tests/              # pytest suite
```

---

## 📖 User Guide

Before running OpenLEC, set up the runtime environment using one of the methods below.

### Method 1: pip (Recommended)

Needs Python 3.10+. Works on Linux, macOS and Windows, and brings its own Yosys:

```bash
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install "openlec[yosys]"
openlec --version
```

The `yosys` extra installs [YoWASP Yosys](https://yowasp.org/), a Yosys compiled to
WebAssembly. Its first run takes about half a minute to prepare. A Yosys on your `PATH` is
used instead when there is one, and is faster on large designs: `sudo apt-get install yosys`
on Ubuntu/Debian, or the OSS CAD Suite below. On Linux, YoWASP Yosys cannot read designs
stored in `/tmp`.

To work on OpenLEC itself, or to run the examples below:

```bash
git clone https://github.com/agneya-na/OpenLEC.git && cd OpenLEC
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,yosys]"
```

**Optional: EQY** (second equivalence engine). EQY, SymbiYosys and their solvers
come with the [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases):
download the archive for your platform, extract it, and run
`source oss-cad-suite/environment` before `openlec`. It also contains a newer Yosys.

**Optional: OpenSTA** (real timing and power with `--liberty`). OpenSTA is built
from source together with CUDD; these are the steps CI uses on Ubuntu 24.04:

```bash
sudo apt-get install -y cmake g++ make autoconf automake libtool tcl-dev swig \
  bison flex libfl-dev libeigen3-dev zlib1g-dev
git clone https://github.com/cuddorg/cudd.git && cd cudd
touch aclocal.m4 && touch Makefile.in configure config.h.in   # skip autotools re-runs
./configure --prefix="$HOME/cudd" && make -j"$(nproc)" install && cd ..
git clone https://github.com/parallaxsw/OpenSTA.git
cmake -S OpenSTA -B OpenSTA/build -DCMAKE_BUILD_TYPE=Release -DCUDD_DIR="$HOME/cudd"
cmake --build OpenSTA/build -j"$(nproc)"
sudo cp OpenSTA/build/sta /usr/local/bin/   # or pass --sta PATH to openlec
```

### Method 2: Docker

The image has OpenLEC and Ubuntu's Yosys 0.33, but not EQY or OpenSTA. Build it
from the repository, then run `openlec` on files in the current folder:

```bash
git clone https://github.com/agneya-na/OpenLEC.git && cd OpenLEC
docker build -t openlec .
docker run --rm -v "$PWD:/work" openlec examples/designs/counter.v --top counter --reset rst
```

---

## 🚀 Running OpenLEC

### Method 1: Run Demo

```bash
python examples/run_demo.py
```

Expected output: PASS/FAIL-style report with delay/power/area estimates, UPF status, and accepted optimization steps.

### Method 2: Run CLI on Custom Designs

```bash
openlec <rtl_file> \
  --revised <netlist.v> \
  --upf <file.upf> \
  --top <top_module> \
  --iterations 5 \
  --delay-budget 10.0 \
  --power-budget 1000 \
  -v
```

Example: verify a Yosys-synthesized netlist against its RTL:

```bash
yosys -p "read_verilog examples/designs/counter.v; synth -top counter; write_verilog -noattr counter_syn.v"
openlec examples/designs/counter.v --revised counter_syn.v --top counter
```

`<rtl_file>` is the golden design. `--revised` is the design to check against it,
for example a synthesized netlist; without it, the golden file is checked against
itself and only the optimization passes are verified. Both files must use the same
top module name. Gate-level netlists made of Yosys internal cells work as-is; for
netlists built from a standard-cell library, pass its Liberty file with `--liberty`
(see below).

Equivalence engines (`--engine`): `native` is the built-in Yosys flow
(`equiv_*` proof plus a bounded counterexample search). `eqy` runs
[EQY](https://github.com/YosysHQ/eqy), which splits the designs into partitions and
proves each one with SymbiYosys (`abc pdr` by default: an unbounded proof). It finds
bugs deeper than the bounded search and treats X in the golden design as don't-care.
`auto` (the default) runs the built-in flow and, when it is inconclusive and `eqy` is
installed, falls back to EQY. EQY, SBY and their solvers come with the
[OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build); `--eqy PATH` picks
the executable.

Sequential designs: pass the reset with `--reset <port>` (add `--reset-active-low`
for an active-low reset). The counterexample search then starts with unknown
registers, asserts the reset in the first cycle and explores only states reachable
from it, and it also runs after
a successful induction proof, so designs that differ right after reset (for example
in a reset value) are reported NOT equivalent. Without `--reset`, the search starts
from an all-zero state, which some designs cannot be in (for example one-hot state
machines), so a counterexample may then be a false alarm. `--bmc-depth N` sets how many
cycles it explores (default 10; 3 cycles are always searched first).

Larger designs: signals and registers with the same name on both sides split the check
into small proofs. Logic that is equal on both sides is merged first, and what is left is
proven for the whole design or, if that takes too long, signal by signal, `--jobs N` at a
time (default: up to 4). `--part-timeout SECONDS` (default 60, `0` for no limit) limits
each of these proofs and the counterexample search. When something cannot be proven, the
result is `Abort` and the report lists the unproven signals and the golden registers that
have no match in the revised design. State machines that synthesis re-encoded are a common
reason: `synth -nofsm` in Yosys keeps their encoding.

`--iterations` (default 0) runs that many Yosys optimization passes after the check,
each re-verified against the golden design. Each Yosys run is limited to `--timeout`
seconds (default 3600, `0` for no limit). Any of these options can also come from a
YAML file passed with `--config` (see `config/default.yaml`); the command line wins.

`--delay-budget` and `--power-budget` are checked against the measured delay and
power: from OpenSTA when `--liberty` is given (see below), otherwise from heuristic
estimates based on cell counts. Going over a budget prints a `Warning:` line in the
report but never changes PASS/FAIL or the exit code. The budgets still decide which
optimization passes are accepted.

### Standard-cell netlists, timing and power (Liberty + OpenSTA)

`--liberty <file.lib>` (repeatable) gives the standard-cell libraries a gate-level
netlist uses, such as sky130 or gf180:

- **Equivalence:** each cell is read as the logic its Liberty `function`/`ff`
  groups describe, so a netlist from any synthesis tool can be checked against the
  RTL. Cells without a function (clock gates, fillers, macros) are reported as
  unknown modules instead of being guessed.
- **Timing and power:** the design is mapped to the cells of the first library
  (cells already in the netlist are kept as they are) and timed with
  [OpenSTA](https://github.com/parallaxsw/OpenSTA). The report shows the worst
  slack, the critical path, the delay it implies (clock period minus slack), total
  power and cell area.

Without an SDC file, OpenLEC creates one clock on the clock port (`--clock`, or the
first port named `clk`, `clock`, `clk_i`, ...; a virtual clock for combinational
designs) with period `--clock-period` (default: the delay budget) and zero input
and output delays. `--sdc <file>` uses your constraints instead. Power uses a fixed
input toggle rate (`--input-activity`, default 0.1 per clock); simulation activity
(VCD/SAIF) is not read yet. `--sta PATH` picks the OpenSTA executable. If OpenSTA
is not installed, the check still runs and the report warns that delay and power
are heuristic estimates.

```bash
lib=examples/liberty/openlec_demo.lib   # small demo library; use your PDK's .lib
yosys -p "read_liberty -lib $lib; read_verilog examples/designs/counter.v; synth -flatten -top counter; dfflibmap -liberty $lib; abc -liberty $lib; write_verilog -noattr counter_cells.v"
openlec examples/designs/counter.v --revised counter_cells.v --top counter --liberty $lib --reset rst
# Metrics: delay=0.26ns power=2.498uW cells=15 area=42 (OpenSTA: worst slack 9.74ns (met), clock clk @ 10ns, critical path ...)
```

`examples/liberty/openlec_demo.lib` is a small made-up library for tests and
examples, not a real process. OpenSTA is built from source (see its README);
CI builds a pinned version in the `OpenSTA timing` job.

### Checking a netlist against its UPF

With `--upf` and `--revised`, OpenLEC checks that the netlist implements the power intent:
every output of a switched domain must be clamped to the right value when the isolation
signal is active, and every register of a retention domain must be connected to the save and
restore signals. Keep the domain's instances in the netlist (do not flatten them):

```bash
yosys -p "read_verilog examples/designs/power_gated.v; synth -top power_gated; write_verilog -noattr gated_syn.v"
openlec examples/designs/power_gated.v --revised gated_syn.v --top power_gated \
  --upf examples/upf/power_gated.upf --reset rst
# UPF isolation cells: PASS
# UPF retention cells: PASS
```

Rules and limits: [docs/UPF_SUPPORT.md](https://github.com/agneya-na/OpenLEC/blob/main/docs/UPF_SUPPORT.md).

### Explaining a failed check (optional local AI)

`--explain` shows one concrete case in which the designs differ, and searches for the golden
RTL line that the revised design implements differently:

```text
Explanation:
  big differs: golden big = 0, revised = 1, for example with
    a=8'h4e, b=8'h4e
    (other signals 0; the case starts from any state, so it may not be reachable)
  Confirmed by Yosys: the revised design behaves as if the golden line
    t.v:11: assign big = a > b;
  were
    assign big = a >= b;
  With that change all outputs and registers match.
```

OpenLEC first tries other operators, constants and signals on the lines behind the signal. If that
finds nothing within 20 seconds, it asks a language model that runs on your computer, which can
point to a line and suggest other changes. It is free: install [Ollama](https://ollama.com), then

```bash
ollama pull qwen3.5:4b     # once, a few GB
openlec rtl.v --revised netlist.v --top top --reset rst --explain
```

- **The model decides nothing.** PASS/FAIL is fixed before it is asked. Each suggestion is
  made in a temporary copy of the golden design and checked by Yosys, and only one that makes
  the signal match is shown. Your files are never changed. The line starting with
  `AI summary` is the model's own, unchecked explanation and can be wrong.
- **Your RTL stays on your computer.** The lines behind the signal go to Ollama on
  `localhost`. OpenLEC prints a warning if `--ai-url` names another computer or
  `--ai-model` is one of Ollama's cloud models.
- **Without a model:** `--ai-model none`, or no Ollama installed. The case, the lines and the
  simple changes are still there.
- **Limits:** only bugs that equal a change of one line are confirmed; for others the report
  lists the lines to look at. The search ends after about 10 minutes.

### Multi-file and SystemVerilog designs

SystemVerilog is read with Yosys's built-in `read_verilog -sv`, which covers only part of
the language (for example, it does not support interfaces). When it cannot read a design,
OpenLEC uses [slang](https://github.com/povik/sv-elab), which covers nearly all
synthesizable SystemVerilog, if your Yosys has it. The
[OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases) does; Ubuntu's
`yosys` package does not. `--frontend slang` always uses slang, and `--frontend yosys`
never does. A side without SystemVerilog files, such as a netlist, is always read with the
built-in reader. slang cannot read file paths that contain a space.

Each side can be several files, given directly or through simulator-style file lists:

```bash
# Several golden files, an include directory and a macro
openlec rtl/pkg.sv rtl/core.sv rtl/top.sv -I include -D WIDTH=32 --top top

# File lists for both sides
openlec -F rtl/golden.f --revised-F syn/revised.f --top top
```

| Option | Applies to | Meaning |
|---|---|---|
| `rtl_file ...` | golden | One or more golden files |
| `-f LIST` / `-F LIST` | golden | File list; `-f` resolves relative paths from the current directory, `-F` from the list's own folder |
| `--revised FILE` (repeatable) | revised | Revised file(s) |
| `--revised-f LIST` / `--revised-F LIST` | revised | Revised file list (same path rules) |
| `-I DIR` | both | `` `include `` search directory |
| `-D NAME[=VALUE]` | both | Macro definition; overrides the same macro from a file list |
| `--frontend NAME` | both | SystemVerilog reader: `auto` (default), `yosys` or `slang` |
| `--sv` | both | Read every file as SystemVerilog (`.sv`/`.svh` files always are) |

File lists support one file per token, `//` and `#` comments, `+incdir+DIR`,
`+define+NAME=VALUE`, `-I`, `-D`, `-v FILE`, nested `-f`/`-F` lists and `$VAR`
environment variables. Other options (`-y`, `+libext+`, ...) are skipped with a warning.
Macros defined while reading the golden design never leak into the revised design.

Yosys cannot take an include directory containing a space; OpenLEC then uses the
path relative to the current folder, and reports an error if that still has a space.

Example: a SystemVerilog design split across files with a shared include:

```bash
openlec -F examples/designs/sv/accum_top.f --top accum_top
```

### Example: a real CPU core

[`examples/cores/`](examples/cores/README.md) has the PicoRV32 RISC-V core and its UART
(third-party code, ISC licence). OpenLEC proves the whole core equivalent to its gate-level
netlist, 1791 compare points in about a minute:

```bash
yosys -p "read_verilog examples/cores/picorv32/picorv32.v; hierarchy -check -top picorv32; script examples/cores/synth_keep_names.ys; write_verilog -noattr picorv32_syn.v"
openlec examples/cores/picorv32/picorv32.v --revised picorv32_syn.v --top picorv32 --reset resetn --reset-active-low
```

The netlist comes from a script that keeps register names and widths. A netlist from plain
`synth` is not fully proven yet; see the
[limits](examples/cores/README.md#known-limit-netlists-from-plain-synth).

### Method 3: Desktop app (Windows `OpenLEC.exe`)

OpenLEC also has a desktop window: add golden and revised files or `.f` file lists,
set the top module (or click **Detect**), include directories, defines, UPF and budgets,
then click **Run verification** (or press F5). **Cancel** (or Esc) stops a run and kills
Yosys. Results show a PASS/FAIL verdict, the UPF checks, metrics, optimization steps, the counterexample and the full report, which
you can save. The last-used inputs are remembered.

- From a Python install: `openlec-gui` (or `python -m openlec.desktop`).
- As a single Windows executable: build `dist\OpenLEC.exe` (about 20 MB, Python included):

  ```powershell
  .\.venv\Scripts\Activate.ps1
  .\scripts\build_windows_exe.ps1
  ```

  CI also builds it on every push and pull request (`OpenLEC-windows` artifact).

The app does not include Yosys. Install it separately, for example the
[OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases) for Windows
extracted to `%USERPROFILE%\oss-cad-suite`. The app finds Yosys there or on `PATH`
automatically, or you can pick `yosys.exe` under **Yosys**.
`OpenLEC.exe --run-last` reopens the app and re-runs the last check.

---

## 🗺 Roadmap

- Expand UPF command coverage beyond structural subset.
- Read simulation activity (VCD/SAIF) for power.
- Add multi-file netlist partitioning and distributed checks.
- Improve reporting outputs (HTML/PDF).
- Agentic AI layer: failures are explained with a local open-source model today
  (`--explain`). Planned: agents that plan the verification flow and propose
  optimizations that the LEC, timing and power gates then verify.

---

## 🤝 Contribution Guide

OpenLEC is maintained by the project owner and sole maintainer: `agneya-na`.

If you would like to propose a change, please open an issue first describing the intended change and link any relevant designs or testcases. The maintainer must approve any non-trivial changes before a pull request is created.

Preferred workflow for small fixes:
1. Fork the repository.
2. Create a branch named `fix/your-short-description`.
3. Run tests and linters (see coding style below).
4. Open a Pull Request against `main` with a clear description and any test results.

For larger changes or new features, open an issue first and wait for the maintainer's guidance.

Coding style and quality checks:
- Formatting and linting: `ruff` (project style).
- Type checks: `mypy`.
- Tests: pytest (see `tests/`).

---

## 📖 Future contributions

This repository is primarily maintained by `agneya-na`. Contributions are welcome as described above but will be reviewed and merged at the maintainer's discretion. If you require that your contribution be merged under a different authoring policy, mention it in the issue and discuss it with the maintainer prior to submission.

---

## 📚 Citation

If you use OpenLEC in research or tapeout flows, please cite:

```bibtex
@software{openlec2026,
  title={OpenLEC: Open-source Infrastructure for Low-Power LEC and UPF Verification},
  author={OpenLEC Contributors},
  year={2026},
  publisher={GitHub},
  url={https://github.com/agneya-na/OpenLEC}
}
```

---

## 💬 Discussion

- Open an issue in this repository.
- Community channels can be linked here when published.

---

## 📜 License

MIT License

---

## 🙏 Acknowledgement

OpenLEC builds on the open-source EDA and Python ecosystems. Reuse is encouraged under the MIT license.
