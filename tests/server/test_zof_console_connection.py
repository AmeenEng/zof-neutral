"""A real accounts login binds an independently approved Console identity to its sender."""

import asyncio
import json
from contextlib import contextmanager

import httpx
import pytest

from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.passwords import hash_password
from tests.server.test_accounts import _build_accounts_app
from tests.server.test_credential_store import _store

BASE = "/v1/connections/zof"
ORIGIN = "https://console.example.test"
BROWSER = {"Origin": "http://localhost:8000"}


@pytest.fixture
def pilot(tmp_path, db_uri, monkeypatch):
    with contextmanager(_build_accounts_app)(
        tmp_path, monkeypatch, init_admin_password="fixture-password", db_uri=db_uri
    ) as client:
        assert (
            client.post(
                "/auth/login", json={"username": "admin", "password": "fixture-password"}
            ).status_code
            == 200
        )
        yield client


def test_unconfigured_connection_is_absent_from_settings(pilot):
    assert "zof" not in pilot.get("/v1/info").json()["enabled_connections"]
    response = pilot.get(BASE + "/status")
    assert response.status_code == 200
    assert response.json() == {"enabled": False, "connected": False}


@pytest.fixture
def console(pilot, db_uri):
    """Mock only the remote issuer; use the app's real accounts and credential store."""
    from types import SimpleNamespace

    from omnigent.server.zof_console_connection import ZofConsoleConnection

    device = "synthetic-device-code"
    state = SimpleNamespace(
        actor={"id": "person-1"},
        tenant={"id": "company-1", "name": "Fixture Co"},
        scopes=["copilot:read"],
        bearer="zofneutral_" + "x" * 43,
        token_scope="copilot:read",
        identity_status=200,
        revoke_status=200,
        calls=[],
    )

    def endpoint(request):
        path = request.url.path
        state.calls.append(path)
        assert request.url.host == "console.example.test"
        if path.endswith("/authorize"):
            assert json.loads(request.content) == {
                "client_id": "zof-neutral",
                "scope": "copilot:read",
            }
            return httpx.Response(
                200,
                json={
                    "device_code": device,
                    "user_code": "ABCD-EFGH",
                    "verification_uri": ORIGIN + "/device",
                    "expires_in": 600,
                    "interval": 5,
                },
            )
        if path.endswith("/token"):
            assert json.loads(request.content) == {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": "zof-neutral",
                "device_code": device,
            }
            return httpx.Response(
                200,
                json={
                    "access_token": state.bearer,
                    "token_type": "Bearer",
                    "scope": state.token_scope,
                    "expires_in": 3600,
                },
            )
        assert request.headers.get("authorization") == "Bearer " + state.bearer
        if path.endswith("/session"):
            return httpx.Response(
                state.identity_status,
                json={
                    "user": state.actor,
                    "tenant": state.tenant,
                    "scopes": state.scopes,
                },
            )
        assert path.endswith("/revoke") and json.loads(request.content) == {}
        return httpx.Response(state.revoke_status, json={"ok": state.revoke_status == 200})

    state.link = ZofConsoleConnection(
        _store(db_uri), ORIGIN, transport=httpx.MockTransport(endpoint)
    )
    pilot.app.state.zof_console_connection = state.link
    return state


