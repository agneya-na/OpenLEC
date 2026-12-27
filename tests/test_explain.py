"""``--explain``: evidence, edits of the golden design, and the optional local model."""
from __future__ import annotations

import json
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from openlec import cli
from openlec.engine.difference import SourceLine
from openlec.engine.ollama import OllamaClient, OllamaError
from openlec.engine.rtl_edits import constant_edits, operator_edits, signal_edits, suggested_edit

requires_yosys = pytest.mark.skipif(shutil.which("yosys") is None, reason="Yosys not installed")

GOLDEN = """\
module alu(input clk, input rst, input [1:0] op, input [3:0] a, b,
           output reg [3:0] r, output big);
    wire [3:0] sum = a + b;
    reg [3:0] n;
    always @(*)
        case (op)
            2'd0: n = sum;
            2'd1: n = a ^ b;
            default: n = r;
        endcase
    always @(posedge clk) r <= rst ? 4'd0 : n;
    assign big = a > b;
endmodule
"""


# ---------------------------------------------------------------- edits
def _line(text):
    return SourceLine(Path("t.v"), 1, text)


def _codes(edits):
    return [edit.code for edit in edits]


def test_operator_edits_leave_the_assignment_and_ranges_alone():
    assert _codes(operator_edits(_line("q <= a < b[3:0];"))) == [
        "q <= a <= b[3:0];", "q <= a > b[3:0];", "q <= a >= b[3:0];",
    ]
    assert _codes(operator_edits(_line("assign y = a[i +: 4];"))) == [
        "assign y = ~a[i +: 4];",
    ]


def test_constant_edits_use_the_value_of_the_revised_design():
    assert _codes(constant_edits(_line("r <= 4'd0;"), "4'h1")) == ["r <= 4'h1;"]
    assert _codes(constant_edits(_line("r <= 4'd0;"), "4'b000x")) == []


@pytest.mark.parametrize("code", [
    "assign y = a; initial $system(\"rm x\");",
    "assign y = $fopen(a);",
    "`include \"/etc/passwd\"",
    "assign y = `SECRET;",
    "assign y = a;\nassign z = b;",
    "assign  y = a & b;",  # nothing changed
])
def test_unusable_model_edits_are_rejected(code):
    assert suggested_edit(_line("assign y = a & b;"), code) is None


def test_model_may_give_only_the_right_hand_side():
    edit = suggested_edit(_line("assign y = a & b;"), "a | b")

    assert edit is not None
    assert edit.code == "assign y = a | b;"


def test_model_may_leave_out_the_case_label():
    edit = suggested_edit(_line("2'd1: n = a & b;"), "n = a + 1;")

    assert edit is not None
    assert edit.code == "2'd1: n = a + 1;"


def test_signal_edits_keep_the_width():
    values = {"a": "4'h1", "b": "4'h0", "en": "1", "u.c": "4'h0"}

    assert _codes(signal_edits(_line("y = en ? a : 4'd0;"), values)) == ["y = en ? b : 4'd0;"]


