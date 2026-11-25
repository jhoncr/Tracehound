"""Evaluate Tracehound against the local MTEB SWEbenchCodeRetrieval benchmark."""

from __future__ import annotations

import argparse
import math
from collections import defaultdict
from pathlib import Path

import httpx
import pyarrow.parquet as pq


def _ndcg_at_k(returned: list[str], relevant: set[str], k: int) -> float:
    dcg = 0.0
    for idx, doc_id in enumerate(returned[:k], start=1):
        if doc_id in relevant:
            dcg += 1.0 / math.log2(idx + 1)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0 else 0.0


def evaluate_swebench(
    api_url: str,
    dataset_dir: Path,
    source_name: str = "swebench_retrieval",
    repos: set[str] | None = None,
    k: int = 10,
    max_queries: int | None = None,
) -> None:
    qrels_table = pq.read_table(sorted(dataset_dir.glob("data/test-*.parquet")))
    qrels: dict[str, set[str]] = defaultdict(set)
    for row in qrels_table.to_pylist():
        if int(row.get("score", 0)) > 0:
            corpus_id = str(row["corpus-id"])
            repo = corpus_id.split(":", 1)[0]
            if repos and repo not in repos:
                continue
            qrels[str(row["query-id"])].add(f"{source_name}:{corpus_id}")

    queries_table = pq.read_table(sorted(dataset_dir.glob("queries/test-*.parquet")))
    queries = [
        (str(r["_id"]), str(r["text"]))
        for r in queries_table.to_pylist()
        if str(r["_id"]) in qrels
    ]
    if max_queries:
        queries = queries[:max_queries]

    if not queries:
        raise SystemExit("No matching queries found for the selected dataset/repos filter.")

    r1 = r5 = r10 = 0
    mrr_total = 0.0
    ndcg_total = 0.0
    latencies: list[float] = []

    with httpx.Client(base_url=api_url.rstrip("/"), timeout=60.0) as client:
        for query_id, query_text in queries:
            resp = client.post(
                "/v1/search",
                json={
                    "query": query_text[:2000],
                    "source_types": [source_name],
                    "limit": k,
                    "group_by_doc": True,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            latencies.append(float(body["took_ms"]))
            returned = [item["parent_doc_id"] for item in body["results"]]
            expected = qrels[query_id]

            first_rank = next(
                (idx + 1 for idx, doc_id in enumerate(returned) if doc_id in expected),
                None,
            )
            if first_rank is not None:
                if first_rank <= 1:
                    r1 += 1
                if first_rank <= 5:
                    r5 += 1
                if first_rank <= k:
                    r10 += 1
                mrr_total += 1.0 / first_rank
            ndcg_total += _ndcg_at_k(returned, expected, k)

    n = len(queries)
    latencies.sort()
    p95 = latencies[int(0.95 * (n - 1))]
    print(f"Evaluated {n} SWE-bench queries (source={source_name}, k={k})")
    print(f"  Recall@1:    {r1 / n:.3f}")
    print(f"  Recall@5:    {r5 / n:.3f}")
    print(f"  Recall@{k}:   {r10 / n:.3f}")
    print(f"  MRR@{k}:      {mrr_total / n:.3f}")
    print(f"  NDCG@{k}:     {ndcg_total / n:.3f}")
    print(f"  p95 latency: {p95:.1f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=Path("/home/dev/data/datasets/swebench-retrieval"),
    )
    parser.add_argument("--source-name", default="swebench_retrieval")
    parser.add_argument(
        "--repos",
        default="",
        help="Optional comma-separated repo filter (e.g. 'pallets/flask,psf/requests')",
    )
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--max-queries", type=int, default=None)
    args = parser.parse_args()
    repo_set = {r.strip() for r in args.repos.split(",") if r.strip()} or None
    evaluate_swebench(
        api_url=args.api_url,
        dataset_dir=args.dataset_dir,
        source_name=args.source_name,
        repos=repo_set,
        k=args.k,
        max_queries=args.max_queries,
    )
