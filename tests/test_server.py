import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from codemcp.index import CodeIndex, chunk_file, tokenize
from codemcp.server import INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, PARSE_ERROR, Server, serve
from codemcp.tools import Tools, ToolError

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "cache.py").write_text(
        "import time\n\n\nclass LRUCache:\n    \"\"\"Least recently used cache with eviction.\"\"\"\n\n"
        "    def get(self, key):\n        return self.data.get(key)\n\n"
        "    def evict_oldest(self):\n        \"\"\"Drop the least recently used entry.\"\"\"\n        self.data.popitem(last=False)\n\n\n"
        "def retry_with_backoff(fn, attempts=3):\n    for i in range(attempts):\n        time.sleep(2 ** i)\n")
    (tmp_path / "server.go").write_text(
        "package main\n\n// Serve accepts TCP connections and spawns a goroutine per client.\n"
        "func Serve(addr string) error {\n\treturn nil\n}\n\n// handleConn reads RESP commands.\n"
        "func (s *Server) handleConn(c net.Conn) {\n}\n")
    (tmp_path / "web.ts").write_text("export async function fetchUser(id: string) {\n  return id\n}\n"
                                     "export const parseToken = (t: string) => t.split('.')\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_cache.py").write_text("def test_evict_oldest():\n    assert True\n")
    (tmp_path / "README.md").write_text("# Demo\nThis project has an LRU cache and a server.\n")
    (tmp_path / ".env").write_text("API_KEY=supersecret\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("function junk() {}\n")
    return tmp_path


# ------------------------------------------------------------------ indexing
def test_tokenize_splits_identifiers():
    assert {"lrucache", "lru", "cache", "evict_oldest", "evict", "oldest"} <= set(tokenize("LRUCache evict_oldest"))


def test_python_chunks_use_the_syntax_tree(repo):
    chunks = {c.symbol: c for c in chunk_file("pkg/cache.py", (repo / "pkg" / "cache.py").read_text())}
    assert chunks["LRUCache.evict_oldest"].kind == "method"
    assert chunks["retry_with_backoff"].start == 15


def test_go_doc_comment_belongs_to_the_function_below_it(repo):
    chunks = {c.symbol: c for c in chunk_file("server.go", (repo / "server.go").read_text())}
    assert "spawns a goroutine" in chunks["Serve"].text
    assert "spawns a goroutine" not in chunks["handleConn"].text
    assert "reads RESP commands" in chunks["handleConn"].text


def test_ts_definitions_detected(repo):
    assert {c.symbol for c in chunk_file("web.ts", (repo / "web.ts").read_text())} == {"fetchUser", "parseToken"}


def test_index_skips_secrets_and_vendored_dirs(repo):
    files = set(CodeIndex(repo).mtimes)
    assert ".env" not in files and not any(f.startswith("node_modules") for f in files)


def test_search_prefers_code_and_implementation(repo):
    ci = CodeIndex(repo)
    top = ci.search("evict oldest entry", k=3)
    assert top[0][0].symbol == "LRUCache.evict_oldest"            # implementation beats its test
    assert all(c.is_code for c, _ in ci.search("LRU cache server", k=10))  # README excluded by default
    assert any(not c.is_code for c, _ in ci.search("LRU cache server", k=10, include_docs=True))


def test_incremental_refresh(repo):
    ci = CodeIndex(repo)
    assert ci.refresh() is False
    (repo / "new.py").write_text("def brand_new_function():\n    pass\n")
    assert ci.refresh() is True and ci.find_symbol("brand_new_function")


# ------------------------------------------------------------------ sandbox
def test_sandbox(repo, tmp_path_factory):
    t = Tools(CodeIndex(repo))
    for bad in ["../../etc/passwd", "/etc/passwd/../../../etc/passwd", "pkg/../../x"]:
        with pytest.raises(ToolError):
            t.read_file(bad)
    with pytest.raises(ToolError, match="secrets"):
        t.read_file(".env")
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.txt").write_text("nope")
    (repo / "link").symlink_to(outside)
    with pytest.raises(ToolError, match="outside"):
        t.read_file("link/secret.txt")


def test_read_file_ranges(repo):
    out = Tools(CodeIndex(repo)).read_file("pkg/cache.py", 7, 8)
    assert "    7      def get(self, key):" in out and "lines 7-8 of 17" in out


def test_git_log_never_uses_a_shell(repo):
    t = Tools(CodeIndex(repo))
    with pytest.raises(ToolError):               # not a git repo yet
        t.git_log()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm",
                    "add cache"], check=True)
    assert "add cache" in t.git_log()
    # shell metacharacters stay a literal (nonexistent) path: no command runs
    assert t.git_log(path="x; touch /tmp/pwned") == "No commits."
    assert not Path("/tmp/pwned").exists()