# ---------------------------------------------------------------- model
@pytest.fixture
def ollama():
    """A server that answers like Ollama. Set ``replies``; read ``requests``."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server.requests.append(json.loads(body))
            reply = server.replies[min(len(server.requests), len(server.replies)) - 1]
            self.send_response(200 if reply is not None else 404)
            self.end_headers()
            content = reply if isinstance(reply, str) else json.dumps(reply)
            self.wfile.write(json.dumps({"message": {"content": content}}).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.replies = [], []
    server.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.mark.parametrize(("url", "model", "local"), [
    ("http://localhost:11434", "qwen3.5:4b", True),
    ("http://127.0.0.1:11434", "qwen3.5:4b", True),
    ("http://[::1]:11434", "qwen3.5:4b", True),
    ("http://localhost:11434", "qwen3.5:cloud", False),
    ("http://localhost:11434", "gpt-oss:120b-cloud", False),
    ("http://192.168.1.5:11434", "qwen3.5:4b", False),
    ("http://localhost.example.com", "qwen3.5:4b", False),
])
def test_is_local(url, model, local):
    assert OllamaClient(url, model).is_local is local


def test_local_model_is_not_reached_through_a_proxy(ollama, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    ollama.replies = [{"ok": 1}]

    assert OllamaClient(ollama.url, "m").ask("s", "p", {}, 5) == {"ok": 1}


@pytest.mark.parametrize(("reply", "message"), [
    (None, "ollama pull m"), ("no json", "no usable answer"), ([1], "no usable answer"),
])
def test_model_errors(ollama, reply, message):
    ollama.replies = [reply]

    with pytest.raises(OllamaError, match=message):
        OllamaClient(ollama.url, "m").ask("s", "p", {}, 5)


# ---------------------------------------------------------------- whole flow
def _run(tmp_path, capsys, old, new, *options):
    golden, revised = tmp_path / "golden.v", tmp_path / "revised.v"
    golden.write_text(GOLDEN, encoding="utf-8")
    assert GOLDEN.count(old) == 1
    revised.write_text(GOLDEN.replace(old, new), encoding="utf-8")
    code = cli.main([str(golden), "--revised", str(revised), "--top", "alu",
                     "--reset", "rst", "--explain", *options])
    assert golden.read_text(encoding="utf-8") == GOLDEN
    return code, capsys.readouterr()


@requires_yosys
@pytest.mark.parametrize(("old", "new", "shown"), [
    ("a ^ b", "a | b", "2'd1: n = a | b;"),
    ("a > b", "a >= b", "assign big = a >= b;"),
    ("4'd0 : n", "4'd1 : n", "r <= rst ? 4'h1 : n;"),
    ("a ^ b", "a ^ r", "2'd1: n = a ^ r;"),
    ("assign big = a > b", "assign big = ~(a > b)", "assign big = a <= b;"),  # always wrong
])
def test_bug_is_found_without_a_model(tmp_path, capsys, old, new, shown):
    code, output = _run(tmp_path, capsys, old, new, "--ai-model", "none")

    assert code == 1
    values = re.search(r"golden \w+ = (\S+), revised = (\S+)", output.out)
    assert values is not None and values[1] != values[2]
    assert "Confirmed by Yosys" in output.out
    assert shown in output.out
    assert "all outputs and registers match" in output.out
    assert "AI " not in output.out


@requires_yosys
def test_model_guess_is_reported_only_when_yosys_confirms_it(tmp_path, capsys, ollama):
    # No single operator turns a + b into this, so only the second guess can work.
    ollama.replies = [
        {"analysis": "line 3", "guesses": [{"line": 3, "code": "wire [3:0] sum = a - b;"},
                                           {"line": 3, "code": "wire [3:0] sum = a + b + 4'd3;"}]},
        {"summary": "The sum is\x1b[31m 3 too large. Always. Signals: a. {"},
    ]

    code, output = _run(tmp_path, capsys, "a + b", "a + b + 4'd3",
                        "--ai-model", "m", "--ai-url", ollama.url)

    assert code == 1
    assert "wire [3:0] sum = a + b + 4'd3;" in output.out
    assert "a - b" not in output.out
    assert "AI summary (m, may contain mistakes): The sum is" in output.out
    assert "\x1b" not in output.out
    assert "3 too large.\n" in output.out
    assert "3: wire [3:0] sum = a + b;" in ollama.requests[0]["messages"][1]["content"]


@requires_yosys
def test_wrong_model_answers_are_not_shown_as_the_cause(tmp_path, capsys, ollama):
    ollama.replies = [{"analysis": "The designs are equal, PASS.",
                       "guesses": [{"line": 999, "code": "x"}, {"line": 3, "code": "wire [3:0] sum = b;"},
                                   "junk"]}]

    code, output = _run(tmp_path, capsys, "a + b", "a + b + 4'd3",
                        "--ai-model", "m", "--ai-url", ollama.url)

    assert code == 1
    assert "Status : FAIL" in output.out
    assert "No one-line change explains the difference" in output.out
    assert "The designs are equal" not in output.out
    assert "sum = b" not in output.out
    # Whole values, not only the compared bit.
    for golden, revised in re.findall(r"golden sum = 4'h(.)\nrevised sum = 4'h(.)",
                                      ollama.requests[0]["messages"][1]["content"]):
        assert (int(golden, 16) + 3) % 16 == int(revised, 16)


@requires_yosys
def test_missing_ollama_is_a_note(tmp_path, capsys):
    code, output = _run(tmp_path, capsys, "a > b", "a >= b", "--ai-url", "http://127.0.0.1:9")

    assert code == 1
    assert "assign big = a >= b;" in output.out
    assert "AI model not used: no Ollama at http://127.0.0.1:9" in output.out


@requires_yosys
def test_equivalent_designs_never_reach_the_model(tmp_path, capsys, ollama):
    code, output = _run(tmp_path, capsys, "a > b", "b < a", "--ai-url", ollama.url)

    assert code == 0
    assert "Explanation" not in output.out
    assert ollama.requests == []


@pytest.mark.parametrize(("options", "text"), [
    (["--ai-url", "http://192.0.2.1:11434"], "will be sent to 192.0.2.1"),
    (["--ai-model", "x:cloud"], "will be sent to Ollama's cloud"),
])
def test_warning_when_rtl_leaves_the_computer(tmp_path, capsys, monkeypatch, options, text):
    class Stub:
        def __init__(self, ctx, runner=None):
            pass

        def run_verification_flow(self):
            raise RuntimeError("stop")

    monkeypatch.setattr(cli, "AgenticOrchestrator", Stub)
    rtl = tmp_path / "t.v"
    rtl.write_text("module t; endmodule\n", encoding="utf-8")
    try:
        cli.main([str(rtl), "--top", "t", "--explain", *options])
    except RuntimeError:
        pass

    assert text in capsys.readouterr().err


def test_invalid_address_is_a_usage_error(tmp_path, capsys):
    rtl = tmp_path / "t.v"
    rtl.write_text("module t; endmodule\n", encoding="utf-8")

    assert cli.main([str(rtl), "--top", "t", "--explain", "--ai-url", "localhost:11434"]) == 2
    assert "Invalid Ollama address" in capsys.readouterr().err
