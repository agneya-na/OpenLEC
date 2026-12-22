# Example cores

Real open-source designs to run OpenLEC on. They are third-party code: each folder keeps
its author's copyright notice and licence, which apply to those files instead of
OpenLEC's MIT licence.

| Design | Top module | Source | Licence |
|---|---|---|---|
| PicoRV32, a RISC-V CPU core | `picorv32` | [YosysHQ/picorv32](https://github.com/YosysHQ/picorv32), `picorv32.v` | [ISC](picorv32/COPYING), © Claire Xenia Wolf |
| PicoSoC UART | `simpleuart` | same project, `picosoc/simpleuart.v` | [ISC](picorv32/COPYING), © Claire Xenia Wolf |

The files are unmodified copies.

## Check a netlist against the RTL

Run from the repository root. The UART takes a few seconds, the CPU about a minute:

```bash
rtl=examples/cores/picorv32/picosoc/simpleuart.v; top=simpleuart
# or: rtl=examples/cores/picorv32/picorv32.v; top=picorv32

yosys -p "read_verilog $rtl; hierarchy -check -top $top; script examples/cores/synth_keep_names.ys; write_verilog -noattr ${top}_syn.v"
openlec $rtl --revised ${top}_syn.v --top $top --reset resetn --reset-active-low
```

| Design | Result with Yosys 0.33 |
|---|---|
| `simpleuart` | Equivalent, all 142 compare points proven |
| `picorv32` (default parameters) | Equivalent, all 1791 compare points proven |

## Known limit: netlists from plain `synth`

[`synth_keep_names.ys`](synth_keep_names.ys) keeps every register's name and width. Yosys's
usual `synth` also removes register bits that never change, and OpenLEC cannot pair the
narrowed registers yet. With `synth -nofsm` the result is `Abort` (inconclusive, not a
mismatch): 1 of 133 points stays unproven for `simpleuart` and 180 of 1781 for `picorv32`.
