"""The registered runner relays a direct Zof turn over its authenticated server connection."""

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from omnigent.harness_plugins import harness_modules
from omnigent.inner.zof_harness import ZofHarness
from omnigent.runner import create_runner_app
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime.harnesses._runner import _load_harness_app
from omnigent.spec import load
from omnigent.zof.copilot_client import ADVISORY_NOTICE
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _spec_resolver_returning,
)


@pytest.mark.asyncio
async def test_registered_runner_relays_only_the_saved_zof_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    room, item = "conv_zof_direct", "item_persisted"
    neutral = FastAPI()
    answer_path = f"/v1/sessions/{room}/zof/answer"
    received: list[str] = []
    service_inputs: list[str] = []
    cancel_entered = asyncio.Event()
    blocked = asyncio.Event()
    release = asyncio.Event()
    queued_finished = asyncio.Event()
    buffered_inputs = []

    async def service(*, message: str, context: dict[str, Any]) -> AsyncGenerator[str, None]:
        assert context["transcript"] == []
        service_inputs.append(message)
        yield "Answer to " + message

    @neutral.post(answer_path)
    async def answer(request: Request) -> Response:
        if request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) != "fixture-runner-binding":
            return Response(status_code=403)
        assert not any(key.startswith("x-zof-") for key in request.headers)
        input_id = request.headers.get("X-Omnigent-Input-Item-Id")
        if input_id == "item_rejected":
            return Response(status_code=503)
        if input_id == "item_cancelled":
            cancel_entered.set()
            await asyncio.Event().wait()
        if input_id == "item_overflow":
            event = {
                "type": "response.failed",
                "error": {"message": "context window 16000 > 8000"},
            }
            return Response(
                content=f"data: {json.dumps(event)}\n\n", media_type="text/event-stream"
            )
        if input_id and input_id.startswith("item_buffer"):
            buffered_inputs.append(input_id)
            if input_id == "item_buffer0":
                blocked.set()
                await release.wait()
            if input_id == "item_buffer2":
                queued_finished.set()
            return Response(status_code=503)
        assert input_id == item
        assert await request.body() == b""
        received.append(str(request.url))
        return await ZofHarness(service).answer(
            room,
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "saved text"}],
                },
            ],
        )

    @neutral.get(f"/v1/sessions/{room}/items")
    async def stored_history() -> dict[str, Any]:
        return {
            "data": [
                {
                    "id": "old",
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "host-side prior text"}],
                }
            ]
        }

    monkeypatch.delenv("ZOF_COPILOT_URL", raising=False)
    monkeypatch.delenv("ZOF_COPILOT_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("ZOF_TENANT_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HARNESS_AUTH_TOKEN", raising=False)
    spec = load(Path(__file__).resolve().parents[2] / "deploy/azure/agents/zof")
    host_app = _load_harness_app("zof", harness_modules()["zof"], room)
    turns = []
    async with (
        _runner_client(host_app) as local_harness,
        httpx.AsyncClient(
            base_url="https://neutral.example",
            transport=httpx.ASGITransport(app=neutral),
            headers={RUNNER_TUNNEL_TOKEN_HEADER: "fixture-runner-binding"},
        ) as server_client,
    ):
        manager = _FakeProcessManager(local_harness)  # type: ignore[arg-type]
        runner = create_runner_app(
            process_manager=manager,  # type: ignore[arg-type]
            spec_resolver=await _spec_resolver_returning(spec),
            server_client=server_client,
        )
        async with _runner_client(runner) as client:

            async def send(current_id, flags):
                return await client.post(
                    f"/v1/sessions/{room}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": "ag_zof",
                        "content": [{"type": "input_text", "text": "host-side replacement"}],
                        "persisted_item_id": current_id,
                        **flags,
                    },
                )

            for current_id, flags in [
                ("item_rejected", {"ask_zof_available": True}),
                ("item_overflow", {"ask_zof_available": True}),
                ("item_cancelled", {"ask_zof_available": True}),
                ("item_prestart_cancelled", {"ask_zof_available": True}),
                (item, {"ask_zof_available": True}),
                ("item_off", {}),
            ]:
                response = await send(current_id, flags)
                assert response.status_code == 202, response.text
                assert response.headers.get("X-Omnigent-Zof-Accepted-Input") == (
                    current_id if flags else None
                )
                if task := runner.state.active_turns.get(room):
                    if current_id in {"item_cancelled", "item_prestart_cancelled"}:
                        if current_id == "item_cancelled":
                            await asyncio.wait_for(cancel_entered.wait(), timeout=5)
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                        assert room not in runner.state.active_turns
                    else:
                        await asyncio.wait_for(task, timeout=5)
                turns.append(
                    _drain_session_event_queue(runner.state.session_event_queues.get(room))
                )
            for i in range(3):
                receipt = await send(f"item_buffer{i}", {"ask_zof_available": True})
                assert receipt.headers["X-Omnigent-Zof-Accepted-Input"] == f"item_buffer{i}"
                if i == 0:
                    await asyncio.wait_for(blocked.wait(), timeout=5)
                else:
                    assert receipt.json()["status"] == "buffered"
            release.set()
            await asyncio.wait_for(queued_finished.wait(), timeout=5)
            if task := runner.state.active_turns.get(room):
                await asyncio.wait_for(task, timeout=5)
            buffered_events = _drain_session_event_queue(
                runner.state.session_event_queues.get(room)
            )

    assert received == ["https://neutral.example" + answer_path]
    assert service_inputs == ["saved text"]
    rejected, overflow, cancelled, prestart, events, disabled = turns
    assert [e.get("zof_finished_item") for e in prestart if e["type"] == "input.zof_finished"] == [
        "item_prestart_cancelled"
    ]
    assert buffered_inputs == ["item_buffer0", "item_buffer1", "item_buffer2"]
    assert [
        e["zof_finished_item"] for e in buffered_events if "zof_finished_item" in e
    ] == buffered_inputs
    [overflow_failed] = [e for e in overflow if e["type"] == "response.failed"]
    assert overflow_failed["response"]["error"]["code"] == "context_length_exceeded"
    assert overflow_failed["zof_finished_item"] == "item_overflow"
    assert [e["zof_finished_item"] for e in cancelled if "zof_finished_item" in e] == [
        "item_cancelled"
    ]
    assert [
        event.get("zof_finished_item") for event in rejected if event["type"] == "response.failed"
    ] == ["item_rejected"]
    assert [
        event["delta"] for event in events if event["type"] == "response.output_text.delta"
    ] == [
        "Answer to saved text",
        "\n\n" + ADVISORY_NOTICE,
    ]
    assert [
        event["zof_finished_item"] for event in events if event["type"] == "response.completed"
    ] == [item]
    assert all(event["type"] != "response.failed" for event in events)
    [failure] = [
        event["response"]["error"] for event in disabled if event["type"] == "response.failed"
    ]
    assert failure["message"] == "Zof isn't set up on this server yet."
    assert not any(
        event["type"] in {"response.completed", "response.output_text.delta"} for event in disabled
    )
