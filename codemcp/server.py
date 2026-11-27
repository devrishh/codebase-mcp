"""A Model Context Protocol server written from scratch: JSON-RPC 2.0 over stdio, no MCP SDK.

Transport: one JSON object per line on stdin/stdout (MCP stdio transport). stdout carries ONLY protocol
messages; all logging goes to stderr, since a stray print() would corrupt the stream.

Implements the handshake-era protocol (2024-11-05 through 2025-11-25):
  initialize, notifications/initialized, ping,
  tools/list, tools/call,
  resources/list (paginated), resources/templates/list, resources/read,
  prompts/list, prompts/get
"""
from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any, Callable

from . import __version__
from .index import CodeIndex
from .tools import TOOL_SPECS, ToolError, Tools

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]   # newest first

# JSON-RPC / MCP error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
RESOURCE_NOT_FOUND = -32002

PAGE_SIZE = 100
URI_PREFIX = "repo://"

log = logging.getLogger("codebase-mcp")


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


PROMPTS = [
    {"name": "explain_symbol", "title": "Explain a function or class",
     "description": "Find a symbol, read its code and callers, and explain what it does and why.",
     "arguments": [{"name": "name", "description": "function / class / method name", "required": True}]},
    {"name": "review_file", "title": "Code review a file",
     "description": "Review one file for bugs, security issues and unclear code, with line references.",
     "arguments": [{"name": "path", "description": "repository-relative path", "required": True}]},
    {"name": "onboard", "title": "Tour this repository",
     "description": "Give a new contributor a guided tour: purpose, layout, entry points, how to run tests.",
     "arguments": []},
]


