"""The call trace (CALLTRACE): each tool call writes the MCP client's call,
its arguments as sent, the command the server ran and, if it failed, how
it ended (success is silent), under one uid per call, and passes the
command the trace's variables.

Run: uv run pytest
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import anyio

from _helpers import load_yaml
from cli_wrap_mcp.server import build_server

# The command: prints the trace's variables it was given (a file, as its
# braces would read as placeholders in argv).
ENV_DUMP = Path(tempfile.mkdtemp()) / "env_dump.py"
ENV_DUMP.write_text(
    "import json, os\n"
    "print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('CALLTRACE_')}))\n"
)
YAML = (
    "server: {name: t}\n"
    "tools:\n"
    "  - name: smoke\n"
    f'    argv: ["{sys.executable}", "{ENV_DUMP}", "{{edition}}", "{{host}}"]\n'
    "    params:\n"
    "      edition: {pattern: '[a-z0-9-]+'}\n"
    "      host: {enum: [mac, hv1]}\n"
    "  - name: fails\n"
    f'    argv: ["{sys.executable}", "-c", "import sys; sys.exit(3)"]\n'
)


def call(server, tool, args):
    result = anyio.run(lambda: server.call_tool(tool, args))
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text


class CallTraceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.file = Path(self.dir) / "trace.log"
        self.saved = {k: os.environ.get(k) for k in ("CALLTRACE", "CALLTRACE_DEPTH")}
        os.environ["CALLTRACE"] = str(self.file)
        os.environ.pop("CALLTRACE_DEPTH", None)
        self.server = build_server(load_yaml(YAML))

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def lines(self):
        return [l.split(" ", 1) for l in self.file.read_text().splitlines()]

    def test_a_call_and_its_command(self):
        out = call(self.server, "smoke", {"edition": "debian-13", "host": "mac"})
        lines = self.lines()
        uids = {u for u, _ in lines}
        self.assertEqual(len(uids), 1, lines)
        uid = uids.pop()
        self.assertEqual(len(uid), 6)
        texts = [t for _, t in lines]
        self.assertEqual(texts[0], '  MCP client called "smoke" {"edition": "debian-13", "host": "mac"}')
        self.assertTrue(texts[1].startswith('    MCP server called "'), texts[1])
        self.assertIn("debian-13 mac", texts[1])
        self.assertEqual(len(texts), 2, "a call that exited 0 writes no end")
        # The command was given the trace's variables, to nest its own lines.
        env = json.loads(out)
        self.assertEqual({k: v for k, v in env.items() if k != "CALLTRACE_SPAN"}, {
            "CALLTRACE_ID": uid, "CALLTRACE_DEPTH": "2",
            "CALLTRACE_CALLER": "MCP server", "CALLTRACE_ANNOUNCED": "1",
        })

    def test_each_call_its_own_uid(self):
        call(self.server, "smoke", {"edition": "a", "host": "mac"})
        call(self.server, "smoke", {"edition": "b", "host": "hv1"})
        self.assertEqual(len({u for u, _ in self.lines()}), 2)

    def test_a_failure(self):
        call(self.server, "fails", {})
        self.assertTrue(self.lines()[-1][1].startswith("      ← exit 3 ("), self.lines())

    def test_a_refusal(self):
        reply = call(self.server, "smoke", {"edition": "debian-13", "host": "pc"})
        self.assertTrue(reply.startswith("error:"), reply)
        texts = [t for _, t in self.lines()]
        self.assertEqual(texts[0], '  MCP client called "smoke" {"edition": "debian-13", "host": "pc"}')
        self.assertTrue(texts[1].startswith("    ← refused: "), texts)
        self.assertEqual(len(texts), 2, "nothing ran, so no server line")

    def test_nested_under_the_servers_caller(self):
        os.environ["CALLTRACE_DEPTH"] = "1"
        out = call(self.server, "smoke", {"edition": "a", "host": "mac"})
        self.assertTrue(self.lines()[0][1].startswith('    MCP client called "smoke"'))
        self.assertEqual(json.loads(out)["CALLTRACE_DEPTH"], "3")

    def audit(self):
        f = self.file.with_name("trace.audit.log")
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def test_audit_spans(self):
        call(self.server, "smoke", {"edition": "a", "host": "mac"})
        call(self.server, "fails", {})
        call(self.server, "smoke", {"edition": "a", "host": "pc"})
        rs = self.audit()
        got = [(r["type"], r["source"], r.get("kind") or r.get("name") or r["status"]["code"]) for r in rs]
        C, S = "MCP client", "MCP server"
        self.assertEqual(got, [
            ("span_start", C, "client"), ("span_start", S, "server"), ("span_start", S, "client"),
            ("span_end", S, "OK"), ("span_end", S, "OK"), ("span_end", C, "OK"),
            ("span_start", C, "client"), ("span_start", S, "server"), ("span_start", S, "client"),
            ("span_end", S, "ERROR"), ("span_end", S, "ERROR"), ("span_end", C, "ERROR"),
            ("span_start", C, "client"), ("span_start", S, "server"), ("span_event", S, "refused"),
            ("span_end", S, "ERROR"), ("span_end", C, "ERROR"),
        ])
        for r in rs:
            for k in ("trace_id", "span_id", "time"):
                self.assertTrue(r[k], k)
        req, srv, cmd = rs[0], rs[1], rs[2]
        self.assertEqual(req["attributes"], {"mcp.tool.name": "smoke", "mcp.tool.arguments": {"edition": "a", "host": "mac"}},
                         "the request as sent")
        self.assertNotIn("parent_span_id", req)
        self.assertEqual(srv["parent_span_id"], req["span_id"], "the server's span receives the client's request")
        self.assertEqual(cmd["parent_span_id"], srv["span_id"], "the command is part of the server's call")
        self.assertEqual(cmd["attributes"]["process.command_args"][-2:], ["a", "mac"], "the command as run, an array")
        self.assertEqual([r["span_id"] for r in rs[3:6]], [cmd["span_id"], srv["span_id"], req["span_id"]], "each end is its span's")
        self.assertEqual(rs[3]["attributes"]["process.exit.code"], 0)
        self.assertEqual(rs[9]["attributes"]["process.exit.code"], 3)
        self.assertEqual(rs[9]["status"]["message"], "exit 3")
        self.assertTrue(rs[16]["status"]["message"].startswith("refused: "))
        for r in rs:
            if r["type"] == "span_end":
                self.assertTrue(r["attributes"]["summary"], "a summary, always")
        self.assertEqual({r["trace_id"] for r in rs}, {u for u, _ in self.lines()}, "the same ids as the trace")
        raw = self.file.with_name("trace.audit.log").read_text()
        self.assertIn(f'"trace_id":"{rs[0]["trace_id"]}"', raw, "compact JSON, greppable as the other programs write it")

    def test_the_clients_name(self):
        os.environ["CALLTRACE_CLIENT"] = "MCP client (LMS API)"
        try:
            call(self.server, "smoke", {"edition": "a", "host": "mac"})
        finally:
            os.environ.pop("CALLTRACE_CLIENT")
        rs = self.audit()
        self.assertEqual((rs[0]["source"], rs[-1]["source"]), ("MCP client (LMS API)", "MCP client (LMS API)"))
        self.assertTrue(self.lines()[0][1].startswith('  MCP client (LMS API) called "smoke"'))

    def test_command_gets_its_span(self):
        out = call(self.server, "smoke", {"edition": "a", "host": "mac"})
        cmd = self.audit()[2]
        self.assertEqual(json.loads(out)["CALLTRACE_SPAN"], cmd["span_id"])

    def test_off(self):
        os.environ.pop("CALLTRACE")
        out = call(self.server, "smoke", {"edition": "a", "host": "mac"})
        self.assertFalse(self.file.exists())
        self.assertEqual(self.audit(), [])
        self.assertEqual(json.loads(out), {})


if __name__ == "__main__":
    unittest.main()
