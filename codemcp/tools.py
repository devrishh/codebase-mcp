"""The tools the server exposes. All read-only, all sandboxed to the repository root."""
from __future__ import annotations

import fnmatch
import subprocess
from pathlib import Path

from .index import CodeIndex, is_secret

MAX_READ_LINES = 400


class ToolError(Exception):
    """Expected failure: returned to the model as a tool result with isError=true, not a protocol error."""


class Tools:
    def __init__(self, index: CodeIndex):
        self.index = index
        self.root = index.root

    # ------------------------------------------------------------------ sandbox
    def resolve(self, rel: str) -> Path:
        rel = (rel or "").strip().lstrip("/").replace("\\", "/")
        p = (self.root / rel).resolve()               # resolve() follows symlinks, so a link out is caught too
        if p != self.root and self.root not in p.parents:
            raise ToolError(f"path {rel!r} is outside the repository")
        if is_secret(p.relative_to(self.root).as_posix()):
            raise ToolError(f"{rel!r} looks like a secrets file; refusing to read it")
        return p

    # ------------------------------------------------------------------ tools
    def search_code(self, query: str, k: int = 8, path_glob: str | None = None, include_docs: bool = False) -> str:
        self.index.refresh()
        hits = self.index.search(query, k=max(1, min(int(k), 25)), path_glob=path_glob, include_docs=bool(include_docs))
        if not hits:
            return f"No matches for {query!r}. Try different words, or list_files to explore."
        blocks = []
        for c, score in hits:
            head = f"{c.path}:{c.start}-{c.end}" + (f"  ({c.kind} {c.symbol})" if c.symbol else "")
            preview = "\n".join(c.text.splitlines()[:12])
            blocks.append(f"## {head}  score={score:.2f}\n```\n{preview}\n```")
        return "\n\n".join(blocks)

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        p = self.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path!r} is not a file")
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            raise ToolError(f"{path!r} is not a text file") from None
        start = max(1, int(start_line))
        end = min(len(lines), int(end_line) if end_line else start + MAX_READ_LINES - 1)
        if end - start + 1 > MAX_READ_LINES:
            end = start + MAX_READ_LINES - 1
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n... {len(lines) - end} more lines (call again with start_line={end + 1})" if end < len(lines) else ""
        return f"{path} (lines {start}-{end} of {len(lines)})\n{body}{more}"

    def list_files(self, glob: str = "*", limit: int = 200) -> str:
        self.index.refresh()
        files = [f for f in self.index.mtimes if fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(f, f"*/{glob}")]
        limit = max(1, min(int(limit), 1000))
        shown = files[:limit]
        tail = f"\n... and {len(files) - limit} more" if len(files) > limit else ""
        return (f"{len(files)} files match {glob!r}\n" + "\n".join(shown) + tail) if files else f"No files match {glob!r}"

    def find_symbol(self, name: str) -> str:
        self.index.refresh()
        found = self.index.find_symbol(name)
        if not found:
            return f"No definition named {name!r} found."
        return "\n".join(f"{c.path}:{c.start}-{c.end}  {c.kind} {c.symbol}" for c in found)

    def git_log(self, path: str | None = None, n: int = 10) -> str:
        argv = ["git", "-C", str(self.root), "log", f"-n{max(1, min(int(n), 50))}",
                "--date=short", "--pretty=format:%h %ad %an  %s"]
        if path:
            argv += ["--", str(self.resolve(path).relative_to(self.root))]
        try:
            # argv list, never a shell string: a path like "x; rm -rf ~" stays a literal path
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise ToolError(f"git unavailable: {e}") from None
        if out.returncode != 0:
            raise ToolError(out.stderr.strip() or "not a git repository")
        return out.stdout or "No commits."


TOOL_SPECS = [
    {"name": "search_code",
     "description": "Search the codebase by meaning-bearing words (identifiers, concepts). Returns the best-matching "
                    "functions/classes/sections with file paths and line ranges. Start here when you don't know where "
                    "something lives.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "e.g. 'retry backoff jitter' or 'where is the AOF loaded'"},
         "k": {"type": "integer", "description": "number of results (1-25)", "default": 8},
         "path_glob": {"type": "string", "description": "optional filter like 'internal/*' or '*.py'"},
         "include_docs": {"type": "boolean", "description": "also search README/docs/config files", "default": False}},
         "required": ["query"]},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "read_file",
     "description": "Read a file with line numbers, up to 400 lines per call. Use the line ranges from search_code.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "start_line": {"type": "integer", "default": 1},
         "end_line": {"type": "integer"}}, "required": ["path"]},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "list_files",
     "description": "List indexed files matching a glob (e.g. '*.go', 'tests/*').",
     "inputSchema": {"type": "object", "properties": {
         "glob": {"type": "string", "default": "*"}, "limit": {"type": "integer", "default": 200}}},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "find_symbol",
     "description": "Find where a function, class or method is defined, by name.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "git_log",
     "description": "Recent commits, optionally for one file: who changed it, when, and why.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "n": {"type": "integer", "default": 10}}},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
]
