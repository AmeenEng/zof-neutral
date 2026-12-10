"""Delivery and authorship of an addressed Zof turn inside a signed-in Codex room."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from omnigent.entities.conversation import ConversationItem
from omnigent.harnesses.codex_native.forwarder import _post_agent_message, _post_status
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_READ
from omnigent.zof.copilot_client import ADVISORY_NOTICE
from tests.server.helpers import install_recording_runner
from tests.server.integration.test_mcp_proxy import (
    _mirror_native_zof_turn,
    _shared_advisory_room,
)
from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app


def message(text, stable_id=None):
    return {
        "type": "message",
        "data": {
            "role": "user",
            "stable_id": stable_id or uuid4().hex,
            "content": [{"type": "input_text", "text": text}],
        },
    }


async def test_codex_room_persists_zof_as_independent_speaker(accounts_app, db_uri, monkeypatch):
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture-tenant")
    app = accounts_app.app
    transport = httpx.ASGITransport(app=app)
    editor, reader = "editor@example.test", "reader@example.test"
    prior = "I changed the checkout receipt."
    stored_details = "Ledger detail available only from the protected receipt."
    question = "@Zof, how would you test that retry?"
    answer = "Count the bank ledger entries for the same order after retry."
    native_inputs = []

    async def on_native(request):
        body = json.loads(request.content) if request.content else {}
        if body.get("type") == "message":
            native_inputs.append(body)
        return httpx.Response(202, json={"queued": True})

    copilot = AsyncMock(return_value=answer)
    monkeypatch.setattr("omnigent.server.zof_speaker.chat_sync", copilot)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        sid, cookies, runner_headers = await _shared_advisory_room(
            client, db_uri, "codex-native", [editor, reader]
        )
        base = f"/v1/sessions/{sid}"
        app.state.permission_store.grant(reader, sid, LEVEL_READ)
        runner_id = token_bound_runner_id(runner_headers[RUNNER_TUNNEL_TOKEN_HEADER])
        monkeypatch.setattr(app.state, "tunnel_registry", {runner_id: object()})
        async with (
            install_recording_runner(monkeypatch, on_native).client,
            httpx.AsyncClient(
                transport=transport, base_url="http://testserver", headers=runner_headers
            ) as host,
        ):
            ordinary = "Describe the checkout change."
            sent = await client.post(
                f"{base}/events", headers=cookies[editor], json=message(ordinary)
            )
            sent.raise_for_status()
            assert len(native_inputs) == 1
            response_id = await _mirror_native_zof_turn(
                host,
                sid,
                "codex-native",
                ordinary,
                turn_id="codex-turn",
                client_id=native_inputs[0]["delivery_attempt_id"],
            )
            assert await _post_agent_message(
                host,
                sid,
                {"threadId": "fixture-thread", "turnId": "codex-turn"},
                {
                    "id": "checkout-reply",
                    "text": prior + " " + stored_details,
                    "phase": "final_answer",
                },
            )
            assert await _post_status(host, sid, "idle", response_id=response_id)
            # A receipt can expose less text to the room than it retains in storage.
            to_api_dict = ConversationItem.to_api_dict

            def room_view(item):
                view = to_api_dict(item)
                if view.get("role") == "assistant" and view["response_id"] == response_id:
                    view["content"] = [{"type": "output_text", "text": prior}]
                return view

            monkeypatch.setattr(ConversationItem, "to_api_dict", room_view)
            event = message(question)
            denied = await client.post(f"{base}/events", headers=cookies[reader], json=event)
            assert denied.status_code in {403, 404}
            copilot.assert_not_awaited()

            sent, retry = await asyncio.gather(
                client.post(f"{base}/events", headers=cookies[editor], json=event),
                client.post(f"{base}/events", headers=cookies[editor], json=event),
            )
            for response in (sent, retry):
                assert response.status_code == 202, response.text
                assert response.json()["item_id"] == event["data"]["stable_id"]
            collision = await client.post(
                f"{base}/events",
                headers=cookies[editor],
                json=message("@Zof, a different question", event["data"]["stable_id"]),
            )
            assert collision.status_code == 409
            copilot.assert_awaited_once()
            assert len(native_inputs) == 1
            call = copilot.await_args.kwargs
            assert call["actor_id"] == editor and call["conversation_id"] == f"neutral:{sid}"
            assert prior in call["message"] and "how would you test that retry?" in call["message"]
            assert stored_details not in call["message"]

            # Read from a new authenticated client, without the original editor's session state.
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as invited:
                opened = await invited.get(
                    f"{base}/items", params={"order": "asc"}, headers=cookies[reader]
                )
                opened.raise_for_status()
                transcript = [item for item in opened.json()["data"] if item["type"] == "message"]
            assert [m["role"] for m in transcript] == ["user", "assistant", "user", "assistant"]
            assert (
                transcript[1]["model"] == "codex-native-ui"
                and transcript[1]["content"][0]["text"] == prior
            )
            assert (
                transcript[2]["created_by"] == editor
                and transcript[2]["content"][0]["text"] == question
            )
            assert (
                transcript[3]["model"] == "zof" and answer in transcript[3]["content"][0]["text"]
            )
            assert transcript[3]["response_id"].startswith("zof_speaker_")
            assert ADVISORY_NOTICE in transcript[3]["content"][0]["text"]
            assert "created_by" not in transcript[3]

            followup = "What do you think of Zof’s suggestion?"
            sent = await client.post(
                f"{base}/events", headers=cookies[editor], json=message(followup)
            )
            sent.raise_for_status()
            assert len(native_inputs) == 2
            assert native_inputs[-1]["content"] == [{"type": "input_text", "text": followup}]
            copilot.assert_awaited_once()


async def test_retracted_editor_access_withholds_copilot_reply(accounts_app, db_uri, monkeypatch):
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture-tenant")
    app = accounts_app.app
    editor = "editor@example.test"
    answer = "Advice that arrived after editor access ended."
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        sid, cookies, _ = await _shared_advisory_room(client, db_uri, "codex-native", [editor])

        async def revoke_before_reply(*args, **kwargs):
            app.state.permission_store.revoke(editor, sid)
            return answer

        copilot = AsyncMock(side_effect=revoke_before_reply)
        monkeypatch.setattr("omnigent.server.zof_speaker.chat_sync", copilot)
        runner = install_recording_runner(monkeypatch)
        async with runner.client:
            sent = await client.post(
                f"/v1/sessions/{sid}/events",
                headers=cookies[editor],
                json=message("@Zof, what would this test cover?"),
            )
            assert answer not in sent.text
            copilot.assert_awaited_once()
            assert not runner.requests

        opened = await client.get(f"/v1/sessions/{sid}/items", headers=cookies["admin"])
        opened.raise_for_status()
        assert answer not in opened.text


async def test_managed_codex_room_answers_first_address_before_host_connects(
    accounts_app, monkeypatch
):
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.startup_inputs import initial_input_id
    from tests.server.helpers import FakeSandboxLauncher, build_agent_bundle
    from tests.server.integration.test_accounts_auth_e2e import _cookie_header, _login
    from tests.server.test_managed_hosts import _injected_config

    app = accounts_app.app
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture-tenant")
    monkeypatch.setattr(app.state, "startup_inputs", app.state.session_inputs)
    monkeypatch.setattr(app.state, "managed_launches", ManagedLaunchTracker())
    monkeypatch.setattr(app.state, "sandbox_config", _injected_config(FakeSandboxLauncher()))
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._run_managed_launch", AsyncMock()
    )
    answer = "A single accepted charge should appear in the ledger."
    copilot = AsyncMock(return_value=answer)
    monkeypatch.setattr("omnigent.server.zof_speaker.chat_sync", copilot)
    runner = install_recording_runner(monkeypatch)
    async with (
        runner.client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        cookie = _cookie_header(await _login(client, "admin", "admin-pw-12345"))
        question = "@Zof, how would you test a lost bank reply?"
        bundle = build_agent_bundle(
            "first-advisory-test",
            executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        )
        new_room = await client.post(
            "/v1/sessions",
            headers=cookie,
            data={
                "metadata": json.dumps(
                    {"host_type": "managed", "initial_input": message(question)}
                )
            },
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
        assert new_room.status_code == 201, new_room.text
        sid = new_room.json()["session_id"]
        opened = await client.get(f"/v1/sessions/{sid}", headers=cookie)
        opened.raise_for_status()
        snapshot = opened.json()
        assert snapshot["harness"] == "codex-native"
        assert not snapshot.get("runner_id") and not runner.requests
        history = await client.get(
            f"/v1/sessions/{sid}/items", headers=cookie, params={"order": "asc"}
        )
        history.raise_for_status()
        user, reply = [row for row in history.json()["data"] if row["type"] == "message"]
        assert user["id"] == initial_input_id(sid) and user["created_by"] == "admin"
        assert user["content"][0]["text"] == question
        assert reply["model"] == "zof" and answer in reply["content"][0]["text"]
        copilot.assert_awaited_once()
