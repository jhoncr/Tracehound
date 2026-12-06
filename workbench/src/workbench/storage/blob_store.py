from __future__ import annotations

import asyncio
import hashlib
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from workbench.core.config import StorageConfig
from workbench.core.errors import NotFoundError, QuotaExceededError, UpstreamError, ValidationError
from workbench.core.models import ObjectMetadata, PresignedPut

try:
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover - optional when running without S3 SDK
    boto3 = None  # type: ignore[assignment]
    BotoConfig = None  # type: ignore[assignment,misc]
    BotoCoreError = Exception  # type: ignore[assignment,misc]
    ClientError = Exception  # type: ignore[assignment,misc]


@runtime_checkable
class BlobStore(Protocol):
    """Object storage protocol for Nutanix Objects S3 / MinIO / LocalFS (§10.1)."""

    async def presign_put(
        self,
        key: str,
        *,
        content_length: int,
        content_type: str,
        content_md5: str | None = None,
        expires_seconds: int = 600,
    ) -> PresignedPut: ...

    async def presign_get(
        self,
        key: str,
        *,
        response_content_type: str,
        response_content_disposition: str,
        expires_seconds: int = 300,
    ) -> str: ...

    async def head_object(self, key: str) -> ObjectMetadata | None: ...

    async def get_range(self, key: str, start: int, end: int) -> bytes: ...

    async def get_bytes(self, key: str, max_bytes: int) -> bytes: ...

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> str: ...

    async def copy_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        content_type: str,
        content_disposition: str,
    ) -> None: ...

    async def delete_object(self, key: str) -> None: ...

    async def ping(self) -> bool: ...


def _validate_object_key(key: str) -> str:
    cleaned = key.lstrip("/")
    if not cleaned or "\x00" in cleaned:
        raise ValidationError("Invalid storage object key.", code="INVALID_OBJECT_KEY")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValidationError("Invalid storage object key path.", code="INVALID_OBJECT_KEY")
    return cleaned