# ------------------------------------------------------------------ protocol (raw JSON-RPC)
def rpc(server, method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return server.handle(msg)


def init(server, version="2025-11-25"):
    r = rpc(server, "initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return r


def test_lifecycle_and_version_negotiation(repo):
    s = Server(str(repo))
    assert rpc(s, "tools/list")["error"]["code"] == INVALID_REQUEST        # before initialize
    assert init(s, "2025-06-18")["result"]["protocolVersion"] == "2025-06-18"
    assert init(Server(str(repo)), "1999-01-01")["result"]["protocolVersion"] == "2025-11-25"
    assert s.initialized


def test_errors_follow_json_rpc(repo):
    s = Server(str(repo))
    init(s)
    assert rpc(s, "nope")["error"]["code"] == METHOD_NOT_FOUND
    assert rpc(s, "tools/call", {"name": "rm_rf"})["error"]["code"] == INVALID_PARAMS
    assert s.handle({"jsonrpc": "1.0", "id": 9, "method": "ping"})["error"]["code"] == INVALID_REQUEST
    assert s.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}) is None
    # a tool failure is a *result* with isError, so the model can read it and recover
    r = rpc(s, "tools/call", {"name": "read_file", "arguments": {"path": "../../etc/passwd"}})["result"]
    assert r["isError"] and "outside" in r["content"][0]["text"]
    r = rpc(s, "tools/call", {"name": "read_file", "arguments": {"pathh": "x"}})["result"]
    assert r["isError"] and "bad arguments" in r["content"][0]["text"]


def test_resources_paginate_and_read(repo, monkeypatch):
    import codemcp.server as srv
    monkeypatch.setattr(srv, "PAGE_SIZE", 2)
    s = Server(str(repo))
    init(s)
    seen, cursor = [], None
    while True:
        res = rpc(s, "resources/list", {"cursor": cursor} if cursor else {})["result"]
        seen += [r["uri"] for r in res["resources"]]
        cursor = res.get("nextCursor")
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == len(s.index.mtimes)
    text = rpc(s, "resources/read", {"uri": "repo://pkg/cache.py"})["result"]["contents"][0]["text"]
    assert "class LRUCache" in text
    assert rpc(s, "resources/read", {"uri": "repo://nope.py"})["error"]["code"] == -32002


def test_prompts(repo):
    s = Server(str(repo))
    init(s)
    names = {p["name"] for p in rpc(s, "prompts/list")["result"]["prompts"]}
    assert names == {"explain_symbol", "review_file", "onboard"}
    msgs = rpc(s, "prompts/get", {"name": "review_file", "arguments": {"path": "pkg/cache.py"}})["result"]["messages"]
    assert msgs[0]["content"]["type"] == "resource" and "LRUCache" in msgs[0]["content"]["resource"]["text"]
    assert rpc(s, "prompts/get", {"name": "explain_symbol", "arguments": {}})["error"]["code"] == INVALID_PARAMS


def test_stdio_transport_handles_garbage_lines(repo):
    import io
    out = io.BytesIO()
    serve(str(repo), stdin=io.BytesIO(b'{not json\n\n{"jsonrpc":"2.0","id":1,"method":"ping"}\n'), stdout=out)
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert replies[0]["error"]["code"] == PARSE_ERROR and replies[1] == {"jsonrpc": "2.0", "id": 1, "result": {}}


# ------------------------------------------------------------------ interop with the official MCP SDK client
def test_official_sdk_client_can_use_every_feature(repo):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def main():
        params = StdioServerParameters(command=sys.executable, args=["-m", "codemcp", "--root", str(repo)],
                                       cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT)})
        async with stdio_client(params, errlog=open(os.devnull, "w")) as (read, write):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                assert info.server_info.name == "codebase-mcp"
                tools = {t.name for t in (await session.list_tools()).tools}
                assert tools == {"search_code", "read_file", "list_files", "find_symbol", "git_log"}
                res = await session.call_tool("search_code", {"query": "retry backoff", "k": 2})
                assert not res.is_error and "retry_with_backoff" in res.content[0].text
                res = await session.call_tool("read_file", {"path": "../../../etc/passwd"})
                assert res.is_error
                resources = (await session.list_resources()).resources
                assert any(str(r.uri) == "repo://pkg/cache.py" for r in resources)
                body = await session.read_resource("repo://server.go")
                assert "func Serve" in body.contents[0].text
                prompt = await session.get_prompt("explain_symbol", {"name": "Serve"})
                assert "find_symbol" in prompt.messages[0].content.text

    asyncio.run(asyncio.wait_for(main(), timeout=30))
