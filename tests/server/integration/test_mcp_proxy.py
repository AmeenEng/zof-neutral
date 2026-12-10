"""Integration tests for the MCP proxy endpoint ``POST /v1/sessions/{id}/mcp``.

Covers JSON-RPC validation, method routing, and error paths that do
not require a live runner connection.  The MCP endpoint proxies
JSON-RPC requests to the runner's MCP servers; these tests exercise
the validation layer and error handling on the AP server side.

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
which wires a real ``RunnerRouter`` with an empty tunnel registry,
so the endpoint is reachable and runner-dependent methods return the
"no runner bound" application error.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.server.helpers import build_agent_bundle, create_test_session
from tests.server.test_accounts import _build_accounts_app

pytestmark = pytest.mark.asyncio


# ── Helpers ───────────────────────────────────────────────


def _jsonrpc(
    method: str,
    rpc_id: int = 1,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 request envelope.

    :param method: JSON-RPC method name, e.g. ``"tools/list"``.
    :param rpc_id: Request id echoed in the response, e.g. ``1``.
    :param params: Optional method parameters.
    :returns: A dict ready to POST as JSON.
    """
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


async def _post_mcp(
    client: httpx.AsyncClient,
    session_id: str,
    body: Any,
) -> httpx.Response:
    """POST to the MCP proxy endpoint with a JSON body.

    :param client: The test HTTP client.
    :param session_id: Target session id.
    :param body: JSON-serialisable request body.
    :returns: The HTTP response.
    """
    return await client.post(f"/v1/sessions/{session_id}/mcp", json=body)


async def _post_mcp_raw(
    client: httpx.AsyncClient,
    session_id: str,
    raw: str | bytes,
    content_type: str = "application/json",
) -> httpx.Response:
    """POST raw bytes to the MCP proxy endpoint.

    :param client: The test HTTP client.
    :param session_id: Target session id.
    :param raw: Raw body content.
    :param content_type: Content-Type header value.
    :returns: The HTTP response.
    """
    data = raw if isinstance(raw, bytes) else raw.encode()
    return await client.post(
        f"/v1/sessions/{session_id}/mcp",
        content=data,
        headers={"Content-Type": content_type},
    )


# ── Tests: JSON-RPC validation layer ─────────────────────


async def test_mcp_invalid_json_returns_parse_error(
    client: httpx.AsyncClient,
) -> None:
    """Malformed JSON body returns a JSON-RPC parse error (-32700)."""
    session = await create_test_session(client, name="mcp-bad-json")
    resp = await _post_mcp_raw(client, session["id"], "not valid json{{{")
    assert resp.status_code == 200  # JSON-RPC errors travel in the body
    payload = resp.json()
    assert payload["error"]["code"] == -32700
    assert "Parse error" in payload["error"]["message"]


async def test_mcp_non_object_body_returns_invalid_request(
    client: httpx.AsyncClient,
) -> None:
    """A JSON array body returns a JSON-RPC invalid request error (-32600)."""
    session = await create_test_session(client, name="mcp-non-object")
    resp = await _post_mcp(client, session["id"], [1, 2, 3])
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["error"]["code"] == -32600
    assert "expected JSON object" in payload["error"]["message"]


# ── Tests: method dispatch ────────────────────────────────