class S3BlobStore:
    """S3-compatible BlobStore for Nutanix Objects S3 and MinIO parity (§5.1).

    Uses SigV4, path-style addressing, optional corporate CA verification, and dual internal vs
    public endpoint clients so browser presigned URLs sign the browser-reachable host.
    """

    def __init__(
        self,
        config: StorageConfig,
        *,
        internal_client: Any | None = None,
        presign_client: Any | None = None,
    ) -> None:
        self._config = config
        self._bucket = config.bucket

        if internal_client is not None:
            self._internal = internal_client
            self._presign = presign_client or internal_client
        else:
            if boto3 is None or BotoConfig is None:
                raise UpstreamError(
                    "boto3 is required for S3BlobStore; install workbench[s3].",
                    code="S3_SDK_MISSING",
                )
            boto_cfg = BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": config.addressing_style},
            )
            verify: str | bool = config.ca_bundle_path if config.ca_bundle_path else True
            common_kwargs: dict[str, Any] = {
                "region_name": config.region,
                "aws_access_key_id": config.access_key_id,
                "aws_secret_access_key": config.secret_access_key,
                "config": boto_cfg,
                "verify": verify,
            }
            self._internal = boto3.client(
                "s3",
                endpoint_url=config.endpoint_url or None,
                **common_kwargs,
            )
            public_ep = config.public_endpoint_url or config.endpoint_url
            if public_ep == config.endpoint_url:
                self._presign = self._internal
            else:
                self._presign = boto3.client(
                    "s3",
                    endpoint_url=public_ep or None,
                    **common_kwargs,
                )

    @property
    def bucket(self) -> str:
        return str(self._bucket)

    async def presign_put(
        self,
        key: str,
        *,
        content_length: int,
        content_type: str,
        content_md5: str | None = None,
        expires_seconds: int = 600,
    ) -> PresignedPut:
        cleaned = _validate_object_key(key)
        params: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": cleaned,
            "ContentLength": content_length,
            "ContentType": content_type,
        }
        required_headers: dict[str, str] = {
            "Content-Type": content_type,
        }
        if content_md5:
            params["ContentMD5"] = content_md5
            required_headers["Content-MD5"] = content_md5

        def _sign() -> str:
            return str(
                self._presign.generate_presigned_url(
                    ClientMethod="put_object",
                    Params=params,
                    ExpiresIn=expires_seconds,
                    HttpMethod="PUT",
                )
            )

        url = await asyncio.to_thread(_sign)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)
        return PresignedPut(url=url, required_headers=required_headers, expires_at=expires_at)

    async def presign_get(
        self,
        key: str,
        *,
        response_content_type: str,
        response_content_disposition: str,
        expires_seconds: int = 300,
    ) -> str:
        cleaned = _validate_object_key(key)
        params = {
            "Bucket": self._bucket,
            "Key": cleaned,
            "ResponseContentType": response_content_type,
            "ResponseContentDisposition": response_content_disposition,
        }

        def _sign() -> str:
            return str(
                self._presign.generate_presigned_url(
                    ClientMethod="get_object",
                    Params=params,
                    ExpiresIn=expires_seconds,
                    HttpMethod="GET",
                )
            )

        return await asyncio.to_thread(_sign)

    async def head_object(self, key: str) -> ObjectMetadata | None:
        cleaned = _validate_object_key(key)

        def _head() -> dict[str, Any] | None:
            try:
                resp = self._internal.head_object(Bucket=self._bucket, Key=cleaned)
                return dict(resp)
            except ClientError as exc:
                err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                resp_meta = getattr(exc, "response", {}).get("ResponseMetadata", {})
                http_status = int(resp_meta.get("HTTPStatusCode", 0))
                if err_code in ("404", "NoSuchKey", "NotFound") or http_status == 404:
                    return None
                raise UpstreamError(f"S3 head_object failed: {exc}", code="S3_ERROR") from exc
            except BotoCoreError as exc:
                raise UpstreamError(f"S3 head_object failed: {exc}", code="S3_ERROR") from exc

        resp = await asyncio.to_thread(_head)
        if resp is None:
            return None
        etag = resp.get("ETag")
        if isinstance(etag, str):
            etag = etag.strip('"')
        return ObjectMetadata(
            key=cleaned,
            content_length=int(resp.get("ContentLength", 0)),
            content_type=str(resp.get("ContentType", "application/octet-stream")),
            etag=etag,
            last_modified=resp.get("LastModified"),
        )

    async def get_range(self, key: str, start: int, end: int) -> bytes:
        cleaned = _validate_object_key(key)
        if start < 0 or end < start:
            raise ValidationError("Invalid byte range.", code="INVALID_RANGE")

        def _read() -> bytes:
            try:
                resp = self._internal.get_object(
                    Bucket=self._bucket,
                    Key=cleaned,
                    Range=f"bytes={start}-{end}",
                )
                body = resp["Body"]
                try:
                    return bytes(body.read())
                finally:
                    body.close()
            except ClientError as exc:
                err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                if err_code in ("404", "NoSuchKey"):
                    raise NotFoundError(f"Object not found: {cleaned}") from exc
                raise UpstreamError(f"S3 get_range failed: {exc}", code="S3_ERROR") from exc
            except BotoCoreError as exc:
                raise UpstreamError(f"S3 get_range failed: {exc}", code="S3_ERROR") from exc

        return await asyncio.to_thread(_read)

    async def get_bytes(self, key: str, max_bytes: int) -> bytes:
        cleaned = _validate_object_key(key)

        def _read() -> bytes:
            try:
                resp = self._internal.get_object(Bucket=self._bucket, Key=cleaned)
                content_length = resp.get("ContentLength")
                if content_length is not None and int(content_length) > max_bytes:
                    resp["Body"].close()
                    raise QuotaExceededError(
                        f"Object exceeds maximum read size ({max_bytes} bytes).",
                        code="OBJECT_TOO_LARGE",
                    )
                body = resp["Body"]
                try:
                    data = bytes(body.read(max_bytes + 1))
                finally:
                    body.close()
                if len(data) > max_bytes:
                    raise QuotaExceededError(
                        f"Object exceeds maximum read size ({max_bytes} bytes).",
                        code="OBJECT_TOO_LARGE",
                    )
                return data
            except (NotFoundError, QuotaExceededError):
                raise
            except ClientError as exc:
                err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                if err_code in ("404", "NoSuchKey"):
                    raise NotFoundError(f"Object not found: {cleaned}") from exc
                raise UpstreamError(f"S3 get_bytes failed: {exc}", code="S3_ERROR") from exc
            except BotoCoreError as exc:
                raise UpstreamError(f"S3 get_bytes failed: {exc}", code="S3_ERROR") from exc

        return await asyncio.to_thread(_read)

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> str:
        cleaned = _validate_object_key(key)

        def _put() -> str:
            try:
                resp = self._internal.put_object(
                    Bucket=self._bucket,
                    Key=cleaned,
                    Body=data,
                    ContentType=content_type,
                )
                etag = str(resp.get("ETag", "")).strip('"')
                return etag or hashlib.md5(data).hexdigest()  # noqa: S324
            except (ClientError, BotoCoreError) as exc:
                raise UpstreamError(f"S3 put_bytes failed: {exc}", code="S3_ERROR") from exc

        return await asyncio.to_thread(_put)

    async def copy_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        content_type: str,
        content_disposition: str,
    ) -> None:
        cleaned_src = _validate_object_key(src_key)
        cleaned_dst = _validate_object_key(dst_key)

        def _copy() -> None:
            try:
                self._internal.copy_object(
                    Bucket=self._bucket,
                    Key=cleaned_dst,
                    CopySource={"Bucket": self._bucket, "Key": cleaned_src},
                    MetadataDirective="REPLACE",
                    ContentType=content_type,
                    ContentDisposition=content_disposition,
                )
            except ClientError as exc:
                err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                if err_code in ("404", "NoSuchKey"):
                    raise NotFoundError(f"Source object not found: {cleaned_src}") from exc
                raise UpstreamError(f"S3 copy_object failed: {exc}", code="S3_ERROR") from exc
            except BotoCoreError as exc:
                raise UpstreamError(f"S3 copy_object failed: {exc}", code="S3_ERROR") from exc

        await asyncio.to_thread(_copy)

    async def delete_object(self, key: str) -> None:
        cleaned = _validate_object_key(key)

        def _delete() -> None:
            try:
                self._internal.delete_object(Bucket=self._bucket, Key=cleaned)
            except (ClientError, BotoCoreError) as exc:
                raise UpstreamError(f"S3 delete_object failed: {exc}", code="S3_ERROR") from exc

        await asyncio.to_thread(_delete)

    async def ping(self) -> bool:
        def _ping() -> bool:
            try:
                self._internal.head_bucket(Bucket=self._bucket)
                return True
            except Exception:
                return False

        return await asyncio.to_thread(_ping)


