"""Code-search eval: 26 hand-written developer questions over three real repos, each labelled with the
function that answers it.

    python eval/run_eval.py --root <folder containing tinyredis/, durable-agent/, hybrid-rag/>

A hit means the labelled file AND symbol appear in the results. Three configurations are compared, so the
README can show what each design choice is worth.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from codemcp import index as idx  # noqa: E402

QUERIES = Path(__file__).with_name("queries.jsonl")


def plain_tokenize(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text) if w.lower() not in idx.STOP]


def matches(chunk, expected: str) -> bool:
    path, sym = expected.split("::")
    return chunk.path == path and (chunk.symbol == sym or chunk.symbol.endswith("." + sym))


def run(root: str, label: str, tokenizer, path_boost: int, symbol_boost: int,
        include_docs: bool = True, test_weight: float = 1.0) -> dict:
    original = idx.tokenize
    idx.tokenize = tokenizer
    try:
        t0 = time.perf_counter()
        ci = idx.CodeIndex(root, path_boost=path_boost, symbol_boost=symbol_boost)
        build_ms = (time.perf_counter() - t0) * 1000
        rows, misses = [], []
        t1 = time.perf_counter()
        for line in QUERIES.read_text().splitlines():
            q = json.loads(line)
            hits = [c for c, _ in ci.search(q["q"], k=10, include_docs=include_docs, test_weight=test_weight)]
            rank = next((r for r, c in enumerate(hits, 1) if any(matches(c, e) for e in q["expect"])), None)
            rows.append(rank)
            if rank is None or rank > 5:
                misses.append((q["q"], [f"{c.path}::{c.symbol or c.kind}" for c in hits[:3]]))
        query_ms = (time.perf_counter() - t1) * 1000 / len(rows)
    finally:
        idx.tokenize = original
    n = len(rows)
    return {"config": label, "hit@1": sum(r == 1 for r in rows if r) / n, "hit@5": sum(r <= 5 for r in rows if r) / n,
            "mrr@10": sum(1 / r for r in rows if r) / n, "chunks": len(ci.chunks), "build_ms": build_ms,
            "query_ms": query_ms, "misses": misses}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", default=str(Path(__file__).with_name("results.md")))
    args = ap.parse_args()
    configs = [
        ("plain BM25 (words only)", plain_tokenize, 0, 0),
        ("+ identifier splitting", idx.tokenize, 0, 0),
        ("+ path & symbol boost", idx.tokenize, 2, 3),
        ("+ code only, tests x0.75 (default)", idx.tokenize, 2, 3, False, 0.75),
    ]
    results = [run(args.root, *c) for c in configs]
    lines = [f"# Code search eval ({len(QUERIES.read_text().splitlines())} queries, {results[-1]['chunks']} chunks)", "",
             "| config | hit@1 | hit@5 | MRR@10 | index build | per query |", "|---|---|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r['config']} | {r['hit@1']:.2f} | {r['hit@5']:.2f} | {r['mrr@10']:.2f} | "
                     f"{r['build_ms']:.0f} ms | {r['query_ms']:.1f} ms |")
    lines += ["", f"## Misses for the default config (not in top 5): {len(results[-1]['misses'])}", ""]
    lines += [f"- **{q}** -> got {', '.join(top)}" for q, top in results[-1]["misses"]]
    Path(args.out).write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
