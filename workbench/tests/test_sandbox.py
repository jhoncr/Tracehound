"""Comprehensive unit and live-runner tests for Tracehound Workbench sandboxes (WS-5)."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import importlib.util
import ipaddress
import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from workbench.sandbox import (
    DockerLocalSandboxManager,
    DockerSandboxConfig,
    InMemorySandboxSessionStore,
    InputArtifactSpec,
    K8sAgentSandboxManager,
    K8sPodSandboxManager,
    RunnerClient,
    SandboxAuthError,
    SandboxConfig,
    SandboxHandle,
    SandboxQuotaExceededError,
    SandboxReaper,
    SandboxSecurityError,
    SandboxUnavailableError,
    WorkspaceSync,
    build_sandbox_manager,
    classify_artifact_content,
    sanitize_workspace_path,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_SCRIPT_PATH = REPO_ROOT / "workbench" / "sandbox-image" / "runner.py"
SANDBOX_DOCKERFILE_PATH = REPO_ROOT / "workbench" / "sandbox-image" / "Dockerfile"


def _load_runner_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("workbench_sandbox_runner", RUNNER_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["workbench_sandbox_runner"] = mod
    spec.loader.exec_module(mod)
    return mod


runner_mod = _load_runner_module()


async def _bytes_stream(data: bytes, chunk_size: int = 16) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk_size):
        yield data[i : i + chunk_size]


def _generate_mtls_certs(cert_dir: Path) -> dict[str, Path]:
    """Generate an ephemeral CA, server cert (127.0.0.1), and client cert for mTLS tests."""
    now = dt.datetime.now(dt.timezone.utc)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "workbench-test-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")]
            ),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    cli_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cli_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "workbench-api")])
    cli_cert = (
        x509.CertificateBuilder()
        .subject_name(cli_name)
        .issuer_name(ca_name)
        .public_key(cli_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    paths = {
        "ca_cert": cert_dir / "ca.crt",
        "srv_cert": cert_dir / "server.crt",
        "srv_key": cert_dir / "server.key",
        "cli_cert": cert_dir / "client.crt",
        "cli_key": cert_dir / "client.key",
    }
    paths["ca_cert"].write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    paths["srv_cert"].write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    paths["srv_key"].write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    paths["cli_cert"].write_bytes(cli_cert.public_bytes(serialization.Encoding.PEM))
    paths["cli_key"].write_bytes(
        cli_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return paths


@pytest.fixture
async def live_runner(tmp_path: Path) -> AsyncIterator[tuple[Any, str, Path]]:
    workspace = tmp_path / "workspace"
    tmp_dir = tmp_path / "tmp"
    cfg = runner_mod.RunnerConfig(
        host="127.0.0.1",
        port=0,
        workspace_dir=workspace,
        tmp_dir=tmp_dir,
        max_input_file_bytes=1024,
        max_output_files=3,
        max_output_file_bytes=512,
        max_output_total_bytes=800,
    )
    server = runner_mod.SandboxRunnerServer(cfg)
    await server.start()
    endpoint = f"http://127.0.0.1:{server.bound_port}"
    try:
        yield server, endpoint, workspace
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 1. Live Runner HTTP/NDJSON Server Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_claim_oneshot_and_auth_enforcement(
    live_runner: tuple[Any, str, Path],
) -> None:
    _server, endpoint, _workspace = live_runner
    client = RunnerClient()
    token = "tok_" + "a" * 32
    try:
        # Unauthenticated /healthz reports unclaimed and never leaks token
        h1 = await client.healthz(endpoint)
        assert h1 == {"status": "ok", "claimed": False}

        # Unclaimed runner rejects exec / outputs / inputs with 401
        with pytest.raises(SandboxAuthError):
            await client.list_output_files(endpoint, token)

        # First claim succeeds (200)
        res = await client.claim(endpoint, token, "sess-1")
        assert res == {"status": "claimed", "session_id": "sess-1"}

        # /healthz now reports claimed without leaking token
        h2 = await client.healthz(endpoint)
        assert h2 == {"status": "ok", "claimed": True}
        assert token not in json.dumps(h2)

        # Any second claim returns 409 Conflict -> SandboxAuthError
        with pytest.raises(SandboxAuthError, match="409"):
            await client.claim(endpoint, "tok_" + "b" * 32, "sess-2")

        # Wrong bearer token is rejected (401)
        with pytest.raises(SandboxAuthError, match="401"):
            await client.list_output_files(endpoint, "wrong_" + "c" * 32)

        # Missing Authorization header is rejected (401)
        async with httpx.AsyncClient() as raw:
            r = await raw.get(f"{endpoint}/v1/files/outputs")
            assert r.status_code == 401
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_runner_exec_streaming_scrubbed_env_timeout_and_cap(
    live_runner: tuple[Any, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _server, endpoint, _workspace = live_runner
    monkeypatch.setenv("TOP_SECRET_CONTROL_PLANE_KEY", "super-secret-value")
    client = RunnerClient()
    token = "tok_" + "x" * 32
    try:
        await client.claim(endpoint, token, "sess-exec")

        # 1. NDJSON streaming of stdout + stderr + exit & scrubbed env
        events = [
            ev
            async for ev in client.exec(
                endpoint,
                token,
                "echo hello_out; echo hello_err >&2; env",
                timeout_seconds=10,
            )
        ]
        stdout_text = "".join(e.chunk for e in events if e.type == "stdout")
        stderr_text = "".join(e.chunk for e in events if e.type == "stderr")
        exit_events = [e for e in events if e.type == "exit"]
        assert "hello_out" in stdout_text
        assert "hello_err" in stderr_text
        assert "TOP_SECRET_CONTROL_PLANE_KEY" not in stdout_text
        assert "super-secret-value" not in stdout_text
        assert token not in stdout_text
        assert len(exit_events) == 1
        assert exit_events[0].exit_code == 0
        assert exit_events[0].timed_out is False
        assert exit_events[0].truncated is False

        # 2. Output byte cap truncation
        cap_events = [
            ev
            async for ev in client.exec(
                endpoint,
                token,
                "python3 -c 'print(\"A\" * 500)'",
                timeout_seconds=10,
                max_output_bytes=64,
            )
        ]
        cap_out = "".join(e.chunk for e in cap_events if e.type == "stdout")
        cap_exit = [e for e in cap_events if e.type == "exit"][-1]
        assert len(cap_out.encode("utf-8")) == 64
        assert cap_exit.truncated is True
        assert cap_exit.timed_out is False

        # 3. Timeout kills entire process group (parent + background grandchild)
        pid_file = _workspace / "grandchild.pid"
        timeout_events = [
            ev
            async for ev in client.exec(
                endpoint,
                token,
                f"sleep 30 & echo $! > {pid_file}; wait",
                timeout_seconds=0.3,
            )
        ]
        t_exit = [e for e in timeout_events if e.type == "exit"][-1]
        assert t_exit.timed_out is True
        assert t_exit.exit_code != 0
        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text().strip())
            await asyncio.sleep(0.05)
            with pytest.raises(ProcessLookupError):
                os.kill(grandchild_pid, 0)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_runner_inputs_outputs_traversal_symlink_fifo_and_caps(
    live_runner: tuple[Any, str, Path], tmp_path: Path
) -> None:
    _server, endpoint, workspace = live_runner
    client = RunnerClient()
    token = "tok_" + "f" * 32
    outside_secret = tmp_path / "host_secret.txt"
    outside_secret.write_text("do-not-read-me")

    try:
        await client.claim(endpoint, token, "sess-files")

        # Valid input push (nested directory)
        payload = b"col1,col2\n1,2\n"
        meta = await client.push_input_file(
            endpoint, token, "nested/data.csv", _bytes_stream(payload)
        )
        assert meta["path"] == "nested/data.csv"
        assert meta["size_bytes"] == len(payload)
        assert meta["sha256"] == hashlib.sha256(payload).hexdigest()
        assert (workspace / "inputs" / "nested" / "data.csv").read_bytes() == payload

        # Input size cap exceeded (> 1024 bytes configured in fixture)
        async with httpx.AsyncClient() as raw:
            r = await raw.put(
                f"{endpoint}/v1/files/inputs/huge.bin",
                content=b"x" * 2048,
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 413

            # Path traversal attempts directly against HTTP server
            for bad_url in (
                f"{endpoint}/v1/files/inputs/%2e%2e/escape.txt",
                f"{endpoint}/v1/files/inputs/sub/%2e%2e/%2e%2e/escape.txt",
                f"{endpoint}/v1/files/inputs/bad%00name.txt",
            ):
                resp = await raw.put(
                    bad_url,
                    content=b"evil",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert resp.status_code == 400

        # Symlink escape defense on inputs/ (O_NOFOLLOW)
        os.symlink(tmp_path, workspace / "inputs" / "escape_dir")
        os.symlink(outside_secret, workspace / "inputs" / "escape_file.txt")
        with pytest.raises(SandboxSecurityError):
            await client.push_input_file(
                endpoint, token, "escape_dir/pwn.txt", _bytes_stream(b"pwned")
            )
        with pytest.raises(SandboxSecurityError):
            await client.push_input_file(
                endpoint, token, "escape_file.txt", _bytes_stream(b"pwned")
            )
        assert outside_secret.read_text() == "do-not-read-me"

        # Outputs: regular files, symlink, FIFO, oversized file, and file count/total caps
        out_dir = workspace / "outputs"
        (out_dir / "a.txt").write_bytes(b"a" * 300)
        (out_dir / "b.txt").write_bytes(b"b" * 300)
        (out_dir / "c_too_big_single.txt").write_bytes(b"c" * 600)  # > 512 single-file cap
        (out_dir / "d_exceeds_total.txt").write_bytes(b"d" * 300)  # 300+300+300 > 800 total cap
        os.symlink(outside_secret, out_dir / "evil_link.txt")
        os.mkfifo(out_dir / "evil_fifo")

        # Listing skips symlink, FIFO (without hanging!), oversized file, and total-cap overflow
        files = await client.list_output_files(endpoint, token)
        assert [f.path for f in files] == ["a.txt", "b.txt"]
        assert files[0].sha256 == hashlib.sha256(b"a" * 300).hexdigest()

        # Pulling valid output works
        pulled = bytearray()
        async for chunk in client.pull_output_file(endpoint, token, "a.txt"):
            pulled.extend(chunk)
        assert bytes(pulled) == b"a" * 300

        # Direct pull of symlink or FIFO is rejected immediately (403, no hang!)
        with pytest.raises(SandboxSecurityError):
            async for _ in client.pull_output_file(endpoint, token, "evil_link.txt"):
                pass
        with pytest.raises(SandboxSecurityError):
            async for _ in client.pull_output_file(endpoint, token, "evil_fifo"):
                pass

        # Workspace file tools + terminate
        await client.write_file(endpoint, token, "script.py", "print('v1')\n")
        read_res = await client.read_file(endpoint, token, "script.py")
        assert read_res["content"] == "print('v1')\n"
        await client.edit_file(endpoint, token, "script.py", "v1", "v2")
        read_res2 = await client.read_file(endpoint, token, "script.py")
        assert read_res2["content"] == "print('v2')\n"
        entries = await client.list_files(endpoint, token)
        assert any(e["path"] == "script.py" for e in entries)

        await client.terminate(endpoint, token)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_runner_mtls_enforcement(tmp_path: Path) -> None:
    certs = _generate_mtls_certs(tmp_path)
    cfg = runner_mod.RunnerConfig(
        host="127.0.0.1",
        port=0,
        workspace_dir=tmp_path / "ws",
        tmp_dir=tmp_path / "tmp",
        tls_cert_path=str(certs["srv_cert"]),
        tls_key_path=str(certs["srv_key"]),
        tls_client_ca_path=str(certs["ca_cert"]),
    )
    server = runner_mod.SandboxRunnerServer(cfg)
    await server.start()
    endpoint = f"https://127.0.0.1:{server.bound_port}"

    # Client WITHOUT mTLS client cert (CA-only verify)
    no_cert_client = RunnerClient(ca_bundle_path=str(certs["ca_cert"]))
    # Client WITH valid mTLS client cert
    mtls_client = RunnerClient(
        ca_bundle_path=str(certs["ca_cert"]),
        client_cert_path=str(certs["cli_cert"]),
        client_key_path=str(certs["cli_key"]),
    )
    try:
        # /healthz works without client cert (for K8s kubelet probes)
        health = await no_cert_client.healthz(endpoint)
        assert health == {"status": "ok", "claimed": False}

        # /v1/claim without client cert is rejected (401 MTLS_REQUIRED)
        with pytest.raises(SandboxAuthError, match="MTLS_REQUIRED"):
            await no_cert_client.claim(endpoint, "tok_" + "m" * 32, "sess-mtls")

        # /v1/claim and /v1/exec succeed with valid mTLS client cert
        token = "tok_" + "m" * 32
        claim_res = await mtls_client.claim(endpoint, token, "sess-mtls")
        assert claim_res["status"] == "claimed"

        events = [
            ev async for ev in mtls_client.exec(endpoint, token, "echo mtls_ok")
        ]
        assert "mtls_ok" in "".join(e.chunk for e in events if e.type == "stdout")
    finally:
        await no_cert_client.aclose()
        await mtls_client.aclose()
        await server.stop()


# ---------------------------------------------------------------------------
# 2. WorkspaceSync & Content-Based MIME Re-Classification Tests
# ---------------------------------------------------------------------------


def test_mime_reclassification_magic_bytes_and_xss_defenses() -> None:
    # Real PDF magic bytes
    assert classify_artifact_content("report.bin", b"%PDF-1.7\n1 0 obj").kind == "pdf"
    # Fake PDF (plain text disguised as .pdf) MUST NOT classify as pdf
    fake_pdf = classify_artifact_content("fake.pdf", b"not actually a pdf")
    assert fake_pdf.kind == "text"

    # Real raster images
    assert classify_artifact_content("a.dat", b"\x89PNG\r\n\x1a\n...").mime_type == "image/png"
    assert classify_artifact_content("b.dat", b"\xff\xd8\xff\xe0...").mime_type == "image/jpeg"
    assert classify_artifact_content("c.dat", b"GIF89a...").mime_type == "image/gif"
    assert (
        classify_artifact_content("d.dat", b"RIFF\x00\x00\x00\x00WEBP...").mime_type
        == "image/webp"
    )

    # SVG disguised as .png MUST be classified as sandboxed `svg`, NEVER `image`
    svg_as_png = classify_artifact_content(
        "chart.png", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    )
    assert svg_as_png.kind == "svg"
    assert svg_as_png.mime_type == "image/svg+xml"

    # SVG preceded by HTML/XML comment disguised as .txt or .png MUST still classify as `svg`
    svg_comment_txt = classify_artifact_content(
        "notes.txt", b"<!-- harmless comment --><svg onload=alert(1)></svg>"
    )
    assert svg_comment_txt.kind == "svg"
    assert svg_comment_txt.mime_type == "image/svg+xml"
    svg_comment_png = classify_artifact_content(
        "avatar.png", b"<!-- comment -->\n<SVG onload=alert(1)>"
    )
    assert svg_comment_png.kind == "svg"
    assert svg_comment_png.mime_type == "image/svg+xml"

    # HTML disguised as .txt or .png MUST be classified as sandboxed `html`
    html_as_txt = classify_artifact_content(
        "notes.txt", b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"
    )
    assert html_as_txt.kind == "html"
    assert html_as_txt.mime_type == "text/html"

    # ELF executable renamed to .png or .txt MUST be rejected
    with pytest.raises(SandboxSecurityError):
        classify_artifact_content("chart.png", b"\x7fELF\x02\x01\x01\x00\x00\x00")

    # Path traversal validation
    assert sanitize_workspace_path("reports/q1/summary.md") == "reports/q1/summary.md"
    for bad in ("", "/etc/passwd", "../secret", "a/../../b", "a\x00b", "a\\b", "a/" + "x" * 256):
        with pytest.raises(SandboxSecurityError):
            sanitize_workspace_path(bad)


@pytest.mark.asyncio
async def test_workspace_sync_hydrate_and_promote_against_live_runner(
    tmp_path: Path,
) -> None:
    cfg = runner_mod.RunnerConfig(
        host="127.0.0.1",
        port=0,
        workspace_dir=tmp_path / "ws",
        tmp_dir=tmp_path / "tmp",
    )
    server = runner_mod.SandboxRunnerServer(cfg)
    await server.start()
    endpoint = f"http://127.0.0.1:{server.bound_port}"
    runner_client = RunnerClient()
    token = "tok_" + "s" * 32

    class _DirectManager:
        async def claim(
            self, room_id: Any, chat_id: Any, user_subject: str, session_id: Any
        ) -> Any:
            raise NotImplementedError

        async def exec(self, handle: SandboxHandle, command: str, **kw: Any) -> AsyncIterator[Any]:
            async for ev in runner_client.exec(
                handle.runner_endpoint, handle.runner_token, command, **kw
            ):
                yield ev

        async def push_input_file(
            self, handle: SandboxHandle, rel_path: str, stream: AsyncIterator[bytes]
        ) -> None:
            await runner_client.push_input_file(
                handle.runner_endpoint, handle.runner_token, rel_path, stream
            )

        async def list_output_files(self, handle: SandboxHandle) -> list[Any]:
            return await runner_client.list_output_files(
                handle.runner_endpoint, handle.runner_token
            )

        async def pull_output_file(
            self, handle: SandboxHandle, rel_path: str
        ) -> AsyncIterator[bytes]:
            async for chunk in runner_client.pull_output_file(
                handle.runner_endpoint, handle.runner_token, rel_path
            ):
                yield chunk

        async def release(self, handle: SandboxHandle) -> None:
            return None

        async def reap_expired(self) -> int:
            return 0

    try:
        await runner_client.claim(endpoint, token, "sess-sync")
        now = dt.datetime.now(dt.timezone.utc)
        handle = SandboxHandle(
            sandbox_id=uuid4(),
            room_id=uuid4(),
            chat_id=uuid4(),
            user_subject="user-1",
            session_id=None,
            backend="docker",
            pod_or_container_id="cid-1",
            runner_endpoint=endpoint,
            runner_token=token,
            created_at=now,
            last_active_at=now,
            idle_expires_at=now + dt.timedelta(minutes=20),
            max_expires_at=now + dt.timedelta(minutes=120),
        )
        sync = WorkspaceSync(_DirectManager(), max_output_files=5, max_output_total_bytes=1024)

        hydrated = await sync.hydrate_inputs(
            handle,
            [
                InputArtifactSpec(
                    rel_path="data/input.csv",
                    stream_factory=lambda: _bytes_stream(b"x,y\n1,2\n"),
                )
            ],
        )
        assert hydrated == ["data/input.csv"]
        assert (tmp_path / "ws" / "inputs" / "data" / "input.csv").read_bytes() == b"x,y\n1,2\n"

        # Produce outputs: one HTML disguised as .txt, one real PNG, one disallowed ELF binary
        out_dir = tmp_path / "ws" / "outputs"
        (out_dir / "1_plot.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNGDATA")
        (out_dir / "2_report.txt").write_bytes(b"<!DOCTYPE html><html><body>Hi</body></html>")
        (out_dir / "3_binary.png").write_bytes(b"\x7fELF\x02\x01\x01\x00binary")

        report = await sync.promote_outputs(handle, room_quota_remaining_bytes=1024)
        assert len(report.promoted) == 2
        by_path = {p.rel_path: p for p in report.promoted}
        assert by_path["1_plot.png"].kind == "image"
        assert by_path["1_plot.png"].mime_type == "image/png"
        assert by_path["2_report.txt"].kind == "html"
        assert by_path["2_report.txt"].mime_type == "text/html"
        assert len(report.skipped) == 1
        assert report.skipped[0].rel_path == "3_binary.png"
    finally:
        await runner_client.aclose()
        await server.stop()


# ---------------------------------------------------------------------------
# 3. Mocked K8s `agent-sandbox` Backend Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_k8s_agent_sandbox_claim_exec_release_and_reap() -> None:
    created_claims: dict[str, dict[str, Any]] = {}
    deleted_claims: list[str] = []
    poll_counts: dict[str, int] = {}

    class _FakeCustomApi:
        def create_namespaced_custom_object(self, **kwargs: Any) -> dict[str, Any]:
            body = kwargs["body"]
            name = body["metadata"]["name"]
            created_claims[name] = body
            poll_counts[name] = 0
            return body

        def get_namespaced_custom_object(self, **kwargs: Any) -> dict[str, Any]:
            name = kwargs["name"]
            poll_counts[name] += 1
            if poll_counts[name] < 2:
                return {"metadata": {"name": name}, "status": {"phase": "Pending"}}
            return {
                "metadata": {"name": name},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "podIP": "10.42.0.55",
                },
            }

        def delete_namespaced_custom_object(self, **kwargs: Any) -> dict[str, Any]:
            name = kwargs["name"]
            deleted_claims.append(name)
            created_claims.pop(name, None)
            return {}

        def list_namespaced_custom_object(self, **kwargs: Any) -> dict[str, Any]:
            old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).isoformat()
            return {
                "items": [
                    {"metadata": {"name": "wb-sb-orphan", "creationTimestamp": old_ts}}
                ]
            }

    claimed_tokens: list[tuple[str, str]] = []
    terminated: list[str] = []

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/claim":
            data = json.loads(req.content)
            claimed_tokens.append((str(req.url), data["session_token"]))
            return httpx.Response(200, json={"status": "claimed", "session_id": data["session_id"]})
        if req.url.path == "/v1/terminate":
            terminated.append(str(req.url))
            return httpx.Response(200, json={"status": "terminating"})
        return httpx.Response(404)

    runner_client = RunnerClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(_runner_handler))
    )
    cfg = SandboxConfig(
        backend="k8s_agent_sandbox",
        namespace="workbench-sandboxes",
        claim_poll_interval_seconds=0.01,
        max_per_user=1,
    )
    store = InMemorySandboxSessionStore()
    mgr = K8sAgentSandboxManager(
        cfg,
        runner_client=runner_client,
        session_store=store,
        custom_objects_api=_FakeCustomApi(),
        core_v1_api=SimpleNamespace(),
    )

    try:
        handle = await mgr.claim(uuid4(), uuid4(), "okta|alice", uuid4())
        assert handle.backend == "k8s_agent_sandbox"
        assert handle.runner_endpoint == "http://10.42.0.55:8088"
        assert len(claimed_tokens) == 1
        # Verify raw user_subject is NOT placed in K8s labels
        claim_body = created_claims[handle.pod_or_container_id]
        assert "okta|alice" not in json.dumps(claim_body)
        assert claim_body["spec"]["sandboxTemplateRef"]["name"] == cfg.template_name

        # Per-user quota cap (max_per_user=1) blocks a second concurrent claim
        with pytest.raises(SandboxQuotaExceededError):
            await mgr.claim(uuid4(), uuid4(), "okta|alice", uuid4())

        # Release terminates runner and destroys SandboxClaim CR (never reused)
        await mgr.release(handle)
        assert len(terminated) == 1
        assert handle.pod_or_container_id in deleted_claims
        assert handle.status == "terminated"

        # Orphan CR reconciliation
        reaped = await mgr.reap_expired()
        assert reaped == 1
        assert "wb-sb-orphan" in deleted_claims

        # Timeout waiting for Ready cleans up SandboxClaim CR and raises SandboxUnavailableError
        class _NeverReadyApi(_FakeCustomApi):
            def get_namespaced_custom_object(self, **kwargs: Any) -> dict[str, Any]:
                return {"metadata": {"name": kwargs["name"]}, "status": {"phase": "Pending"}}

        timeout_mgr = K8sAgentSandboxManager(
            SandboxConfig(
                backend="k8s_agent_sandbox",
                claim_ready_timeout_seconds=0.03,
                claim_poll_interval_seconds=0.01,
            ),
            runner_client=runner_client,
            custom_objects_api=_NeverReadyApi(),
            core_v1_api=SimpleNamespace(),
        )
        before_deletes = len(deleted_claims)
        with pytest.raises(SandboxUnavailableError):
            await timeout_mgr.claim(uuid4(), uuid4(), "okta|alice", None)
        assert len(deleted_claims) == before_deletes + 1
    finally:
        await runner_client.aclose()


# ---------------------------------------------------------------------------
# 4. Mocked K8s Pod Fallback Backend Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_k8s_pod_manifest_hardening_warm_claim_and_destroy() -> None:
    pods: dict[str, dict[str, Any]] = {
        "warm-pod-1": {
            "metadata": {
                "name": "warm-pod-1",
                "resourceVersion": "42",
                "labels": {
                    "app.kubernetes.io/managed-by": "tracehound-workbench",
                    "workbench.tracehound.io/backend": "k8s_pod",
                    "workbench.tracehound.io/pool-state": "warm",
                },
            },
            "status": {
                "phase": "Running",
                "podIP": "10.42.1.10",
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
    }
    deleted: list[str] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    class _FakeCoreApi:
        def list_namespaced_pod(self, **kwargs: Any) -> dict[str, Any]:
            selector = kwargs.get("label_selector", "")
            if "pool-state=warm" in selector:
                return {
                    "items": [
                        p
                        for p in pods.values()
                        if p["metadata"]["labels"].get("workbench.tracehound.io/pool-state")
                        == "warm"
                    ]
                }
            return {"items": []}

        def patch_namespaced_pod(self, **kwargs: Any) -> dict[str, Any]:
            name = kwargs["name"]
            body = kwargs["body"]
            patched.append((name, body))
            pods[name]["metadata"]["labels"].update(body["metadata"]["labels"])
            return pods[name]

        def create_namespaced_pod(self, **kwargs: Any) -> dict[str, Any]:
            body = kwargs["body"]
            name = body["metadata"]["name"]
            pods[name] = {
                **body,
                "status": {
                    "phase": "Running",
                    "podIP": "10.42.1.20",
                    "conditions": [{"type": "Ready", "status": "True"}],
                },
            }
            return pods[name]

        def read_namespaced_pod(self, **kwargs: Any) -> dict[str, Any]:
            return pods[kwargs["name"]]

        def delete_namespaced_pod(self, **kwargs: Any) -> dict[str, Any]:
            name = kwargs["name"]
            deleted.append(name)
            pods.pop(name, None)
            return {}

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/claim":
            return httpx.Response(200, json={"status": "claimed"})
        if req.url.path == "/v1/terminate":
            return httpx.Response(200, json={"status": "terminating"})
        return httpx.Response(404)

    runner_client = RunnerClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(_runner_handler))
    )
    cfg = SandboxConfig(
        backend="k8s_pod",
        runtime_class="gvisor",
        claim_poll_interval_seconds=0.01,
    )
    mgr = K8sPodSandboxManager(
        cfg, runner_client=runner_client, core_v1_api=_FakeCoreApi()
    )

    try:
        # 1. Verify PodSecurity `restricted` manifest invariants
        manifest = mgr.build_pod_manifest(
            pod_name="wb-sb-test",
            sandbox_id=uuid4(),
            room_id=uuid4(),
            user_subject="okta|bob",
        )
        spec = manifest["spec"]
        assert spec["automountServiceAccountToken"] is False
        assert spec["enableServiceLinks"] is False
        assert spec["hostNetwork"] is False
        assert spec["hostPID"] is False
        assert spec["hostIPC"] is False
        assert spec["runtimeClassName"] == "gvisor"
        assert spec["securityContext"]["runAsNonRoot"] is True
        assert spec["securityContext"]["runAsUser"] == 10001
        assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        container = spec["containers"][0]
        assert container["env"] == []
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]

        # 2. First claim grabs warm-pod-1 via optimistic patch
        h1 = await mgr.claim(uuid4(), uuid4(), "okta|bob", None)
        assert h1.pod_or_container_id == "warm-pod-1"
        assert h1.runner_endpoint == "http://10.42.1.10:8088"
        assert patched[0][0] == "warm-pod-1"
        assert patched[0][1]["metadata"]["labels"]["workbench.tracehound.io/pool-state"] == "active"

        # 3. Second claim creates a fresh hardened Pod since warm pool is empty
        h2 = await mgr.claim(uuid4(), uuid4(), "okta|bob", None)
        assert h2.pod_or_container_id.startswith("wb-sb-")
        assert h2.runner_endpoint == "http://10.42.1.20:8088"

        # 4. Releasing deletes pods (never returns to warm pool)
        await mgr.release(h1)
        await mgr.release(h2)
        assert "warm-pod-1" in deleted
        assert h2.pod_or_container_id in deleted
    finally:
        await runner_client.aclose()


# ---------------------------------------------------------------------------
# 5. Mocked Docker Local Backend Tests (via docker-socket-proxy HTTP)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docker_local_internal_network_hardening_and_lifecycle() -> None:
    network_created: list[dict[str, Any]] = []
    container_specs: list[dict[str, Any]] = []
    removed_containers: list[str] = []
    networks: dict[str, dict[str, Any]] = {}

    def _docker_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and path.startswith("/networks/"):
            name = path.split("/")[-1]
            if name in networks:
                return httpx.Response(200, json=networks[name])
            return httpx.Response(404, json={"message": "not found"})
        if req.method == "POST" and path == "/networks/create":
            body = json.loads(req.content)
            network_created.append(body)
            networks[body["Name"]] = body
            return httpx.Response(201, json={"Id": "net-123"})
        if req.method == "POST" and path == "/containers/create":
            body = json.loads(req.content)
            container_specs.append(body)
            return httpx.Response(201, json={"Id": "ctr-abc123"})
        if req.method == "POST" and path == "/containers/ctr-abc123/start":
            return httpx.Response(204)
        if req.method == "GET" and path == "/containers/ctr-abc123/json":
            return httpx.Response(
                200,
                json={
                    "Id": "ctr-abc123",
                    "NetworkSettings": {
                        "Networks": {
                            "workbench-sandbox-internal": {"IPAddress": "172.30.0.8"}
                        }
                    },
                },
            )
        if req.method == "DELETE" and path.startswith("/containers/"):
            cid = path.split("/")[-1]
            removed_containers.append(cid)
            return httpx.Response(204)
        if req.method == "GET" and path == "/containers/json":
            return httpx.Response(
                200,
                json=[{"Id": "ctr-orphan", "State": "exited", "Created": 1000}],
            )
        return httpx.Response(404)

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok", "claimed": False})
        if req.url.path == "/v1/claim":
            return httpx.Response(200, json={"status": "claimed"})
        if req.url.path == "/v1/terminate":
            return httpx.Response(200, json={"status": "terminating"})
        return httpx.Response(404)

    docker_client = httpx.AsyncClient(
        base_url="http://docker-socket-proxy:2375",
        transport=httpx.MockTransport(_docker_handler),
    )
    runner_client = RunnerClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(_runner_handler))
    )
    cfg = SandboxConfig(
        backend="docker",
        claim_poll_interval_seconds=0.01,
        docker=DockerSandboxConfig(
            host="http://docker-socket-proxy:2375",
            internal_network="workbench-sandbox-internal",
        ),
    )
    mgr = DockerLocalSandboxManager(
        cfg, runner_client=runner_client, docker_client=docker_client
    )

    try:
        handle = await mgr.claim(uuid4(), uuid4(), "okta|charlie", None)
        assert handle.pod_or_container_id == "ctr-abc123"
        assert handle.runner_endpoint == "http://172.30.0.8:8088"

        # Verify internal bridge network created with Internal=True
        assert len(network_created) == 1
        assert network_created[0]["Internal"] is True
        assert network_created[0]["Name"] == "workbench-sandbox-internal"

        # Verify hardened container HostConfig
        spec = container_specs[0]
        assert spec["User"] == "10001:10001"
        assert spec["Env"] == []
        hc = spec["HostConfig"]
        assert hc["CapDrop"] == ["ALL"]
        assert "no-new-privileges:true" in hc["SecurityOpt"]
        assert hc["PidsLimit"] == 128
        assert hc["ReadonlyRootfs"] is True
        assert hc["NetworkMode"] == "workbench-sandbox-internal"
        assert "/tmp" in hc["Tmpfs"] and "/workspace" in hc["Tmpfs"]

        # Release destroys container
        await mgr.release(handle)
        assert "ctr-abc123" in removed_containers

        # Reap removes exited orphan container
        reaped = await mgr.reap_expired()
        assert reaped == 1
        assert "ctr-orphan" in removed_containers

        # Misconfigured non-internal network is rejected with SandboxSecurityError
        networks["workbench-sandbox-internal"] = {
            "Name": "workbench-sandbox-internal",
            "Internal": False,
        }
        with pytest.raises(SandboxSecurityError, match="Internal=true"):
            await mgr.claim(uuid4(), uuid4(), "okta|charlie", None)
    finally:
        await docker_client.aclose()
        await runner_client.aclose()


# ---------------------------------------------------------------------------
# 6. Reaper, Factory & Dockerfile Hardening Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reaper_enforces_idle_max_lifetime_and_caps() -> None:
    now = dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=dt.timezone.utc)
    store = InMemorySandboxSessionStore()
    released_ids: list[str] = []

    class _FakeManager:
        async def claim(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        async def exec(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            if False:
                yield None

        async def push_input_file(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def list_output_files(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

        async def pull_output_file(self, *args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
            if False:
                yield b""

        async def release(self, handle: SandboxHandle) -> None:
            released_ids.append(handle.pod_or_container_id)
            await store.mark_terminated(handle.sandbox_id)

        async def reap_expired(self) -> int:
            return 1  # Simulate 1 backend orphan cleaned

    def _make_handle(
        name: str,
        user: str,
        *,
        created_ago_min: int,
        active_ago_min: int,
    ) -> SandboxHandle:
        created = now - dt.timedelta(minutes=created_ago_min)
        last_active = now - dt.timedelta(minutes=active_ago_min)
        return SandboxHandle(
            sandbox_id=uuid4(),
            room_id=uuid4(),
            chat_id=uuid4(),
            user_subject=user,
            session_id=None,
            backend="docker",
            pod_or_container_id=name,
            runner_endpoint="http://127.0.0.1:8088",
            runner_token="tok",
            created_at=created,
            last_active_at=last_active,
            idle_expires_at=last_active + dt.timedelta(minutes=20),
            max_expires_at=created + dt.timedelta(minutes=120),
        )

    # 1 expired by max lifetime (130m old, active 1m ago)
    await store.save(_make_handle("max-expired", "u1", created_ago_min=130, active_ago_min=1))
    # 1 expired by idle timeout (30m old, active 25m ago)
    await store.save(_make_handle("idle-expired", "u1", created_ago_min=30, active_ago_min=25))
    # 3 active for u2 (exceeds max_per_user=2 -> oldest u2-a should be evicted)
    await store.save(_make_handle("u2-a", "u2", created_ago_min=15, active_ago_min=10))
    await store.save(_make_handle("u2-b", "u2", created_ago_min=10, active_ago_min=5))
    await store.save(_make_handle("u2-c", "u2", created_ago_min=5, active_ago_min=1))
    # 2 active for u3 (total surviving after user cap = 4 > max_global=3 -> oldest u3-a evicted)
    await store.save(_make_handle("u3-a", "u3", created_ago_min=12, active_ago_min=8))
    await store.save(_make_handle("u3-b", "u3", created_ago_min=4, active_ago_min=2))

    cfg = SandboxConfig(
        idle_timeout_minutes=20,
        max_lifetime_minutes=120,
        max_per_user=2,
        max_global=3,
    )

    # First verify lock_skipped when advisory lock returns False
    reaper_locked = SandboxReaper(
        _FakeManager(),
        store,
        cfg,
        acquire_lock=lambda: asyncio.sleep(0, result=False),
        clock=lambda: now,
    )
    skipped_stats = await reaper_locked.run_once()
    assert skipped_stats.lock_skipped is True
    assert skipped_stats.total_reaped == 0

    # Now run with lock acquired
    released_lock = False

    async def _release_lock() -> None:
        nonlocal released_lock
        released_lock = True

    reaper = SandboxReaper(
        _FakeManager(),
        store,
        cfg,
        interval_seconds=0.05,
        acquire_lock=lambda: asyncio.sleep(0, result=True),
        release_lock=_release_lock,
        clock=lambda: now,
    )
    stats = await reaper.run_once()
    assert released_lock is True
    assert stats.max_lifetime_expired == 1
    assert stats.idle_expired == 1
    assert stats.per_user_evicted == 1
    assert stats.global_evicted == 1
    assert stats.backend_orphans_reaped == 1
    assert stats.total_reaped == 5
    assert set(released_ids) == {"max-expired", "idle-expired", "u2-a", "u3-a"}

    # Background start/stop sanity
    reaper.start()
    assert reaper.is_running is True
    await asyncio.sleep(0.02)
    await reaper.stop()
    assert reaper.is_running is False


def test_factory_builds_backends_and_enforces_prod_guardrail() -> None:
    m1 = build_sandbox_manager({"backend": "docker"}, environment="development")
    assert isinstance(m1, DockerLocalSandboxManager)

    m2 = build_sandbox_manager({"backend": "k8s_pod"}, environment="production")
    assert isinstance(m2, K8sPodSandboxManager)

    m3 = build_sandbox_manager({"backend": "k8s_agent_sandbox"}, environment="production")
    assert isinstance(m3, K8sAgentSandboxManager)

    with pytest.raises(ValueError, match="allow_docker_in_prod"):
        build_sandbox_manager({"backend": "docker"}, environment="production")

    m4 = build_sandbox_manager(
        {"backend": "docker", "allow_docker_in_prod": True}, environment="production"
    )
    assert isinstance(m4, DockerLocalSandboxManager)

    with pytest.raises(ValueError, match="Unsupported sandbox backend"):
        build_sandbox_manager({"backend": "unknown"})


def test_sandbox_dockerfile_hardening_invariants() -> None:
    content = SANDBOX_DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert "FROM python:3.11-slim" in content
    assert "USER 10001:10001" in content
    assert "EXPOSE 8088" in content
    assert "nodejs" in content
    assert "chmod 0444 /opt/sandbox-runner/runner.py" in content
    # Ensure zero secrets baked into Dockerfile
    for forbidden in ("AWS_SECRET", "API_KEY", "OKTA_", "PASSWORD", "TOKEN="):
        assert forbidden not in content


@pytest.mark.asyncio
async def test_runner_mtls_fail_closed_on_incomplete_config(tmp_path: Path) -> None:
    # CA path set without server cert/key MUST fail closed (never silently fall back to HTTP)
    cfg_ca_only = runner_mod.RunnerConfig(
        host="127.0.0.1",
        port=0,
        workspace_dir=tmp_path / "ws1",
        tmp_dir=tmp_path / "tmp1",
        tls_client_ca_path="/etc/sandbox/certs/client-ca/ca.crt",
    )
    with pytest.raises(RuntimeError, match="Incomplete TLS/mTLS"):
        runner_mod.build_server_ssl_context(cfg_ca_only)

    server = runner_mod.SandboxRunnerServer(cfg_ca_only)
    with pytest.raises(RuntimeError, match="Incomplete TLS/mTLS"):
        await server.start()

    # Server cert set without server key MUST also fail closed
    cfg_cert_only = runner_mod.RunnerConfig(
        host="127.0.0.1",
        port=0,
        workspace_dir=tmp_path / "ws2",
        tmp_dir=tmp_path / "tmp2",
        tls_cert_path="/etc/sandbox/certs/server/tls.crt",
    )
    with pytest.raises(RuntimeError, match="Incomplete TLS/mTLS"):
        runner_mod.build_server_ssl_context(cfg_cert_only)


@pytest.mark.asyncio
async def test_runner_outputs_deep_dir_and_read_cap_defenses(
    live_runner: tuple[Any, str, Path],
) -> None:
    _server, endpoint, workspace = live_runner
    client = RunnerClient()
    token = "tok_" + "d" * 32
    try:
        await client.claim(endpoint, token, "sess-dos")

        # Create a 22-level nested directory under outputs/ (exceeds max_depth=16)
        deep = workspace / "outputs"
        for i in range(22):
            deep = deep / f"d{i}"
        deep.mkdir(parents=True)
        (deep / "hidden.txt").write_text("too deep")
        (workspace / "outputs" / "ok.txt").write_text("reachable")

        async with httpx.AsyncClient() as raw:
            resp = await raw.get(
                f"{endpoint}/v1/files/outputs",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert [f["path"] for f in body["files"]] == ["ok.txt"]
            assert body["truncated"] is True
            assert any(s["reason"] == "max_depth_exceeded" for s in body["skipped"])

            # Invalid max_bytes on /v1/files/read rejected cleanly with 400
            bad_read = await raw.post(
                f"{endpoint}/v1/files/read",
                json={"path": "outputs/ok.txt", "max_bytes": 0},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert bad_read.status_code == 400
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_release_destroys_resources_when_terminate_returns_500_or_401() -> None:
    now = dt.datetime.now(dt.timezone.utc)

    def _failing_runner(status_code: int) -> RunnerClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status_code,
                json={"error": {"code": "COMPROMISED", "message": "refusing terminate"}},
            )

        return RunnerClient(client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))

    def _make_handle(backend: Any, resource_id: str) -> SandboxHandle:
        return SandboxHandle(
            sandbox_id=uuid4(),
            room_id=uuid4(),
            chat_id=uuid4(),
            user_subject="okta|alice",
            session_id=None,
            backend=backend,
            pod_or_container_id=resource_id,
            runner_endpoint="http://10.0.0.5:8088",
            runner_token="tok_" + "z" * 32,
            created_at=now,
            last_active_at=now,
            idle_expires_at=now + dt.timedelta(minutes=20),
            max_expires_at=now + dt.timedelta(minutes=120),
        )

    # 1. K8sAgentSandboxManager still deletes SandboxClaim on HTTP 500 terminate
    deleted_claims: list[str] = []
    store1 = InMemorySandboxSessionStore()
    rc500 = _failing_runner(500)
    h1 = _make_handle("k8s_agent_sandbox", "wb-sb-claim-500")
    await store1.save(h1)
    mgr1 = K8sAgentSandboxManager(
        SandboxConfig(backend="k8s_agent_sandbox"),
        runner_client=rc500,
        session_store=store1,
        custom_objects_api=SimpleNamespace(
            delete_namespaced_custom_object=lambda **kw: deleted_claims.append(kw["name"])
        ),
        core_v1_api=SimpleNamespace(),
    )
    await mgr1.release(h1)
    assert deleted_claims == ["wb-sb-claim-500"]
    assert h1.status == "terminated"
    assert await store1.count_active_global() == 0

    # 2. K8sPodSandboxManager still deletes Pod on HTTP 401 terminate
    deleted_pods: list[str] = []
    store2 = InMemorySandboxSessionStore()
    rc401 = _failing_runner(401)
    h2 = _make_handle("k8s_pod", "wb-sb-pod-401")
    await store2.save(h2)
    mgr2 = K8sPodSandboxManager(
        SandboxConfig(backend="k8s_pod"),
        runner_client=rc401,
        session_store=store2,
        core_v1_api=SimpleNamespace(
            delete_namespaced_pod=lambda **kw: deleted_pods.append(kw["name"])
        ),
    )
    await mgr2.release(h2)
    assert deleted_pods == ["wb-sb-pod-401"]
    assert h2.status == "terminated"
    assert await store2.count_active_global() == 0

    # 3. DockerLocalSandboxManager still removes container on HTTP 500 terminate
    deleted_containers: list[str] = []
    store3 = InMemorySandboxSessionStore()
    h3 = _make_handle("docker", "ctr-500")
    await store3.save(h3)

    def _docker_del(req: httpx.Request) -> httpx.Response:
        if req.method == "DELETE":
            deleted_containers.append(req.url.path.split("/")[-1])
            return httpx.Response(204)
        return httpx.Response(404)

    docker_client = httpx.AsyncClient(
        base_url="http://docker-socket-proxy:2375",
        transport=httpx.MockTransport(_docker_del),
    )
    mgr3 = DockerLocalSandboxManager(
        SandboxConfig(backend="docker"),
        runner_client=rc500,
        session_store=store3,
        docker_client=docker_client,
    )
    await mgr3.release(h3)
    assert deleted_containers == ["ctr-500"]
    assert h3.status == "terminated"
    assert await store3.count_active_global() == 0

    await rc500.aclose()
    await rc401.aclose()
    await docker_client.aclose()


def test_k8s_pod_manifest_wires_mtls_mounts_and_https_probes() -> None:
    cfg = SandboxConfig(
        backend="k8s_pod",
        runner_client_cert_path="/etc/workbench/certs/client.crt",
        runner_client_key_path="/etc/workbench/certs/client.key",
        runner_ca_bundle_path="/etc/workbench/certs/ca.crt",
        sandbox_server_cert_secret="sandbox-runner-server-tls",
        sandbox_client_ca_configmap="sandbox-client-ca",
    )
    dummy_runner = RunnerClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    )
    mgr = K8sPodSandboxManager(cfg, runner_client=dummy_runner, core_v1_api=SimpleNamespace())
    manifest = mgr.build_pod_manifest(pod_name="wb-sb-mtls", sandbox_id=uuid4())
    spec = manifest["spec"]
    container = spec["containers"][0]

    env_map = {e["name"]: e["value"] for e in container["env"]}
    assert env_map["SANDBOX_TLS_CERT_PATH"] == "/etc/sandbox/certs/server/tls.crt"
    assert env_map["SANDBOX_TLS_KEY_PATH"] == "/etc/sandbox/certs/server/tls.key"
    assert env_map["SANDBOX_TLS_CLIENT_CA_PATH"] == "/etc/sandbox/certs/client-ca/ca.crt"

    mounts = {m["name"]: m for m in container["volumeMounts"]}
    assert mounts["sandbox-server-cert"]["readOnly"] is True
    assert mounts["sandbox-client-ca"]["readOnly"] is True

    vols = {v["name"]: v for v in spec["volumes"]}
    assert vols["sandbox-server-cert"]["secret"]["secretName"] == "sandbox-runner-server-tls"
    assert vols["sandbox-server-cert"]["secret"]["defaultMode"] == 0o400
    assert vols["sandbox-client-ca"]["configMap"]["name"] == "sandbox-client-ca"

    assert container["readinessProbe"]["httpGet"]["scheme"] == "HTTPS"
    assert container["livenessProbe"]["httpGet"]["scheme"] == "HTTPS"
