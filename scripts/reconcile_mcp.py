#!/usr/bin/env python3
"""Local stdio MCP transport. The trusted supervisor supplies the host factory.

Usage: python scripts/reconcile_mcp.py trusted_module:factory
The factory returns a ToolAdapter or HostCase. The module must be trusted code;
this transport does not isolate a client or confer host authorization.
"""

import importlib
import json
import sys

from bettong.canonical import loads_strict
from bettong.reconcile_tools import ToolAdapter, protected_host

_MAX = 65536


def dispatch(adapter, request):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    ident = request.get("id")
    method = request.get("method")
    if (
        set(request) - {"jsonrpc", "id", "method", "params"}
        or type(method) is not str
        or ("params" in request and not isinstance(request["params"], dict))
        or (method != "notifications/initialized" and ("id" not in request or type(ident) not in (str, int)))
    ):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if method == "notifications/initialized" and "id" not in request:
        return None
    if method == "initialize":
        result = {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "bettong", "version": "4.1"},
        }
    elif method == "tools/list":
        try:
            result = {"tools": adapter.definitions()}
        except Exception:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "Host unavailable"}}
    elif method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict) or set(params) != {"name", "arguments"}:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "Invalid params"}}
        output = adapter.call(params["name"], params["arguments"])
        result = {
            "content": [{"type": "text", "text": json.dumps(output, separators=(",", ":"))}],
            "isError": output["status"] != "ok",
        }
    else:
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main():
    if len(sys.argv) != 2 or sys.argv[1].count(":") != 1:
        raise SystemExit("A trusted module:factory is required")
    module, factory = sys.argv[1].split(":")
    host = getattr(importlib.import_module(module), factory)()
    adapter = host if isinstance(host, ToolAdapter) else protected_host(host)
    last_tools = None
    while True:
        raw = sys.stdin.buffer.readline(_MAX + 1)
        if not raw:
            break
        if len(raw) > _MAX or not raw.endswith(b"\n"):
            raise SystemExit("Request too large")
        try:
            response = dispatch(adapter, loads_strict(raw))
        except Exception:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            try:
                current_tools = [item["name"] for item in adapter.definitions()]
            except Exception:
                current_tools = []
            changed = last_tools is not None and current_tools != last_tools
            last_tools = current_tools
            sys.stdout.write(json.dumps(response, separators=(",", ":"), allow_nan=False) + "\n")
            if changed:
                sys.stdout.write(
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n"
                )
            sys.stdout.flush()


if __name__ == "__main__":
    main()
