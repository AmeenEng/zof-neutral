"""Native Zof calls require both the admitted delivery attempt and its confirmed human echo."""

from uuid import uuid4

import pytest
from fastapi import Request

from omnigent.db.account_authority import account_authority_scope
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.pending_inputs import make_pending_id
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.zof_native_turn import (
    confirm_native_zof_turn,
    finish_native_zof_response,
    reserve_native_zof_turn,
    revoke_native_zof_turn,
)
from omnigent.server.zof_turn import require_zof_turn_actor
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


async def test_native_echo_binds_exact_actor_attempt_row_and_terminal(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    token = "fixture-native-runner"
    runner = token_bound_runner_id(token)
    room = store.create_conversation(runner_id=runner).id
    alice = accounts.create_user_with_password("alice", "fixture-hash")
    bob = accounts.create_user_with_password("bob", "fixture-hash")
    permissions.grant("alice", room, LEVEL_EDIT)
    permissions.grant("bob", room, LEVEL_EDIT)

    def reserve(actor):
        origin = (make_pending_id(room), uuid4().hex)
        with account_authority_scope(actor.id, actor.account_generation):
            assert reserve_native_zof_turn(store, room, *origin, actor.id, runner_id=runner)
        return origin

    def echo(actor, response, **flags):
        data = MessageData(role="user", content=[{"type": "input_text", "text": "Hello"}], **flags)
        row = NewConversationItem(
            type="message", response_id=response, data=data, created_by=actor
        )
        return store.append(room, [row])[0].id

    def confirm(origin, actor, item):
        return confirm_native_zof_turn(store, room, *origin, actor, item, runner_id=runner)

    async def read(origin):
        pending, attempt = origin
        req = Request(
            {
                "type": "http",
                "headers": [
                    (RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), token.encode()),
                    (b"x-omnigent-zof-delivery-attempt", attempt.encode()),
                ],
            }
        )
        return await require_zof_turn_actor(
            req,
            room,
            pending,
            conversation_store=store,
            permission_store=permissions,
        )

    async def refused(origin):
        with pytest.raises(OmnigentError) as denied:
            await read(origin)
        assert denied.value.http_status == 403

    older = echo("alice", "old-response")
    first = reserve(alice)
    second = reserve(bob)
    await refused(first)
    assert not confirm(first, "alice", older)
    assert not confirm(first, "alice", echo("alice", "meta", is_meta=True))
    second_item = echo("bob", "second-response")
    assert not confirm(first, "bob", second_item)
    await refused(second)
    first_item = echo("alice", "first-response")
    assert not confirm((first[0], second[1]), "alice", first_item)
    assert confirm(first, "alice", first_item)
    assert confirm(first, "alice", first_item)
    assert not confirm(first, "alice", echo("alice", "later"))
    await refused((first[0], second[1]))
    assert await read(first) == "alice"

    finish_native_zof_response(store, room, "old-response", runner_id=runner)
    assert await read(first) == "alice"
    finish_native_zof_response(store, room, "first-response", runner_id=runner)
    await refused(first)
    assert confirm(second, "bob", second_item)
    assert await read(second) == "bob"
    accounts.update_password("bob", "updated-fixture-hash", revoke_sessions=True)
    await refused(second)

    finish_native_zof_response(store, room, "second-response", runner_id=runner)
    third = reserve(alice)
    revoke_native_zof_turn(store, room, third[0], uuid4().hex, runner_id=runner)
    assert confirm(third, "alice", echo("alice", "third-response"))
    fourth = reserve(alice)
    assert await read(third) == "alice"
    await refused(fourth)
    assert not confirm(fourth, "alice", echo("alice", "fourth-response"))
    await refused(third)
    await refused(fourth)

    fresh = reserve(alice)
    assert confirm(fresh, "alice", echo("alice", "fresh-response"))
    assert await read(fresh) == "alice"
    following = reserve(alice)
    finish_native_zof_response(store, room, None, runner_id=runner)
    await refused(fresh)
    assert not confirm(following, "alice", echo("alice", "following-response"))

    cancelled = reserve(alice)
    revoke_native_zof_turn(store, room, *cancelled, runner_id=runner)
    assert not confirm(cancelled, "alice", echo("alice", "cancelled"))
    early = reserve(alice)
    finish_native_zof_response(store, room, "early-response", runner_id=runner)
    assert not confirm(early, "alice", echo("alice", "early-response"))
