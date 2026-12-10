"""The credential-owning server exchanges only fixed Console API messages."""

import json

import httpx
import pytest

from omnigent.server.zof_workspace import ConsoleTurns, WorkspaceUnavailable

QUESTION = "Which runs failed in my workspace?"
PRIVATE = "Only the original editor may see this answer."
CONVERSATION = "conv_1"


def event_stream(events):
    return "".join(
        f"id: {i}\ndata: {json.dumps({'v': 1, 'runId': 'r1', **e})}\n\n"
        for i, e in enumerate(events)
    )


@pytest.mark.parametrize(
    "fault",
    ["", "wrong_start", "missing_done", "denied", "different_answer", "ambiguous", "oversized"],
)
async def test_console_turn_checks_exact_saved_pair_and_keeps_answer_private(fault):
    calls = []
    history = [
        {"id": "msg_q", "role": "user", "text": QUESTION},
        {"id": "msg_a", "role": "assistant", "text": PRIVATE, "status": "complete"},
    ]

    def respond(req):
        assert req.headers["authorization"] == "Bearer fixture-only"
        assert not ({"cookie", "x-zof-actor-id", "x-zof-tenant-id"} & req.headers.keys())
        calls.append(req.url.path)
        if req.url.path == "/api/copilot/conversations":
            assert set(json.loads(req.content)) == {"title"}
            return httpx.Response(200, json={"id": CONVERSATION})
        if req.url.path == "/api/copilot/chat":
            assert json.loads(req.content) == {
                "conversationId": CONVERSATION,
                "message": QUESTION,
                "stream": True,
            }
            events = [
                {
                    "type": "start",
                    "conversationId": "other" if fault == "wrong_start" else CONVERSATION,
                    "messageId": "stream_msg",
                },
                {"type": "token", "text": "private thought", "kind": "thinking"},
                {"type": "final", "text": PRIVATE, "status": "complete"},
                {"type": "done", "reason": "complete"},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=event_stream(events[:-1] if fault == "missing_done" else events),
            )
        assert req.url.path == "/api/copilot/conversations/conv_1/messages"
        if fault == "denied":
            return httpx.Response(404)
        if len(history) > 2 and "before" not in req.url.params:
            return httpx.Response(200, json={"messages": history[2:], "nextCursor": "older_1"})
        rows = history[:2]
        if fault == "different_answer":
            rows[1] = {**rows[1], "text": "different text"}
        if fault == "ambiguous":
            rows += history
        if fault == "oversized":
            return httpx.Response(
                200,
                headers={"content-type": "application/json", "content-length": "2097152"},
                text="{}",
            )
        return httpx.Response(200, json={"messages": rows, "nextCursor": None})

    async def recheck():
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        turns = ConsoleTurns(client, "https://console.example.test", "fixture-only")
        if fault:
            with pytest.raises(WorkspaceUnavailable):
                await turns.ask(QUESTION, recheck)
        else:
            assert await turns.ask(QUESTION, recheck) == (CONVERSATION, "msg_a")
            history.append(
                {
                    "role": "assistant",
                    "id": "later",
                    "text": "new unrelated text",
                    "status": "complete",
                }
            )
            assert await turns.read(CONVERSATION, "msg_a") == PRIVATE
            assert calls.count("/api/copilot/conversations") == 1


