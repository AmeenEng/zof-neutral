"""Private, on-demand delivery of an individual Console answer to the room's original sender."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import (
    ConversationItem,
    MessageData,
    NewConversationItem,
    ResourceEventData,
)
from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_READ, AuthProvider, UnifiedAuthProvider
from omnigent.server.permissions import check_session_access
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.server.zof_console_connection import (
    ZofConsoleConnectionError,
    ZofConsoleGrant,
    resolve_zof_console_grant,
)
from omnigent.server.zof_workspace import ID, ConsoleTurns, WorkspaceUnavailable
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.zof.copilot_client import MAX_MESSAGE_CHARS, message_units

NO_ACCESS = "I couldn’t access your Zof workspace. Check your Zof Console connection in Settings."
GENERIC_NOTICE = "General advice only. This reply has no access to your Zof Console workspace."
CONNECT = "Connect your own Zof Console account in Settings to ask about your workspace."
SERVER_SETUP = (
    "Workspace questions are unavailable on this server. "
    "Ask your Neutral administrator to enable the Zof Console connection."
)
PRIVATE_NOTICE = "The workspace answer is private to the person who asked."
REF = re.compile(r"[A-Za-z0-9_-]{40,1024}")
NO_STORE = {"Cache-Control": "private, no-store"}
ADDRESS = re.compile(r"^\s*@zof(?=[\s,:!?]|$)", re.I)
PERSONAL = re.compile(
    r"\b(?:(?:my|our|our team's|our company's)\s+"
    r"(?:(?:latest|recent|current|failed|last|saved)\s+){0,3}"
    r"(?:zof|workspace|company|projects?|runs?|tests?|suites?|applications?|environments?|"
    r"issues?|reports?|teams?)|(?:in|from)\s+(?:the\s+)?(?:workspace|console)|"
    r"(?:latest|recent|last|failed)\s+(?:test\s+)?runs?)\b",
    re.I,
)


def saved_text(item: ConversationItem | None, actor: str) -> str | None:
    if not item or item.created_by != actor or not isinstance(item.data, MessageData):
        return None
    data = item.data
    if data.role != "user" or data.is_meta or len(data.content) != 1:
        return None
    block = data.content[0]
    text = block.get("text")
    return (
        text
        if block.get("type") == "input_text" and isinstance(text, str) and text.strip()
        else None
    )


def generic_request(text: str) -> bool:
    """Keep code and explicitly generic opinions on the established advice path."""
    plain = ADDRESS.sub("", text, count=1).lstrip(" ,:").strip().casefold()
    return (
        plain.rstrip(" .!?") in {"check this", "review this", "review this diff"}
        or plain.startswith(
            ("general advice", "generic advice", "in general,", "review this diff")
        )
        or any(
            line.startswith(("diff --git ", "@@ ", "--- ", "+++ ", "```"))
            for line in text.splitlines()
        )
    )


def _binding(grant: ZofConsoleGrant) -> tuple[str, ...]:
    return grant.origin, grant.user_id, grant.company_id, grant.generation


def _scope(
    auth: AuthProvider | None, room: str, actor: str, grant: ZofConsoleGrant
) -> tuple[AESGCM, bytes]:
    if not isinstance(auth, UnifiedAuthProvider):
        raise WorkspaceUnavailable
    config = auth._accounts_config if auth._source == "accounts" else auth._oidc_config
    if config is None:
        raise WorkspaceUnavailable
    key = hmac.digest(config.cookie_secret, b"zof-neutral/private-workspace-answer/v1", "sha256")
    bound = json.dumps(
        [current_workspace_id(), room, actor, *_binding(grant)], separators=(",", ":")
    ).encode()
    return AESGCM(key), bound


def _encode(
    auth: AuthProvider | None,
    room: str,
    actor: str,
    grant: ZofConsoleGrant,
    source: str,
    question: str,
    conversation: str,
    message: str,
) -> str:
    cipher, bound = _scope(auth, room, actor, grant)
    nonce = os.urandom(12)
    data = json.dumps(
        [source, hashlib.sha256(question.encode()).hexdigest(), conversation, message],
        separators=(",", ":"),
    ).encode()
    ref = (
        base64.urlsafe_b64encode(nonce + cipher.encrypt(nonce, data, bound)).rstrip(b"=").decode()
    )
    if not REF.fullmatch(ref):
        raise WorkspaceUnavailable
    return ref


def _decode(
    auth: AuthProvider | None, room: str, actor: str, grant: ZofConsoleGrant, ref: str
) -> tuple[str, str, str, str]:
    if not REF.fullmatch(ref):
        raise WorkspaceUnavailable
    cipher, bound = _scope(auth, room, actor, grant)
    try:
        raw = base64.urlsafe_b64decode(ref + "=" * (-len(ref) % 4))
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != ref:
            raise WorkspaceUnavailable
        source, digest, conversation, message = json.loads(
            cipher.decrypt(raw[:12], raw[12:], bound)
        )
        if (
            isinstance(source, str)
            and isinstance(digest, str)
            and ID.fullmatch(conversation)
            and ID.fullmatch(message)
        ):
            return source, digest, conversation, message
    except (InvalidTag, ValueError, TypeError):
        pass
    raise WorkspaceUnavailable


@dataclass(frozen=True)
class WorkspaceReply:
    text: str
    ref: str | None = None


def _client(request: Request) -> httpx.AsyncClient:
    link = getattr(request.app.state, "zof_console_connection", None)
    if link is None:
        raise WorkspaceUnavailable
    return httpx.AsyncClient(transport=link.transport, trust_env=False, follow_redirects=False)


async def reference_is_current(
    request: Request, auth: AuthProvider | None, room: str, actor: str, ref: str
) -> bool:
    try:
        grant = await resolve_zof_console_grant(request, actor)
        _decode(auth, room, actor, grant, ref)
        return True
    except (WorkspaceUnavailable, ZofConsoleConnectionError):
        return False


async def workspace_turn(
    request: Request,
    auth: AuthProvider | None,
    room: str,
    actor: str,
    source: str,
    question: str,
    recheck_actor: Callable[[], Awaitable[None]],
) -> WorkspaceReply | None:
    """None selects the generic service only for a genuinely unlinked/general request."""
    if generic_request(question):
        return None
    if getattr(request.app.state, "zof_console_connection", None) is None:
        return WorkspaceReply(SERVER_SETUP) if PERSONAL.search(question) else None
    try:
        grant = await resolve_zof_console_grant(request, actor)
    except ZofConsoleConnectionError as exc:
        if exc.code == "not_linked":
            return WorkspaceReply(CONNECT) if PERSONAL.search(question) else None
        return WorkspaceReply(NO_ACCESS)
    if len(question) > MAX_MESSAGE_CHARS or message_units(question) > MAX_MESSAGE_CHARS:
        return WorkspaceReply("Shorten this workspace question and send it again.")

    async def recheck() -> None:
        current = await resolve_zof_console_grant(request, actor)
        if _binding(current) != _binding(grant):
            raise WorkspaceUnavailable
        await recheck_actor()

    try:
        _scope(auth, room, actor, grant)
        await recheck_actor()
        async with _client(request) as client:
            turn = ConsoleTurns(client, grant.origin, grant.bearer)
            conversation, message = await turn.ask(question, recheck)
        await recheck()
        ref = _encode(auth, room, actor, grant, source, question, conversation, message)
        path = f"/v1/sessions/{room}/zof/workspace-answers/{ref}"
        return WorkspaceReply(f"{PRIVATE_NOTICE}\n\n[View private workspace answer]({path})", ref)
    except (WorkspaceUnavailable, ZofConsoleConnectionError, TimeoutError):
        return WorkspaceReply(NO_ACCESS)


def workspace_reference_item(room: str, source: str, ref: str) -> NewConversationItem:
    stable = hashlib.sha256(f"zof-workspace-answer:{room}:{source}".encode()).hexdigest()[:32]
    return NewConversationItem(
        type="resource_event",
        stable_id=stable,
        response_id=f"zof_{stable}",
        data=ResourceEventData(
            event_type="session.resource.created",
            resource_type="zof_workspace_answer",
            resource_id=source,
            resource={"ref": ref},
        ),
    )


async def publish_workspace_reference(
    store: ConversationStore, room: str, source: str, ref: str
) -> None:
    marker = workspace_reference_item(room, source, ref)
    recorded = (await asyncio.to_thread(store.append, room, [marker]))[0]
    if not recorded.deduplicated:
        event = OutputItemDoneEvent(type="response.output_item.done", item=recorded.to_api_dict())
        session_stream.publish(room, event.model_dump())


def register_workspace_answer_route(
    router: APIRouter,
    store: ConversationStore,
    permissions: PermissionStore | None,
    auth: AuthProvider | None,
) -> None:
    @router.get("/sessions/{session_id}/zof/workspace-answers/{ref}", include_in_schema=False)
    async def private_answer(request: Request, session_id: str, ref: str) -> JSONResponse:
        denied = JSONResponse(
            {"detail": "Private workspace answer unavailable."}, status_code=404, headers=NO_STORE
        )

        def browser_reader() -> str:
            if not isinstance(auth, UnifiedAuthProvider) or permissions is None:
                raise WorkspaceUnavailable
            actor = auth.get_user_id(request)
            if not actor or not auth.has_browser_session(request, actor):
                raise WorkspaceUnavailable
            room = store.get_conversation(session_id)
            if (
                not room
                or room.archived
                or not check_session_access(
                    actor, session_id, LEVEL_READ, permissions, store, conversation=room
                )
            ):
                raise WorkspaceUnavailable
            return actor

        try:
            if not REF.fullmatch(ref):
                return denied
            actor = await asyncio.to_thread(browser_reader)
            grant = await resolve_zof_console_grant(request, actor)
            source, digest, conversation, message = _decode(auth, session_id, actor, grant, ref)

            def current_source() -> str:
                text = saved_text(store.get_item(session_id, source), actor)
                if text is None or hashlib.sha256(text.encode()).hexdigest() != digest:
                    raise WorkspaceUnavailable
                return text

            question = await asyncio.to_thread(current_source)
            async with _client(request) as client:
                answer = await ConsoleTurns(client, grant.origin, grant.bearer).read(
                    conversation, message, question=question
                )
            latest = await resolve_zof_console_grant(request, actor)
            if (
                _binding(latest) != _binding(grant)
                or await asyncio.to_thread(browser_reader) != actor
            ):
                return denied
            await asyncio.to_thread(current_source)
            return JSONResponse({"answer": answer}, headers=NO_STORE)
        except (WorkspaceUnavailable, ZofConsoleConnectionError, TimeoutError):
            return denied
