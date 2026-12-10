"""Check a revision posted to a session and publish Zof's answer in that session."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Coroutine
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import ConversationItem, MessageData, NewConversationItem, ResourceEventData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import session_stream
from omnigent.server import zof_verification
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.backoff import retry_delay
from omnigent.util.uuid import parse_uuid

# Accept a whole link in prose or Markdown. A branch, abbreviated SHA, URL suffix,
# or commit on another host cannot stand in for the posted immutable revision.
_COMMIT_LINK = re.compile(
    r"(?:^|[\s(\[<\"'`])https://github\.com/([\w.-]+/[\w.-]+)/commit/([0-9a-f]{40})"
    r"(?=$|[\s)\]>\"'`]|[.,;:!](?:$|\s))",
    re.ASCII | re.IGNORECASE,
)


# The payment agent has a 15-minute budget; allow time for dispatch and evidence publication.
_COLLECTION_WINDOW_SECONDS = 20 * 60
_POLL_INTERVAL_SECONDS = 5.0
_MAX_COLLECTORS = 16
_MAX_UNAVAILABLE = 5
_T = TypeVar("_T")


class PostedCheck(BaseModel):
    source_item_id: str
    repo: str
    commit: str
    run_id: str
    status: Literal["running", "passed", "failed", "inconclusive"]
    verification_run_id: str | None = None
    bundle_sha256: str | None = None
    ledger_charges: int | None = None
    duplicate_charges: int | None = None
    order_id: str | None = None
    ledger_entries: tuple[zof_verification.LedgerEntry, ...] = ()
    reason: str | None = None


def _revision(item: ConversationItem, repository: str) -> str:
    text = item.data
    if isinstance(text, MessageData) and not text.is_meta and item.status == "completed":
        links = {
            (repo.lower(), commit.lower())
            for block in text.content
            if block.get("type") in ("input_text", "output_text", "text")
            and isinstance(block.get("text"), str)
            for repo, commit in _COMMIT_LINK.findall(block["text"])
        }
        if len(links) == 1:
            repo, sha = links.pop()
            if repo == repository.lower():
                return sha
    raise OmnigentError(
        "Post one full commit link for the configured repository.", code=ErrorCode.INVALID_INPUT
    )


def _item_key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def _marker(key: str, check: PostedCheck) -> NewConversationItem:
    return NewConversationItem(
        stable_id=key,
        response_id=key,
        type="resource_event",
        data=ResourceEventData(
            event_type="zof.verification",
            resource_type="zof_check",
            resource_id=check.source_item_id,
            resource=check.model_dump(exclude_none=True),
        ),
    )


def _read_marker(item: ConversationItem, source: str, repo: str, commit: str) -> PostedCheck:
    data = item.data
    if (
        isinstance(data, ResourceEventData)
        and data.event_type == "zof.verification"
        and data.resource_type == "zof_check"
        and data.resource_id == source
    ):
        try:
            check = PostedCheck.model_validate(data.resource)
        except ValidationError:
            pass
        else:
            if (check.source_item_id, check.repo, check.commit) == (source, repo, commit):
                return check
    raise OmnigentError(
        "This check's saved record does not match the posted change.", code=ErrorCode.CONFLICT
    )


def _publish(session_id: str, item: ConversationItem) -> None:
    if not item.deduplicated:
        event = OutputItemDoneEvent(type="response.output_item.done", item=item.to_api_dict())
        session_stream.publish(session_id, event.model_dump())


def _answer(check: PostedCheck) -> str:
    lines = [
        f"Zof · {check.status.capitalize()} — payment retry after a lost response",
        f"`{check.repo}` at `{check.commit}`",
        f"Run `{check.run_id}`",
    ]
    if check.reason:
        lines.append(check.reason)
    if check.verification_run_id:
        lines.append(f"Verification `{check.verification_run_id}`")
    if check.bundle_sha256:
        lines.append(f"Evidence SHA-256 `{check.bundle_sha256}`")
    if check.order_id:
        lines.append(f"Order `{check.order_id}`")
    if check.ledger_charges is not None:
        lines.append(
            f"Ledger charges: {check.ledger_charges}. Duplicate charges: {check.duplicate_charges}."
        )
    if check.ledger_entries:
        totals: Counter[str] = Counter()
        for entry in check.ledger_entries:
            totals[entry.currency] += entry.amount_cents
        lines.append(
            "Total charged: "
            + ", ".join(
                f"{currency} {cents // 100}.{cents % 100:02d}"
                for currency, cents in sorted(totals.items())
            )
        )
        lines.append(
            "\n".join(
                f"- Charge `{entry.charge_id}` · {entry.currency} {entry.amount_cents // 100}.{entry.amount_cents % 100:02d}"
                for entry in check.ledger_entries
            )
        )
    lines.append(f"[View verification receipt](#zof-receipt-{check.source_item_id})")
    return "\n\n".join(lines)


def register_zof_check_routes(
    router: APIRouter,
    store: ConversationStore,
    auth: AuthProvider | None,
    permissions: PermissionStore | None,
) -> None:
    starting: dict[str, asyncio.Task[PostedCheck]] = {}
    collecting: dict[str, asyncio.Task[None]] = {}

    def track(
        tasks: dict[str, asyncio.Task[_T]], key: str, job: Coroutine[Any, Any, _T]
    ) -> asyncio.Task[_T]:
        # create_task copies this authorized request's workspace/identity ContextVars.
        task = asyncio.create_task(job, name=f"zof-verification-{key}")
        tasks[key] = task

        def finished(done: asyncio.Task[_T]) -> None:
            tasks.pop(key, None)
            if not done.cancelled():
                done.exception()  # Its HTTP caller may already have disconnected.

        task.add_done_callback(finished)
        return task

    async def stop_collectors() -> None:
        tasks = [*starting.values(), *collecting.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    router.add_event_handler("shutdown", stop_collectors)

    async def refresh(session_id: str, key: str, running: PostedCheck) -> PostedCheck:
        done_key = _item_key(key, "result")
        done = await asyncio.to_thread(store.get_item, session_id, done_key)
        if done is not None:
            return _read_marker(done, running.source_item_id, running.repo, running.commit)
        client = zof_verification.ZofVerificationClient.from_env()
        receipt = await client.status(running.repo, running.commit, running.run_id)
        if receipt.status == "running":
            return running
        check = PostedCheck(
            source_item_id=running.source_item_id,
            repo=running.repo,
            commit=running.commit,
            run_id=running.run_id,
            status=receipt.status,
            verification_run_id=receipt.verification_run_id,
            bundle_sha256=receipt.bundle_sha256,
            ledger_charges=receipt.ledger_charges,
            duplicate_charges=receipt.duplicate_charges,
            order_id=receipt.order_id,
            ledger_entries=receipt.ledger_entries,
            reason=receipt.reason,
        )
        message = NewConversationItem(
            type="message",
            stable_id=_item_key(key, "answer"),
            response_id=done_key,
            data=MessageData(
                role="assistant",
                agent="Zof",
                content=[{"type": "output_text", "text": _answer(check)}],
            ),
        )
        marker, answer = await asyncio.to_thread(
            store.append, session_id, [_marker(done_key, check), message]
        )
        _publish(session_id, marker)
        _publish(session_id, answer)
        return _read_marker(marker, running.source_item_id, running.repo, running.commit)

    async def collect(session_id: str, key: str, running: PostedCheck) -> None:
        failures = 0
        try:
            async with asyncio.timeout(_COLLECTION_WINDOW_SECONDS):
                while failures < _MAX_UNAVAILABLE:
                    await asyncio.sleep(
                        retry_delay(
                            failures + 1, base_seconds=_POLL_INTERVAL_SECONDS, max_seconds=30.0
                        )
                    )
                    if zof_verification.verification_repository() != running.repo:
                        return
                    try:
                        if await asyncio.to_thread(store.get_item, session_id, key) is None:
                            return  # The room or check was deleted.
                        check = await refresh(session_id, key, running)
                    except (zof_verification.ZofVerificationError, SQLAlchemyError):
                        failures += 1
                        continue
                    if check.status != "running":
                        return
                    failures = 0
        except TimeoutError:
            return  # A later authorized GET can resume from the durable run marker.

    async def open_run(
        session_id: str, item_id: str, repo: str, commit: str, key: str
    ) -> PostedCheck:
        client = zof_verification.ZofVerificationClient.from_env()
        run_id = await client.start(repo, commit, idempotency_key="neutral-" + key)
        initial = PostedCheck(
            source_item_id=item_id, repo=repo, commit=commit, run_id=run_id, status="running"
        )
        (pending,) = await asyncio.to_thread(store.append, session_id, [_marker(key, initial)])
        running = _read_marker(pending, item_id, repo, commit)
        _publish(session_id, pending)
        if key not in collecting:
            track(collecting, key, collect(session_id, key, running))
        return running

    async def check_post(
        request: Request, session_id: str, item_id: str, *, start: bool
    ) -> PostedCheck:
        repo = zof_verification.verification_repository()
        if not repo:
            raise OmnigentError("Zof verification is not configured.", code=ErrorCode.NOT_FOUND)
        canonical_session = parse_uuid(session_id)
        canonical_item = parse_uuid(item_id)
        if canonical_session is None or canonical_item is None:
            raise OmnigentError("Posted change not found.", code=ErrorCode.NOT_FOUND)
        session_id, item_id = canonical_session, canonical_item
        await require_access(
            get_user_id(request, auth),
            session_id,
            LEVEL_EDIT if start else LEVEL_READ,
            permissions,
            store,
        )
        source = await asyncio.to_thread(store.get_item, session_id, item_id)
        if source is None:
            raise OmnigentError("Posted change not found.", code=ErrorCode.NOT_FOUND)
        commit = _revision(source, repo)
        key = _item_key(
            "zof-check-v1", str(current_workspace_id()), session_id, item_id, repo, commit
        )
        done_key = _item_key(key, "result")
        done = await asyncio.to_thread(store.get_item, session_id, done_key)
        if done is not None:
            if (collector := collecting.get(key)) is not None:
                collector.cancel()
            return _read_marker(done, item_id, repo, commit)
        pending = await asyncio.to_thread(store.get_item, session_id, key)
        if pending is None and not start:
            raise OmnigentError("This change has not been checked.", code=ErrorCode.NOT_FOUND)
        try:
            if pending is None:
                opening = starting.get(key)
                if opening is None:
                    if len(starting.keys() | collecting.keys()) >= _MAX_COLLECTORS:
                        raise HTTPException(
                            503, "Zof is checking other changes. Try again shortly."
                        )
                    opening = track(
                        starting, key, open_run(session_id, item_id, repo, commit, key)
                    )
                running = await asyncio.shield(opening)
            else:
                running = _read_marker(pending, item_id, repo, commit)
                if (
                    key not in collecting
                    and len(starting.keys() | collecting.keys()) < _MAX_COLLECTORS
                ):
                    track(collecting, key, collect(session_id, key, running))
            result = await refresh(session_id, key, running)
            if result.status != "running" and (collector := collecting.get(key)) is not None:
                collector.cancel()
            return result
        except zof_verification.ZofVerificationError as exc:
            raise HTTPException(503, "Zof verification is temporarily unavailable.") from exc

    @router.post("/sessions/{session_id}/items/{item_id}/zof-check")
    async def start_zof_check(request: Request, session_id: str, item_id: str) -> PostedCheck:
        return await check_post(request, session_id, item_id, start=True)

    @router.get("/sessions/{session_id}/items/{item_id}/zof-check")
    async def read_zof_check(request: Request, session_id: str, item_id: str) -> PostedCheck:
        return await check_post(request, session_id, item_id, start=False)
