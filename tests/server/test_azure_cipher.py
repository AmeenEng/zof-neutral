"""Azure grant encryption contract. All keys, grants and transport responses are disposable."""

from __future__ import annotations

import base64
import io
import json
import secrets
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from omnigent.stores.credential_store.azure_cipher import AzureKeyVaultSecretCipher
from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher, build_secret_cipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.credential_store.vault_cipher import VaultSecretCipher

KEY = "https://example.vault.azure.net/keys/grants"
CLIENT_ID = "00000000-0000-0000-0000-000000000001"
FIRST = "1" * 32
SECOND = "2" * 32
CONTEXT = {"workspace_id": "1", "user_id": "alice", "provider": "zof-console", "account_id": "one"}


class MemoryKeyTransport:
    def __init__(self):
        self.current = FIRST
        self.wrapped_keys: dict[tuple[str, bytes], bytes] = {}

    def wrap(self, dek: bytes) -> tuple[str, bytes]:
        assert len(dek) == 32
        wrapped = secrets.token_bytes(256)
        self.wrapped_keys[self.current, wrapped] = dek
        return self.current, wrapped

    def unwrap(self, version: str, wrapped: bytes) -> bytes:
        return self.wrapped_keys[version, wrapped]


def test_large_grant_survives_key_rotation_and_reopen():
    keys = MemoryKeyTransport()
    cipher = AzureKeyVaultSecretCipher(KEY, transport=keys)
    grant = json.dumps({"refresh_token": "disposable-" * 800, "company": "demo"})
    before = cipher.encrypt(grant, context=CONTEXT)
    keys.current = SECOND
    after = cipher.encrypt(grant, context=CONTEXT)
    assert before != after
    assert {version for version, _ in keys.wrapped_keys} == {FIRST, SECOND}
    assert len(set(keys.wrapped_keys.values())) == 2

    reopened = AzureKeyVaultSecretCipher(KEY, transport=keys)
    for stored in (before, after):
        assert reopened.decrypt(stored, context=CONTEXT) == grant
        for field in CONTEXT:
            assert reopened.decrypt(stored, context={**CONTEXT, field: "another"}) is None


def test_corrupt_envelope_and_ciphertext_are_unusable():
    keys = MemoryKeyTransport()
    cipher = AzureKeyVaultSecretCipher(KEY, transport=keys)
    assert cipher.decrypt("osazure1:not-an-envelope", context=CONTEXT) is None
    stored = cipher.encrypt("a disposable grant", context=CONTEXT)
    prefix, payload = stored.split(":", 1)
    packed = json.loads(base64.urlsafe_b64decode(payload + "==="))
    encrypted = bytearray(base64.urlsafe_b64decode(packed["ciphertext"] + "==="))
    encrypted[0] ^= 1
    packed["ciphertext"] = base64.urlsafe_b64encode(encrypted).decode().rstrip("=")
    edited = base64.urlsafe_b64encode(json.dumps(packed).encode()).decode().rstrip("=")
    assert cipher.decrypt(prefix + ":" + edited, context=CONTEXT) is None


def test_repointed_key_or_provider_fails_before_unwrap():
    keys = MemoryKeyTransport()
    stored = AzureKeyVaultSecretCipher(KEY, transport=keys).encrypt("grant", context=CONTEXT)
    unexpected_transport = Mock()
    repointed = AzureKeyVaultSecretCipher(KEY + "-new", transport=unexpected_transport)
    for previous in (stored, "osvault:opaque", "YXdza21z"):
        with pytest.raises(ValueError):
            repointed.decrypt(previous, context=CONTEXT)
    unexpected_transport.unwrap.assert_not_called()


@pytest.mark.parametrize("backend", [KmsSecretCipher, VaultSecretCipher])
def test_other_backend_treats_azure_envelope_as_configuration_failure(backend):
    stored = AzureKeyVaultSecretCipher(KEY, transport=MemoryKeyTransport()).encrypt(
        "disposable", context=CONTEXT
    )
    remote = Mock()
    with pytest.raises(ValueError, match="different encryption backend"):
        backend("fixture", client=remote).decrypt(stored, context=CONTEXT)
    assert not remote.mock_calls


@pytest.mark.parametrize("change", ["from-azure", "to-azure", "different-key"])
def test_backend_change_preserves_secret_and_metadata_on_writes(db_uri, change):
    from tests.server.test_credential_store import _store

    keys = MemoryKeyTransport()
    azure = CredentialStore(db_uri, AzureKeyVaultSecretCipher(KEY, transport=keys))
    legacy = _store(db_uri)
    original, switched = (legacy, azure) if change == "to-azure" else (azure, legacy)
    error = "different encryption backend"
    if change == "different-key":
        switched = CredentialStore(db_uri, AzureKeyVaultSecretCipher(KEY + "-new", transport=keys))
        error = "different vault or key"
    row = ("alice", "zof-console")
    old_secret = {"device": "disposable"}
    old_meta = {"state": "pending", "revision": "old"}
    original.upsert(*row, secret=old_secret, metadata=old_meta)
    observed = switched.get(*row)
    assert observed is not None and observed.secret is None
    new_secret = {"device": "replacement"}
    new_meta = {"state": "pending", "revision": "new"}
    with pytest.raises(ValueError, match=error):
        switched.upsert(*row, expected=observed, secret=new_secret, metadata=new_meta)
    with pytest.raises(ValueError, match=error):
        switched.update_secret(*row, secret=new_secret, metadata=new_meta)
    saved = original.get(*row, with_secret=True)
    assert saved is not None and saved.secret == old_secret and saved.metadata == old_meta
    keys.current = SECOND
    assert original.update_secret(*row, secret=new_secret, metadata=new_meta)
    saved = original.get(*row, with_secret=True)
    assert saved is not None and saved.secret == new_secret and saved.metadata == new_meta


