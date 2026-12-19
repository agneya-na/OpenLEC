"""OpenLEC desktop app: pick designs, run the verification flow, read the results.

Start it with `openlec-gui`, `python -m openlec.desktop`, or the OpenLEC.exe
built by scripts/build_windows_exe.ps1. Runs happen on a worker thread so the
window stays responsive; results come back through a queue polled with after().
"""
from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import tkinter as tk
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from openlec import __version__
from openlec.desktop.model import (
    DesignInputs,
    InputError,
    RunCancelled,
    RunRequest,
    RunResult,
    find_yosys,
    guess_top,
    load_settings,
    run_request,
    save_settings,
    yosys_version,
)
from openlec.engine.design_source import parse_filelist
from openlec.models.optimization_step import StepVerdict

HDL_TYPES = [("HDL files", "*.v *.sv *.vh *.svh"), ("All files", "*.*")]
LIST_TYPES = [("File lists", "*.f *.vc *.lst"), ("All files", "*.*")]
UPF_TYPES = [("UPF files", "*.upf"), ("All files", "*.*")]
EXE_TYPES = [("Yosys", "yosys.exe yosys"), ("All files", "*.*")]
PASS_COLOR, FAIL_COLOR, IDLE_COLOR = "#1b7f3b", "#b3261e", "#5f6368"
LIST_PREFIX = "[list] "


class DesignPanel(ttk.LabelFrame):
    """A list of HDL files and file lists for one side of the comparison."""

    def __init__(self, master: tk.Misc, title: str, hint: str) -> None:
        super().__init__(master, text=title, padding=6)
        ttk.Label(self, text=hint, foreground=IDLE_COLOR).grid(row=0, column=0, columnspan=4,
                                                               sticky="w")
        self.listbox = tk.Listbox(self, height=4, selectmode=tk.EXTENDED, activestyle="none")
        self.listbox.grid(row=1, column=0, columnspan=4, sticky="nsew", pady=(2, 4))
        for col, (label, cmd) in enumerate((
            ("Add files…", self.add_files), ("Add file list…", self.add_filelist),
            ("Remove", self.remove_selected), ("Clear", self.clear),
        )):
            ttk.Button(self, text=label, command=cmd).grid(row=2, column=col, sticky="ew", padx=1)
        self.columnconfigure(tuple(range(4)), weight=1)
        self.rowconfigure(1, weight=1)

    def add_files(self) -> None:
        for name in filedialog.askopenfilenames(parent=self, title="Add HDL files",
                                                filetypes=HDL_TYPES):
            self.listbox.insert(tk.END, name)

    def add_filelist(self) -> None:
        name = filedialog.askopenfilename(parent=self, title="Add a file list (.f)",
                                          filetypes=LIST_TYPES)
        if name:
            self.listbox.insert(tk.END, LIST_PREFIX + name)

    def remove_selected(self) -> None:
        for index in reversed(self.listbox.curselection()):
            self.listbox.delete(index)

    def clear(self) -> None:
        self.listbox.delete(0, tk.END)

    def get(self) -> DesignInputs:
        items = list(self.listbox.get(0, tk.END))
        return DesignInputs(
            files=[i for i in items if not i.startswith(LIST_PREFIX)],
            filelists=[i[len(LIST_PREFIX):] for i in items if i.startswith(LIST_PREFIX)],
        )

    def set(self, inputs: DesignInputs) -> None:
        self.clear()
        for f in inputs.files:
            self.listbox.insert(tk.END, f)
        for f in inputs.filelists:
            self.listbox.insert(tk.END, LIST_PREFIX + f)

    def all_hdl_files(self) -> list[Path]:
        """Direct files plus the files named in file lists (for top-module detection)."""
        inputs = self.get()
        paths = [Path(f) for f in inputs.files]
        for lst in inputs.filelists:
            try:
                paths += parse_filelist(lst, relative_to_list=True).files
            except ValueError:
                pass
        return paths


