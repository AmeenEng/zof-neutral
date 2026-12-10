"""A runner may act for the authenticated human whose input is at the head of its room."""

import json
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import Request

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
from omnigent.server.passwords import hash_password
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.orchestration import (
    _mark_runner_sessions_offline_once,
    _relay_runner_stream_once,
)
from omnigent.server.schemas import ErrorDetail, SessionEventInput
from omnigent.server.zof_turn import (
    ZOF_TURNS_LABEL,
    discard_zof_turns,
    register_zof_turn,
    require_zof_turn_actor,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import install_recording_runner
from tests.server.test_accounts import _build_accounts_app


@pytest.fixture
def pilot(db_uri, tmp_path, monkeypatch):
    yield from _build_accounts_app(tmp_path, monkeypatch, init_admin_password=None, db_uri=db_uri)


async def test_only_current_forwarded_human_input_authorizes_its_bound_runner(
    pilot, db_uri, monkeypatch
):
    owner, editor = "owner@example.test", "editor@example.test"
    password = "fixture-password"
    accounts = SqlAlchemyAccountStore(db_uri)
    token = "synthetic-room-runner"
    runner_id = token_bound_runner_id(token)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    room, other = (
        conversations.create_conversation(runner_id=runner_id, harness_override="zof").id
        for _ in range(2)
    )
    cookies = {}
    for user, level in ((owner, LEVEL_OWNER), (editor, LEVEL_EDIT)):
        accounts.create_user_with_password(user, hash_password(password))
        login = pilot.post("/auth/login", json={"username": user, "password": password})
        login.raise_for_status()
        cookies[user] = login.cookies["ap_session"]
        for session_id in (room, other):
            permissions.grant(user, session_id, level)

    async def actor(session_id, item, binding=token):
        request = Request(
            {
                "type": "http",
                "app": pilot.app,
                "headers": [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), binding.encode())],
            }
        )
        return await require_zof_turn_actor(
            request,
            session_id,
            item,
            conversation_store=conversations,
            permission_store=permissions,
        )

    async def refused(session_id, item, binding=token):
        with pytest.raises(OmnigentError) as exc:
            await actor(session_id, item, binding)
        assert exc.value.http_status in (403, 404)

    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture-tenant")
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    ack = "current"
    terminal = {}

    async def answer(request):
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, text=f"data: {json.dumps(terminal)}\n\ndata: [DONE]\n\n")
        item = json.loads(request.content).get("persisted_item_id")
        headers = (
            {"X-Omnigent-Zof-Accepted-Input": item if ack == "current" else ack}
            if ack and item
            else {}
        )
        return httpx.Response(202, headers=headers, json={"queued": True})

    runner = install_recording_runner(monkeypatch, answer)
    async with (
        runner.client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=pilot.app), base_url="http://testserver"
        ) as client,
    ):

        async def send(session_id, sender, *, runner_attribution=None):
            headers = {"cookie": f"ap_session={cookies[sender]}"}
            body = {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            }
            if runner_attribution:
                headers[RUNNER_TUNNEL_TOKEN_HEADER] = token
                body["created_by"] = runner_attribution
            response = await client.post(
                f"/v1/sessions/{session_id}/events", headers=headers, json=body
            )
            response.raise_for_status()
            return response.json()["item_id"]

        first = await send(room, owner)
        second = await send(room, editor)
        with monkeypatch.context() as clock:
            later = time.time() + 100
            clock.setattr(time, "time", lambda: later)
            assert await actor(room, first) == owner
            await refused(room, second)
            await refused(other, first)
            await refused(room, first, "different-runner")

            terminal.update(
                type="response.failed",
                response={"id": "resp_failure", "status": "failed"},
                zof_finished_item=first,
            )
            await _relay_runner_stream_once(
                room, runner.client, conversations, runner_id=runner_id
            )
            await refused(room, first)
            assert await actor(room, second) == editor
            terminal.update(type="input.zof_finished")
            await _relay_runner_stream_once(
                room, runner.client, conversations, runner_id=runner_id
            )
            assert await actor(room, second) == editor

        # Runners without an exact capability receipt may still accept ordinary chat.
        for ack in ("", first):
            legacy = await send(other, editor)
            await refused(other, legacy)
        ack = "current"

        SqlAlchemyPermissionStore(db_uri).revoke(editor, room)
        await refused(room, second)

        attributed = await send(other, owner, runner_attribution=editor)
        await refused(other, attributed)
        real = await send(other, editor)
        assert await actor(other, real) == editor
        conversations.update_conversation(other, archived=True)
        await refused(other, real)


