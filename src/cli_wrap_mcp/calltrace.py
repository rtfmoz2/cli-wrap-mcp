"""Call trace (CALLTRACE): with CALLTRACE set, each tool call is traced two
ways, under a trace id of its own (CALLTRACE_ID), in lanerun's calltrace
contract (environment variables only: any program can take part):

- the trace, for a person to watch: what the MCP client asked for, with
  its arguments as sent, the command the server ran for it, and, only if
  it failed, how it ended (success is silent):

    3f9a1c   MCP client called "smoke" {"edition": "debian-13", "host": "mac"}
    3f9a1c     MCP server called "lanerun -lane mac ... -- tester smoke debian-13"
    3f9a1c       ...the command's own lines, if it takes part...

- the audit log beside it (NAME.audit.log for NAME.log): every call, step
  and end as one JSON record a line, success or failure, in
  OpenTelemetry's span model and names: the request a span the client
  sent (span_start, kind client, mcp.tool.name, mcp.tool.arguments),
  written on the client's behalf (its source CALLTRACE_CLIENT, default "MCP
  client"), the server's receiving it its child (kind server), the command
  a span the server called (kind client, process.command_args), and each
  one's end (span_end: status OK, or ERROR and why; summary,
  process.exit.code, duration_s).

CALLTRACE is the trace (1: ~/.cache/calltrace.log, under XDG_CACHE_HOME if
set). The command gets CALLTRACE_ID, CALLTRACE_SPAN (its span: it takes it
as its own, CALLTRACE_ANNOUNCED=1, and nests its own records under it),
CALLTRACE_DEPTH and CALLTRACE_CALLER ("MCP server"). A span the server
itself was given (CALLTRACE_SPAN) is the tool call's parent. Off, it does
nothing.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import time
from pathlib import Path


def trace_file() -> Path | None:
    """The trace's file, or None when tracing is off."""
    v = os.environ.get("CALLTRACE", "")
    if not v:
        return None
    if v == "1":
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        return Path(base) / "calltrace.log"
    return Path(v)


def audit_file(trace: Path) -> Path:
    """The audit log beside a trace file (NAME.log: NAME.audit.log)."""
    name = trace.name[:-4] if trace.name.endswith(".log") else trace.name
    return trace.with_name(name + ".audit.log")


def _append(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass  # a trace that can't be written never fails the call


def _write(path: Path, uid: str, depth: int, text: str) -> None:
    _append(path, f"{uid} {'  ' * depth}{text}")


def _now() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1e6) % 1000000:06d}Z"


class Call:
    """One tool call in the trace and the audit log. In the audit, the tool
    call is a span the server received (kind server, its name the tool's,
    its arguments as sent), and the command it ran a span the server called
    (kind client, the command as run); each ends with a status (OK, or ERROR
    and why) and a summary. env is what the command is started with: it
    takes the command's span as its own (CALLTRACE_SPAN, ANNOUNCED)."""

    def __init__(self, tool: str, arguments: dict, argv: list[str] | None = None):
        self.path = trace_file()
        self.env: dict[str, str] = {}
        if self.path is None:
            return
        self.uid = secrets.token_hex(3)
        d = int(os.environ.get("CALLTRACE_DEPTH") or 0)
        self.at = d + 2  # the end's depth in the trace: under the client's call, or under the server's
        self.tool, self.name, self.cmd_span = tool, None, None
        self.t0 = time.monotonic()
        args = json.dumps(arguments, ensure_ascii=False, default=str)
        # The MCP client can't write its own record: the server writes it on
        # the client's behalf (its source the client, CALLTRACE_CLIENT, e.g.
        # "MCP client (LMS API)"): the request, as sent. The server's own span
        # receiving it is its child.
        self.client = os.environ.get("CALLTRACE_CLIENT") or "MCP client"
        _write(self.path, self.uid, d + 1, f"{self.client} called {json.dumps(tool)} {args}")
        self.client_span = secrets.token_hex(4)
        self._record("span_start", self.client_span, parent_span_id=os.environ.get("CALLTRACE_SPAN") or None,
                     source=self.client, name=tool, kind="client", attributes={
                         "mcp.tool.name": tool,
                         "mcp.tool.arguments": json.loads(json.dumps(arguments, default=str))})
        self.tool_span = secrets.token_hex(4)
        self._record("span_start", self.tool_span, parent_span_id=self.client_span,
                     name=tool, kind="server", attributes={"mcp.tool.name": tool})
        if argv is not None:
            _write(self.path, self.uid, d + 2, f"MCP server called {json.dumps(shlex.join(argv))}")
            self.cmd_span = secrets.token_hex(4)
            self.name = os.path.basename(argv[0])
            self._record("span_start", self.cmd_span, parent_span_id=self.tool_span, name=self.name,
                         kind="client", attributes={"process.command_args": list(argv)})
            self.at = d + 3
            self.env = {
                "CALLTRACE_ID": self.uid,
                "CALLTRACE_SPAN": self.cmd_span,
                "CALLTRACE_ANNOUNCED": "1",
                "CALLTRACE_DEPTH": str(d + 2),
                "CALLTRACE_CALLER": "MCP server",
            }

    def _record(self, type_: str, span_id: str, source: str = "MCP server", **fields) -> None:
        r = {"type": type_, "trace_id": self.uid, "span_id": span_id, "source": source, "time": _now()}
        r.update({k: v for k, v in fields.items() if v is not None})
        # Compact, as the other programs write it, so one grep finds a
        # trace's records whoever wrote them.
        _append(audit_file(self.path), json.dumps(r, ensure_ascii=False, separators=(",", ":")))

    def end(self, outcome: str, ok: bool = False, code: int | None = None) -> None:
        """Note how the call ended (its exit status, a timeout, a refusal):
        always in the audit log (the command's span, then the tool call's),
        in the trace only if it failed (success is silent)."""
        if self.path is None:
            return
        took = round(time.monotonic() - self.t0, 2)
        status = {"code": "OK"} if ok else {"code": "ERROR", "message": outcome}
        if self.cmd_span:
            attrs = {"summary": f"{self.name} exited {code}" if code is not None else outcome, "duration_s": took}
            if code is not None:
                attrs["process.exit.code"] = code
            self._record("span_end", self.cmd_span, status=status, attributes=attrs)
            summary = f"ran {self.name}, which exited {code}" if code is not None else outcome
        else:
            self._record("span_event", self.tool_span, name="refused", attributes={"message": outcome})
            summary = "refused"
        self._record("span_end", self.tool_span, status=status, attributes={"summary": summary, "duration_s": took})
        # And the client's, on its behalf: the reply it got.
        self._record("span_end", self.client_span, source=self.client, status=status,
                     attributes={"summary": f"got the reply to {self.tool}", "duration_s": took})
        if not ok:
            _write(self.path, self.uid, self.at, f"← {outcome} ({took:.2f}s)")


def refused(tool: str, arguments: dict, reason: str) -> None:
    """A call the server refused before running anything (bad arguments)."""
    c = Call(tool, arguments)
    c.end(f"refused: {reason}")