def test_azure_selection_is_lazy_and_unambiguous(monkeypatch):
    import sys

    for name in (
        "CIPHER",
        "KMS_KEY_ID",
        "VAULT_KEY",
        "AZURE_KEY_ID",
        "AZURE_CLIENT_ID",
        "AZURE_AUTH",
    ):
        monkeypatch.delenv("OMNIGENT_CREDENTIAL_" + name, raising=False)
    monkeypatch.setitem(sys.modules, "azure.identity", None)
    monkeypatch.setitem(sys.modules, "azure.keyvault.keys", None)
    assert build_secret_cipher() is None
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_AZURE_KEY_ID", KEY)
    with pytest.raises(ValueError, match="CLIENT_ID"):
        build_secret_cipher()
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_AZURE_CLIENT_ID", CLIENT_ID)
    assert isinstance(build_secret_cipher(), AzureKeyVaultSecretCipher)
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_KMS_KEY_ID", "alias/example")
    with pytest.raises(ValueError, match="multiple"):
        build_secret_cipher()
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_CIPHER", "azure")
    assert isinstance(build_secret_cipher(), AzureKeyVaultSecretCipher)


@pytest.mark.parametrize(
    "uri", ["http://example.vault.azure.net/keys/grants", KEY + "/" + FIRST, KEY + "?v=1"]
)
def test_invalid_key_configuration_is_rejected(uri):
    with pytest.raises(ValueError):
        AzureKeyVaultSecretCipher(uri, transport=MemoryKeyTransport())


@pytest.mark.parametrize("auth", ["managed-identity", "cli"])
def test_azure_sdk_uses_remote_versioned_key_and_propagates_denial(monkeypatch, auth):
    identity = pytest.importorskip("azure.identity")
    pytest.importorskip("azure.keyvault.keys")
    from azure.core.credentials import AccessToken
    from azure.core.exceptions import HttpResponseError
    from requests import Response
    from requests.adapters import HTTPAdapter

    get_token = Mock(return_value=AccessToken("test-token", int(time.time()) + 3600))
    test_identity = Mock(spec=["get_token"], get_token=get_token)
    managed_identity = Mock(return_value=test_identity)
    cli_identity = Mock(return_value=test_identity)
    monkeypatch.setattr(identity, "ManagedIdentityCredential", managed_identity)
    monkeypatch.setattr(identity, "AzureCliCredential", cli_identity)
    requested_paths = []
    sent_keys = []
    denied = False

    def send(_adapter, request, **kwargs):
        url = urlsplit(request.url)
        assert url.netloc == "example.vault.azure.net"
        assert parse_qs(url.query).get("api-version")
        requested_paths.append((request.method, url.path))
        kid = KEY + "/" + FIRST
        status = 200
        authorization = request.headers.get("Authorization")
        if not authorization:
            status, body = 401, {"error": {"code": "Unauthorized"}}
        elif request.method == "GET":
            assert authorization == "Bearer test-token"
            assert url.path.rstrip("/") == "/keys/grants"
            body = {"key": {"kid": kid, "kty": "RSA", "key_ops": ["wrapKey", "unwrapKey"]}}
        else:
            params = json.loads(request.body)
            assert params["alg"] == "RSA-OAEP-256"
            if url.path.endswith("/wrapkey"):
                sent_keys.append(params["value"])
                assert len(base64.urlsafe_b64decode(params["value"] + "===")) == 32
                body = {
                    "kid": kid,
                    "value": base64.urlsafe_b64encode(b"x" * 256).decode().rstrip("="),
                }
            elif url.path.endswith("/unwrapkey"):
                if denied:
                    status, body = (
                        403,
                        {"error": {"code": "Forbidden", "message": "Access denied"}},
                    )
                else:
                    body = {"kid": kid, "value": sent_keys[-1]}
            else:
                pytest.fail("Unexpected Key Vault operation")
        response = Response()
        response.status_code, response.url, response.request = status, request.url, request
        response.headers["Content-Type"] = "application/json"
        if status == 401:
            response.headers["WWW-Authenticate"] = (
                'Bearer authorization="https://login.microsoftonline.com/tenant", '
                'resource="https://vault.azure.net"'
            )
        response.raw = io.BytesIO(json.dumps(body).encode())
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    if auth == "managed-identity":
        cipher = AzureKeyVaultSecretCipher(KEY, client_id=CLIENT_ID)
    else:
        cipher = AzureKeyVaultSecretCipher(KEY, auth="cli")
    stored = cipher.encrypt("disposable", context=CONTEXT)
    assert cipher.decrypt(stored, context=CONTEXT) == "disposable"
    assert requested_paths[-2:] == [
        ("POST", f"/keys/grants/{FIRST}/wrapkey"),
        ("POST", f"/keys/grants/{FIRST}/unwrapkey"),
    ]
    if auth == "managed-identity":
        managed_identity.assert_called_once_with(client_id=CLIENT_ID)
        cli_identity.assert_not_called()
    else:
        cli_identity.assert_called_once_with()
        managed_identity.assert_not_called()
    denied = True
    with pytest.raises(HttpResponseError) as exc:
        cipher.decrypt(stored, context=CONTEXT)
    assert exc.value.status_code == 403