def test_full_turn_queue_preserves_admitted_inputs_within_sql_label_limit(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    runner = token_bound_runner_id("synthetic-room-runner")
    room = store.create_conversation(runner_id=runner).id
    actor = "long-editor-name" * 3 + "@example.test"
    data = MessageData(role="user", content=[{"type": "input_text", "text": "Hello"}])
    message = NewConversationItem(type="message", response_id="turn", created_by=actor, data=data)
    admitted = 0
    for item in store.append(room, [message] * 32):
        prior = store.get_labels(room, (ZOF_TURNS_LABEL,))
        if not register_zof_turn(store, room, item.id, actor, runner_id=runner):
            assert store.get_labels(room, (ZOF_TURNS_LABEL,)) == prior
            break
        admitted += 1
        assert (
            len(store.get_labels(room, (ZOF_TURNS_LABEL,))[ZOF_TURNS_LABEL]) <= LABEL_VALUE_MAX_LEN
        )
    assert 2 <= admitted < 32


async def test_disconnect_revokes_idle_room_grant_without_probing_dormant_rooms(
    db_uri, monkeypatch
):
    store = SqlAlchemyConversationStore(db_uri)
    runner = token_bound_runner_id("disconnected-runner")
    granted, dormant = (store.create_conversation(runner_id=runner).id for _ in range(2))
    message = NewConversationItem(
        type="message",
        response_id="turn",
        created_by="human",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hello"}]),
    )
    [item] = store.append(granted, [message])
    assert register_zof_turn(store, granted, item.id, "human", runner_id=runner)
    snapshots = store.list_conversations_by_runner_id(runner)
    assert {snapshot.id for snapshot in snapshots} == {granted, dormant}
    cleanup = Mock(wraps=discard_zof_turns)
    monkeypatch.setattr("omnigent.server.zof_turn.discard_zof_turns", cleanup)
    await _mark_runner_sessions_offline_once(
        snapshots,
        ErrorDetail(code="runner_disconnected", message="Fixture disconnect"),
        store,
        fail_idle_top_level=False,
        swept_at=int(time.time()),
    )
    cleanup.assert_called_once_with(store, granted, runner_id=runner)
    assert not store.get_labels(granted, (ZOF_TURNS_LABEL,))


@pytest.mark.parametrize("scenario", ["never-enabled", "admitted", "adopted", "rebound"])
async def test_relay_transport_loss_retires_only_its_uncertain_turns(
    db_uri, monkeypatch, scenario
):
    from omnigent.server import zof_turn

    monkeypatch.delenv("ZOF_COPILOT_URL", raising=False)
    monkeypatch.setattr(orchestration, "_zof_grants_observed", False, raising=False)
    monkeypatch.setattr(orchestration, "_RELAY_RETRY_INTERVAL_S", 0)
    store = SqlAlchemyConversationStore(db_uri)
    runner = "lost-runner"
    conv = store.create_conversation(runner_id=runner, harness_override="zof")
    cleanup = Mock(wraps=discard_zof_turns)
    monkeypatch.setattr(zof_turn, "discard_zof_turns", cleanup)
    frames = iter((b'data: {"type":"session.heartbeat"}\n\n', b"", b"data: [DONE]\n\n"))
    cleanups_before_connect = []

    def respond(request):
        if request.method == "POST":
            item_id = json.loads(request.content)["persisted_item_id"]
            return httpx.Response(202, headers={"X-Omnigent-Zof-Accepted-Input": item_id})
        cleanups_before_connect.append(cleanup.call_count)
        return httpx.Response(200, content=next(frames))

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(respond)
    ) as client:
        if scenario != "never-enabled":
            with monkeypatch.context() as enabled:
                enabled.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
                enabled.setenv("ZOF_TENANT_ID", "fixture")
                event = SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                    },
                )
                item = await orchestration._forward_event_to_runner(
                    conv.id,
                    conv,
                    event,
                    store,
                    client,
                    created_by="editor",
                    zof_human_actor="editor",
                )
            assert store.get_labels(conv.id, (ZOF_TURNS_LABEL,))
        adopted = store.get_conversation(conv.id) if scenario == "adopted" else None
        if adopted:
            monkeypatch.setattr(orchestration, "_zof_grants_observed", False)  # fresh server
        if scenario == "rebound":
            store.replace_runner_id(conv.id, "successor", expected_runner_id=runner)
            assert register_zof_turn(store, conv.id, item, "editor", runner_id="successor")
        retained = store.get_labels(conv.id, (ZOF_TURNS_LABEL,)) if scenario == "rebound" else {}
        relay = orchestration._ensure_runner_relay(
            conv.id, runner, client, store, conversation=adopted
        )
        assert relay is not None
        await relay.task

    assert next(frames, None) is None
    if scenario == "never-enabled":
        cleanup.assert_not_called()
    else:
        cleanup.assert_called_once_with(store, conv.id, runner_id=runner)
        assert cleanups_before_connect == [0, 1, 1]
    assert store.get_labels(conv.id, (ZOF_TURNS_LABEL,)) == retained
