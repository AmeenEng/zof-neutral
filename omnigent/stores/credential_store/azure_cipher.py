"""Azure Key Vault envelope encryption for each credential store row.

A fresh AES-GCM key encrypts each grant with its row identity as associated data.
Only this small key is wrapped by the configured Azure RSA key. Each envelope
retains the immutable Azure key version needed to open it after key rotation.
"""

from __future__ import annotations

import base64
import json
import os
import re
from functools import cached_property
from typing import TYPE_CHECKING, Protocol

from omnigent.stores.credential_store.secret_cipher import (
    AZURE_ENVELOPE_PREFIX,
    SecretContext,
    check_azure_envelope,
)

if TYPE_CHECKING:
    from azure.keyvault.keys import KeyClient

CREDENTIAL_AZURE_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_AZURE_KEY_ID"
_ALGORITHM = "RSA-OAEP-256"
_KEY_ID = re.compile(
    r"https://[a-z][a-z0-9-]{1,22}[a-z0-9]\.vault\.azure\.net/keys/[a-zA-Z0-9-]{1,127}",
    re.ASCII,
)
_VERSION = re.compile(r"[0-9a-f]{32}", re.ASCII)


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode(value: str) -> bytes:
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if not decoded or _encode(decoded) != value:
        raise ValueError("Invalid base64url value")
    return decoded


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _envelope_fields(ciphertext: str, *, expected_key: str | None = None) -> dict[str, str] | None:
    check_azure_envelope(ciphertext, azure=True)
    try:
        fields = json.loads(_decode(ciphertext[len(AZURE_ENVELOPE_PREFIX) :]))
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, dict) or fields.keys() != {
        "key",
        "version",
        "wrapped",
        "nonce",
        "ciphertext",
    }:
        return None
    if not all(isinstance(value, str) for value in fields.values()):
        return None
    if expected_key is not None and fields["key"] != expected_key:
        raise ValueError("Stored Azure credentials use a different vault or key")
    return fields


def check_azure_replacement(previous: str, replacement: str) -> None:
    """Check the backend and versionless Azure key before overwriting a stored row."""
    if replacement.startswith(AZURE_ENVELOPE_PREFIX):
        fields = _envelope_fields(replacement)
        if fields is None:
            raise ValueError("Invalid replacement Azure credential envelope")
        _envelope_fields(previous, expected_key=fields["key"])
    else:
        check_azure_envelope(previous, azure=False)


def _associated_data(context: SecretContext, key_id: str, version: str, wrapped: str) -> bytes:
    row = {key: value for key, value in context.items() if value != ""}
    if not all(row.get(field) for field in ("workspace_id", "user_id", "provider")):
        raise ValueError("Azure credential encryption requires a workspace, user and provider")
    return _json_bytes([AZURE_ENVELOPE_PREFIX, key_id, version, wrapped, row])


class AzureKeyTransport(Protocol):
    """Only these two operations need access to an Azure identity."""

    def wrap(self, dek: bytes) -> tuple[str, bytes]: ...

    def unwrap(self, version: str, wrapped: bytes) -> bytes: ...


