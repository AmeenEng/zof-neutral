"""Serve a human's addressed advisory turn in their current coding room."""

import asyncio
import hashlib
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

from fastapi import Request

from omnigent.db.account_authority import account_generation
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.runtime import pending_inputs
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._sessions.helpers import (
    _build_actor,
    _build_new_item,
    _evaluate_output_policy,
    _publish_external_assistant_message,
    _publish_external_conversation_item,
    _publish_input_consumed,
    _stable_id_reuse_is_exact_retry,
    _web_send_stable_id,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import StartupInputContext
from omnigent.server.zof_workspace_answers import (
    ADDRESS,
    GENERIC_NOTICE,
    NO_ACCESS,
    reference_is_current,
    workspace_reference_item,
    workspace_turn,
)
from omnigent.session_level_cap import ZOF_SPEAKER_CLAIM
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID, ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.zof import DIRECT_RESPONSE_PREFIX
from omnigent.zof.copilot_client import ADVISORY_NOTICE, ZofCopilotError, chat_sync, load_settings
from omnigent.zof.history import message_with_history

# Locally concurrent sends queue in order. The durable claim fences other replicas.
_room_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    weakref.WeakValueDictionary
)


@asynccontextmanager
async def _room_turn(store: ConversationStore, room: str) -> AsyncIterator[None]:
    lock = _room_locks.setdefault(room, asyncio.Lock())
    async with lock:
        labels = await asyncio.to_thread(store.get_labels, room, (ZOF_SPEAKER_CLAIM,))
        previous = labels.get(ZOF_SPEAKER_CLAIM)
        now = int(time.time())
        expiry = previous.partition(":")[0] if previous else ""
        if expiry.isascii() and expiry.isdigit() and len(expiry) <= 12 and int(expiry) > now:
            raise OmnigentError("A Zof reply is in progress in this room", code=ErrorCode.CONFLICT)
        claim = f"{now + 300}:{uuid4().hex}"
        try:
            if not await to_thread_joined(
                store.replace_label_if, room, ZOF_SPEAKER_CLAIM, expected=previous, value=claim
            ):
                raise OmnigentError(
                    "A Zof reply is in progress in this room", code=ErrorCode.CONFLICT
                )
            # Leave time for the database write and cleanup before another replica
            # can recover a crashed request. A personal Console turn can take 120s.
            async with asyncio.timeout(240):
                yield
        except TimeoutError as exc:
            raise OmnigentError(
                "Zof could not finish this reply in time. Send the message again.",
                code=ErrorCode.CONFLICT,
            ) from exc
        finally:
            await to_thread_joined(
                store.replace_label_if, room, ZOF_SPEAKER_CLAIM, expected=claim, value=None
            )


def direct_question(event: SessionEventInput, harness: str | None) -> str | None:
    if not harness or harness == "zof":
        return None
    if event.type != "message" or event.data.get("role") != "user" or event.data.get("is_meta"):
        return None
    blocks = event.data.get("content")
    if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict):
        return None
    text = blocks[0].get("text")
    if blocks[0].get("type") != "input_text" or not isinstance(text, str):
        return None
    match = ADDRESS.match(text)
    if not match:
        return None
    question = text[match.end() :].lstrip(" ,:!?").strip()
    # Posted checks and workspace-diff requests have separate evidence and host paths.
    command = " ".join(question.partition("\n")[0].casefold().rstrip(".!?").split())
    if not command or command in {"check this", "review this", "review this diff"}:
        return None
    return text


def _room_transcript(store: ConversationStore, room: str, source: str) -> list[dict[str, str]]:
    rows = store.list_items(room, order="desc", type="message", limit=20).data
    messages = []
    for item in reversed(rows):
        data = item.data
        if (
            item.id == source
            or item.response_id == PENDING_INPUT_RESPONSE_ID
            or not isinstance(data, MessageData)
            or data.is_meta
        ):
            continue
        # Serialize through the same projection as GET /items; a saved verification
        # may contain receipt details the room renders only as a link.
        content = item.to_api_dict().get("content", [])
        text = "\n".join(
            block["text"]
            for block in content
            if block.get("type") in {"text", "input_text", "output_text"}
            and isinstance(block.get("text"), str)
        )
        if text and "/zof/workspace-answers/" not in text:
            messages.append({"role": data.role, "text": text})
    return messages


