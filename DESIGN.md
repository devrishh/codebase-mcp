# Design notes & interview prep

## What MCP is, in one paragraph
MCP is a standard way for an AI app (the *client*, e.g. Claude Desktop or Cursor) to talk to *servers* that
provide context and actions. It's JSON-RPC 2.0: requests carry an `id` and get exactly one response;
notifications have no `id` and get none. A server can offer **tools** (functions the model calls),
**resources** (data the app can attach, addressed by URI) and **prompts** (reusable workflows a user picks).
Before anything else, the client sends `initialize`; both sides agree on a protocol version and capabilities,
then the client sends `notifications/initialized`.

## Why write the protocol by hand instead of using the SDK?
To understand it, and to show I do. The SDK is what I'd use at work. The test that runs the official SDK client
against this server is the proof that hand-written ≠ incompatible.

## Decisions

**stdio transport, stdout is sacred.** Every byte on stdout must be a protocol message, so all logging goes to
stderr. One stray `print()` breaks the session, a classic MCP bug.

**Version negotiation.** If the client asks for a version I support, I echo it; otherwise I answer with my
newest and the client decides whether to continue. I support the handshake era (2024-11-05 → 2025-11-25). The
2026-07-28 spec moves to a stateless `server/discover` model; that's listed as future work.

**Protocol errors vs tool errors.** Unknown method → JSON-RPC error `-32601`. Unknown tool → `-32602`. But a tool
that *runs and fails* (file outside the repo, bad argument) returns a normal result with `isError: true`: that
text goes back to the model, which can read "path is outside the repository" and try something else. A JSON-RPC
error would only reach the client app, not the model.

**Why BM25 and not embeddings?** Code queries are dense with identifiers, which exact-term ranking handles well;
there's no model download, no GPU, no API key, and the server starts instantly inside an editor. Identifier
splitting (`evictOldest` → `evict`, `oldest`) gets most of the benefit embeddings would give on paraphrase.
My hybrid-rag project shows how I'd add dense retrieval with RRF if the eval said it was needed.

**Chunking by symbol.** A search result should be "the function that does X", not "lines 60–120". Python uses
the real `ast`. Other languages use regex definition detection, which is cheap and good enough; tree-sitter would
be the production upgrade.

**Incremental refresh.** Every search compares file modification times with the last index; it rebuilds only if
something changed. Agents edit files while they work, so a stale index would send them to the wrong lines.

**Pagination cursors are opaque strings.** Today it's an offset. Clients must not parse it, so I can change it
later (e.g. to a path) without breaking anyone.

## Security model (read-only, local, but still hostile input)
The model decides the tool arguments, and the model can be steered by text inside the repo (prompt injection).
So every argument is treated as attacker-controlled:
- paths are resolved (following symlinks) and must stay inside the root
- secrets-looking files (`.env`, `*.pem`, `id_rsa`, credentials) are never indexed or served, even if asked
- git is called with an argv list, never `shell=True`: `x; rm -rf ~` stays a filename
- reads are capped at 400 lines; results are bounded; there are no write tools at all

## The three bugs the eval found
1. **Go doc comments in the wrong chunk.** Go puts the comment above the function. My chunker started each chunk
   at the `func` line, so `// Load replays the AOF...` was glued to the end of the *previous* function. Fix: walk up
   over contiguous comment lines and start the chunk there. That alone lifted plain BM25 from 0.62 to 0.73 hit@5.
2. **Docs outranked code.** READMEs and design docs explain the same concepts in prose, so they matched queries
   better than the code itself. Fix: `search_code` searches source files by default; `include_docs=true` opts in.
3. **Tests outranked implementations.** `TestExpiryLazyAndTTL` contains every word of "lazy expiry TTL". Fix:
   test files are weighted ×0.75: still findable, but below the implementation.

## Limitations
- The eval queries were also my development set: numbers are optimistic. Next: a held-out set written by someone else.
- Regex chunking misses some definitions (C++ templates, Go generics on separate lines). Tree-sitter fixes that.
- Single-threaded: one request at a time. Fine for one editor; a shared HTTP deployment would need concurrency
  and the Streamable HTTP transport with auth.

## Questions to expect
1. Walk me through an MCP session from launch to the first tool call.
2. Why is a failed tool call not a JSON-RPC error?
3. How do you stop the model from reading `~/.ssh/id_rsa`? What about symlinks?
4. How would you add semantic search? How would you know it helped? *(eval, ablation)*
5. How would you make this work for a 2M-line monorepo? *(persistent on-disk index, file-watcher instead of mtime scan,
   tree-sitter, maybe trigram index like Zoekt for regex search)*

## Make it yours
- Point it at Seat Signal and use it from Claude Desktop for a day; fix whatever annoys you.
- Write 15 eval queries about a repo *you* didn't build, and report the held-out score.
- Add a `grep` tool (regex, ripgrep-style) and decide how to bound its output.