def test_personal_link_checks_actor_scope_and_current_membership(pilot, db_uri, console):
    from starlette.requests import Request

    from omnigent.server.zof_console_connection import (
        ZofConsoleConnectionError,
        resolve_zof_console_grant,
    )

    assert "zof" in pilot.get("/v1/info").json()["enabled_connections"]

    def post(path):
        return pilot.post(BASE + path, json={}, headers=BROWSER)

    assert (
        pilot.post(
            BASE + "/connect", json={}, headers={"Origin": "https://elsewhere.example"}
        ).status_code
        == 403
    )
    start = post("/connect")
    assert start.status_code == 200
    assert start.json() == {
        "userCode": "ABCD-EFGH",
        "verificationUri": ORIGIN + "/device",
        "interval": 5,
        "expiresIn": 600,
    }
    alice_cookie = dict(pilot.cookies)
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("another", hash_password("different-fixture-password"))
    pilot.cookies.clear()
    assert (
        pilot.post(
            "/auth/login", json={"username": "another", "password": "different-fixture-password"}
        ).status_code
        == 200
    )
    pilot.cookies.set("zof_console_attempt", alice_cookie["zof_console_attempt"], path=BASE)
    assert post("/poll").json() == {"status": "expired"}
    assert console.calls == ["/api/auth/device/authorize"]
    pilot.cookies.clear()
    pilot.cookies.update(alice_cookie)
    result = post("/poll")
    assert result.json() == {"status": "connected"}
    status = pilot.get(BASE + "/status")
    assert status.json() == {
        "enabled": True,
        "connected": True,
        "account": {"userId": "person-1", "companyId": "company-1", "companyName": "Fixture Co"},
    }
    request = Request({"type": "http", "app": pilot.app, "headers": []})
    grant = asyncio.run(resolve_zof_console_grant(request, "admin"))
    assert grant.bearer == console.bearer and grant.company_id == "company-1" and grant.generation
    assert console.bearer not in repr(grant)
    console.tenant["id"] = "company-2"

    with pytest.raises(ZofConsoleConnectionError) as err:
        asyncio.run(resolve_zof_console_grant(request, "admin"))
    assert err.value.code == "revoked"
    console.tenant["id"] = "company-1"
    assert post("/disconnect").json() == {"connected": False}
    assert console.calls[-1] == "/api/auth/device/revoke"
    assert console.bearer not in status.text + result.text + start.text
    assert "synthetic-device-code" not in start.text
    with pytest.raises(ZofConsoleConnectionError) as err:
        asyncio.run(resolve_zof_console_grant(request, "admin"))
    assert err.value.code == "revoked"


@pytest.mark.parametrize("mismatch", ["cli_token", "exchange_scope", "session_scope"])
def test_refuses_general_or_wider_grants(pilot, console, mismatch):
    if mismatch == "cli_token":
        console.bearer = "zofcli_" + "x" * 43
    elif mismatch == "exchange_scope":
        console.token_scope = "copilot:read cli"
    else:
        console.scopes.append("cli")
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).json() == {"status": "denied"}
    assert pilot.get(BASE + "/status").json() == {"enabled": True, "connected": False}
    assert console.calls.count("/api/cli/session") == int(mismatch == "session_scope")
    assert console.calls.count("/api/auth/device/revoke") == int(mismatch != "cli_token")


def test_unavailable_identity_and_revoke_leave_grant_for_explicit_cleanup(pilot, console):
    console.identity_status = console.revoke_status = 503
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).status_code == 503
    assert pilot.get(BASE + "/status").json() == {"enabled": True, "connected": False}
    assert pilot.post(BASE + "/disconnect", headers=BROWSER, json={}).status_code == 503
    console.revoke_status = 200
    assert pilot.post(BASE + "/disconnect", headers=BROWSER, json={}).json() == {
        "connected": False
    }
    assert console.calls.count("/api/auth/device/revoke") == 3
    assert console.calls.count("/api/auth/device/token") == 1
    assert asyncio.run(console.link.get("admin", secret=True)).secret == {}


def test_explicit_reconnect_and_subpath_cookie(pilot, console, monkeypatch):
    monkeypatch.setattr(pilot.app.state, "base_path", "/preview")
    first = pilot.post(BASE + "/connect", headers=BROWSER, json={})
    assert "Path=/preview" + BASE in first.headers["set-cookie"]
    # This TestClient dispatches directly to the mounted API.
    monkeypatch.setattr(pilot.app.state, "base_path", "")
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).json() == {"status": "connected"}
    revision = asyncio.run(console.link.get("admin")).metadata["revision"]
    console.identity_status = 401
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    console.identity_status = 200
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).json() == {"status": "connected"}
    assert asyncio.run(console.link.get("admin")).metadata["revision"] != revision


