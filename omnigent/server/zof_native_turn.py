"""Bind a native chat delivery to the human message confirmed by its transcript mirror."""

import re
from typing import NamedTuple

from omnigent.db.account_authority import account_generation
from omnigent.entities.conversation import ConversationItem, MessageData
from omnigent.server.zof_turn import _edit_zof_queue, _fingerprint, discard_zof_turns
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


class _NativeEntry(NamedTuple):
    alias: str
    identity: str
    registration: str
    confirmed: bool
    boundary: int

    def encode(self) -> str:
        # Keep confirmation the same size as its reservation, even when the SQL label is full.
        phase = "c" if self.confirmed else "p"
        return f"{self.alias}:{self.identity}:{self.registration}:{phase}{self.boundary:016x}"

    @classmethod
    def parse(cls, entry: str) -> "_NativeEntry | None":
        parts = entry.split(":")
        if len(parts) != 4 or not re.fullmatch(r"[pc][0-9a-f]{16}", parts[3]):
            return None
        return cls(parts[0], parts[1], parts[2], parts[3][0] == "c", int(parts[3][1:], 16))


def _alias(room: str, runner: str, pending: str, attempt: str) -> str | None:
    if not re.fullmatch(r"pending_[0-9a-f]{32}", pending) or not re.fullmatch(
        r"[0-9a-f]{32}", attempt
    ):
        return None
    return _fingerprint(room, runner, pending, attempt)


def _ordinary_row(row: ConversationItem | None) -> bool:
    if (
        row is None
        or not row.created_by
        or not row.response_id
        or not isinstance(row.data, MessageData)
    ):
        return False
    data = row.data
    return (
        data.role == "user"
        and not data.is_meta
        and not data.agent
        and not data.origin
        and not data.interrupted
        and not data.subagent_return_id
        and any(
            block.get("type") == "input_text"
            and isinstance(text := block.get("text"), str)
            and text.strip()
            for block in data.content
        )
    )


def _row_proof(alias: str, row: ConversationItem) -> str:
    return _fingerprint(alias, row.id, row.response_id, row.created_by or "")


def _confirmed_row(
    store: ConversationStore, room: str, entry: _NativeEntry
) -> ConversationItem | None:
    if not entry.confirmed:
        return None
    rows = store.list_items(room, before_position=entry.boundary, order="desc", limit=1).data
    if rows and _ordinary_row(rows[0]) and entry.identity == _row_proof(entry.alias, rows[0]):
        return rows[0]
    return None


def reserve_native_zof_turn(
    store: ConversationStore,
    session_id: str,
    pending_id: str,
    delivery_attempt_id: str,
    actor_id: str,
    *,
    runner_id: str,
) -> bool:
    """Reserve this authenticated dispatch before the runner receives its delivery attempt."""
    alias = _alias(session_id, runner_id, pending_id, delivery_attempt_id)
    if not alias or not actor_id:
        return False
    # An old same-author message must never stand in for the new delivery.
    latest = store.list_items(session_id, order="desc", limit=1).data
    floor = store.transcript_boundary_after_item(session_id, latest[0].id) if latest else 0
    if floor is None:
        return False
    registration = _fingerprint(alias, actor_id, account_generation(actor_id) or "")
    entry = _NativeEntry(alias, _fingerprint(alias, actor_id), registration, False, floor)

    def reserve(turns: list[str]) -> list[str] | None:
        for raw in turns:
            if raw.startswith(alias + ":"):
                previous = _NativeEntry.parse(raw)
                return turns if previous and previous.registration == registration else None
        return [*turns, entry.encode()]

    return _edit_zof_queue(store, session_id, runner_id, reserve)


def confirm_native_zof_turn(
    store: ConversationStore,
    session_id: str,
    pending_id: str,
    delivery_attempt_id: str,
    actor_id: str,
    item_id: str,
    *,
    runner_id: str,
) -> bool:
    """Confirm the exact reservation against the stored user row after the mirror commits."""
    alias = _alias(session_id, runner_id, pending_id, delivery_attempt_id)
    if not alias:
        return False
    row = store.get_item(session_id, item_id)
    if row is None or not _ordinary_row(row) or row.created_by != actor_id:
        return False
    boundary = store.transcript_boundary_after_item(session_id, item_id)
    if boundary is None:
        return False

    overlap = False

    def confirm(turns: list[str]) -> list[str] | None:
        nonlocal overlap
        overlap = False
        for index, raw in enumerate(turns):
            if not raw.startswith(alias + ":"):
                continue
            previous = _NativeEntry.parse(raw)
            if previous is None:
                return None
            saved = _NativeEntry(
                alias, _row_proof(alias, row), previous.registration, True, boundary
            ).encode()
            if previous.confirmed:
                return turns if saved == raw else None
            if boundary <= previous.boundary or previous.identity != _fingerprint(alias, actor_id):
                return None
            # Two mirrored inputs with no terminal between them cannot identify the active one.
            overlap = any(
                other.confirmed
                for entry in turns
                if (other := _NativeEntry.parse(entry)) is not None
            )
            if overlap:
                return []
            return [*turns[:index], saved, *turns[index + 1 :]]
        return None

    return _edit_zof_queue(store, session_id, runner_id, confirm) and not overlap


def revoke_native_zof_turn(
    store: ConversationStore,
    session_id: str,
    pending_id: str,
    delivery_attempt_id: str,
    *,
    runner_id: str,
) -> None:
    """Withdraw only the failed or superseded delivery attempt."""
    alias = _alias(session_id, runner_id, pending_id, delivery_attempt_id)
    if alias:
        _edit_zof_queue(
            store,
            session_id,
            runner_id,
            lambda turns: [entry for entry in turns if not entry.startswith(alias + ":")],
        )


def finish_native_zof_response(
    store: ConversationStore,
    session_id: str,
    response_id: str | None,
    *,
    runner_id: str,
) -> None:
    """Close the confirmed head by response identity, clearing ambiguous terminal state."""
    if not response_id or response_id == "codex_native":
        discard_zof_turns(store, session_id, runner_id=runner_id)
        return

    def finish(turns: list[str]) -> list[str] | None:
        entry = _NativeEntry.parse(turns[0]) if turns else None
        if entry is None:
            return None
        row = _confirmed_row(store, session_id, entry)
        if row is None:
            return []  # Its terminal cannot safely promote the next reservation.
        return turns[1:] if row.response_id == response_id else None

    _edit_zof_queue(store, session_id, runner_id, finish)


def native_origin(
    store: ConversationStore,
    session_id: str,
    runner_id: str,
    input_item_id: str,
    attempt: str,
    head: str,
    *,
    permission_store: PermissionStore,
) -> tuple[str, str] | None:
    """Resolve only this confirmed head and the account generation that authorized it."""
    entry = _NativeEntry.parse(head)
    if entry is None or entry.alias != _alias(session_id, runner_id, input_item_id, attempt):
        return None
    row = _confirmed_row(store, session_id, entry)
    if row is None or not row.created_by:
        return None
    account = permission_store.get_user(row.created_by)
    if account is None or entry.registration != _fingerprint(
        entry.alias, row.created_by, account.account_generation or ""
    ):
        return None
    return row.id, row.created_by
