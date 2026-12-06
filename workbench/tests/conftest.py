from __future__ import annotations

from pathlib import Path

import pytest

from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import AESGCMEnvelopeCipher, generate_key_b64
from workbench.storage.blob_store import LocalFSBlobStore
from workbench.storage.postgres import InMemoryWorkbenchStore
from workbench.storage.room_vector_store import InMemoryRoomVectorStore


@pytest.fixture
def test_cipher() -> AESGCMEnvelopeCipher:
    return AESGCMEnvelopeCipher(
        {"k1": generate_key_b64(), "k2": generate_key_b64()},
        active_key_id="k1",
    )


@pytest.fixture
def test_settings(tmp_path: Path) -> WorkbenchSettings:
    return WorkbenchSettings(
        storage={  # type: ignore[arg-type]
            "backend": "local_fs",
            "local_root_dir": str(tmp_path / "blobs"),
        }
    )


@pytest.fixture
def in_memory_store() -> InMemoryWorkbenchStore:
    return InMemoryWorkbenchStore()


@pytest.fixture
def local_blob_store(tmp_path: Path) -> LocalFSBlobStore:
    return LocalFSBlobStore(tmp_path / "blobs")


@pytest.fixture
def in_memory_vector_store() -> InMemoryRoomVectorStore:
    return InMemoryRoomVectorStore()
