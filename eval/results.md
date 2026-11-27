# Code search eval (26 queries, 492 chunks)

| config | hit@1 | hit@5 | MRR@10 | index build | per query |
|---|---|---|---|---|---|
| plain BM25 (words only) | 0.46 | 0.73 | 0.58 | 60 ms | 0.1 ms |
| + identifier splitting | 0.46 | 0.85 | 0.59 | 121 ms | 0.3 ms |
| + path & symbol boost | 0.50 | 0.88 | 0.64 | 90 ms | 0.2 ms |
| + code only, tests x0.75 (default) | 0.62 | 0.88 | 0.74 | 84 ms | 0.2 ms |

## Misses for the default config (not in top 5): 3

- **lazy expiry when a key is read** -> got tinyredis/internal/store/store_test.go::TestExpiryLazyAndTTL, tinyredis/internal/aof/aof_test.go::TestReplayReproducesStateExactly, tinyredis/internal/store/store.go::StartActiveExpiry
- **rebuild agent state by replaying the event log** -> got durable-agent/agent/runner.py::RunState, tinyredis/internal/aof/aof.go::Rewrite, durable-agent/agent/store.py::EventStore.runs
- **exponential backoff with full jitter** -> got durable-agent/agent/retry.py::window, durable-agent/tests/test_agent.py::test_backoff_is_bounded_full_jitter, hybrid-rag/rag/corpus.py::Chunk.full_text