@pytest.mark.parametrize("configured", [False, True])
async def test_unlinked_workspace_request_needs_connection_but_generic_chat_remains_available(
    monkeypatch, configured
):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI, Request

    from omnigent.server.zof_console_connection import ZofConsoleConnectionError
    from omnigent.server.zof_workspace_answers import CONNECT, workspace_turn

    app = FastAPI()
    lookup = AsyncMock(side_effect=ZofConsoleConnectionError("not_linked"))
    monkeypatch.setattr("omnigent.server.zof_workspace_answers.resolve_zof_console_grant", lookup)
    app.state.zof_console_connection = object() if configured else None
    request = Request({"type": "http", "app": app, "headers": []})
    expected_workspace = (
        CONNECT
        if configured
        else (
            "Workspace questions are unavailable on this server. "
            "Ask your Neutral administrator to enable the Zof Console connection."
        )
    )
    for question, expected in [
        (QUESTION, expected_workspace),
        ("How many days are in a week?", None),
    ]:
        reply = await workspace_turn(
            request, None, "room", "actor", "source", question, AsyncMock()
        )
        assert (reply.text if reply else None) == expected
    assert lookup.await_count == (2 if configured else 0)


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"citations": [1], "sources": [{"n": 1, "hidden": True, "title": "Redacted title"}]},
        {"sources": [{"n": 1, "title": "Uncited title"}], "citations": [True, "1", 0, {}]},
        {
            "citations": [1, 2, 3, 4, 5, 6],
            "sources": [
                {"n": 1, "title": "https://example.test/private"},
                {"n": 2, "title": "<b>HTML</b>"},
                {"n": 3, "title": "two\nlines"},
                {"n": 4, "title": "one interpretation"},
                {"n": 4, "title": "another"},
                {"n": 5, "title": 123},
                {"n": 6, "url": "/private-only"},
            ],
        },
    ],
)
async def test_private_read_leaves_prose_exact_without_usable_citations(metadata):
    prose = "  A saved answer.\n\n"
    row = {"id": "reply", "role": "assistant", "text": prose, "status": "complete", **metadata}
    calls = []

    def history(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"messages": [row], "nextCursor": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(history)) as client:
        turn = ConsoleTurns(client, "https://console.example.test", "fixture-only")
        assert await turn.read(CONVERSATION, "reply") == prose
    assert calls == [("GET", "/api/copilot/conversations/conv_1/messages")]


@pytest.mark.parametrize("is_list_question", [True, False])
async def test_private_read_separates_saved_test_results_from_numeric_citations(is_list_question):
    first, second = "c" + "a" * 24, "c" + "b" * 24
    marker = "a0000000-1000-4000-8000-000000000001"
    prose = f"Your checkout and invoice tests include {marker}."
    question = (
        "What are the exact names of the saved tests in my workspace?"
        if is_list_question
        else f"Explain this example from the saved tests guide: {marker}"
    )
    titles = ["Test Saved Checkout " + marker, "Test Saved Invoice Export"]
    sources = [
        {"n": 7, "title": titles[1], "url": "/tests?test=" + second},
        {"n": 6, "title": titles[0], "url": "/run/new?save=1&test_id=" + first},
        {"n": 1, "title": "Help reference", "url": "/docs/saved-tests"},
        {"n": 2, "title": "Unrelated " + marker, "url": "/docs/other"},
        {"n": 3, "title": "Offsite", "url": "https://example.test/tests?test=" + first},
        {"n": 4, "title": "Extra parameter", "url": "/tests?test=" + first + "&mode=other"},
        {"n": 5, "hidden": True, "title": "Revoked", "url": "/tests?test=" + first},
    ]
    row = {
        "role": "assistant",
        "id": "recorded",
        "text": prose,
        "status": "complete",
        "citations": [],
        "sources": sources,
    }
    calls = []

    def history(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"messages": [row], "nextCursor": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(history)) as client:
        turn = ConsoleTurns(client, "https://console.example.test", "fixture-only")
        expected = prose + (
            "\n\nSaved tests returned by Console\n- " + "\n- ".join(titles)
            if is_list_question
            else ""
        )
        assert await turn.read(CONVERSATION, "recorded", question=question) == expected
        row["citations"] = [6, 1]
        expected = prose + "\n\nSources\n- Help reference\n- " + titles[0]
        if is_list_question:
            expected += "\n\nSaved tests returned by Console\n- " + titles[1]
        assert await turn.read(CONVERSATION, "recorded", question=question) == expected
    assert calls == [("GET", "/api/copilot/conversations/conv_1/messages")] * 2
