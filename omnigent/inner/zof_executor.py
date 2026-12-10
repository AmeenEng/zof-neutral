"""Render an advisory Zof turn. Only the authenticated server binds its transport."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, Protocol

from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    TextChunk,
    ToolSpec,
    TurnComplete,
)
from omnigent.zof.copilot_client import ADVISORY_NOTICE, ZofCopilotError, trim_message


class ChatTransport(Protocol):
    def __call__(self, *, message: str, context: dict[str, Any]) -> AsyncGenerator[str, None]: ...


def thread_context(messages: list[Message], limit: int = 20) -> dict[str, Any]:
    """Return only prior visible text, in chronological order."""
    transcript = []
    for row in reversed(messages[:-1]):
        if len(transcript) >= limit:
            break
        role, text = row.get("role"), row.get("content")
        if role in ("assistant", "user") and isinstance(text, str) and text:
            transcript.append({"role": role, "text": trim_message(text)})
    return {"source": "zof-neutral", "transcript": transcript[::-1]}


class ZofExecutor(Executor):
    def __init__(self, transport: ChatTransport | None = None) -> None:
        self._transport = transport

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return False

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        del tools, system_prompt, config
        try:
            if self._transport is None:
                raise ZofCopilotError("not_configured")
            current = messages[-1] if messages else {}
            text = current.get("content")
            if current.get("role") != "user" or not isinstance(text, str) or not text.strip():
                raise ZofCopilotError("unavailable")
            chunks = []
            async with aclosing(
                self._transport(
                    message=trim_message(text),
                    context=thread_context(messages),
                )
            ) as deltas:
                async for chunk in deltas:
                    chunks.append(chunk)
                    yield TextChunk(chunk)
        except ZofCopilotError as error:
            yield ExecutorError(
                message=error.user_message, retryable=error.kind == "unavailable", code=error.kind
            )
            return
        notice = "\n\n" + ADVISORY_NOTICE
        yield TextChunk(notice)
        yield TurnComplete(response="".join(chunks) + notice)
