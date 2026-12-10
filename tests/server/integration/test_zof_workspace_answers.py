"""Real browser identities and mounted runner callbacks, with an inert, owned Console."""

import json
import re
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request

from omnigent.runner.app import _sdk_zof_item
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.zof_console_connection import ZofConsoleConnection, current_owner
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import install_recording_runner
from tests.server.integration.test_mcp_proxy import (
    _jsonrpc,
    _mirror_native_zof_turn,
    _shared_advisory_room,
)
from tests.server.integration.test_mcp_proxy import (
    accounts_app as accounts_app,
)
from tests.server.test_credential_store import _store
from tests.server.test_zof_workspace import event_stream


@pytest.mark.parametrize("delivery", ["zof-room", "codex-tool", "codex-room-mention"])
async def test_saved_answer_is_only_released_to_original_browser(
    accounts_app, db_uri, monkeypatch, delivery
):
    app = accounts_app.app
    actor = "editor@example.test"
    harness = "zof" if delivery == "zof-room" else "codex-native"
    question = "@Zof what are the exact names of the saved tests in my workspace?"
    private = "Private project answer number 47."
    titles = ["Checkout retry — EUR", "Invoice Export (v2)"]
    returned_title = "Test Saved Checkout (Not set up yet)"
    bearer = "zofneutral_" + "a" * 43
    company = "company-personal"
    history_reads = 0
    revocation = None
    store = SqlAlchemyConversationStore(db_uri)

    async def console(req):
        nonlocal history_reads
        assert req.headers["authorization"] == "Bearer " + bearer
        assert not ({"cookie", "x-zof-tenant-id", "x-zof-actor-id"} & req.headers.keys())
        path = req.url.path
        if path == "/api/cli/session":
            return httpx.Response(
                200,
                json={
                    "user": {"id": "console-editor"},
                    "tenant": {"id": company},
                    "scopes": ["copilot:read"],
                },
            )
        if path == "/api/copilot/conversations":
            assert json.loads(req.content) == {"title": "Zof Neutral"}
            return httpx.Response(200, json={"id": "owned_thread"})
        if path == "/api/copilot/chat":
            assert json.loads(req.content) == {
                "conversationId": "owned_thread",
                "message": question,
                "stream": True,
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=event_stream(
                    [
                        {
                            "type": "start",
                            "conversationId": "owned_thread",
                            "messageId": "stream_id",
                        },
                        {"type": "final", "text": private, "status": "complete"},
                        {"type": "done", "reason": "complete"},
                    ]
                ),
            )
        assert path == "/api/copilot/conversations/owned_thread/messages"
        history_reads += 1
        if revocation is not None:
            revocation()
        return httpx.Response(
            200,
            json={
                "messages": [
                    {"id": "msg_1", "role": "user", "text": question},
                    {
                        "id": "msg_2",
                        "role": "assistant",
                        "text": private,
                        "status": "complete",
                        "citations": [2, 3, 1],
                        "sources": [
                            {"n": 2, "title": titles[1], "url": "/reports/private"},
                            {"n": 3, "hidden": True, "kind": "run"},
                            {"n": 1, "title": titles[0], "url": "/runs/private"},
                            {"n": 4, "title": "Uncited item", "url": "/other"},
                            {
                                "n": 5,
                                "title": returned_title,
                                "url": "/run/new?save=1&test_id=c" + "a" * 24,
                            },
                        ],
                    },
                ],
                "nextCursor": None,
            },
        )

    monkeypatch.setenv("ZOF_COPILOT_URL", "https://generic.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        sid, cookies, headers = await _shared_advisory_room(client, db_uri, harness, [actor])
        base = f"/v1/sessions/{sid}"
        link = ZofConsoleConnection(
            _store(db_uri), "https://console.example.test", transport=httpx.MockTransport(console)
        )
        monkeypatch.setattr(app.state, "zof_console_connection", link, raising=False)
        owner = await current_owner(Request({"type": "http", "app": app, "headers": []}), actor)
        spec = {
            "state": "connected",
            "owner": owner,
            "secret": {"bearer": bearer},
            "user_id": "console-editor",
            "company_id": company,
        }
        await link.replace(actor, None, **spec)
        other_owner = await current_owner(
            Request({"type": "http", "app": app, "headers": []}), "admin"
        )
        await link.replace("admin", None, **{**spec, "owner": other_owner})
        forwarded = []

        async def receive(req):
            body = json.loads(req.content)
            forwarded.append(body)
            item = _sdk_zof_item(body)
            return httpx.Response(
                202,
                json={"queued": True},
                headers={"X-Omnigent-Zof-Accepted-Input": item} if item else {},
            )

        monkeypatch.setattr(
            "omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
        )
        monkeypatch.setattr(
            app.state,
            "tunnel_registry",
            {token_bound_runner_id(headers[RUNNER_TUNNEL_TOKEN_HEADER]): object()},
        )
        async with (
            install_recording_runner(monkeypatch, receive).client,
            httpx.AsyncClient(
                transport=transport, base_url="http://testserver", headers=headers
            ) as host,
        ):
            with monkeypatch.context() as intake:
                if delivery == "codex-tool":
                    # A native turn admitted by an older Neutral server can still call its tool.
                    intake.setattr("omnigent.server.zof_speaker.direct_question", lambda *_: None)
                sent = await client.post(
                    f"{base}/events",
                    headers=cookies[actor],
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "stable_id": "d" * 32,
                            "content": [{"type": "input_text", "text": question}],
                        },
                    },
                )
            assert sent.status_code == 202, sent.text
            if delivery == "codex-room-mention":
                assert not forwarded
                result = await client.get(f"{base}/items", headers=cookies[actor])
                [reply] = [row for row in result.json()["data"] if row.get("role") == "assistant"]
                assert reply["model"] == "zof"
                visible = "".join(block["text"] for block in reply["content"])
            elif delivery == "zof-room":
                result = await host.post(
                    f"{base}/zof/answer",
                    headers={"X-Omnigent-Input-Item-Id": sent.json()["item_id"]},
                    json={"actor": "admin", "context": "do not send"},
                )
                texts = [
                    json.loads(line[6:])
                    for line in result.text.splitlines()
                    if line.startswith("data: ")
                ]
                visible = "".join(
                    e["delta"] for e in texts if e["type"] == "response.output_text.delta"
                )
            else:
                turn = next(f for f in reversed(forwarded) if f.get("type") == "message")
                attempt = turn["delivery_attempt_id"]
                await _mirror_native_zof_turn(
                    host, sid, harness, question, turn_id="workspace-turn", client_id=attempt
                )
                grant = {
                    "X-Omnigent-Input-Item-Id": sent.json()["pending_id"],
                    "X-Omnigent-Zof-Delivery-Attempt": attempt,
                }
                rpc = _jsonrpc(
                    "tools/call",
                    params={
                        "name": "ask_zof",
                        "arguments": {
                            "request": "invented model question",
                            "files": ["do-not-send"],
                        },
                    },
                )
                from omnigent.policies.types import PolicyResult
                from omnigent.spec.types import Phase, PolicyAction
                from tests.server.routes.test_sessions_mcp_proxy_policy_retry import (
                    _FixedPolicyEngine,
                )

                class DenyResult(_FixedPolicyEngine):
                    async def evaluate(self, ctx, *, read_only=False):
                        if ctx.phase == Phase.TOOL_RESULT and ctx.tool_name == "ask_zof":
                            return self.result
                        return PolicyResult(action=PolicyAction.ALLOW)

                with monkeypatch.context() as policy:
                    engine = DenyResult(
                        PolicyResult(action=PolicyAction.DENY, reason="Fixture output denied")
                    )
                    policy.setattr(
                        "omnigent.server.routes.sessions._build_policy_engine_from_spec",
                        lambda *args: engine,
                    )
                    withheld = await host.post(f"{base}/mcp", json=rpc, headers=grant)
                    assert "View private workspace answer" not in withheld.text
                    assert not any(
                        m.type == "resource_event"
                        and m.data.resource_type == "zof_workspace_answer"
                        for m in store.list_items(sid).data
                    )
                    assert private not in withheld.text
                history_reads = 0
                result = await host.post(f"{base}/mcp", json=rpc, headers=grant)
                visible = result.json()["result"]["content"][0]["text"]
            assert result.status_code == 200
            assert all(
                value not in result.text
                for value in (
                    private,
                    bearer,
                    company,
                    "owned_thread",
                    "msg_2",
                    *titles,
                    returned_title,
                )
            )
            found = re.search(
                r"\[View private workspace answer\]\((/v1/sessions/[^)/]+"
                r"/zof/workspace-answers/([A-Za-z0-9_-]+))\)",
                visible,
            )
            assert found, visible
            path, ref = found.groups()
            if harness == "codex-native":
                markers = [
                    m
                    for m in store.list_items(sid).data
                    if m.type == "resource_event"
                    and m.data.resource_type == "zof_workspace_answer"
                ]
                assert len(markers) == 1 and markers[0].data.resource == {"ref": ref}
                assert (
                    markers[0].id
                    and markers[0].response_id
                    and private not in str(markers[0].to_api_dict())
                )
            assert history_reads == 1
            ok = await client.get(path, headers=cookies[actor])
            expected = private + "\n\nSources\n- " + "\n- ".join(titles)
            assert ok.json() == {
                "answer": expected + "\n\nSaved tests returned by Console\n- " + returned_title
            }
            assert "no-store" in ok.headers["cache-control"]
            assert history_reads == 2
            other = store.fork_conversation(sid).id
            copied = store.list_items(other).data
            assert any(m.type == "message" and m.created_by == actor for m in copied)
            if harness == "codex-native":
                assert any(
                    m.type == "resource_event" and m.data.resource == {"ref": ref} for m in copied
                )
            app.state.permission_store.grant(actor, other, LEVEL_EDIT)
            for url, session in [
                (path, cookies["admin"]),
                (path, headers),
                (path.replace(sid, other), cookies[actor]),
                (path[:-3] + "ABC", cookies[actor]),
            ]:
                refused = await client.get(url, headers=session)
                assert (
                    refused.status_code == 404
                    and private not in refused.text
                    and "no-store" in refused.headers["cache-control"]
                )
            assert history_reads == 2

            def revoke_room():
                app.state.permission_store.revoke(actor, sid)

            revocation = revoke_room
            refused = await client.get(path, headers=cookies[actor])
            assert (
                refused.status_code == 404 and private not in refused.text and history_reads == 3
            )
            revocation = None
            app.state.permission_store.grant(actor, sid, LEVEL_EDIT)
            company = "different-company"
            assert (await client.get(path, headers=cookies[actor])).status_code == 404
            company = spec["company_id"]
            await link.replace(actor, await link.get(actor), **spec)
            assert (await client.get(path, headers=cookies[actor])).status_code == 404
            assert history_reads == 3
