"""Server-side client for a payment retry check on a configured repository."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

_CAPABILITY = "payments.idempotency"
_AGENT = "idempotency-testing-agent"
_RUNS = "/v1/standalone-runs"
_SHA = re.compile(r"[0-9a-f]{40}")
_RUN_ID = re.compile(r"arun_[0-9A-Z]{26}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_LEDGER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


class ZofVerificationError(Exception):
    """Safe to display. Upstream messages, credentials and response bodies stay private."""


@dataclass(frozen=True)
class LedgerEntry:
    charge_id: str
    amount_cents: int
    currency: str


@dataclass(frozen=True)
class VerificationReceipt:
    run_id: str
    status: Literal["running", "passed", "failed", "inconclusive"]
    repo: str
    commit: str
    verification_run_id: str | None = None
    evidence_url: str | None = None
    bundle_sha256: str | None = None
    ledger_charges: int | None = None
    duplicate_charges: int | None = None
    reason: str | None = None
    order_id: str | None = None
    ledger_entries: tuple[LedgerEntry, ...] = ()


def _valid_origin(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(
            url.hostname
            and url.port != 0
            and (
                url.scheme == "https"
                or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
            )
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
            and url.path in ("", "/")
            and not any(char.isspace() or char == "\\" for char in value)
        )
    except ValueError:
        return False


def verification_repository() -> str | None:
    """Return the single repository available to this server without contacting Zof."""
    try:
        return ZofVerificationClient.from_env().repo
    except ZofVerificationError:
        return None


def _records(value: Any) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ZofVerificationError("Verification returned an invalid record.")
    return value


def _record(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ZofVerificationError("Verification returned an invalid record.")
    return value


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        raise ZofVerificationError("Verification returned an invalid record.") from None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class ZofVerificationClient:
    origin: str
    token: str = field(repr=False)
    repo: str
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> ZofVerificationClient:
        origin = os.environ.get("ZOF_VERIFICATION_URL", "").rstrip("/")
        token = os.environ.get("ZOF_VERIFICATION_TOKEN", "")
        repo = os.environ.get("ZOF_VERIFICATION_REPO", "")
        if not _valid_origin(origin) or not token or not _REPO.fullmatch(repo):
            raise ZofVerificationError("Payment verification is not configured.")
        return cls(origin, token, repo)

    def _revision(self, repo: str, commit: str) -> str:
        if repo.casefold() != self.repo.casefold() or not _SHA.fullmatch(commit.lower()):
            raise ZofVerificationError("Select a full commit from the configured repository.")
        return commit.lower()

    @asynccontextmanager
    async def _http(self) -> AsyncIterator[httpx.AsyncClient]:
        # HTTP tracing can be configured to export request headers. Keep this
        # service credential out of spans, including on error responses.
        try:
            from opentelemetry.instrumentation.utils import suppress_http_instrumentation
        except ImportError:
            tracing = nullcontext()
        else:
            tracing = suppress_http_instrumentation()
        with tracing:
            async with httpx.AsyncClient(
                base_url=self.origin,
                transport=self.transport,
                follow_redirects=False,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=15.0,
            ) as client:
                yield client

    async def start(self, repo: str, commit: str, *, idempotency_key: str) -> str:
        commit = self._revision(repo, commit)
        if not re.fullmatch(r"[!-~]{1,200}", idempotency_key):
            raise ZofVerificationError("Invalid verification request key.")
        # The target harness checks out this revision and supplies the serving target's log.
        body = {
            "repo": self.repo,
            "commit": commit,
            "capability": _CAPABILITY,
            "agent_slug": _AGENT,
            "environment": "test",
            "trigger": "api",
        }
        try:
            async with self._http() as client:
                response = await client.post(
                    _RUNS, json=body, headers={"Idempotency-Key": idempotency_key}
                )
        except httpx.HTTPError:
            raise ZofVerificationError("Verification could not be reached.") from None
        if response.status_code != 202:
            raise ZofVerificationError(
                f"Verification could not start the run (HTTP {response.status_code})."
            )
        run_id = _record(_json(response)).get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ZofVerificationError("Verification returned an invalid run ID.")
        return run_id

    async def status(self, repo: str, commit: str, run_id: str) -> VerificationReceipt:
        commit = self._revision(repo, commit)
        if not _RUN_ID.fullmatch(run_id):
            raise ZofVerificationError("Invalid verification run ID.")
        path = f"{_RUNS}/{run_id}"
        receipt = VerificationReceipt(run_id, "inconclusive", self.repo, commit)
        try:
            async with self._http() as client:
                view = _record(_read(await client.get(path)))
                info = _record(view.get("standalone"))
                if (
                    view.get("run_id") != run_id
                    or str(info.get("repo")).casefold() != self.repo.casefold()
                    or info.get("commit") != commit
                    or info.get("mode") != "verification_only"
                    or info.get("capability") != _CAPABILITY
                    or info.get("agent_slug") != _AGENT
                ):
                    raise ZofVerificationError(
                        "Verification returned a different run or revision."
                    )
                state = info.get("status")
                if state in ("queued", "running"):
                    return replace(receipt, status="running")
                if state not in ("passed", "failed"):
                    reasons = {
                        "errored": "Verification encountered an execution error.",
                        "cancelled": "The verification run was cancelled.",
                        "timed_out": "The verification run timed out.",
                        "unverifiable": "Verification could not establish this check.",
                    }
                    reason = reasons.get(
                        str(state), "Verification returned an unknown run status."
                    )
                    receipt = replace(receipt, reason=reason)
                    if state != "unverifiable":
                        return receipt
                engine_id = view.get("verification_run_id")
                if not isinstance(engine_id, str) or not re.fullmatch(
                    r"vr_[0-9A-Z]{26}", engine_id
                ):
                    return replace(
                        receipt, reason=receipt.reason or "The run has no verification record."
                    )
                bundle_path = path + "/evidence-bundle"
                if view.get("evidence_url") != bundle_path:
                    return replace(
                        receipt,
                        reason=receipt.reason or "The run has no matching evidence bundle.",
                    )
                response = await client.get(bundle_path)
                if state == "unverifiable" and response.status_code == 404:
                    return receipt
                bundle = _record(_read(response, sealed=True))
                receipt = replace(receipt, verification_run_id=engine_id)
                _verify_bundle(bundle, receipt)
                receipt = replace(
                    receipt, evidence_url=bundle_path, bundle_sha256=bundle["bundle_sha256"]
                )
                if state == "unverifiable":
                    return receipt
                if bundle.get("commit_claim"):
                    return replace(
                        receipt, reason="The target revision was declared but not verified."
                    )
                artifact = _payment_artifact(bundle, receipt, state)
                if artifact is None:
                    return replace(
                        receipt,
                        reason="The evidence does not establish a payment check on this revision.",
                    )
                items = _records(
                    _read(
                        await client.get(f"{path}/artifacts/{artifact['artifact_id']}"),
                        sealed=True,
                        expected=artifact["sha256"],
                    )
                )
                return _payment_receipt(receipt, items, state)
        except httpx.HTTPError:
            raise ZofVerificationError("Verification could not be reached.") from None


def _read(response: httpx.Response, *, sealed: bool = False, expected: str | None = None) -> Any:
    if response.status_code != 200:
        raise ZofVerificationError(
            f"Verification could not read the run or evidence (HTTP {response.status_code})."
        )
    if sealed:
        digest = _digest(response.content)
        if response.headers.get("X-Content-SHA256") != digest or (
            expected is not None and expected != digest
        ):
            raise ZofVerificationError("Verification evidence failed its integrity check.")
    return _json(response)


def _verify_bundle(bundle: dict, receipt: VerificationReceipt) -> None:
    change, result = _record(bundle.get("change")), _record(bundle.get("result"))
    if (
        bundle.get("schema_version") != "evidence-bundle/v1"
        or bundle.get("verification_run_id") != receipt.verification_run_id
        or change.get("id") != receipt.run_id
        or change.get("head_sha") != receipt.commit
        or str(change.get("repo")).casefold() != receipt.repo.casefold()
        or result.get("change_id") != receipt.run_id
        or result.get("verification_run_id") != receipt.verification_run_id
        or result.get("commit") != receipt.commit
    ):
        raise ZofVerificationError("Verification evidence belongs to a different run or revision.")
    canonical = json.dumps(
        {k: v for k, v in bundle.items() if k != "bundle_sha256"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    if bundle.get("bundle_sha256") != _digest(canonical):
        raise ZofVerificationError("Verification evidence failed its integrity check.")


def _payment_artifact(bundle: dict, receipt: VerificationReceipt, state: str) -> dict | None:
    result = bundle["result"]
    if result.get("status") != {"passed": "VERIFIED", "failed": "FAILED"}[state]:
        return None
    requirements = [
        r for r in _records(result.get("requirements")) if r.get("capability") == _CAPABILITY
    ]
    if (
        len(requirements) != 1
        or requirements[0].get("status") != {"passed": "ESTABLISHED", "failed": "FAILED"}[state]
    ):
        return None
    requirement = requirements[0]
    # Counts for other scenarios in the same run can differ from the one-order retry.
    evidence = [
        e
        for e in _records(bundle.get("evidence"))
        if e.get("evidence_id") in (requirement.get("evidence_refs") or [])
        and e.get("requirement_id") == requirement.get("requirement_id")
        and e.get("capability") == _CAPABILITY
    ]
    if len(evidence) != 1:
        return None
    record = evidence[0]
    if (
        record.get("commit_witnessed") is False
        or record.get("change_id") != receipt.run_id
        or record.get("verification_run_id") != receipt.verification_run_id
        or record.get("served_commit") != receipt.commit
        or _record(record.get("target")).get("commit") != receipt.commit
        or _record(record.get("execution")).get("status") != "completed"
    ):
        return None
    refs = [
        a
        for a in _records(record.get("artifacts"))
        if a.get("name") == f"{_AGENT}.results.json"
        and a.get("media_type") == "application/vnd.zof.agent-result.v1+json"
    ]
    if len(refs) != 1 or refs[0] not in _records(bundle.get("manifest")):
        return None
    ref = refs[0]
    if not re.fullmatch(r"art_[0-9A-Z]{26}", str(ref.get("artifact_id"))) or not re.fullmatch(
        r"[0-9a-f]{64}", str(ref.get("sha256"))
    ):
        return None
    return ref


def _payment_receipt(
    receipt: VerificationReceipt, items: list[dict], state: str
) -> VerificationReceipt:
    unknown = replace(
        receipt, reason="The lost-response case has no conclusive, matching ledger evidence."
    )
    cases = [
        i
        for i in items
        if i.get("agent_slug") == _AGENT
        and isinstance(i.get("output"), dict)
        and i["output"].get("check") == "lost-response"
    ]
    if len(cases) != 1:
        return unknown
    case = cases[0]
    output = case["output"]
    orders, ledger = output.get("order_ids"), output.get("ledger")
    if (
        not isinstance(orders, list)
        or len(orders) != 1
        or not isinstance(orders[0], str)
        or not isinstance(ledger, dict)
    ):
        return unknown
    order_id = orders[0]
    if not _LEDGER_ID.fullmatch(order_id) or set(ledger) != {order_id}:
        return unknown
    rows = ledger[order_id]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        return unknown
    entries = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.get("kind") != "charge"
            or row.get("order_id") != order_id
        ):
            return unknown
        charge, cents, currency = (
            row.get("charge_id"),
            row.get("amount_cents"),
            row.get("currency"),
        )
        if (
            not isinstance(charge, str)
            or not _LEDGER_ID.fullmatch(charge)
            or type(cents) is not int
            or not 1 <= cents <= 999999999
            or not isinstance(currency, str)
            or not re.fullmatch(r"[A-Za-z]{3}", currency)
        ):
            return unknown
        entries.append(LedgerEntry(charge, cents, currency.upper()))
    if len({entry.charge_id for entry in entries}) != len(entries):
        return unknown
    counts = (
        output.get("expected_charges"),
        output.get("ledger_charges"),
        output.get("duplicate_charges"),
    )
    if any(type(n) is not int for n in counts) or counts != (1, len(rows), len(rows) - 1):
        return unknown
    # The fixture logs both the lost response and the retry on one checkout.
    exchanges = [
        r
        for r in _records(output.get("requests", []))
        if r.get("method") == "POST" and r.get("path") == "/api/checkout"
    ]
    if len(exchanges) != 1:
        return unknown
    attempts = _records(exchanges[0].get("attempts", []))
    if (
        len(attempts) < 2
        or attempts[0].get("result") != "timeout"
        or type(attempts[0].get("amount_cents")) is not int
        or any(entry.amount_cents != attempts[0]["amount_cents"] for entry in entries)
        or len({entry.currency for entry in entries}) != 1
        or not any(
            a.get("amount_cents") == attempts[0]["amount_cents"] and type(a.get("result")) is int
            for a in attempts[1:]
        )
    ):
        return unknown
    passed = len(rows) == 1
    if case.get("status") != ("pass" if passed else "fail") or state != (
        "passed" if passed else "failed"
    ):
        return unknown
    return replace(
        receipt,
        status="passed" if passed else "failed",
        ledger_charges=len(rows),
        duplicate_charges=len(rows) - 1,
        order_id=order_id,
        ledger_entries=tuple(entries),
    )
