"""Server-owned human dispatch bindings for the registered host's Zof requests."""

import asyncio
import base64
import hashlib
import json
from collections.abc import Callable

from fastapi import Request

from omnigent.db.account_authority import account_generation
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.permissions import check_session_access
from omnigent.session_level_cap import ZOF_TURNS_LABEL
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


def _fingerprint(*fields: str) -> str:
    # Room and runner participate even if a fork inherits labels and item ids.
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()[:16]).rstrip(b"=").decode()


def _edit_zof_queue(
    store: ConversationStore,
    room: str,
    runner: str,
    update: Callable[[list[str]], list[str] | None],
) -> bool:
    """CAS one bounded label shared by direct, SDK and native turns."""
    if not store.atomic_label_cas or not store.exact_label_cas:
        return False
    prefix = _fingerprint(room, runner)
    while True:
        conv = store.get_conversation(room, label_keys=(ZOF_TURNS_LABEL,))
        if not conv or conv.runner_id != runner or conv.archived:
            return False
        raw = conv.labels.get(ZOF_TURNS_LABEL)
        parts = raw.split(".") if raw else []
        turns = parts[1:] if parts and parts[0] == prefix else []
        changed = update(turns)
        if changed is None:
            return False
        if changed == turns:
            return True
        value = ".".join([prefix, *changed]) if changed else None
        if value and len(value) > LABEL_VALUE_MAX_LEN:
            return False
        if store.replace_label_if(room, ZOF_TURNS_LABEL, expected=raw, value=value):
            return True


def discard_zof_turns(store: ConversationStore, session_id: str, *, runner_id: str) -> None:
    """Revoke just the departing runner's grants, preserving a successor's binding."""
    prefix = _fingerprint(session_id, runner_id)
    while True:
        raw = store.get_labels(session_id, (ZOF_TURNS_LABEL,)).get(ZOF_TURNS_LABEL)
        if not raw or raw.partition(".")[0] != prefix:
            return
        if store.replace_label_if(session_id, ZOF_TURNS_LABEL, expected=raw, value=None):
            return


def register_zof_turn(
    store: ConversationStore,
    session_id: str,
    item_id: str,
    actor_id: str,
    *,
    runner_id: str,
) -> bool:
    row = store.get_item(session_id, item_id)
    if (
        not row
        or row.created_by != actor_id
        or not isinstance(row.data, MessageData)
        or row.data.role != "user"
        or row.data.is_meta
    ):
        return False
    origin = _fingerprint(session_id, runner_id, item_id)
    proof = _fingerprint(origin, actor_id, account_generation(actor_id) or "")
    entry = origin + "~" + proof
    return _edit_zof_queue(
        store, session_id, runner_id, lambda turns: turns if entry in turns else [*turns, entry]
    )


def finish_zof_turn(
    store: ConversationStore, session_id: str, item_id: str, *, runner_id: str
) -> None:
    origin = _fingerprint(session_id, runner_id, item_id)
    _edit_zof_queue(
        store,
        session_id,
        runner_id,
        lambda turns: [entry for entry in turns if entry.partition("~")[0] != origin],
    )


def _bound_input(
    store: ConversationStore,
    permissions: PermissionStore | None,
    session_id: str,
    item_id: str,
    token: str,
    attempt: str,
) -> tuple[str, str]:
    denied = OmnigentError("No authorized Zof turn", code=ErrorCode.FORBIDDEN)
    if not token or not item_id or permissions is None or not store.exact_label_cas:
        raise denied
    runner = token_bound_runner_id(token)
    conv = store.get_conversation(session_id, label_keys=(ZOF_TURNS_LABEL,))
    if not conv or conv.archived or conv.runner_id != runner:
        raise denied
    parts = conv.labels.get(ZOF_TURNS_LABEL, "").split(".")
    if len(parts) < 2 or parts[0] != _fingerprint(session_id, runner):
        raise denied
    if attempt:
        from omnigent.server.zof_native_turn import native_origin

        confirmed = native_origin(
            store, session_id, runner, item_id, attempt, parts[1], permission_store=permissions
        )
        if confirmed is None:
            raise denied
        item_id, actor = confirmed
    else:
        item = store.get_item(session_id, item_id)
        if (
            not item
            or not item.created_by
            or not isinstance(item.data, MessageData)
            or item.data.role != "user"
            or item.data.is_meta
        ):
            raise denied
        actor = item.created_by
        account = permissions.get_user(actor)
        origin = _fingerprint(session_id, runner, item_id)
        if not account or parts[1] != origin + "~" + _fingerprint(
            origin, actor, account.account_generation or ""
        ):
            raise denied
    if not check_session_access(
        actor, session_id, LEVEL_EDIT, permissions, store, conversation=conv
    ):
        raise denied
    return actor, item_id


async def require_zof_turn_input(
    request: Request,
    session_id: str,
    input_item_id: str,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> tuple[str, str]:
    """Return the confirmed human and persisted input ID, including a native delivery."""
    token = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER, "").strip()
    return await asyncio.to_thread(
        _bound_input,
        conversation_store,
        permission_store,
        session_id,
        input_item_id,
        token,
        request.headers.get("X-Omnigent-Zof-Delivery-Attempt", ""),
    )


async def require_zof_turn_actor(
    request: Request,
    session_id: str,
    input_item_id: str,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> str:
    actor, _ = await require_zof_turn_input(
        request,
        session_id,
        input_item_id,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    return actor
