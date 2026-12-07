# CSV & Metrics Analysis Checklist

1. Inspect column headers, row count, and missing values before computing percentiles.
2. Separate `p50`, `p95`, and `p99` latency metrics clearly with explicit units (`ms` vs `s`).
3. Verify timestamp timezone (prefer UTC) before aligning incident spikes with deploy markers.
4. Save charts as high-DPI PNG (`dpi=150`) under `/workspace/outputs/` so Workbench promotes them into versioned Room Artifacts.
