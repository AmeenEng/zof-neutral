"""Database-backed advisory authorization without installing a runner or chat route."""

import pytest
from fastapi import Request

from omnigent.db.account_authority import account_authority_scope
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.passwords import hash_password
from omnigent.server.schemas import SessionEventInput
from omnigent.server.zof_turn import finish_zof_turn, register_zof_turn, require_zof_turn_actor
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.zof.human_input import browser_chat_actor
from tests.server.test_accounts import _build_accounts_app


@pytest.fixture
def pilot(db_uri, tmp_path, monkeypatch):
    yield from _build_accounts_app(tmp_path, monkeypatch, init_admin_password=None, db_uri=db_uri)


async def test_browser_issuance_and_queue_require_current_room_authority(
    pilot, db_uri, monkeypatch
):
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://fixture.invalid")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture")
    accounts = SqlAlchemyAccountStore(db_uri)
    people = [
        accounts.create_user_with_password(name, hash_password("fixture-password"))
        for name in ("alice", "bob")
    ]
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    token = "fixture-bound-runner"
    runner = token_bound_runner_id(token)
    room, other = [store.create_conversation(runner_id=runner).id for _ in range(2)]
    content = {"role": "user", "content": [{"type": "input_text", "text": "Fixture"}]}
    event = SessionEventInput(type="message", data=content)

    def request(headers):
        return Request(
            {
                "type": "http",
                "app": pilot.app,
                "headers": [(key.lower().encode(), val.encode()) for key, val in headers.items()],
            }
        )

    def authorize(where, item_id, binding):
        return require_zof_turn_actor(
            request({RUNNER_TUNNEL_TOKEN_HEADER: binding}),
            where,
            item_id,
            conversation_store=store,
            permission_store=permissions,
        )

    rows = []
    for account in people:
        permissions.grant(account.id, room, LEVEL_EDIT)
        credentials = {"username": account.id, "password": "fixture-password"}
        browser = pilot.post("/auth/login", json=credentials)
        browser.raise_for_status()
        cookie = browser.cookies["ap_session"]
        host = pilot.post("/auth/login", json={**credentials, "issue_refresh": True})
        host.raise_for_status()
        provider = pilot.app.state.mcp_registry_auth
        with account_authority_scope(account.id, account.account_generation):

            async def author(headers, *, actor=account.id, auth=provider):
                return await browser_chat_actor(request(headers), actor, event, auth, store, room)

            assert await author({"cookie": f"ap_session={cookie}"}) == account.id
            assert await author({"cookie": f"ap_session={host.json()['token']}"}) is None
            assert await author({"authorization": f"Bearer {cookie}"}) is None
            data = MessageData.model_validate(content)
            row = NewConversationItem(
                type="message", response_id="turn", created_by=account.id, data=data
            )
            item = store.append(room, [row])[0]
            assert register_zof_turn(store, room, item.id, account.id, runner_id=runner)
            rows.append(item.id)

    with monkeypatch.context() as incompatible:
        incompatible.setattr(store, "exact_label_cas", False)
        assert not register_zof_turn(store, room, rows[0], "alice", runner_id=runner)
        with pytest.raises(OmnigentError):
            await authorize(room, rows[0], token)
    assert await authorize(room, rows[0], token) == "alice"
    for where, item, binding in (
        (room, rows[1], token),
        (other, rows[0], token),
        (room, rows[0], "other-runner"),
    ):
        with pytest.raises(OmnigentError):
            await authorize(where, item, binding)
    finish_zof_turn(store, room, rows[0], runner_id=runner)
    assert await authorize(room, rows[1], token) == "bob"
    with pytest.raises(OmnigentError):
        await authorize(room, rows[0], token)
    SqlAlchemyPermissionStore(db_uri).revoke("bob", room)
    with pytest.raises(OmnigentError):
        await authorize(room, rows[1], token)


async def test_session_reads_never_forward_private_advisory_grants(client, db_uri):
    from omnigent.server.zof_turn import ZOF_TURNS_LABEL
    from tests.server.helpers import create_test_agent

    store = SqlAlchemyConversationStore(db_uri)
    room = (await create_test_agent(client))["_session_id"]
    store.set_labels(room, {"team": "support", ZOF_TURNS_LABEL: "private-fixture-marker"})
    snapshot = await client.get(f"/v1/sessions/{room}")
    listing = await client.get("/v1/sessions")
    labels = await client.get(f"/v1/sessions/{room}/labels")
    for response in (snapshot, listing, labels):
        response.raise_for_status()
        assert ZOF_TURNS_LABEL not in response.text
        assert "private-fixture-marker" not in response.text
    assert room in listing.text
    assert labels.json()["labels"]["team"] == "support"
    copied = await client.patch(f"/v1/sessions/{room}", json={"labels": labels.json()["labels"]})
    copied.raise_for_status()
    assert store.get_labels(room, (ZOF_TURNS_LABEL,)) == {
        ZOF_TURNS_LABEL: "private-fixture-marker"
    }
