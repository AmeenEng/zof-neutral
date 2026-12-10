"""The registered host supplies only an item ID. The server loads the permitted room."""

import hashlib
import json

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.zof_direct import register_direct_zof_route
from omnigent.server.zof_turn import register_zof_turn
from omnigent.server.zof_workspace_answers import GENERIC_NOTICE
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.zof.copilot_client import ADVISORY_NOTICE, ZofCopilotError


@pytest.mark.parametrize(
    "outcome", ["complete", "disconnect", "revoke", "disabled", "tiny", "buffered_failure"]
)
async def test_direct_bridge_uses_authorized_visible_history(db_uri, monkeypatch, outcome):
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    actor, token = "alice@example.test", "fixture-bound-runner"
    runner = token_bound_runner_id(token)
    room = store.create_conversation(runner_id=runner, harness_override="zof").id
    other = store.create_conversation(runner_id=runner, harness_override="zof").id
    permissions.ensure_user(actor)
    permissions.grant(actor, room, LEVEL_EDIT)

    def message(where, text, *, meta=False):
        data = MessageData(
            role="user", content=[{"type": "input_text", "text": text}], is_meta=meta
        )
        return store.append(
            where,
            [NewConversationItem(type="message", response_id="turn", created_by=actor, data=data)],
        )[0].id

    message(other, "other-room")
    repo, commit = "example/payments", "ab" * 20
    posted = f"visible earlier https://github.com/{repo}/commit/{commit}"
    source = message(room, posted)
    footer = f"[View verification receipt](#zof-receipt-{source})"
    receipt_text = (
        f"Zof · Passed — payment retry after a lost response\n\n`{repo}` at `{commit}`"
        f"\n\nRun `arun_{'A' * 26}`\n\nOrder `example-order`\n\n{footer}"
    )

    # Archived replies and their paired result used deterministic IDs in the room.
    def archived_id(*parts):
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]

    key = archived_id("zof-check-v1", str(current_workspace_id()), room, source, repo, commit)
    (receipt,) = store.append(
        room,
        [
            NewConversationItem(
                type="message",
                stable_id=archived_id(key, "answer"),
                response_id=archived_id(key, "result"),
                data=MessageData(
                    role="assistant",
                    agent="Zof",
                    content=[{"type": "output_text", "text": receipt_text}],
                ),
            )
        ],
    )
    message(room, "private meta", meta=True)
    current = message(room, "current text")
    message(room, "future queued text")
    assert register_zof_turn(store, room, current, actor, runner_id=runner)
    endpoint = f"/v1/sessions/{room}/zof/answer"
    calls = []

    from omnigent.server.zof_turn import require_zof_turn_actor

    checks = 0

    async def counted(*args, **kwargs):
        nonlocal checks
        checks += 1
        return await require_zof_turn_actor(*args, **kwargs)

    monkeypatch.setattr("omnigent.server.zof_direct.require_zof_turn_actor", counted)

    async def fixture_service(settings, **body):
        calls.append(body)
        yield "Partial"
        if outcome == "tiny":
            for _ in range(1000):
                yield "a"
            return
        if outcome == "buffered_failure":
            yield " pending"
            raise ZofCopilotError("unavailable")
        if outcome == "disconnect":
            raise ZofCopilotError("unavailable")
        if outcome == "revoke":
            permissions.revoke(actor, room)
        yield "Complete"

    monkeypatch.setenv(
        "ZOF_COPILOT_URL", "" if outcome == "disabled" else "https://fixture.invalid"
    )
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture")
    monkeypatch.setattr("omnigent.server.zof_direct.stream_chat", fixture_service)
    app, router = FastAPI(), APIRouter(prefix="/v1")

    @app.exception_handler(OmnigentError)
    async def refused(_request, error):
        return JSONResponse(status_code=error.http_status, content={"error": "refused"})

    register_direct_zof_route(
        router,
        conversation_store=store,
        permission_store=permissions,
        agent_store=None,
        agent_cache=None,
    )
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"X-Omnigent-Input-Item-Id": current, RUNNER_TUNNEL_TOKEN_HEADER: token}
        denied = await client.post(
            endpoint, headers={**headers, RUNNER_TUNNEL_TOKEN_HEADER: "wrong"}
        )
        assert denied.status_code == 403 and not calls
        result = await client.post(
            endpoint, headers=headers, json={"actor_id": "foreign", "message": "injected"}
        )
    assert result.status_code == 200
    events = [
        json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")
    ]
    deltas = [event["delta"] for event in events if event["type"] == "response.output_text.delta"]
    if outcome == "disabled":
        assert calls == []
        assert (
            events[-1]["response"]["error"]["message"]
            == ZofCopilotError("not_configured").user_message
        )
    else:
        assert len(calls) == 1
        wire = calls[0]
        assert wire["actor_id"] == actor and wire["conversation_id"] == f"neutral:{room}"
        assert wire["context"] == {"source": "zof-neutral"}
        assert "visible earlier" in wire["message"] and wire["message"].endswith("current text")
        history = wire["message"].partition("\nCurrent user message:\n")[0].splitlines()[1:]
        assert [json.loads(line)["text"] for line in history] == [
            posted,
            receipt.to_api_dict()["content"][0]["text"],
        ]
        assert not any(
            s in str(wire) for s in ["injected", "other-room", "future queued", "private meta"]
        )
    if outcome == "tiny":
        assert (
            "".join(deltas)
            == "Partial" + "a" * 1000 + "\n\n" + GENERIC_NOTICE + "\n\n" + ADVISORY_NOTICE
        )
        assert 1 < checks < 16
        assert events[-1]["type"] == "response.completed"
    elif outcome == "complete":
        assert "".join(deltas) == "PartialComplete\n\n" + GENERIC_NOTICE + "\n\n" + ADVISORY_NOTICE
        assert events[-1]["type"] == "response.completed"
    else:
        assert "".join(deltas) == {"disabled": "", "buffered_failure": "Partial pending"}.get(
            outcome, "Partial"
        )
        assert events[-1]["type"] == "response.failed"
