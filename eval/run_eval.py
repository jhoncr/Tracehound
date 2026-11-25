"""Offline search relevance evaluation harness (Recall@K and MRR@K)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx


def evaluate(api_url: str, dataset_path: Path, k: int = 10) -> None:
    lines = [line for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    cases = [json.loads(line) for line in lines]
    if not cases:
        raise SystemExit("No evaluation cases found.")

    hits = 0
    reciprocal_ranks: list[float] = []
    latencies: list[float] = []

    with httpx.Client(base_url=api_url.rstrip("/"), timeout=30.0) as client:
        for case in cases:
            resp = client.post(
                "/v1/search",
                json={"query": case["query"], "limit": k, "group_by_doc": True},
            )
            resp.raise_for_status()
            body = resp.json()
            latencies.append(float(body["took_ms"]))
            returned_ids = [r["parent_doc_id"] for r in body["results"]]
            expected = set(case["expected_parent_doc_ids"])

            rank = next((idx + 1 for idx, doc_id in enumerate(returned_ids) if doc_id in expected), None)
            if rank is not None:
                hits += 1
                reciprocal_ranks.append(1.0 / rank)
            else:
                reciprocal_ranks.append(0.0)

    latencies.sort()
    p95 = latencies[int(0.95 * (len(latencies) - 1))]
    print(f"Evaluated {len(cases)} queries (k={k})")
    print(f"  Recall@{k}: {hits / len(cases):.3f}")
    print(f"  MRR@{k}:    {sum(reciprocal_ranks) / len(cases):.3f}")
    print(f"  p95 latency: {p95:.1f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--dataset", type=Path, default=Path("eval/golden_queries.example.jsonl"))
    parser.add_argument("--k", type=int, default=10)
    args = parser.parse_args()
    evaluate(args.api_url, args.dataset, args.k)
