"""Direct Zof harness on the credential-owning server, reachable by the bound runner."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, Request, Response

from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.zof_harness import ZofHarness
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._sessions.helpers import _resolve_harness
from omnigent.server.zof_turn import require_zof_turn_actor
from omnigent.server.zof_workspace_answers import GENERIC_NOTICE, saved_text, workspace_turn
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.zof.copilot_client import ZofCopilotError, load_settings, stream_chat
from omnigent.zof.history import message_with_history


def _visible_inputs(
    store: ConversationStore, session_id: str, item_id: str
) -> list[dict[str, Any]]:
    current = store.get_item(session_id, item_id)
    if current is None:
        raise OmnigentError("Zof input is unavailable", code=ErrorCode.FORBIDDEN)
    previous = store.list_items(session_id, after=item_id, order="desc", type="message", limit=20)
    inputs: list[dict[str, Any]] = []
    for item in [*reversed(previous.data), current]:
        data = item.data
        if not isinstance(data, MessageData) or data.is_meta:
            continue
        blocks = [
            {"type": block["type"], "text": block["text"]}
            for block in item.to_api_dict()["content"]
            if block.get("type") in ("text", "input_text", "output_text")
            and isinstance(block.get("text"), str)
        ]
        inputs.append({"type": "message", "role": data.role, "content": blocks})
    # The adapter skips empty messages. Never let an attachment-only turn reuse earlier text.
    if not inputs or not any(block["text"].strip() for block in inputs[-1]["content"]):
        raise OmnigentError("Zof needs a text message", code=ErrorCode.INVALID_INPUT)
    return inputs


def register_direct_zof_route(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
    auth_provider: AuthProvider | None = None,
) -> None:
    @router.post("/sessions/{session_id}/zof/answer", include_in_schema=False)
    async def direct_answer(session_id: str, request: Request) -> Response:
        item_id = request.headers.get("X-Omnigent-Input-Item-Id", "")

        async def authorized_actor() -> str:
            return await require_zof_turn_actor(
                request,
                session_id,
                item_id,
                conversation_store=conversation_store,
                permission_store=permission_store,
            )

        actor = await authorized_actor()
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
        )
        if harness != "zof":
            raise OmnigentError("No authorized Zof chat", code=ErrorCode.FORBIDDEN)
        inputs = await asyncio.to_thread(_visible_inputs, conversation_store, session_id, item_id)
        source = await asyncio.to_thread(conversation_store.get_item, session_id, item_id)
        question = saved_text(source, actor)

        async def send(*, message: str, context: dict[str, Any]) -> AsyncGenerator[str, None]:
            settings = load_settings()
            if settings is None:
                raise ZofCopilotError("not_configured")

            async def recheck() -> None:
                try:
                    if await authorized_actor() == actor:
                        return
                except OmnigentError:
                    pass
                raise ZofCopilotError("unavailable")

            await recheck()
            if question is not None:
                reply = await workspace_turn(
                    request, auth_provider, session_id, actor, item_id, question, recheck
                )
                await recheck()
                if reply is not None:
                    yield reply.text
                    return
            async with aclosing(
                stream_chat(
                    settings,
                    conversation_id=f"neutral:{session_id}",
                    actor_id=actor,
                    message=message_with_history(message, context["transcript"]),
                    context={"source": "zof-neutral"},
                )
            ) as deltas:
                # Flush the first token immediately. Coalesce subsequent tokens so a
                # fast answer doesn't spend one database round trip per token.
                pending: list[str] = []
                size = 0
                loop = asyncio.get_running_loop()
                next_flush = 0.0
                try:
                    async for delta in deltas:
                        if not delta:
                            continue
                        pending.append(delta)
                        size += len(delta)
                        if size >= 256 or loop.time() >= next_flush:
                            chunk = "".join(pending)
                            pending.clear()
                            await recheck()
                            yield chunk
                            size = 0
                            next_flush = loop.time() + 0.075
                except ZofCopilotError:
                    if pending:
                        await recheck()
                        yield "".join(pending)
                    raise
                if pending:
                    await recheck()
                    yield "".join(pending)
            await recheck()
            yield "\n\n" + GENERIC_NOTICE

        return await ZofHarness(send).answer(session_id, inputs)