def test_stale_connect_cannot_supersede_concurrent_new_consent(pilot, console, monkeypatch):
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).json() == {"status": "connected"}
    original = console.link.identity
    concurrent_revision = None

    async def change_during_identity(bearer):
        nonlocal concurrent_revision
        old_identity = await original(bearer)
        monkeypatch.setattr(console.link, "identity", original)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=pilot.app),
            base_url=pilot.base_url,
            cookies=httpx.Cookies(pilot.cookies),
            headers=BROWSER,
        ) as other_tab:
            assert (await other_tab.post(BASE + "/disconnect", json={})).is_success
            assert (await other_tab.post(BASE + "/connect", json={})).is_success
            assert (await other_tab.post(BASE + "/poll", json={})).json() == {
                "status": "connected"
            }
        concurrent_revision = (await console.link.get("admin")).metadata["revision"]
        return old_identity

    monkeypatch.setattr(console.link, "identity", change_during_identity)
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).status_code == 409
    assert pilot.get(BASE + "/status").json()["connected"]
    assert asyncio.run(console.link.get("admin")).metadata["revision"] == concurrent_revision


def test_old_status_request_cannot_read_recreated_account(pilot, db_uri, console, monkeypatch):
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.routes import connections_zof

    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("member", hash_password("first-fixture-password"))
    assert pilot.post(
        "/auth/login", json={"username": "member", "password": "first-fixture-password"}
    ).is_success
    original = connections_zof.resolve_zof_console_grant

    async def replace_account_before_read(request, actor):
        async def recreate():
            with account_authority_scope(None, None):
                assert accounts.delete_user("member")
                accounts.create_user_with_password("member", hash_password("new-fixture-password"))
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=pilot.app),
                    base_url=pilot.base_url,
                    headers=BROWSER,
                ) as new_member:
                    assert (
                        await new_member.post(
                            "/auth/login",
                            json={"username": "member", "password": "new-fixture-password"},
                        )
                    ).is_success
                    assert (await new_member.post(BASE + "/connect", json={})).is_success
                    assert (await new_member.post(BASE + "/poll", json={})).json() == {
                        "status": "connected"
                    }

        await asyncio.create_task(recreate())
        return await original(request, actor)

    monkeypatch.setattr(connections_zof, "resolve_zof_console_grant", replace_account_before_read)
    stale = pilot.get(BASE + "/status")
    assert stale.json() == {"enabled": True, "connected": False}
    assert console.calls.count("/api/cli/session") == 1


def test_machine_login_cannot_connect(pilot, console):
    pilot.cookies.clear()
    assert pilot.post(
        "/auth/login",
        json={
            "username": "admin",
            "password": "fixture-password",
            "issue_refresh": True,
        },
    ).is_success
    assert pilot.get(BASE + "/status").status_code == 403
    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).status_code == 403
    assert not console.calls


def test_azure_console_grant_survives_reopening_then_disconnects(
    pilot, db_uri, console, monkeypatch
):
    import sqlalchemy as sa

    from omnigent.server.zof_console_connection import build_zof_console_connection
    from tests.server.test_azure_cipher import KEY, MemoryKeyTransport

    key_service = MemoryKeyTransport()
    monkeypatch.setattr(
        "omnigent.stores.credential_store.azure_cipher._AzureKeyVaultTransport",
        lambda *args: key_service,
    )
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", ORIGIN)
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_CIPHER", "azure")
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_AZURE_KEY_ID", KEY)
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_AZURE_AUTH", "cli")

    def reopen():
        link = build_zof_console_connection(db_uri)
        assert link is not None
        link.transport = console.link.transport
        pilot.app.state.zof_console_connection = link
        return link

    reopen()
    assert pilot.post(BASE + "/connect", json={}, headers=BROWSER).status_code == 200
    assert pilot.post(BASE + "/poll", json={}, headers=BROWSER).json() == {"status": "connected"}

    engine = sa.create_engine(db_uri)
    try:
        with engine.connect() as db:
            ciphertext = db.execute(
                sa.text("SELECT secret_enc FROM connections WHERE provider = 'zof-console'")
            ).scalar_one()
        assert ciphertext.startswith("osazure1:") and console.bearer not in ciphertext
    finally:
        engine.dispose()

    link = reopen()
    assert pilot.get(BASE + "/status").json()["account"]["companyId"] == "company-1"
    assert asyncio.run(link.get("another", secret=True)) is None
    assert pilot.post(BASE + "/disconnect", json={}, headers=BROWSER).json() == {
        "connected": False
    }
    assert console.calls[-1] == "/api/auth/device/revoke"