async def answer_as_zof(
    request: Request | StartupInputContext,
    event: SessionEventInput,
    question: str,
    actor: str,
    conv: Conversation,
    store: ConversationStore,
    permissions: PermissionStore | None,
    auth: AuthProvider | None,
    agents: AgentStore | None,
) -> dict[str, bool | str]:
    room = conv.id
    source = _web_send_stable_id(event) or uuid4().hex
    response = DIRECT_RESPONSE_PREFIX + source
    user = _build_new_item(event, response, created_by=actor).model_copy(
        update={"stable_id": source}
    )
    ack: dict[str, bool | str] = {"queued": False, "item_id": source, "answered_by": "zof"}
    generation = account_generation(actor)

    def allowed() -> bool:
        current = store.get_conversation(room, label_keys=())
        account = permissions.get_user(actor) if permissions else None
        return bool(
            permissions
            and account
            and account.account_generation == generation
            and current
            and not current.archived
            and check_session_access(
                actor, room, LEVEL_EDIT, permissions, store, conversation=current
            )
        )

    async def recheck() -> None:
        if not await asyncio.to_thread(allowed):
            raise OmnigentError("This Zof turn is no longer authorized", code=ErrorCode.FORBIDDEN)

    async with _room_turn(store, room):
        await recheck()
        previous = await asyncio.to_thread(store.get_item, room, source)
        deferred = isinstance(request, StartupInputContext)
        if previous is not None and not (
            deferred and previous.response_id == PENDING_INPUT_RESPONSE_ID
        ):
            if previous.response_id == response and _stable_id_reuse_is_exact_retry(
                previous, user
            ):
                return ack
            raise OmnigentError(
                "This message ID already belongs to a different turn", code=ErrorCode.CONFLICT
            )

        # Workspace lookup consumes only the server-verified actor and returns a
        # sender-bound reference. Raw personal answers never enter the shared transcript.
        workspace = await workspace_turn(
            cast(Request, request), auth, room, actor, source, question, recheck
        )
        if workspace is None:
            try:
                settings = load_settings()
                if settings is None:
                    raise ZofCopilotError("not_configured")
                transcript = await asyncio.to_thread(_room_transcript, store, room, source)
                await recheck()
                result = await chat_sync(
                    settings,
                    conversation_id=f"neutral:{room}",
                    actor_id=actor,
                    message=message_with_history(question, transcript),
                    context={"source": "zof-neutral", "via": "direct_mention"},
                )
                if not result.strip():
                    raise ZofCopilotError("unavailable")
                answer = f"{result}\n\n{GENERIC_NOTICE}\n\n{ADVISORY_NOTICE}"
            except ZofCopilotError as exc:
                answer = exc.user_message
        else:
            answer = workspace.text + "\n\n" + ADVISORY_NOTICE

        ref = workspace.ref if workspace else None
        if ref and not await reference_is_current(cast(Request, request), auth, room, actor, ref):
            ref, answer = None, NO_ACCESS
        output = SessionEventInput(
            type="message",
            data={
                "role": "assistant",
                "agent": "zof",
                "content": [{"type": "output_text", "text": answer}],
            },
        )
        if agents is not None and conv.agent_id is not None:
            verdict = await _evaluate_output_policy(
                room, conv, output, store, agents, None, actor=_build_actor(actor), turn_final=True
            )
            if verdict is not None:
                output, ref = verdict["_denied_body"], None
        reply = _build_new_item(output, response).model_copy(
            update={"stable_id": hashlib.sha256(f"{room}:{response}".encode()).hexdigest()[:32]}
        )
        await recheck()
        if isinstance(request, StartupInputContext):
            if not await request.claim(store, room):
                return {"queued": True}
            user = user.model_copy(update={"replaces_pending_id": request.input_id})

        # Save both messages together; a server restart cannot leave a human
        # question in the native harness's history without its matching answer.
        items = [user, reply]
        if ref is not None:
            items.append(workspace_reference_item(room, source, ref))
        stored = await asyncio.to_thread(store.append, room, items)
        if not stored[0].deduplicated:
            _publish_input_consumed(
                room,
                stored[0],
                cleared_pending_id=(
                    pending_inputs.make_pending_id(room, source) if deferred else source
                ),
            )
        if not stored[1].deduplicated:
            _publish_external_assistant_message(
                room, stored[1], response_id=response, agent_name="zof"
            )
        if len(stored) > 2 and not stored[2].deduplicated:
            _publish_external_conversation_item(room, stored[2])
        return ack