class _AzureKeyVaultTransport:
    def __init__(self, key_id: str, client_id: str | None, auth: str) -> None:
        self._key_id = key_id
        self._client_id = client_id
        self._auth = auth

    @cached_property
    def client(self) -> KeyClient:
        from azure.core.pipeline.policies import RedirectPolicy
        from azure.identity import AzureCliCredential, ManagedIdentityCredential
        from azure.keyvault.keys import KeyClient

        credential = (
            AzureCliCredential()
            if self._auth == "cli"
            else ManagedIdentityCredential(client_id=self._client_id)
        )
        return KeyClient(
            vault_url=self._key_id.split("/keys/")[0],
            credential=credential,
            redirect_policy=RedirectPolicy(permit_redirects=False),
        )

    def _operation(self, version: str, operation: str, value: bytes) -> bytes:
        from azure.core.rest import HttpRequest

        # Use the SDK's authenticated data-plane pipeline and always perform the
        # wrap in the vault. A CryptographyClient can wrap locally with a public
        # JWK, which would skip the operator's wrapKey authorization and audit.
        if not _VERSION.fullmatch(version):
            raise ValueError("Invalid Azure key version")
        kid = f"{self._key_id}/{version}"
        request = HttpRequest(
            "POST", f"{kid}/{operation}", json={"alg": _ALGORITHM, "value": _encode(value)}
        )
        response = self.client.send_request(request)
        response.raise_for_status()
        body = response.json()
        if body["kid"].lower() != kid.lower():
            raise RuntimeError("Azure returned a different key for a credential operation")
        return _decode(body["value"])

    def wrap(self, dek: bytes) -> tuple[str, bytes]:
        name = self._key_id.rsplit("/", 1)[1]
        current_id = self.client.get_key(name).id
        base, _, version = current_id.rpartition("/")
        if base.lower() != self._key_id.lower() or not _VERSION.fullmatch(version):
            raise RuntimeError("Azure did not return a current version of the configured key")
        return version, self._operation(version, "wrapkey", dek)

    def unwrap(self, version: str, wrapped: bytes) -> bytes:
        return self._operation(version, "unwrapkey", wrapped)


class AzureKeyVaultSecretCipher:
    def __init__(
        self,
        key_id: str,
        *,
        transport: AzureKeyTransport | None = None,
        client_id: str | None = None,
        auth: str = "managed-identity",
    ) -> None:
        if not _KEY_ID.fullmatch(key_id):
            raise ValueError(
                "Azure credential key must be a versionless public Azure Key Vault key URL"
            )
        if auth not in ("managed-identity", "cli"):
            raise ValueError("Azure credential auth must be 'managed-identity' or 'cli'")
        if transport is None and auth == "managed-identity" and not client_id:
            raise ValueError("Azure managed identity requires OMNIGENT_CREDENTIAL_AZURE_CLIENT_ID")
        self._key_id = key_id.lower()
        self._transport = transport or _AzureKeyVaultTransport(self._key_id, client_id, auth)

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        dek = AESGCM.generate_key(bit_length=256)
        version, wrapped = self._transport.wrap(dek)
        if not _VERSION.fullmatch(version) or not wrapped:
            raise RuntimeError("Azure did not return a versioned wrapped credential key")
        nonce = os.urandom(12)
        wrapped_text = _encode(wrapped)
        aad = _associated_data(context, self._key_id, version, wrapped_text)
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad)
        envelope = {
            "key": self._key_id,
            "version": version,
            "wrapped": wrapped_text,
            "nonce": _encode(nonce),
            "ciphertext": _encode(ciphertext),
        }
        return AZURE_ENVELOPE_PREFIX + _encode(_json_bytes(envelope))

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        data = _envelope_fields(ciphertext, expected_key=self._key_id)
        if data is None:
            return None
        try:
            version = data["version"]
            wrapped = _decode(data["wrapped"])
            nonce = _decode(data["nonce"])
            encrypted = _decode(data["ciphertext"])
            if not _VERSION.fullmatch(version) or len(nonce) != 12 or len(encrypted) < 16:
                return None
        except ValueError:
            return None

        aad = _associated_data(context, self._key_id, version, data["wrapped"])
        # Let service failures propagate. Permission denials, revoked key
        # versions, outages and malformed service responses require operator
        # attention. Reporting a disconnected user could overwrite a valid grant.
        dek = self._transport.unwrap(version, wrapped)
        if len(dek) != 32:
            raise RuntimeError("Azure returned an invalid credential data key")
        try:
            return AESGCM(dek).decrypt(nonce, encrypted, aad).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            return None


def build_azure_secret_cipher() -> AzureKeyVaultSecretCipher | None:
    key_id = os.environ.get(CREDENTIAL_AZURE_KEY_ENV_VAR, "").strip()
    if not key_id:
        return None
    return AzureKeyVaultSecretCipher(
        key_id,
        client_id=os.environ.get("OMNIGENT_CREDENTIAL_AZURE_CLIENT_ID", "").strip() or None,
        auth=os.environ.get("OMNIGENT_CREDENTIAL_AZURE_AUTH", "managed-identity").strip(),
    )