@pytest.mark.parametrize("repoint", ["kms", "different-azure-key"])
def test_backend_change_keeps_pending_grant_on_reconnect_and_disconnect(
    pilot, db_uri, console, repoint
):
    from unittest.mock import Mock

    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.credential_store.azure_cipher import AzureKeyVaultSecretCipher
    from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher
    from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
    from tests.server.test_azure_cipher import KEY, SECOND, MemoryKeyTransport

    keys = MemoryKeyTransport()
    azure = CredentialStore(db_uri, AzureKeyVaultSecretCipher(KEY, transport=keys))
    console.link.store = azure
    assert pilot.post(BASE + "/connect", json={}, headers=BROWSER).is_success

    def persisted():
        with get_or_create_engine(db_uri).connect() as db:
            return db.execute(
                sa.text(
                    "SELECT secret_enc, metadata_json FROM connections "
                    "WHERE provider = 'zof-console'"
                )
            ).one()

    before = persisted()
    if repoint == "kms":
        kms = Mock()
        kms.encrypt.return_value = {"CiphertextBlob": b"disposable"}
        console.link.store = CredentialStore(db_uri, KmsSecretCipher("alias/fixture", client=kms))
    else:
        changed = AzureKeyVaultSecretCipher(KEY + "-another", transport=keys)
        console.link.store = CredentialStore(db_uri, changed)
    for action in ("/connect", "/disconnect"):
        assert pilot.post(BASE + action, json={}, headers=BROWSER).status_code == 503
        assert persisted() == before

    console.link.store = azure
    keys.current = SECOND
    assert pilot.post(BASE + "/poll", json={}, headers=BROWSER).json() == {"status": "connected"}


def test_operator_origin_and_cipher_required(monkeypatch, db_uri):
    from omnigent.server.zof_console_connection import build_zof_console_connection, console_origin

    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", ORIGIN)
    for key in (
        "OMNIGENT_CREDENTIAL_CIPHER",
        "OMNIGENT_CREDENTIAL_AZURE_KEY_ID",
        "OMNIGENT_CREDENTIAL_VAULT_KEY",
        "OMNIGENT_CREDENTIAL_KMS_KEY_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    assert build_zof_console_connection(db_uri) is None
    monkeypatch.setenv("OMNIGENT_CREDENTIAL_KMS_KEY_ID", "alias/fixture")
    assert build_zof_console_connection(db_uri).origin == ORIGIN
    monkeypatch.delenv("ZOF_CONSOLE_ORIGIN")
    assert build_zof_console_connection(db_uri) is None
    assert console_origin("http://127.0.0.1:4000") == "http://127.0.0.1:4000"
    for invalid in ("http://console.example.test", ORIGIN + "/subpath", ORIGIN + "?hint=x"):
        with pytest.raises(ValueError):
            console_origin(invalid)


def test_origin_change_does_not_send_previous_bearer(pilot, console):
    from omnigent.server.zof_console_connection import ZofConsoleConnection

    assert pilot.post(BASE + "/connect", headers=BROWSER, json={}).is_success
    assert pilot.post(BASE + "/poll", headers=BROWSER, json={}).json() == {"status": "connected"}

    def unexpected_request(request):
        pytest.fail("Changing issuer must not contact it with an old grant")

    pilot.app.state.zof_console_connection = ZofConsoleConnection(
        console.link.store,
        "https://new.example.test",
        transport=httpx.MockTransport(unexpected_request),
    )
    assert pilot.get(BASE + "/status").json() == {"enabled": True, "connected": False}
    assert pilot.post(BASE + "/disconnect", headers=BROWSER, json={}).json() == {
        "connected": False
    }
