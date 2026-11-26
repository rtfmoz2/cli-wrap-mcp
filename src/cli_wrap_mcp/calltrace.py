"""Call trace (CALLTRACE): with CALLTRACE set, each tool call is traced two
ways, under a uid of its own (CALLTRACE_ID), in lanerun's calltrace
contract (environment variables only: any program can take part):

- the trace, for a person to watch: what the MCP client asked for, with
  its arguments as sent, the command the server ran for it, and, only if
  it failed, how it ended (success is silent):

    3f9a1c   MCP client called "smoke" {"edition": "debian-13", "host": "mac"}
    3f9a1c     MCP server called "lanerun -lane mac ... -- tester smoke debian-13"
    3f9a1c       ...the command's own lines, if it takes part...

- the audit log beside it (NAME.audit.log for NAME.log), every event as
  one JSON object a line, success or failure, for whoever runs the chain to
  see what happened with each call: the client's call (the server received
  it), the server's call of the command, and its end.

CALLTRACE is the trace (1: ~/.cache/calltrace.log, under XDG_CACHE_HOME if
set). The command gets CALLTRACE_ID, CALLTRACE_DEPTH (its depth),
CALLTRACE_CALLER ("MCP server") and CALLTRACE_ANNOUNCED=1 (the server wrote
its call, so it doesn't again). A depth the server itself was given
(CALLTRACE_DEPTH) nests the whole call under whatever started the server.
Off, it does nothing.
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


class Call:
    """One tool call in the trace and the audit log: the client's call, the
    server's command, and its end; env is what the command is started with."""

    def __init__(self, tool: str, arguments: dict, argv: list[str] | None = None):
        self.path = trace_file()
        self.env: dict[str, str] = {}
        if self.path is None:
            return
        self.uid = secrets.token_hex(3)
        d = int(os.environ.get("CALLTRACE_DEPTH") or 0)
        self.at = d + 2  # the end's depth: under the client's call, or under the server's
        self.of = tool
        self.t0 = time.monotonic()
        args = json.dumps(arguments, ensure_ascii=False, default=str)
        _write(self.path, self.uid, d + 1, f"MCP client called {json.dumps(tool)} {args}")
        self._audit(d + 1, event="call", caller="MCP client", tool=tool,
                    arguments=json.loads(json.dumps(arguments, default=str)))
        if argv is not None:
            _write(self.path, self.uid, d + 2, f"MCP server called {json.dumps(shlex.join(argv))}")
            self._audit(d + 2, event="call", caller="MCP server", command=list(argv))
            self.at = d + 3
            self.of = os.path.basename(argv[0])
            self.env = {
                "CALLTRACE_ID": self.uid,
                "CALLTRACE_DEPTH": str(d + 2),
                "CALLTRACE_CALLER": "MCP server",
                "CALLTRACE_ANNOUNCED": "1",
            }

    def _audit(self, depth: int, **fields) -> None:
        entry = {"id": self.uid, "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
                 + f".{int(time.time() * 1e6) % 1000000:06d}Z", "depth": depth, "source": "MCP server"}
        entry.update({k: v for k, v in fields.items() if v is not None})
        # Compact, as the other programs write it, so one grep finds a uid's
        # entries whoever wrote them.
        _append(audit_file(self.path), json.dumps(entry, ensure_ascii=False, separators=(",", ":")))

    def end(self, outcome: str, ok: bool = False, code: int | None = None) -> None:
        """Note how the call ended (its exit status, a timeout, a refusal):
        always in the audit log, in the trace only if it failed (success is
        silent)."""
        if self.path is None:
            return
        took = time.monotonic() - self.t0
        self._audit(self.at, event="end", of=self.of, exit=code, outcome=outcome, seconds=round(took, 2))
        if not ok:
            _write(self.path, self.uid, self.at, f"← {outcome} ({took:.2f}s)")


def refused(tool: str, arguments: dict, reason: str) -> None:
    """A call the server refused before running anything (bad arguments)."""
    c = Call(tool, arguments)
    c.end(f"refused: {reason}")
