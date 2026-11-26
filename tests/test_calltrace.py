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
        self.assertEqual(json.loads(out), {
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

    def test_audit_has_every_event(self):
        call(self.server, "smoke", {"edition": "a", "host": "mac"})
        call(self.server, "fails", {})
        call(self.server, "smoke", {"edition": "a", "host": "pc"})
        es = self.audit()
        got = [(e["source"], e["event"], e.get("tool") or (e.get("command") or [None])[0] and "command" or e.get("of"), e.get("exit")) for e in es]
        self.assertEqual(got, [
            ("MCP server", "call", "smoke", None), ("MCP server", "call", "command", None), ("MCP server", "end", Path(sys.executable).name, 0),
            ("MCP server", "call", "fails", None), ("MCP server", "call", "command", None), ("MCP server", "end", Path(sys.executable).name, 3),
            ("MCP server", "call", "smoke", None), ("MCP server", "end", "smoke", None),
        ])
        self.assertEqual(es[0]["arguments"], {"edition": "a", "host": "mac"}, "the arguments as sent")
        self.assertEqual(es[1]["command"][-2:], ["a", "mac"], "the command as run, an array")
        self.assertTrue(es[-1]["outcome"].startswith("refused: "))
        self.assertEqual([e["depth"] for e in es[:3]], [1, 2, 3])
        self.assertEqual({e["id"] for e in es}, {u for u, _ in self.lines()}, "the same uids as the trace")
        raw = self.file.with_name("trace.audit.log").read_text()
        self.assertIn(f'"id":"{es[0]["id"]}"', raw, "compact JSON, greppable as the other programs write it")

    def test_off(self):
        os.environ.pop("CALLTRACE")
        out = call(self.server, "smoke", {"edition": "a", "host": "mac"})
        self.assertFalse(self.file.exists())
        self.assertEqual(self.audit(), [])
        self.assertEqual(json.loads(out), {})


if __name__ == "__main__":
    unittest.main()
