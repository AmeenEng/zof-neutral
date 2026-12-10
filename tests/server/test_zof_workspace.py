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


async def test_unlinked_workspace_request_needs_connection_but_generic_chat_remains_available():
    from unittest.mock import AsyncMock

    from fastapi import FastAPI, Request

    from omnigent.server.zof_workspace_answers import CONNECT, workspace_turn

    request = Request({"type": "http", "app": FastAPI(), "headers": []})
    for question, expected in [(QUESTION, CONNECT), ("How many days are in a week?", None)]:
        reply = await workspace_turn(
            request, None, "room", "actor", "source", question, AsyncMock()
        )
        assert (reply.text if reply else None) == expected