class Server:
    def __init__(self, root: str):
        t0 = time.perf_counter()
        self.index = CodeIndex(root)
        self.tools = Tools(self.index)
        log.info("indexed %d chunks from %d files under %s in %.0f ms", len(self.index.chunks),
                 len(self.index.mtimes), self.index.root, (time.perf_counter() - t0) * 1000)
        self.initialized = False
        self.protocol_version: str | None = None
        self.handlers: dict[str, Callable[[dict], Any]] = {
            "initialize": self.initialize, "ping": lambda p: {},
            "tools/list": self.tools_list, "tools/call": self.tools_call,
            "resources/list": self.resources_list, "resources/templates/list": self.resource_templates,
            "resources/read": self.resources_read,
            "prompts/list": lambda p: {"prompts": PROMPTS}, "prompts/get": self.prompts_get,
        }

    # ------------------------------------------------------------------ dispatch
    def handle(self, msg: Any) -> dict | None:
        """Process one decoded message; return the response object, or None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST,
                               "expected a JSON-RPC 2.0 object")
        method, mid = msg.get("method"), msg.get("id")
        if method is None:
            return None                                  # a response to something we never send: ignore
        if "id" not in msg:                              # notification: never answered
            if method == "notifications/initialized":
                self.initialized = True
            return None
        if not isinstance(method, str):
            return self._error(mid, INVALID_REQUEST, "method must be a string")
        if self.protocol_version is None and method not in ("initialize", "ping"):
            return self._error(mid, INVALID_REQUEST, "server not initialized: send 'initialize' first")
        handler = self.handlers.get(method)
        if handler is None:
            return self._error(mid, METHOD_NOT_FOUND, f"method not found: {method}")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return self._error(mid, INVALID_PARAMS, "params must be an object")
        try:
            return {"jsonrpc": "2.0", "id": mid, "result": handler(params)}
        except RpcError as e:
            return self._error(mid, e.code, e.message, e.data)
        except Exception as e:                          # noqa: BLE001 - a bug must not kill the session
            log.exception("internal error in %s", method)
            return self._error(mid, INTERNAL_ERROR, f"internal error: {type(e).__name__}")

    @staticmethod
    def _error(mid, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": mid, "error": err}

    # ------------------------------------------------------------------ lifecycle
    def initialize(self, p: dict) -> dict:
        requested = p.get("protocolVersion")
        # version negotiation: echo the client's version if we speak it, otherwise offer our newest
        self.protocol_version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        client = (p.get("clientInfo") or {}).get("name", "unknown client")
        log.info("initialize from %s, protocol %s (asked %s)", client, self.protocol_version, requested)
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": {"tools": {"listChanged": False},
                             "resources": {"subscribe": False, "listChanged": False},
                             "prompts": {"listChanged": False}},
            "serverInfo": {"name": "codebase-mcp", "title": "Codebase MCP", "version": __version__},
            "instructions": "Read-only access to one code repository. Use search_code to locate code, read_file to "
                            "read it with line numbers, find_symbol for definitions and git_log for history.",
        }

    # ------------------------------------------------------------------ tools
    def tools_list(self, p: dict) -> dict:
        return {"tools": TOOL_SPECS}

    def tools_call(self, p: dict) -> dict:
        name, args = p.get("name"), p.get("arguments") or {}
        spec = next((t for t in TOOL_SPECS if t["name"] == name), None)
        if spec is None:
            raise RpcError(INVALID_PARAMS, f"unknown tool: {name}")       # protocol error, per spec
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        missing = [r for r in spec["inputSchema"].get("required", []) if r not in args]
        unknown = [a for a in args if a not in spec["inputSchema"]["properties"]]
        try:
            if missing or unknown:
                raise ToolError(f"bad arguments: missing {missing}, unexpected {unknown}")
            text, is_error = getattr(self.tools, name)(**args), False
        except ToolError as e:
            # execution errors go back to the model as a result, so it can read them and recover
            text, is_error = f"Error: {e}", True
        except (TypeError, ValueError) as e:
            text, is_error = f"Error: invalid argument value: {e}", True
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    # ------------------------------------------------------------------ resources
    def resources_list(self, p: dict) -> dict:
        self.index.refresh()
        files = sorted(self.index.mtimes)
        try:
            offset = int(p.get("cursor") or 0)
        except ValueError:
            raise RpcError(INVALID_PARAMS, "invalid cursor") from None
        page = files[offset:offset + PAGE_SIZE]
        result: dict = {"resources": [{"uri": URI_PREFIX + f, "name": f, "mimeType": "text/plain"} for f in page]}
        if offset + PAGE_SIZE < len(files):
            result["nextCursor"] = str(offset + PAGE_SIZE)          # opaque to clients
        return result

    def resource_templates(self, p: dict) -> dict:
        return {"resourceTemplates": [{"uriTemplate": URI_PREFIX + "{path}", "name": "Repository file",
                                       "description": "Any text file in the repository", "mimeType": "text/plain"}]}

    def resources_read(self, p: dict) -> dict:
        uri = p.get("uri", "")
        if not isinstance(uri, str) or not uri.startswith(URI_PREFIX):
            raise RpcError(INVALID_PARAMS, f"unsupported uri {uri!r}; expected {URI_PREFIX}<path>")
        try:
            path = self.tools.resolve(uri[len(URI_PREFIX):])
        except ToolError as e:
            raise RpcError(INVALID_PARAMS, str(e)) from None
        if not path.is_file():
            raise RpcError(RESOURCE_NOT_FOUND, "resource not found", {"uri": uri})
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise RpcError(INVALID_PARAMS, "not a text file") from None
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]}

    # ------------------------------------------------------------------ prompts
    def prompts_get(self, p: dict) -> dict:
        name, args = p.get("name"), p.get("arguments") or {}
        spec = next((x for x in PROMPTS if x["name"] == name), None)
        if spec is None:
            raise RpcError(INVALID_PARAMS, f"unknown prompt: {name}")
        for a in spec["arguments"]:
            if a.get("required") and not args.get(a["name"]):
                raise RpcError(INVALID_PARAMS, f"missing required argument: {a['name']}")
        if name == "explain_symbol":
            text = (f"Explain `{args['name']}` in this repository. First call find_symbol to locate it, read_file "
                    f"to read it, and search_code for its callers. Then explain: what it does, its inputs and "
                    f"outputs, edge cases, and why it is designed this way. Cite file:line for every claim.")
            return {"description": spec["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
        if name == "review_file":
            uri = URI_PREFIX + args["path"]
            contents = self.resources_read({"uri": uri})["contents"][0]
            return {"description": spec["description"], "messages": [
                {"role": "user", "content": {"type": "resource", "resource": contents}},
                {"role": "user", "content": {"type": "text", "text":
                    "Review the file above. List concrete bugs, security problems and confusing code, most severe "
                    "first, each with a line number and a suggested fix. Say so if you find nothing serious."}}]}
        files = len(self.index.mtimes)
        text = (f"This repository has {files} indexed files. Give me a guided tour: call list_files, read the README "
                f"and the main entry points, then explain the purpose, the layout, how a request or main flow moves "
                f"through the code, and how to run the tests.")
        return {"description": spec["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def serve(root: str, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    server = Server(root)
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as e:
            resp = Server._error(None, PARSE_ERROR, f"parse error: {e.msg}")
        else:
            resp = server.handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False).encode() + b"\n")
            stdout.flush()
