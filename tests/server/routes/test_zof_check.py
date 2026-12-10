"""Session authorization, revision binding and durable Zof replies."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import generate_agent_id
from omnigent.entities import ConversationItem, MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes.sessions import routes_zof_check
from omnigent.server.routes.sessions.routes_zof_check import _revision
from omnigent.server.zof_verification import (
    LedgerEntry,
    VerificationReceipt,
    ZofVerificationClient,
    ZofVerificationError,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async

_REPO = "example/checkout"
_COMMIT = "ab" * 20
_LINK = f"https://github.com/{_REPO}/commit/{_COMMIT}"
_RUN = "arun_" + "A" * 26


@pytest.mark.parametrize(
    "text",
    [
        _LINK[:-1],
        _LINK + "0",
        _LINK + "?target=other",
        _LINK + "#target",
        _LINK + "/",
        _LINK.replace("github.com", "example.test"),
        _LINK.replace(_REPO, "other/checkout"),
        _LINK + " " + _LINK.replace(_COMMIT, "0" * 40),
        _LINK.replace("github.com/", "example.test/?ref=https://github.com/"),
    ],
)
def test_ambiguous_or_unpinned_post(text: str) -> None:
    item = ConversationItem(
        id="item",
        type="message",
        status="completed",
        response_id="turn",
        created_at=1,
        data=MessageData(
            role="assistant", agent="helper", content=[{"type": "output_text", "text": text}]
        ),
    )
    with pytest.raises(OmnigentError, match="one full commit link"):
        _revision(item, _REPO)


async def test_authorized_check_is_recoverable_from_the_original_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(agent_id, name="helper", bundle_location="test:///bundle")
    session = store.create_conversation(agent_id=agent_id)
    other = store.create_conversation(agent_id=agent_id)
    owner, reader = "owner@example.test", "reader@example.test"
    for user, level in [(owner, LEVEL_OWNER), (reader, LEVEL_READ)]:
        grants.ensure_user(user)
        grants.grant(user, session.id, level)
    grants.grant(owner, other.id, LEVEL_OWNER)
    posted = store.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id=session.id,
                data=MessageData(
                    role="assistant",
                    agent="helper",
                    content=[{"type": "output_text", "text": f"[Change]({_LINK}). Also {_LINK}."}],
                ),
            )
        ],
    )[0]
    url = f"/v1/sessions/{session.id}/items/{posted.id}/zof-check"
    editor = {"X-Forwarded-Email": owner}
    viewer = {"X-Forwarded-Email": reader}
    monkeypatch.delenv("ZOF_VERIFICATION_URL", raising=False)
    assert (await auth_client.post(url, headers=editor)).status_code == 404
    assert (await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)).json().get(
        "zof_verification_repository"
    ) is None
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", _REPO)
    starter = AsyncMock(return_value=_RUN)
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "start", starter)
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    assert (await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)).json()[
        "zof_verification_repository"
    ] == _REPO
    assert (await auth_client.post(url, headers=viewer)).status_code == 403
    assert (await auth_client.get(url, headers=viewer)).status_code == 404
    assert (
        await auth_client.post(url.replace(session.id, other.id), headers=editor)
    ).status_code == 404
    starter.assert_not_called()
    # A lost start acknowledgement may hide a successfully opened upstream run.
    starter.side_effect = ZofVerificationError("upstream details")
    lost = await auth_client.post(url, headers=editor)
    assert lost.status_code == 503 and "upstream details" not in lost.text
    starter.side_effect = None
    starts = await asyncio.gather(*(auth_client.post(url, headers=editor) for _ in range(2)))
    assert all(r.status_code == 200 and r.json()["status"] == "running" for r in starts)
    started = starts[0]
    sent = starter.await_count
    assert sent >= 2
    assert len({call.kwargs["idempotency_key"] for call in starter.await_args_list}) == 1
    # An alternate supported spelling of the room id still finds the same run.
    replay = await auth_client.post(url.replace(session.id, str(UUID(session.id))), headers=editor)
    assert replay.json() == started.json()
    assert starter.await_count == sent
    assert starter.await_args is not None and starter.await_args.args == (_REPO, _COMMIT)
    assert (
        await auth_client.get(url, headers={"X-Forwarded-Email": "outsider@example.test"})
    ).status_code == 404
    status.return_value = VerificationReceipt(
        _RUN,
        "failed",
        _REPO,
        _COMMIT,
        "vr_test",
        "/private/bundle",
        "d" * 64,
        2,
        1,
        order_id="order-1",
        ledger_entries=(LedgerEntry("charge-1", 107, "USD"), LedgerEntry("charge-2", 107, "USD")),
    )
    # Shut down the original route collectors. A fresh application reading the same
    # database recovers the run using GET, without issuing a second start.
    await auth_app.router._shutdown()
    fresh_app = await client.get(url)
    assert fresh_app.status_code == 200 and fresh_app.json()["status"] == "failed"
    assert starter.await_count == sent
    responses = await asyncio.gather(*(auth_client.get(url, headers=viewer) for _ in range(2)))
    assert all(r.status_code == 200 and r.json()["status"] == "failed" for r in responses)
    receipt = responses[0].json()
    assert "evidence_url" not in receipt
    assert receipt["order_id"] == "order-1"
    assert receipt["ledger_entries"] == [
        {"charge_id": charge, "amount_cents": 107, "currency": "USD"}
        for charge in ("charge-1", "charge-2")
    ]
    observed = status.await_count
    assert (await auth_client.get(url, headers=viewer)).json() == responses[0].json()
    assert status.await_count == observed
    history = (await auth_client.get(f"/v1/sessions/{session.id}/items", headers=viewer)).json()[
        "data"
    ]
    replies = [m for m in history if m.get("model") == "Zof"]
    assert len(replies) == 1
    text = replies[0]["content"][0]["text"]
    assert "Zof · Failed" in text and "Duplicate charges: 1" in text and "d" * 64 in text
    assert "payment retry after a lost response" in text
    assert f"[View verification receipt](#zof-receipt-{posted.id})" in text and url not in text
    assert "Order `order-1`" in text and "Total charged: USD 2.14" in text
    assert "`charge-1` · USD 1.07" in text and "`charge-2` · USD 1.07" in text
    assert "/private/bundle" not in text
    assert store.list_items(other.id).data == []


async def test_posts_after_viewers_leave_in_original_workspace(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", _REPO)
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setattr(routes_zof_check, "_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(routes_zof_check, "_MAX_COLLECTORS", 1)
    start = AsyncMock(return_value=_RUN)
    monkeypatch.setattr(ZofVerificationClient, "start", start)
    disconnected = asyncio.Event()
    room_workspace = 17
    workspace_ids = []
    disconnected_attempts = 0

    async def status(
        self: ZofVerificationClient, repo: str, commit: str, run_id: str
    ) -> VerificationReceipt:
        nonlocal disconnected_attempts
        workspace_ids.append(current_workspace_id())
        if not disconnected.is_set():
            return VerificationReceipt(run_id, "running", repo, commit)
        disconnected_attempts += 1
        if disconnected_attempts == 1:
            raise ZofVerificationError("temporary outage")
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            ledger_charges=1,
            duplicate_charges=0,
            order_id="order-1",
            ledger_entries=(LedgerEntry("charge-1", 4900, "USD"),),
        )

    monkeypatch.setattr(ZofVerificationClient, "status", status)
    store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(room_workspace):
        room = store.create_conversation()
        message = NewConversationItem(
            type="message",
            response_id=room.id,
            data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
        )
        posted, another = store.append(room.id, [message, message])
        path = f"/v1/sessions/{room.id}/items/{posted.id}/zof-check"
        assert (await client.post(path)).json()["status"] == "running"
        assert (await client.post(path.replace(posted.id, another.id))).status_code == 503
    disconnected.set()

    def persisted_answer() -> bool:
        with workspace_scope(room_workspace):
            replies = [
                item.data
                for item in store.list_items(room.id).data
                if isinstance(item.data, MessageData) and item.data.agent == "Zof"
            ]
            return (
                len(replies) == 1 and "Total charged: USD 49.00" in replies[0].content[0]["text"]
            )

    # Inspect persistence directly: nobody polls the API or reconnects to a stream.
    await poll_until_async(persisted_answer, timeout_s=4)
    assert disconnected_attempts == 2 and set(workspace_ids) == {room_workspace}
    assert not store.list_items(room.id).data
    start.assert_awaited_once()
