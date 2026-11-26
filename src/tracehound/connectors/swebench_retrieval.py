from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor


def parse_swebench_doc_id(doc_id: str) -> tuple[str, str, str]:
    """Parse SWE-bench corpus ID '{repo}:{commit_prefix}:{filepath}' into components."""
    parts = doc_id.split(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return parts[0], "", parts[1]
    return "unknown", "", doc_id


def _parse_repos_filter(raw: Any) -> set[str]:
    if not raw:
        return set()
    if isinstance(raw, str):
        return {item.strip() for item in raw.split(",") if item.strip()}
    if isinstance(raw, (list, tuple, set)):
        return {str(item).strip() for item in raw if str(item).strip()}
    return set()


def _parse_optional_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    val = int(raw)
    return val if val > 0 else None


class SWEBenchRetrievalConnector(BaseConnector):
    """Local Parquet connector for the MTEB SWEbenchCodeRetrieval benchmark dataset."""

    source_type = "swebench_retrieval"

    def _corpus_files(self) -> list[Path]:
        dataset_dir = Path(str(self.config.get("dataset_dir", ""))).expanduser()
        corpus_glob = str(self.config.get("corpus_glob", "corpus/test-*.parquet"))
        if not dataset_dir.exists():
            return []
        return sorted(dataset_dir.glob(corpus_glob))

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        import pyarrow.parquet as pq

        files = self._corpus_files()
        if not files:
            return

        repo_filter = _parse_repos_filter(self.config.get("repos"))
        max_docs = _parse_optional_int(self.config.get("max_docs"))
        batch_size = int(self.config.get("batch_size") or 500)

        yielded = 0
        for shard_path in files:
            shard_mtime = datetime.fromtimestamp(shard_path.stat().st_mtime, tz=timezone.utc)
            pf = pq.ParquetFile(shard_path)

            for batch in pf.iter_batches(batch_size=batch_size, columns=["_id", "title", "text"]):
                ids = batch.column("_id").to_pylist()
                titles = batch.column("title").to_pylist()
                texts = batch.column("text").to_pylist()

                for raw_id, raw_title, raw_text in zip(ids, titles, texts, strict=False):
                    external_id = str(raw_id)
                    repo, commit, filepath = parse_swebench_doc_id(external_id)

                    if repo_filter and repo not in repo_filter:
                        continue

                    title = str(raw_title or filepath or external_id)
                    content = str(raw_text or "")
                    component = repo.split("/")[-1] if "/" in repo else repo
                    url = (
                        f"https://github.com/{repo}/blob/{commit}/{filepath}"
                        if repo != "unknown" and commit and filepath
                        else f"file://{shard_path}#{external_id}"
                    )

                    yield CanonicalDocument(
                        parent_doc_id=f"{self.source_name}:{external_id}",
                        source_type=self.source_name,
                        external_id=external_id,
                        title=title,
                        content=content,
                        updated_at=shard_mtime,
                        url=url,
                        metadata={
                            "repo": repo,
                            "component": component,
                            "commit": commit,
                            "filepath": filepath,
                            "language": "python",
                            "status": "indexed",
                        },
                    )
                    yielded += 1
                    if max_docs is not None and yielded >= max_docs:
                        return

    def health_check(self) -> HealthStatus:
        dataset_dir = Path(str(self.config.get("dataset_dir", ""))).expanduser()
        if not dataset_dir.exists():
            return HealthStatus(ok=False, detail=f"Dataset directory not found: {dataset_dir}")

        files = self._corpus_files()
        if not files:
            glob_pat = self.config.get("corpus_glob", "corpus/test-*.parquet")
            return HealthStatus(
                ok=False,
                detail=f"No parquet shards matched '{glob_pat}' under {dataset_dir}",
            )

        try:
            import pyarrow.parquet as pq

            total_rows = sum(pq.ParquetFile(f).metadata.num_rows for f in files)
            return HealthStatus(
                ok=True,
                detail=(
                    f"Found {len(files)} parquet shard(s) ({total_rows} corpus docs) "
                    f"in {dataset_dir}."
                ),
            )
        except ImportError:
            return HealthStatus(
                ok=False,
                detail=(
                    "pyarrow is required for SWEBenchRetrievalConnector. "
                    "Install with 'pip install pyarrow'."
                ),
            )
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
