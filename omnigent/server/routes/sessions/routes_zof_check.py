"""Check a revision posted to a session and publish Zof's answer in that session."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Coroutine
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import ConversationItem, MessageData, NewConversationItem, ResourceEventData
from omnigent.entities.conversation import ZOF_VERIFICATION_EVENT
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
    result_item_id: str | None = None
    legacy_answer_item_id: str | None = None
    verification_run_id: str | None = None
    bundle_sha256: str | None = None
    ledger_charges: int | None = None
    duplicate_charges: int | None = None
    order_id: str | None = None
    ledger_entries: tuple[zof_verification.LedgerEntry, ...] = ()
    reason: str | None = None
    evidence_validation: str | None = Field(default=None, exclude=True)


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
    resource = check.model_dump(mode="json", exclude_none=True)
    if check.evidence_validation is not None:
        resource["evidence_validation"] = check.evidence_validation
    return NewConversationItem(
        stable_id=key,
        response_id=key,
        type="resource_event",
        data=ResourceEventData(
            event_type=ZOF_VERIFICATION_EVENT,
            resource_type="zof_check",
            resource_id=check.source_item_id,
            resource=resource,
        ),
    )


def _read_marker(
    item: ConversationItem, key: str, source: str, repo: str, commit: str
) -> PostedCheck:
    data = item.data
    if (
        isinstance(data, ResourceEventData)
        and data.event_type == ZOF_VERIFICATION_EVENT
        and data.resource_type == "zof_check"
        and data.resource_id == source
        and item.response_id == item.id
    ):
        try:
            check = PostedCheck.model_validate(data.resource)
        except ValidationError:
            pass
        else:
            terminal = check.status != "running"
            expected_id = _item_key(key, "result") if terminal else key
            if item.id == expected_id and (check.source_item_id, check.repo, check.commit) == (
                source,
                repo,
                commit,
            ):
                # Older terminal rows were appended atomically with a text reply.
                legacy = terminal and "result_item_id" not in check.model_fields_set
                return check.model_copy(
                    update={
                        "result_item_id": item.id if terminal else None,
                        "legacy_answer_item_id": _item_key(key, "answer") if legacy else None,
                    }
                )
    raise OmnigentError(
        "This check's saved record does not match the posted change.", code=ErrorCode.CONFLICT
    )


def _from_receipt(
    original: PostedCheck,
    receipt: zof_verification.VerificationReceipt,
    result_item_id: str | None,
) -> PostedCheck:
    return PostedCheck(
        source_item_id=original.source_item_id,
        repo=original.repo,
        commit=original.commit,
        run_id=original.run_id,
        status=receipt.status,
        result_item_id=result_item_id,
        legacy_answer_item_id=original.legacy_answer_item_id,
        verification_run_id=receipt.verification_run_id,
        bundle_sha256=receipt.bundle_sha256,
        ledger_charges=receipt.ledger_charges,
        duplicate_charges=receipt.duplicate_charges,
        order_id=receipt.order_id,
        ledger_entries=receipt.ledger_entries,
        reason=receipt.reason,
        evidence_validation=zof_verification.PAYMENT_EVIDENCE_VALIDATION
        if receipt.status in ("passed", "failed")
        else None,
    )


async def _revalidate_historical(check: PostedCheck) -> PostedCheck:
    if (
        check.status not in ("passed", "failed")
        or check.evidence_validation == zof_verification.PAYMENT_EVIDENCE_VALIDATION
    ):
        return check
    try:
        receipt = await zof_verification.ZofVerificationClient.from_env().status(
            check.repo, check.commit, check.run_id
        )
    except zof_verification.ZofVerificationError:
        receipt = None
    if (
        receipt is None
        or receipt.status == "running"
        or (
            check.verification_run_id is not None
            and check.verification_run_id != receipt.verification_run_id
        )
        or (check.bundle_sha256 is not None and check.bundle_sha256 != receipt.bundle_sha256)
    ):
        receipt = zof_verification.VerificationReceipt(
            check.run_id,
            "inconclusive",
            check.repo,
            check.commit,
            reason="The evidence for this saved check could not be verified.",
        )
    return _from_receipt(check, receipt, check.result_item_id)


def _publish(session_id: str, item: ConversationItem) -> None:
    if not item.deduplicated:
        event = OutputItemDoneEvent(type="response.output_item.done", item=item.to_api_dict())
        session_stream.publish(session_id, event.model_dump())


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
            return _read_marker(done, key, running.source_item_id, running.repo, running.commit)
        client = zof_verification.ZofVerificationClient.from_env()
        receipt = await client.status(running.repo, running.commit, running.run_id)
        if receipt.status == "running":
            return running
        check = _from_receipt(running, receipt, done_key)
        (marker,) = await asyncio.to_thread(store.append, session_id, [_marker(done_key, check)])
        saved = _read_marker(marker, key, running.source_item_id, running.repo, running.commit)
        _publish(session_id, marker)
        return saved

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
        running = _read_marker(pending, key, item_id, repo, commit)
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
        user_id = get_user_id(request, auth)
        await require_access(
            user_id, session_id, LEVEL_EDIT if start else LEVEL_READ, permissions, store
        )
        check = await resolve_check(session_id, item_id, repo, start=start)
        check = await _revalidate_historical(check)
        await require_access(user_id, session_id, LEVEL_READ, permissions, store)
        current_repo = zof_verification.verification_repository()
        if current_repo is None or current_repo.lower() != check.repo.lower():
            raise OmnigentError("Posted change not found.", code=ErrorCode.NOT_FOUND)
        return check

    async def resolve_check(
        session_id: str, item_id: str, repo: str, *, start: bool
    ) -> PostedCheck:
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
            return _read_marker(done, key, item_id, repo, commit)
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
                running = _read_marker(pending, key, item_id, repo, commit)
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