class OpenLECApp:
    def __init__(
        self,
        root: tk.Tk | tk.Toplevel,
        run: Callable[[RunRequest], RunResult] | None = None,
    ) -> None:
        self.root = root
        # Set by Cancel; the default run passes it to Yosys, which is then killed.
        self._cancel = threading.Event()
        self._run = run or (lambda req: run_request(req, cancel=self._cancel))
        self._results: queue.Queue[tuple[str, object]] = queue.Queue()
        self.running = False
        self.last_result: RunResult | None = None

        root.title(f"OpenLEC {__version__}")
        root.geometry("1180x760")
        root.minsize(980, 620)
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Verdict.TLabel", font=("Segoe UI", 20, "bold"))
        style.configure("Run.TButton", font=("Segoe UI", 11, "bold"), padding=8)

        paned = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        paned.add(self._build_inputs(paned), weight=2)
        paned.add(self._build_results(paned), weight=3)

        for key in ("<F5>", "<Control-Return>"):
            root.bind(key, lambda _event: self.start_run())
        root.bind("<Escape>", lambda _event: self.cancel_run())
        self.status = tk.StringVar(value="Ready.")
        ttk.Label(root, textvariable=self.status, anchor="w", padding=(10, 2)).pack(fill=tk.X)
        self.apply_request(load_settings())
        if not self.yosys_var.get():
            self.detect_yosys(quiet=True)

    # ------------------------------------------------------------ layout
    def _build_inputs(self, master: tk.Misc) -> ttk.Frame:
        frame = ttk.Frame(master, padding=4)
        frame.columnconfigure(0, weight=1)
        self.golden = DesignPanel(frame, "Golden design",
                                  "Reference RTL: HDL files and/or .f file lists")
        self.golden.grid(row=0, column=0, sticky="nsew")
        self.revised = DesignPanel(frame, "Revised design (optional)",
                                   "e.g. a synthesized netlist; empty = golden vs itself")
        self.revised.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        frame.rowconfigure((0, 1), weight=1)

        opts = ttk.LabelFrame(frame, text="Options", padding=6)
        opts.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        opts.columnconfigure(1, weight=1)
        self.top_var = tk.StringVar()
        self.defines_var = tk.StringVar()
        self.upf_var = tk.StringVar()
        self.sv_var = tk.BooleanVar()
        self.iter_var = tk.IntVar(value=0)
        self.delay_var = tk.StringVar(value="10.0")
        self.power_var = tk.StringVar(value="1000.0")
        self.yosys_var = tk.StringVar()

        def row(r: int, label: str, widget: tk.Widget, button: ttk.Button | None = None) -> None:
            ttk.Label(opts, text=label).grid(row=r, column=0, sticky="w", padx=(0, 6), pady=2)
            widget.grid(row=r, column=1, sticky="ew", pady=2)
            if button is not None:
                button.grid(row=r, column=2, sticky="ew", padx=(4, 0), pady=2)

        row(0, "Top module", ttk.Entry(opts, textvariable=self.top_var),
            ttk.Button(opts, text="Detect", command=self.detect_top))
        self.incdirs = tk.Listbox(opts, height=2, activestyle="none")
        inc_buttons = ttk.Frame(opts)
        ttk.Button(inc_buttons, text="Add…", command=self.add_include_dir).pack(fill=tk.X)
        ttk.Button(inc_buttons, text="Remove", command=self.remove_include_dir).pack(fill=tk.X)
        ttk.Label(opts, text="Include dirs").grid(row=1, column=0, sticky="nw", pady=2)
        self.incdirs.grid(row=1, column=1, sticky="ew", pady=2)
        inc_buttons.grid(row=1, column=2, sticky="new", padx=(4, 0), pady=2)
        row(2, "Defines", ttk.Entry(opts, textvariable=self.defines_var))
        ttk.Checkbutton(opts, text="Read all files as SystemVerilog (.sv/.svh always are)",
                        variable=self.sv_var).grid(row=3, column=1, sticky="w", pady=2)
        row(4, "UPF file", ttk.Entry(opts, textvariable=self.upf_var),
            ttk.Button(opts, text="Browse…", command=self.browse_upf))
        budgets = ttk.Frame(opts)
        ttk.Spinbox(budgets, from_=0, to=5, width=4, textvariable=self.iter_var).pack(side=tk.LEFT)
        ttk.Label(budgets, text="  Delay budget (ns)").pack(side=tk.LEFT)
        ttk.Entry(budgets, width=8, textvariable=self.delay_var).pack(side=tk.LEFT, padx=4)
        ttk.Label(budgets, text="Power budget (uW)").pack(side=tk.LEFT)
        ttk.Entry(budgets, width=8, textvariable=self.power_var).pack(side=tk.LEFT, padx=4)
        row(5, "Optimization passes", budgets)
        row(6, "Yosys", ttk.Entry(opts, textvariable=self.yosys_var),
            ttk.Button(opts, text="Browse…", command=self.browse_yosys))
        self.yosys_info = tk.StringVar(value="")
        ttk.Label(opts, textvariable=self.yosys_info, foreground=IDLE_COLOR).grid(
            row=7, column=1, sticky="w")
        ttk.Button(opts, text="Detect", command=self.detect_yosys).grid(
            row=7, column=2, sticky="ew", padx=(4, 0))

        run_bar = ttk.Frame(frame)
        run_bar.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.run_button = ttk.Button(run_bar, text="▶  Run verification (F5)",
                                     style="Run.TButton", command=self.start_run)
        self.run_button.pack(side=tk.LEFT)
        self.cancel_button = ttk.Button(run_bar, text="Cancel (Esc)", command=self.cancel_run)
        self.cancel_button.state(["disabled"])
        self.cancel_button.pack(side=tk.LEFT, padx=(6, 0))
        self.progress = ttk.Progressbar(run_bar, mode="determinate", length=180, value=0)
        self.progress.pack(side=tk.LEFT, padx=10)
        return frame

    def _build_results(self, master: tk.Misc) -> ttk.Frame:
        frame = ttk.Frame(master, padding=4)
        head = ttk.Frame(frame)
        head.pack(fill=tk.X)
        self.verdict = ttk.Label(head, text="No run yet", style="Verdict.TLabel",
                                 foreground=IDLE_COLOR)
        self.verdict.pack(side=tk.LEFT)
        ttk.Button(head, text="Save report…", command=self.save_report).pack(side=tk.RIGHT)
        self.summary = ttk.Label(frame, text="Choose a golden design and a top module, then Run.",
                                 wraplength=620, justify=tk.LEFT)
        self.summary.pack(fill=tk.X, pady=(2, 6))
        # Wrap the summary to the panel's current width instead of a fixed width.
        self.summary.bind("<Configure>",
                          lambda e: self.summary.configure(wraplength=max(200, e.width - 8)))

        tabs = ttk.Notebook(frame)
        tabs.pack(fill=tk.BOTH, expand=True)
        self.tabs = tabs
        overview = ttk.Frame(tabs, padding=6)
        tabs.add(overview, text="Overview")
        self.checks = ttk.Treeview(overview, columns=("result", "details"), height=9)
        self.checks.heading("#0", text="Check")
        self.checks.heading("result", text="Result")
        self.checks.heading("details", text="Details")
        self.checks.column("#0", width=150, stretch=False)
        self.checks.column("result", width=110, stretch=False)
        self.checks.column("details", width=420)
        self.checks.tag_configure("pass", foreground=PASS_COLOR)
        self.checks.tag_configure("fail", foreground=FAIL_COLOR)
        self.checks.pack(fill=tk.BOTH, expand=True)

        steps = ttk.Frame(tabs, padding=6)
        tabs.add(steps, text="Optimization")
        self.steps = ttk.Treeview(steps, columns=("pass", "verdict", "detail"), show="headings")
        for col, text, width in (("pass", "Pass", 120), ("verdict", "Verdict", 90),
                                 ("detail", "Metrics / reason", 420)):
            self.steps.heading(col, text=text)
            self.steps.column(col, width=width, stretch=col == "detail")
        self.steps.tag_configure("pass", foreground=PASS_COLOR)
        self.steps.tag_configure("fail", foreground=FAIL_COLOR)
        self.steps.pack(fill=tk.BOTH, expand=True)

        self.cex = self._text_tab(tabs, "Counterexample")
        self.report_text = self._text_tab(tabs, "Report")
        self.log_text = self._text_tab(tabs, "Log")
        return frame

    @staticmethod
    def _text_tab(tabs: ttk.Notebook, title: str) -> tk.Text:
        frame = ttk.Frame(tabs, padding=6)
        tabs.add(frame, text=title)
        text = tk.Text(frame, wrap=tk.NONE, font=("Consolas", 9), height=10)
        yscroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=text.yview)
        xscroll = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=text.xview)
        text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set, state=tk.DISABLED)
        text.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        return text

    # ------------------------------------------------------------ input actions
    def detect_top(self) -> None:
        top = guess_top(self.golden.all_hdl_files())
        if top:
            self.top_var.set(top)
            self.status.set(f"Top module detected: {top}")
        else:
            self.status.set("Could not detect a single top module; please type it in.")

    def add_include_dir(self) -> None:
        name = filedialog.askdirectory(parent=self.root, title="Add include directory")
        if name:
            self.incdirs.insert(tk.END, name)

    def remove_include_dir(self) -> None:
        for index in reversed(self.incdirs.curselection()):
            self.incdirs.delete(index)

    def browse_upf(self) -> None:
        name = filedialog.askopenfilename(parent=self.root, title="UPF file", filetypes=UPF_TYPES)
        if name:
            self.upf_var.set(name)

    def browse_yosys(self) -> None:
        name = filedialog.askopenfilename(parent=self.root, title="Yosys executable",
                                          filetypes=EXE_TYPES)
        if name:
            self.yosys_var.set(name)
            self.check_yosys()

    def detect_yosys(self, quiet: bool = False) -> None:
        found = find_yosys()
        if found:
            self.yosys_var.set(str(found))
            self.check_yosys()
        else:
            self.yosys_info.set("Yosys not found: install OSS CAD Suite or Browse to yosys.exe")
            if not quiet:
                self.status.set("Yosys not found.")

    def check_yosys(self) -> None:
        try:
            self.yosys_info.set(yosys_version(Path(self.yosys_var.get())))
        except InputError as exc:
            self.yosys_info.set(str(exc))

    # ------------------------------------------------------------ request <-> widgets
    def collect_request(self) -> RunRequest:
        try:
            delay = float(self.delay_var.get())
            power = float(self.power_var.get())
            iterations = int(self.iter_var.get())
        except (ValueError, tk.TclError):
            raise InputError("Budgets must be numbers and passes a whole number.") from None
        return RunRequest(
            golden=self.golden.get(), revised=self.revised.get(),
            top_module=self.top_var.get().strip(),
            include_dirs=list(self.incdirs.get(0, tk.END)),
            defines=self.defines_var.get(), sv=self.sv_var.get(), upf_file=self.upf_var.get(),
            iterations=iterations, delay_budget_ns=delay, power_budget_uw=power,
            yosys_path=self.yosys_var.get(),
        )

    def apply_request(self, req: RunRequest) -> None:
        self.golden.set(req.golden)
        self.revised.set(req.revised)
        self.top_var.set(req.top_module)
        self.incdirs.delete(0, tk.END)
        for d in req.include_dirs:
            self.incdirs.insert(tk.END, d)
        self.defines_var.set(req.defines)
        self.sv_var.set(req.sv)
        self.upf_var.set(req.upf_file)
        self.iter_var.set(req.iterations)
        self.delay_var.set(str(req.delay_budget_ns))
        self.power_var.set(str(req.power_budget_uw))
        self.yosys_var.set(req.yosys_path)
        if req.yosys_path:
            self.check_yosys()

    # ------------------------------------------------------------ running
    def start_run(self) -> None:
        if self.running:
            return
        try:
            req = self.collect_request()
        except InputError as exc:
            messagebox.showerror("OpenLEC", str(exc), parent=self.root)
            return
        save_settings(req)
        self.running = True
        self._cancel.clear()
        self.run_button.state(["disabled"])
        self.cancel_button.state(["!disabled"])
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.verdict.configure(text="Running…", foreground=IDLE_COLOR)
        self.status.set("Running Yosys: parsing, UPF checks, equivalence, optimization…")
        threading.Thread(target=self._worker, args=(req,), daemon=True).start()
        self.root.after(100, self._poll)

    def cancel_run(self) -> None:
        if not self.running or self._cancel.is_set():
            return
        self._cancel.set()
        self.cancel_button.state(["disabled"])
        self.status.set("Cancelling: stopping Yosys…")

    def _worker(self, req: RunRequest) -> None:
        try:
            result = self._run(req)
            if self._cancel.is_set():
                raise RunCancelled("Run cancelled.")
            self._results.put(("ok", result))
        except RunCancelled as exc:
            self._results.put(("cancelled", str(exc)))
        except InputError as exc:
            self._results.put(("input", str(exc)))
        except Exception as exc:  # noqa: BLE001 - show any crash instead of hanging
            self._results.put(("crash", f"{type(exc).__name__}: {exc}"))

    def _poll(self) -> None:
        try:
            kind, payload = self._results.get_nowait()
        except queue.Empty:
            self.root.after(100, self._poll)
            return
        self.running = False
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.run_button.state(["!disabled"])
        self.cancel_button.state(["disabled"])
        if kind == "ok":
            assert isinstance(payload, RunResult)
            self.show_result(payload)
        elif kind == "cancelled":
            self.verdict.configure(text="Cancelled", foreground=IDLE_COLOR)
            self.summary.configure(text="The run was cancelled; no result.")
            self.status.set("Cancelled. Ready.")
        else:
            self.verdict.configure(text="Not run", foreground=FAIL_COLOR)
            self.summary.configure(text=str(payload))
            self.status.set("Fix the input and run again.")
            messagebox.showerror("OpenLEC", str(payload), parent=self.root)

    # ------------------------------------------------------------ results
    def show_result(self, result: RunResult) -> None:
        self.last_result = result
        report = result.report
        self.verdict.configure(text="PASS" if report.passed else "FAIL",
                               foreground=PASS_COLOR if report.passed else FAIL_COLOR)
        self.summary.configure(text=report.summary)

        self.checks.delete(*self.checks.get_children())
        lec = report.lec_result

        def add(name: str, ok: bool | None, result_text: str, details: str) -> None:
            tags = () if ok is None else ("pass" if ok else "fail",)
            self.checks.insert("", tk.END, text=name, values=(result_text, details), tags=tags)

        add("Golden", None, "", report.golden_file)
        add("Revised", None, "", report.revised_file)
        if lec is not None:
            add("Equivalence", lec.verdict.value == "Equivalent", lec.verdict.value, lec.message)
        else:
            add("Equivalence", False, "Not run", "")
        for family, check in report.upf_checks.items():
            add(f"UPF {family}", check.passed, "PASS" if check.passed else "FAIL",
                "; ".join(check.violations) or ", ".join(check.checked_rules))
        if report.metrics is not None:
            m = report.metrics
            add("Metrics", None, "", f"delay {m.delay_ns} ns, power {m.power_uw} uW, "
                                     f"{m.area_cells} cells (estimates)")
        for warning in [*report.warnings, *result.warnings]:
            add("Warning", False, "", warning)

        self.steps.delete(*self.steps.get_children())
        for step in report.steps:
            ok = step.verdict is StepVerdict.ACCEPT
            if ok and step.metrics is not None:
                detail = (f"delay {step.metrics.delay_ns} ns, power {step.metrics.power_uw} uW, "
                          f"{step.metrics.area_cells} cells")
            else:
                detail = step.reject_reason
            self.steps.insert("", tk.END, values=(step.pass_name, "ACCEPT" if ok else "REJECT",
                                                  detail), tags=("pass" if ok else "fail",))

        cex = lec.counterexample if lec is not None else ""
        self._set_text(self.cex, cex or "No counterexample (none was needed or found).")
        self._set_text(self.report_text, report.to_text())
        self._set_text(self.log_text, result.log or "(no log output)")
        if cex:
            self.tabs.select(2)
        self.status.set(f"Done. Yosys: {result.yosys}")

    @staticmethod
    def _set_text(widget: tk.Text, text: str) -> None:
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", text)
        widget.configure(state=tk.DISABLED)

    def save_report(self) -> None:
        if self.last_result is None:
            messagebox.showinfo("OpenLEC", "Run a verification first.", parent=self.root)
            return
        name = filedialog.asksaveasfilename(parent=self.root, title="Save report",
                                            defaultextension=".txt",
                                            filetypes=[("Text report", "*.txt")])
        if name:
            Path(name).write_text(self.last_result.report.to_text() + "\n", encoding="utf-8")
            self.status.set(f"Report saved to {name}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openlec-gui", description="OpenLEC desktop app")
    parser.add_argument("--smoke-test", action="store_true",
                        help="Open the window, then close it straight away (used by CI)")
    parser.add_argument("--run-last", action="store_true",
                        help="Start a run with the last-used settings as soon as the window opens")
    args = parser.parse_args(argv)
    # A windowed .exe has no console: give stray prints somewhere to go.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115
    root = tk.Tk()
    app = OpenLECApp(root)
    if args.run_last:
        root.after(300, app.start_run)
    if args.smoke_test:
        root.update()
        root.destroy()
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
