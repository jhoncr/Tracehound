"""Pure-Python CSV quick summary helper mounted read-only into Pyodide."""

from __future__ import annotations

import csv
import sys
from pathlib import Path


def summarize_csv(path: str | Path) -> dict[str, object]:
    file_path = Path(path)
    with file_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        columns = list(reader.fieldnames or [])
    null_counts = {
        col: sum(1 for row in rows if not (row.get(col) or "").strip())
        for col in columns
    }
    return {
        "file": file_path.name,
        "row_count": len(rows),
        "columns": columns,
        "null_counts": null_counts,
    }


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "/workspace/inputs/data.csv"
    print(summarize_csv(target))
