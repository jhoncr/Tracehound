from __future__ import annotations

import base64
import binascii
import os
from typing import Protocol, runtime_checkable
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from workbench.core.config import DEV_DEFAULT_ENCRYPTION_KEY_B64, EncryptionConfig
from workbench.core.errors import CryptoError

NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32


@runtime_checkable
class EnvelopeCipher(Protocol):
    """Protocol for versioned AEAD envelope encryption (§10.1)."""

    @property
    def active_key_id(self) -> str: ...

    def encrypt(self, plaintext: bytes, *, aad: bytes) -> tuple[str, bytes]: ...

    def decrypt(self, key_id: str, ciphertext: bytes, *, aad: bytes) -> bytes: ...


def generate_key_b64() -> str:
    """Generate a fresh CSPRNG 256-bit (32-byte) base64-encoded AES key."""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def decode_key(raw: bytes | str, *, key_id: str = "") -> bytes:
    """Decode and validate a 32-byte AES-256 key from bytes or base64 string."""
    if isinstance(raw, bytes):
        key_bytes = raw
    else:
        try:
            key_bytes = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise CryptoError(
                f"Encryption key '{key_id}' is not valid base64.",
                code="INVALID_ENCRYPTION_KEY",
            ) from exc

    if len(key_bytes) != KEY_BYTES:
        raise CryptoError(
            f"Encryption key '{key_id}' must be exactly {KEY_BYTES} bytes, got {len(key_bytes)}.",
            code="INVALID_ENCRYPTION_KEY",
        )
    return key_bytes


def session_aad(session_id: UUID | str, user_subject: str) -> bytes:
    """AAD binding for user_sessions.encrypted_tokens (§4.3)."""
    return f"session:{session_id}:{user_subject}".encode()


def mcp_credential_aad(user_subject: str, mcp_server_id: UUID | str) -> bytes:
    """AAD binding for user_mcp_credentials.encrypted_token (§4.3)."""
    return f"mcp_cred:{user_subject}:{mcp_server_id}".encode()


def oidc_state_aad(state_hash: str) -> bytes:
    """AAD binding for oidc_auth_states.encrypted_pkce_verifier (§4.3)."""
    return f"oidc_state:{state_hash}".encode()


def sandbox_token_aad(sandbox_id: UUID | str, user_subject: str) -> bytes:
    """AAD binding for sandbox_sessions.encrypted_runner_token."""
    return f"sandbox:{sandbox_id}:{user_subject}".encode()


class AESGCMEnvelopeCipher:
    """AES-256-GCM versioned keyring cipher with 96-bit nonces and mandatory AAD (§4.3)."""

    def __init__(self, keys: dict[str, bytes | str], active_key_id: str) -> None:
        if not keys:
            raise CryptoError("Keyring must contain at least one key.", code="EMPTY_KEYRING")
        if active_key_id not in keys:
            raise CryptoError(
                f"Active key ID '{active_key_id}' is not present in keyring.",
                code="MISSING_ACTIVE_KEY",
            )
        self._ciphers: dict[str, AESGCM] = {}
        for kid, raw_key in keys.items():
            if not kid:
                raise CryptoError("Key ID must not be empty.", code="INVALID_KEY_ID")
            self._ciphers[kid] = AESGCM(decode_key(raw_key, key_id=kid))
        self._active_key_id = active_key_id

    @property
    def active_key_id(self) -> str:
        return self._active_key_id

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(self._ciphers.keys())

    def encrypt(
        self,
        plaintext: bytes,
        *,
        aad: bytes,
        key_id: str | None = None,
    ) -> tuple[str, bytes]:
        """Encrypt plaintext using active (or specified) key_id with fresh 96-bit nonce.

        Returns (key_id, nonce || ciphertext || tag).
        """
        target_kid = key_id or self._active_key_id
        cipher = self._ciphers.get(target_kid)
        if cipher is None:
            raise CryptoError(f"Unknown encryption key ID '{target_kid}'.", code="UNKNOWN_KEY_ID")
        nonce = os.urandom(NONCE_BYTES)
        sealed = cipher.encrypt(nonce, plaintext, aad)
        return target_kid, nonce + sealed

    def decrypt(self, key_id: str, ciphertext: bytes, *, aad: bytes) -> bytes:
        """Decrypt wire bytes (nonce || ciphertext || tag) verifying key_id and AAD."""
        cipher = self._ciphers.get(key_id)
        if cipher is None:
            raise CryptoError(f"Unknown encryption key ID '{key_id}'.", code="UNKNOWN_KEY_ID")
        if len(ciphertext) < NONCE_BYTES + TAG_BYTES:
            raise CryptoError("Ciphertext is truncated or malformed.", code="MALFORMED_CIPHERTEXT")
        nonce = ciphertext[:NONCE_BYTES]
        body = ciphertext[NONCE_BYTES:]
        try:
            return cipher.decrypt(nonce, body, aad)
        except InvalidTag as exc:
            raise CryptoError(
                "Decryption failed: authentication tag or AAD mismatch.",
                code="DECRYPTION_FAILED",
            ) from exc

    def reencrypt(
        self,
        key_id: str,
        ciphertext: bytes,
        *,
        aad: bytes,
        target_key_id: str | None = None,
    ) -> tuple[str, bytes]:
        """Decrypt under existing key_id and re-encrypt under target_key_id (or active_key_id)."""
        plaintext = self.decrypt(key_id, ciphertext, aad=aad)
        return self.encrypt(plaintext, aad=aad, key_id=target_key_id or self._active_key_id)


def build_cipher(
    encryption_cfg: EncryptionConfig,
    *,
    environment: str = "development",
) -> AESGCMEnvelopeCipher:
    """Construct AESGCMEnvelopeCipher from config, allowing a dev fallback only in development."""
    resolved_keys: dict[str, bytes | str] = {}
    for kid, raw in encryption_cfg.keys.items():
        if raw:
            resolved_keys[kid] = raw
        elif environment.lower() == "development":
            resolved_keys[kid] = DEV_DEFAULT_ENCRYPTION_KEY_B64
        else:
            raise CryptoError(
                f"Encryption key '{kid}' is empty in environment '{environment}'.",
                code="EMPTY_ENCRYPTION_KEY",
            )

    active_kid = encryption_cfg.active_key_id
    if not resolved_keys and environment.lower() == "development":
        active_kid = active_kid or "dev-k1"
        resolved_keys[active_kid] = DEV_DEFAULT_ENCRYPTION_KEY_B64

    return AESGCMEnvelopeCipher(resolved_keys, active_key_id=active_kid)