class LocalFSBlobStore:
    """Filesystem-backed BlobStore for unit tests and offline local development."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        public_base_url: str = "http://localhost:9000/workbench-artifacts",
    ) -> None:
        self._root = Path(root_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._public_base_url = public_base_url.rstrip("/")

    def _resolve_path(self, key: str) -> Path:
        cleaned = _validate_object_key(key)
        target = (self._root / cleaned).resolve()
        if not target.is_relative_to(self._root):
            raise ValidationError("Path escapes storage root.", code="INVALID_OBJECT_KEY")
        return target

    def _meta_path(self, data_path: Path) -> Path:
        return data_path.with_name(f"{data_path.name}.meta.json")

    async def presign_put(
        self,
        key: str,
        *,
        content_length: int,
        content_type: str,
        content_md5: str | None = None,
        expires_seconds: int = 600,
    ) -> PresignedPut:
        cleaned = _validate_object_key(key)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)
        query: dict[str, str] = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Expires": str(expires_seconds),
            "X-Amz-Signature": hashlib.sha256(
                f"put:{cleaned}:{content_length}:{content_type}".encode()
            ).hexdigest(),
        }
        headers = {"Content-Type": content_type}
        if content_md5:
            headers["Content-MD5"] = content_md5
        url = f"{self._public_base_url}/{cleaned}?{urllib.parse.urlencode(query)}"
        return PresignedPut(url=url, required_headers=headers, expires_at=expires_at)

    async def presign_get(
        self,
        key: str,
        *,
        response_content_type: str,
        response_content_disposition: str,
        expires_seconds: int = 300,
    ) -> str:
        cleaned = _validate_object_key(key)
        query = {
            "response-content-type": response_content_type,
            "response-content-disposition": response_content_disposition,
            "X-Amz-Expires": str(expires_seconds),
            "X-Amz-Signature": hashlib.sha256(f"get:{cleaned}".encode()).hexdigest(),
        }
        return f"{self._public_base_url}/{cleaned}?{urllib.parse.urlencode(query)}"

    async def head_object(self, key: str) -> ObjectMetadata | None:
        path = self._resolve_path(key)
        if not path.exists():
            return None
        stat = path.stat()
        content_type = "application/octet-stream"
        etag: str | None = None
        meta_file = self._meta_path(path)
        if meta_file.exists():
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            content_type = str(meta.get("content_type", content_type))
            etag = meta.get("etag")
        return ObjectMetadata(
            key=_validate_object_key(key),
            content_length=stat.st_size,
            content_type=content_type,
            etag=etag,
            last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
        )

    async def get_range(self, key: str, start: int, end: int) -> bytes:
        if start < 0 or end < start:
            raise ValidationError("Invalid byte range.", code="INVALID_RANGE")
        path = self._resolve_path(key)
        if not path.exists():
            raise NotFoundError(f"Object not found: {key}")
        with path.open("rb") as fh:
            fh.seek(start)
            return fh.read(end - start + 1)

    async def get_bytes(self, key: str, max_bytes: int) -> bytes:
        path = self._resolve_path(key)
        if not path.exists():
            raise NotFoundError(f"Object not found: {key}")
        if path.stat().st_size > max_bytes:
            raise QuotaExceededError(
                f"Object exceeds maximum read size ({max_bytes} bytes).",
                code="OBJECT_TOO_LARGE",
            )
        return path.read_bytes()

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> str:
        path = self._resolve_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        etag = hashlib.md5(data).hexdigest()  # noqa: S324
        self._meta_path(path).write_text(
            json.dumps({"content_type": content_type, "etag": etag}),
            encoding="utf-8",
        )
        return etag

    async def copy_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        content_type: str,
        content_disposition: str,
    ) -> None:
        src = self._resolve_path(src_key)
        if not src.exists():
            raise NotFoundError(f"Source object not found: {src_key}")
        dst = self._resolve_path(dst_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        dst.write_bytes(data)
        etag = hashlib.md5(data).hexdigest()  # noqa: S324
        self._meta_path(dst).write_text(
            json.dumps(
                {
                    "content_type": content_type,
                    "content_disposition": content_disposition,
                    "etag": etag,
                }
            ),
            encoding="utf-8",
        )

    async def delete_object(self, key: str) -> None:
        path = self._resolve_path(key)
        path.unlink(missing_ok=True)
        self._meta_path(path).unlink(missing_ok=True)

    async def ping(self) -> bool:
        return self._root.exists()


def build_blob_store(config: StorageConfig) -> BlobStore:
    """Instantiate configured BlobStore ('s3' or 'local_fs')."""
    if config.backend == "local_fs":
        root = config.local_root_dir or "/tmp/workbench-local-blobs"
        return LocalFSBlobStore(root_dir=root)
    return S3BlobStore(config)