async def test_mcp_initialize_returns_capabilities(
    client: httpx.AsyncClient,
) -> None:
    """The ``initialize`` method returns protocol version and capabilities."""
    session = await create_test_session(client, name="mcp-init")
    resp = await _post_mcp(client, session["id"], _jsonrpc("initialize"))
    assert resp.status_code == 200
    payload = resp.json()
    assert "result" in payload
    result = payload["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert "tools" in result["capabilities"]
    assert result["serverInfo"]["name"] == "omnigent-mcp-proxy"
    # Echoes the request id.
    assert payload["id"] == 1


async def test_mcp_initialize_echoes_rpc_id(
    client: httpx.AsyncClient,
) -> None:
    """The response echoes the caller's JSON-RPC id."""
    session = await create_test_session(client, name="mcp-init-id")
    resp = await _post_mcp(client, session["id"], _jsonrpc("initialize", rpc_id=99))
    assert resp.status_code == 200
    assert resp.json()["id"] == 99


async def test_mcp_unknown_method_returns_method_not_found(
    client: httpx.AsyncClient,
) -> None:
    """An unknown JSON-RPC method returns -32601 (method not found)."""
    session = await create_test_session(client, name="mcp-unknown")
    resp = await _post_mcp(client, session["id"], _jsonrpc("resources/list", rpc_id=42))
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 42
    assert payload["error"]["code"] == -32601
    assert "Method not found" in payload["error"]["message"]
    assert "resources/list" in payload["error"]["message"]


# ── Tests: tools/list without runner ──────────────────────


async def test_mcp_tools_list_no_runner_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """``tools/list`` with no runner bound returns a -32000 application error."""
    session = await create_test_session(client, name="mcp-list-no-runner")
    resp = await _post_mcp(client, session["id"], _jsonrpc("tools/list", rpc_id=5))
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 5
    assert payload["error"]["code"] == -32000
    assert "No runner bound" in payload["error"]["message"]


# ── Tests: tools/call validation ──────────────────────────


async def test_mcp_tools_call_missing_name_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """``tools/call`` without a ``name`` param returns an application error."""
    session = await create_test_session(client, name="mcp-call-no-name")
    resp = await _post_mcp(
        client,
        session["id"],
        _jsonrpc("tools/call", rpc_id=9, params={}),
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["error"]["code"] == -32000
    assert "Missing tool name" in payload["error"]["message"]


# ── Tests: nonexistent session ────────────────────────────


async def test_mcp_nonexistent_session_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """MCP on a nonexistent session returns an error.

    The session lookup (``_require_access``) runs before the JSON-RPC
    dispatch.  Without a permission store the access check is a no-op,
    so the request reaches the JSON-RPC layer.  ``tools/list`` then
    fails with "No runner bound" because the tunnel registry has no
    binding for the nonexistent session.
    """
    resp = await _post_mcp(
        client,
        "3628cfc9b00f747da23485e2534458a6",
        _jsonrpc("tools/list", rpc_id=10),
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 10
    assert payload["error"]["code"] == -32000
    assert "No runner bound" in payload["error"]["message"]


async def _mirror_native_zof_turn(
    host: httpx.AsyncClient,
    session_id: str,
    harness: str,
    prompt: str,
    *,
    turn_id: str,
    client_id: str | None = None,
) -> str:
    """Mirror the user message through the harness forwarder and return its response id."""
    if harness == "codex-native":
        from omnigent.harnesses.codex_native.forwarder import _post_user_message, _response_id

        params = {"threadId": "fixture-thread", "turnId": turn_id}
        assert await _post_user_message(
            host,
            session_id,
            params,
            {
                "type": "userMessage",
                "id": "fixture-item",
                **({"clientId": client_id} if client_id is not None else {}),
                "content": [{"type": "text", "text": prompt}],
            },
        )
        return _response_id(params)

    from omnigent.harnesses.claude_native.bridge import _transcript_items_from_entry
    from omnigent.harnesses.claude_native.forwarder import _post_external_conversation_item

    _, [item] = _transcript_items_from_entry(
        {"type": "user", "uuid": turn_id, "message": {"role": "user", "content": prompt}},
        line_number=1,
        agent_name="claude",
        current_response_id=None,
    )
    await _post_external_conversation_item(host, session_id=session_id, item=item)
    return item.response_id


@pytest.fixture
def accounts_app(tmp_path, db_uri, monkeypatch):
    """Include the saved-input worker in the accounts-mode application."""
    from functools import partial

    from omnigent.server.app import create_app
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    monkeypatch.setattr(
        "omnigent.server.app.create_app",
        partial(create_app, project_store=SqlAlchemyProjectStore(db_uri)),
    )
    yield from _build_accounts_app(
        tmp_path,
        monkeypatch,
        init_admin_password="admin-pw-12345",
        db_uri=db_uri,
    )


@pytest.mark.parametrize("harness", ["claude-sdk", "claude-native", "codex-native"])
async def test_ask_zof_bound_forward_checks_current_actor_and_edit_on_release(
    accounts_app,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.runner.app import _sdk_zof_item
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
    from omnigent.server.passwords import hash_password
    from omnigent.server.zof_turn import finish_zof_turn
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.zof import ask_zof
    from omnigent.zof.copilot_client import ADVISORY_NOTICE
    from tests.server.helpers import install_recording_runner
    from tests.server.integration.test_sessions_attribution import _bind_runner

    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example.test")
    monkeypatch.setenv("ZOF_TENANT_ID", "example-tenant")
    owner, editor = "admin", "editor@example.test"
    password = "editor-fixture-password"
    SqlAlchemyAccountStore(db_uri).create_user_with_password(editor, hash_password(password))
    cookies = {}
    for actor, pw in ((owner, "admin-pw-12345"), (editor, password)):
        login = accounts_app.post("/auth/login", json={"username": actor, "password": pw})
        login.raise_for_status()
        cookies[actor] = {"cookie": f"ap_session={login.cookies['ap_session']}"}
    host_login = accounts_app.post(
        "/auth/login",
        json={"username": owner, "password": "admin-pw-12345", "issue_refresh": True},
    )
    host_login.raise_for_status()
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        bundle = build_agent_bundle(
            "advisory-test", executor={"type": "omnigent", "config": {"harness": harness}}
        )
        native = harness.endswith("-native")
        metadata: dict[str, Any] = {"title": "Advisory test"}
        if native:
            wrapper = "claude-code-native-ui" if harness == "claude-native" else "codex-native-ui"
            metadata["labels"] = {"omnigent.ui": "terminal", "omnigent.wrapper": wrapper}
        created = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
            headers=cookies[owner],
        )
        created.raise_for_status()
        sid = created.json()["session_id"]
        headers = {
            "Authorization": f"Bearer {host_login.json()['token']}",
            **_bind_runner(db_uri, sid),
        }
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.grant(editor, sid, LEVEL_EDIT)
        turns: list[dict[str, Any]] = []
        acknowledge = True

        async def accept_forwarded(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content) if request.content else {}
            turns.append(body)
            item = _sdk_zof_item(body) if acknowledge else None
            ack_headers = {"X-Omnigent-Zof-Accepted-Input": item} if item else {}
            return httpx.Response(202, json={"queued": True}, headers=ack_headers)

        forwarded = install_recording_runner(monkeypatch, accept_forwarded).client
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
        )
        monkeypatch.setattr(
            accounts_app.app.state,
            "tunnel_registry",
            {token_bound_runner_id(headers[RUNNER_TUNNEL_TOKEN_HEADER]): object()},
        )
        base = f"/v1/sessions/{sid}"
        prompt = "@zof review this"

        async def send(actor: str, text: str = prompt) -> dict[str, str]:
            response = await client.post(
                f"{base}/events",
                headers=cookies[actor],
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                },
            )
            assert response.status_code == 202, response.text
            turn = next(t for t in reversed(turns) if t.get("type") == "message")
            if harness == "claude-native":
                assert "ask_zof_available" not in turn
            else:
                assert turn.get("ask_zof_available") is True, turn
            if native:
                pending = response.json()["pending_id"]
                assert (
                    pending and pending == turn["pending_id"] and "item_id" not in response.json()
                )
                return {
                    "X-Omnigent-Input-Item-Id": pending,
                    "X-Omnigent-Zof-Delivery-Attempt": turn["delivery_attempt_id"],
                }
            assert response.json()["item_id"] == turn["persisted_item_id"]
            return {"X-Omnigent-Input-Item-Id": turn["persisted_item_id"]}

        calls = []
        revoke_on_call = False

        async def copilot(settings, **kwargs):
            calls.append(kwargs)
            if revoke_on_call:
                permissions.grant(editor, sid, LEVEL_READ)
            return "example advice"

        monkeypatch.setattr(ask_zof, "chat_sync", copilot)
        rpc = _jsonrpc(
            "tools/call", params={"name": "ask_zof", "arguments": {"request": "review"}}
        )

        async def call(grant, *, bound=True):
            return await client.post(
                f"{base}/mcp",
                headers={**(headers if bound else cookies[owner]), **grant},
                json=rpc,
            )

        async with (
            forwarded,
            httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers=headers,
            ) as host,
        ):
            if not native:
                acknowledge = False
                old = await send(editor, "An ordinary chat message on an older runner")
                saved = SqlAlchemyConversationStore(db_uri).get_item(
                    sid, old["X-Omnigent-Input-Item-Id"]
                )
                assert (
                    saved
                    and saved.created_by == editor
                    and saved.data.content == turns[-1]["content"]
                )
                assert (await call(old)).status_code == 403 and not calls
                acknowledge = True
            if harness == "codex-native":
                from omnigent.server.routes._sessions.helpers import _persist_native_policy_notice
                from omnigent.stores.conversation_store import STARTUP_LABEL

                store = SqlAlchemyConversationStore(db_uri)
                startup = accounts_app.app.state.session_inputs
                store.set_labels(sid, {STARTUP_LABEL: "pending"})

                async def deliver_after_notice(app, session_id, _conv):
                    [queued] = store.list_pending_inputs(session_id)
                    assert queued.created_by == editor and queued.status == "in_progress"
                    await _persist_native_policy_notice(
                        session_id, store, "Fixture startup notice"
                    )
                    await startup._deliver(app, session_id, queued)

                with monkeypatch.context() as pending:
                    pending.setattr(startup, "deliver_pending", deliver_after_notice)
                    grant = await send(editor)
                store.set_labels(sid, {STARTUP_LABEL: "ready"})
            else:
                grant = await send(editor)
            assert (await call(grant, bound=False)).status_code == 403
            assert (await call({**grant, "X-Omnigent-Input-Item-Id": "1" * 32})).status_code in {
                403,
                404,
            }
            if native:
                assert (await call(grant)).status_code == 403
                terminal_response = await _mirror_native_zof_turn(
                    host,
                    sid,
                    harness,
                    prompt,
                    turn_id="first",
                    client_id=grant["X-Omnigent-Zof-Delivery-Attempt"],
                )
                if harness == "claude-native":
                    assert (await call(grant)).status_code == 403
                    assert not calls
                    return
                # Replacing the pending row keeps its original position ahead of the later notice.
                user, notice = store.list_items(sid).data
                assert user.data.role == "user" and user.created_by == editor
                assert notice.type == "error" and not store.list_pending_inputs(sid)
                assert (
                    await call({**grant, "X-Omnigent-Zof-Delivery-Attempt": "0" * 32})
                ).status_code == 403
            assert not calls
            result = await call(grant)
            assert result.status_code == 200, result.text
            assert result.json()["result"]["content"] == [
                {"type": "text", "text": f"example advice\n\n{ADVISORY_NOTICE}"}
            ]
            assert (
                calls[0]["actor_id"] == editor and calls[0]["conversation_id"] == f"neutral:{sid}"
            )

            if not native:
                queued = await send(owner)
                assert queued != grant and (await call(queued)).status_code == 403
            revoke_on_call = True
            refused = await call(grant)
            assert refused.status_code in {403, 404} and "example advice" not in refused.text
            assert calls[-1]["actor_id"] == editor
            assert (await call(grant)).status_code in {403, 404}
            permissions.grant(editor, sid, LEVEL_EDIT)
            revoke_on_call = False
            restored = await call(grant)
            assert restored.status_code == 200 and "example advice" in restored.text
            if native:
                from omnigent.harnesses.codex_native.forwarder import _post_status

                assert await _post_status(host, sid, "failed", response_id=terminal_response)
            else:
                store = SqlAlchemyConversationStore(db_uri)
                finish_zof_turn(
                    store,
                    sid,
                    grant["X-Omnigent-Input-Item-Id"],
                    runner_id=store.get_conversation(sid).runner_id,
                )
            assert (await call(grant)).status_code == 403
            if native:
                next_grant = await send(owner)
                await _mirror_native_zof_turn(
                    host, sid, harness, "Typed directly in the terminal", turn_id="second"
                )
                assert (await call(next_grant)).status_code == 403
                assert (await call(grant)).status_code == 403
            assert len(calls) == 3
            if native:
                for observed_id in (None, "0" * 32):
                    # Direct terminal input can be byte-identical to a pending web submission.
                    pending = await send(editor)
                    await _mirror_native_zof_turn(
                        host,
                        sid,
                        harness,
                        prompt,
                        turn_id=f"receipt-{observed_id}",
                        client_id=observed_id,
                    )
                    assert (await call(pending)).status_code == 403
                    assert len(calls) == 3
                # A second reservation can queue, but a second mirror needs a proven turn end.
                for boundary in ("no-status", "unbound-status"):
                    first_text = "Review the first document"
                    second_text = "Review the second document"
                    first = await send(editor, first_text)
                    response_id = await _mirror_native_zof_turn(
                        host,
                        sid,
                        harness,
                        first_text,
                        turn_id=f"{boundary}-first",
                        client_id=first["X-Omnigent-Zof-Delivery-Attempt"],
                    )
                    second = await send(owner, second_text)
                    assert (await call(second)).status_code == 403
                    if boundary == "unbound-status":
                        # A valid host account by itself cannot confirm that its runner ended A.
                        edge = await client.post(
                            f"{base}/events",
                            headers={"Authorization": headers["Authorization"]},
                            json={
                                "type": "external_session_status",
                                "data": {
                                    "status": "idle",
                                    "turn_completed": True,
                                    "response_id": response_id,
                                },
                            },
                        )
                        edge.raise_for_status()
                    active = await call(first)
                    assert active.status_code == 200 and "example advice" in active.text
                    assert calls[-1]["actor_id"] == editor
                    await _mirror_native_zof_turn(
                        host,
                        sid,
                        harness,
                        second_text,
                        turn_id=f"{boundary}-second",
                        client_id=second["X-Omnigent-Zof-Delivery-Attempt"],
                    )
                    assert (await call(first)).status_code == 403
                    assert (await call(second)).status_code == 403
            expected_calls = 5 if native else 3
            assert len(calls) == expected_calls
            monkeypatch.delenv("ZOF_COPILOT_URL")
            assert (await call(grant)).json()["error"][
                "message"
            ] == "Zof isn't set up on this server yet."
            response = await client.post(
                f"{base}/events",
                headers=cookies[editor],
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Next turn"}],
                    },
                },
            )
            assert response.status_code == 202
            disabled_turn = next(turn for turn in reversed(turns) if turn.get("type") == "message")
            assert not disabled_turn.get("ask_zof_available")
            assert len(calls) == expected_calls
