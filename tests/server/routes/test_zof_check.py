"""Session authorization, revision binding and durable Zof replies."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import generate_agent_id
from omnigent.entities import ConversationItem, MessageData, NewConversationItem
from omnigent.entities.conversation import ZOF_VERIFICATION_EVENT, ResourceEventData
from omnigent.errors import OmnigentError
from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes._sessions.helpers import (
    _build_new_item,
    _parse_external_conversation_item,
)
from omnigent.server.routes.imports import ImportItemInput
from omnigent.server.routes.sessions import routes_zof_check
from omnigent.server.routes.sessions.routes_zof_check import _revision
from omnigent.server.schemas import SessionEventInput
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
from tests.server import test_zof_verification as evidence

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


def test_transcript_ingress_preserves_verification_events_as_references() -> None:
    marker = {
        "event_type": ZOF_VERIFICATION_EVENT,
        "resource_type": "zof_check",
        "resource_id": "original",
        "resource": {"status": "running"},
    }
    copies = (
        _build_new_item(SessionEventInput(type="resource_event", data=marker), "turn"),
        _parse_external_conversation_item(
            SessionEventInput(
                type="external_conversation_item",
                data={"item_type": "resource_event", "item_data": marker},
            )
        ),
        ImportItemInput(type="resource_event", response_id="turn", data=marker).to_item(),
    )
    for copy in copies:
        assert isinstance(copy.data, ResourceEventData)
        assert copy.data.event_type == "zof.verification.reference"
        assert copy.data.resource_id == "original" and copy.data.resource == marker["resource"]


def test_historical_terminal_marker_identifies_its_original_companion() -> None:
    key = "a" * 32
    result_id = routes_zof_check._item_key(key, "result")
    posted = routes_zof_check.PostedCheck(
        source_item_id="source", repo=_REPO, commit=_COMMIT, run_id=_RUN, status="passed"
    )
    old_marker = routes_zof_check._marker(result_id, posted)
    item = ConversationItem(
        id=result_id,
        type=old_marker.type,
        response_id=old_marker.response_id,
        status="completed",
        data=old_marker.data,
        created_at=1,
    )
    receipt = routes_zof_check._read_marker(item, key, "source", _REPO, _COMMIT)
    assert receipt.result_item_id == result_id
    assert receipt.legacy_answer_item_id == routes_zof_check._item_key(key, "answer")
    with pytest.raises(OmnigentError, match="saved record"):
        routes_zof_check._read_marker(item, "b" * 32, "source", _REPO, _COMMIT)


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
    async with aclosing(
        session_stream.subscribe(session.id, ready_event={"type": "ready"})
    ) as live:
        await anext(live)
        starts = await asyncio.gather(*(auth_client.post(url, headers=editor) for _ in range(2)))
        pending_event = await asyncio.wait_for(anext(live), timeout=2)
    assert all(r.status_code == 200 and r.json()["status"] == "running" for r in starts)
    started = starts[0]
    assert started.json()["result_item_id"] is None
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
    async with aclosing(
        session_stream.subscribe(session.id, ready_event={"type": "ready"})
    ) as live:
        await anext(live)
        fresh_app = await client.get(url)
        event = await asyncio.wait_for(anext(live), timeout=2)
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
    ordinary = ResourceEventData(
        event_type="session.resource.created",
        resource_type="file",
        resource_id="file-1",
        resource={"name": "notes.txt"},
    )
    store.append(
        session.id,
        [NewConversationItem(type="resource_event", response_id=session.id, data=ordinary)],
    )
    monkeypatch.delenv("ZOF_VERIFICATION_URL")
    history = (await auth_client.get(f"/v1/sessions/{session.id}/items", headers=viewer)).json()[
        "data"
    ]
    _, pending, terminal, file_event = history
    assert file_event["resource"] == {"name": "notes.txt"}
    snapshot = await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)
    assert snapshot.status_code == 200
    nested = {item["id"]: item["data"] for item in snapshot.json()["items"]}
    assert pending_event["type"] == event["type"] == "response.output_item.done"
    assert pending_event["item"] == pending and event["item"] == terminal
    for marker, done in [(pending, False), (terminal, True)]:
        assert nested[marker["id"]]["resource"] == {"terminal": done}
        assert marker == {
            "id": marker["id"],
            "response_id": marker["id"],
            "created_at": marker["created_at"],
            "type": "resource_event",
            "status": "completed",
            "event_type": ZOF_VERIFICATION_EVENT,
            "resource_type": "zof_check",
            "resource_id": posted.id,
            "resource": {"terminal": done},
        }
    assert terminal["id"] == receipt["result_item_id"] == terminal["response_id"]
    assert receipt["legacy_answer_item_id"] is None
    assert "evidence_validation" not in receipt
    saved = store.get_item(session.id, terminal["id"])
    assert saved is not None and isinstance(saved.data, ResourceEventData)
    assert saved.data.resource == {
        **{key: value for key, value in receipt.items() if value is not None},
        "evidence_validation": "sealed-payment-retry/2",
    }
    assert "/private/bundle" not in str(terminal)
    assert store.list_items(other.id).data == []


@pytest.mark.parametrize(
    "case", ["sealed", "unqualified", "unavailable", "changed-bundle", "changed-engine", "revoked"]
)
async def test_historical_receipt_uses_current_evidence_for_its_original_run(
    case: str, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    items, bundle = evidence.records(1 if case == "unqualified" else 2)
    if case == "unqualified":
        items[-1]["output"]["requests"][0]["attempts"][-1]["result"] = 503
        bundle["manifest"][0]["sha256"] = evidence.hashed(evidence.encoded(items))
    bundle["bundle_sha256"] = evidence.hashed(evidence.encoded(bundle))

    def read(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if case == "unavailable":
            assert request.url.path == evidence.PATH
            return httpx.Response(404)
        if case == "revoked" and request.url.path == evidence.PATH + "/artifacts/" + evidence.LOG:
            assert grants.revoke(reader, room.id)
        return {
            evidence.PATH: httpx.Response(
                200, json=evidence.run_view("passed" if case == "unqualified" else "failed")
            ),
            evidence.PATH + "/evidence-bundle": evidence.sealed(evidence.encoded(bundle)),
            evidence.PATH + "/artifacts/" + evidence.ART: evidence.sealed(evidence.encoded(items)),
            evidence.PATH + "/artifacts/" + evidence.LOG: evidence.sealed(
                evidence.encoded(evidence.recorded_log())
            ),
        }[request.url.path]

    monkeypatch.setattr(ZofVerificationClient, "from_env", lambda: evidence.client(read))
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation()
    grants = SqlAlchemyPermissionStore(db_uri)
    reader = "reader@example.test"
    grants.ensure_user(reader)
    grants.grant(reader, room.id, LEVEL_READ)
    message = MessageData(
        role="user",
        content=[
            {
                "type": "input_text",
                "text": f"https://github.com/{evidence.REPO}/commit/{evidence.SHA}",
            }
        ],
    )
    (posted,) = store.append(
        room.id, [NewConversationItem(type="message", response_id=room.id, data=message)]
    )
    key = routes_zof_check._item_key(
        "zof-check-v1",
        str(current_workspace_id()),
        room.id,
        posted.id,
        evidence.REPO,
        evidence.SHA,
    )
    result_id = routes_zof_check._item_key(key, "result")
    answer_id = routes_zof_check._item_key(key, "answer")
    old = routes_zof_check.PostedCheck(
        source_item_id=posted.id,
        repo=evidence.REPO,
        commit=evidence.SHA,
        run_id=evidence.RUN,
        status="passed",
        verification_run_id="vr_" + "C" * 26 if case == "changed-engine" else evidence.ENGINE,
        bundle_sha256="0" * 64 if case == "changed-bundle" else bundle["bundle_sha256"],
        order_id="historical-order",
        ledger_charges=1,
        ledger_entries=(LedgerEntry("historical-charge", 500, "USD"),),
    )
    store.append(
        room.id,
        [
            routes_zof_check._marker(result_id, old),
            NewConversationItem(
                stable_id=answer_id,
                response_id=result_id,
                type="message",
                data=MessageData(
                    role="assistant",
                    agent="helper",
                    content=[{"type": "output_text", "text": "Previous result"}],
                ),
            ),
        ],
    )
    before = store.list_items(room.id).data
    response = await auth_client.get(
        f"/v1/sessions/{room.id}/items/{posted.id}/zof-check",
        headers={"X-Forwarded-Email": reader},
    )
    assert store.list_items(room.id).data == before
    assert "historical-order" not in response.text and "historical-charge" not in response.text
    if case == "revoked":
        assert response.status_code == 404 and "charge-0" not in response.text
        return
    assert response.status_code == 200
    receipt = response.json()
    assert (
        receipt["source_item_id"],
        receipt["run_id"],
        receipt["result_item_id"],
        receipt["legacy_answer_item_id"],
    ) == (posted.id, evidence.RUN, result_id, answer_id)
    if case == "sealed":
        assert receipt["status"] == "failed" and receipt["duplicate_charges"] == 1
        assert [entry["charge_id"] for entry in receipt["ledger_entries"]] == [
            "charge-0",
            "charge-1",
        ]
    else:
        assert receipt["status"] == "inconclusive" and receipt["reason"]
        assert receipt["order_id"] is None and receipt["ledger_entries"] == []
        assert receipt["ledger_charges"] is None and receipt["duplicate_charges"] is None


@pytest.mark.parametrize(
    "case",
    [
        "generated",
        "human",
        "other-agent",
        "different-answer-id",
        "different-result-id",
        "quoted-header",
        "edited-footer",
        "extra-block",
    ],
)
async def test_history_projects_only_the_original_payment_reply(
    case: str, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(17):
        agent_id = generate_agent_id()
        SqlAlchemyAgentStore(db_uri).create(
            agent_id, name="helper", bundle_location="test:///bundle"
        )
        parent = store.create_conversation(agent_id=agent_id)
        room = store.create_conversation(
            agent_id=agent_id, kind="sub_agent", parent_conversation_id=parent.id
        )
        (source,) = store.append(
            room.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=room.id,
                    data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
                )
            ],
        )
        key = routes_zof_check._item_key("zof-check-v1", "17", room.id, source.id, _REPO, _COMMIT)
        answer_id = routes_zof_check._item_key(key, "answer")
        result_id = routes_zof_check._item_key(key, "result")
        footer = f"[View verification receipt](#zof-receipt-{source.id})"
        text = (
            f"Zof · Failed — payment retry after a lost response\n\n`{_REPO}` at `{_COMMIT}`"
            f"\n\nRun `{_RUN}`\n\nOrder `order-1`\n\nLedger charges: 2. Duplicate charges: 1."
            "\n\nTotal charged: USD 2.14\n\n- Charge `charge-1` · USD 1.07"
            f"\n- Charge `charge-2` · USD 1.07\n\n{footer}"
        )
        if case == "quoted-header":
            text = "> " + text
        if case == "edited-footer":
            text += " (for discussion)"
        content = [{"type": "output_text", "text": text}]
        if case == "extra-block":
            content.append({"type": "output_text", "text": "My own notes."})
        reply = NewConversationItem(
            type="message",
            stable_id=None if case == "different-answer-id" else answer_id,
            response_id=room.id if case == "different-result-id" else result_id,
            data=MessageData(
                role="user" if case == "human" else "assistant",
                agent={"human": None, "other-agent": "helper"}.get(case, "Zof"),
                content=content,
            ),
        )
        (answer,) = store.append(room.id, [reply])
        expected = [{"type": "output_text", "text": footer}] if case == "generated" else content
        # A one-item page carries no companion marker from which to infer provenance.
        page = await client.get(
            f"/v1/sessions/{room.id}/items", params={"after": source.id, "limit": 1}
        )
        assert page.status_code == 200
        (visible,) = page.json()["data"]
        assert visible["id"] == answer.id and visible["content"] == expected
        snapshot = await client.get(f"/v1/sessions/{room.id}")
        assert snapshot.status_code == 200
        assert (
            next(
                item["data"]["content"]
                for item in snapshot.json()["items"]
                if item["id"] == answer.id
            )
            == expected
        )
        saved = store.get_item(room.id, answer.id)
        assert saved is not None and saved.to_api_dict()["content"] == expected
        assert isinstance(saved.data, MessageData) and saved.data.content == content
        children = await client.get(f"/v1/sessions/{parent.id}/child_sessions")
        assert children.status_code == 200
        preview = children.json()["data"][0]["last_message_preview"]
        if case == "generated":
            assert preview == footer
        else:
            assert preview.startswith(text.splitlines()[0])


@pytest.mark.parametrize("cached", [False, True], ids=["awaited", "cached"])
async def test_receipt_requires_read_access_at_disclosure(
    cached: bool, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", _REPO)
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    room = store.create_conversation()
    actor = "editor@example.test"
    grants.ensure_user(actor)
    grants.grant(actor, room.id, LEVEL_OWNER)
    (source,) = store.append(
        room.id,
        [
            NewConversationItem(
                type="message",
                response_id=room.id,
                data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
            )
        ],
    )
    path = f"/v1/sessions/{room.id}/items/{source.id}/zof-check"
    headers = {"X-Forwarded-Email": actor}
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))

    async def finish(
        self: ZofVerificationClient, repo: str, commit: str, run_id: str
    ) -> VerificationReceipt:
        if not cached:
            assert grants.revoke(actor, room.id)
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            order_id="saved-order",
            ledger_entries=(LedgerEntry("saved-charge", 107, "USD"),),
        )

    monkeypatch.setattr(ZofVerificationClient, "status", finish)
    if cached:
        saved = await auth_client.post(path, headers=headers)
        assert saved.status_code == 200
        result_id = saved.json()["result_item_id"]
        get_item = SqlAlchemyConversationStore.get_item

        def read_then_revoke(
            self: SqlAlchemyConversationStore, conversation_id: str, item_id: str
        ) -> ConversationItem | None:
            item = get_item(self, conversation_id, item_id)
            if conversation_id == room.id and item_id == result_id:
                assert grants.revoke(actor, room.id)
            return item

        with monkeypatch.context() as patch:
            patch.setattr(SqlAlchemyConversationStore, "get_item", read_then_revoke)
            response = await auth_client.get(path, headers=headers)
    else:
        response = await auth_client.post(path, headers=headers)

    assert response.status_code == 404
    assert "saved-order" not in response.text and "saved-charge" not in response.text
    grants.grant(actor, room.id, LEVEL_READ)
    restored = await auth_client.get(path, headers=headers)
    assert restored.status_code == 200
    assert restored.json()["order_id"] == "saved-order"
    assert restored.json()["ledger_entries"] == [
        {"charge_id": "saved-charge", "amount_cents": 107, "currency": "USD"}
    ]


@pytest.mark.parametrize(
    ("current_repo", "expected_status"),
    [(None, 404), ("example/another", 404), (_REPO.upper(), 200)],
    ids=["disabled", "changed", "same-repository"],
)
async def test_pending_receipt_requires_current_repository_at_disclosure(
    current_repo: str | None,
    expected_status: int,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", _REPO)
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation()
    message = MessageData(role="user", content=[{"type": "input_text", "text": _LINK}])
    (source,) = store.append(
        room.id, [NewConversationItem(type="message", response_id=room.id, data=message)]
    )
    path = f"/v1/sessions/{room.id}/items/{source.id}/zof-check"
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    assert (await client.post(path)).json()["status"] == "running"

    def finish(repo: str, commit: str, run_id: str) -> VerificationReceipt:
        if current_repo is None:
            monkeypatch.delenv("ZOF_VERIFICATION_REPO")
        else:
            monkeypatch.setenv("ZOF_VERIFICATION_REPO", current_repo)
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            order_id="recorded-order",
            ledger_entries=(LedgerEntry("recorded-charge", 107, "USD"),),
        )

    status.side_effect = finish
    response = await client.get(path)
    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["order_id"] == "recorded-order"
    else:
        assert "recorded-order" not in response.text and "recorded-charge" not in response.text
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", _REPO)
    restored = await client.get(path)
    assert restored.status_code == 200 and restored.json()["ledger_entries"] == [
        {"charge_id": "recorded-charge", "amount_cents": 107, "currency": "USD"}
    ]
    assert status.await_count == 2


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
            items = store.list_items(room.id).data
            terminal = [
                item.data.resource
                for item in items
                if isinstance(item.data, ResourceEventData)
                and item.data.resource
                and item.data.resource.get("status") == "passed"
            ]
            return len(terminal) == 1 and terminal[0]["ledger_entries"] == [
                {"charge_id": "charge-1", "amount_cents": 4900, "currency": "USD"}
            ]

    # Inspect persistence directly: nobody polls the API or reconnects to a stream.
    await poll_until_async(persisted_answer, timeout_s=4)
    assert disconnected_attempts == 2 and set(workspace_ids) == {room_workspace}
    assert not store.list_items(room.id).data
    start.assert_awaited_once()
