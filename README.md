# codebase-mcp

A **Model Context Protocol server written from scratch** (no MCP SDK, zero dependencies) that gives AI coding
agents like Claude Desktop, Cursor or your own agent safe, read-only access to one code repository:
symbol-aware code search, file reading with line numbers, definition lookup and git history.

- **Protocol from scratch**: JSON-RPC 2.0 over stdio, version negotiation (2024-11-05 to 2025-11-25),
  tools, paginated resources, resource templates, prompts, correct error semantics
- **Verified against the official MCP Python SDK client**: a test drives every feature through it
- **Symbol-aware indexing**: Python via its real syntax tree; Go, TS/JS, Rust, Java and C-like languages via
  definition detection (doc comments attached to the right function); line windows for everything else
- **Identifier-aware BM25 search**, incremental re-indexing on file changes, under 0.1 s to index three repos (~490 chunks)
- **Security**: path sandbox (including symlink escapes), refuses `.env`/keys/credentials, skips vendored
  dirs, git runs as an argv list (never through a shell), 400-line read cap
- **Measured**: a 26-query hand-labelled code-search eval with an ablation for every design choice

## Tools, resources, prompts

| kind | name | what it does |
|---|---|---|
| tool | `search_code` | ranked functions/classes/sections for a query, with `path:start-end` |
| tool | `read_file` | file contents with line numbers, paged in 400-line windows |
| tool | `find_symbol` | where a function/class/method is defined |
| tool | `list_files` | files matching a glob |
| tool | `git_log` | recent commits, optionally for one file |
| resource | `repo://{path}` | every indexed file, paginated `resources/list` |
| prompt | `explain_symbol`, `review_file`, `onboard` | ready-made workflows; `review_file` embeds the file as a resource |

## Search quality

26 developer-style questions ("where is the append only file replayed at startup and a torn write repaired")
over three real repos (a Go Redis clone, a Python agent, a RAG system), each labelled with the function that answers it.

| configuration | hit@1 | hit@5 | MRR@10 |
|---|---|---|---|
| plain BM25 on words | 0.46 | 0.73 | 0.58 |
| + split `snake_case` / `CamelCase` identifiers | 0.46 | 0.85 | 0.59 |
| + boost file path and symbol name | 0.50 | 0.88 | 0.64 |
| **+ code-only by default, tests weighted 0.75** | **0.62** | **0.88** | **0.74** |

The first version scored 0.73 hit@5 / 0.52 MRR. Reading the misses showed three real bugs, not tuning
problems (details in [DESIGN.md](DESIGN.md)): Go doc comments were indexed under the *previous* function,
READMEs outranked the code they describe, and tests outranked their implementations.
**Caveat:** these 26 queries were also used during development, so the numbers are optimistic. A held-out
query set is the honest next step. Full results: [eval/results.md](eval/results.md).

## Use it

```bash
pip install -e .            # no runtime dependencies
codebase-mcp --root /path/to/repo      # speaks MCP on stdin/stdout
```

**Claude Desktop**: add to `claude_desktop_config.json` (Windows: `%APPDATA%\Claude\claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "my-repo": {
      "command": "python",
      "args": ["-m", "codemcp", "--root", "C:\\Users\\you\\projects\\Seat Signal"],
      "env": {"PYTHONPATH": "C:\\Users\\you\\projects\\codebase-mcp"}
    }
  }
}
```
**Cursor**: the same block in `.cursor/mcp.json`.

## Tests
```bash
pip install -e ".[test]"
pytest -q                          # 16 tests, ~1 s
python eval/run_eval.py --root <folder with tinyredis/, durable-agent/, hybrid-rag/>
```
Covers chunking per language, sandbox escapes (`../`, absolute paths, symlinks), secrets refusal, shell
injection through `git_log`, JSON-RPC error codes, lifecycle/version negotiation, resource pagination,
prompts, malformed input on the wire, and a full session through the **official SDK client**.

## Layout
```
codemcp/server.py   JSON-RPC dispatch, lifecycle, tools/resources/prompts handlers, stdio loop
codemcp/tools.py    tool implementations + JSON Schemas, sandbox
codemcp/index.py    file walking, per-language chunking, BM25 index, symbol table
eval/               labelled queries and the ablation script
```
