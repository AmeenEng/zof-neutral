from __future__ import annotations

from omnigent.inner.executor import ExecutorError, TextChunk, TurnComplete
from omnigent.inner.zof_executor import ZofExecutor, thread_context
from omnigent.zof.copilot_client import ADVISORY_NOTICE, ZofCopilotError


async def collect(executor, messages):
    return [event async for event in executor.run_turn(messages, [], "", None)]


async def test_streaming_uses_bound_identity_and_keeps_history_distinct():
    calls = []

    async def transport(**kwargs):
        calls.append(kwargs)
        yield "Hi"

    executor = ZofExecutor(transport)
    events = await collect(
        executor,
        [
            {"role": "assistant", "content": "Earlier", "session_id": "adapter"},
            {"role": "user", "content": "Now", "actor_id": "spoof"},
        ],
    )
    assert events == [
        TextChunk("Hi"),
        TextChunk("\n\n" + ADVISORY_NOTICE),
        TurnComplete(response="Hi\n\n" + ADVISORY_NOTICE),
    ]
    assert calls == [
        {
            "message": "Now",
            "context": {
                "source": "zof-neutral",
                "transcript": [
                    {"role": "assistant", "text": "Earlier"},
                ],
            },
        }
    ]


async def test_executor_keeps_partial_text_then_errors():
    async def interrupted(**kwargs):
        yield "Par"
        raise ZofCopilotError("unavailable")

    assert await collect(ZofExecutor(interrupted), [{"role": "user", "content": "current"}]) == [
        TextChunk("Par"),
        ExecutorError(
            message=ZofCopilotError("unavailable").user_message, retryable=True, code="unavailable"
        ),
    ]


async def test_unbound_harness_makes_no_request_even_if_host_has_settings(monkeypatch):
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://invalid.example")
    monkeypatch.setenv("ZOF_TENANT_ID", "fixture")
    assert await collect(ZofExecutor(), [{"role": "user", "content": "hello"}]) == [
        ExecutorError(
            message=ZofCopilotError("not_configured").user_message,
            retryable=False,
            code="not_configured",
        ),
    ]


def test_thread_context_includes_only_the_last_twenty_visible_messages():
    rows = [{"role": "user", "content": str(i)} for i in range(25)]
    assert thread_context(rows) == {
        "source": "zof-neutral",
        "transcript": [{"role": "user", "text": str(i)} for i in range(4, 24)],
    }
    assert thread_context(rows, limit=0)["transcript"] == []
