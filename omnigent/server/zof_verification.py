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
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

PAYMENT_EVIDENCE_VALIDATION = "sealed-payment-retry/2"
_CAPABILITY = "payments.idempotency"
_AGENT = "idempotency-testing-agent"
_RUNS = "/v1/standalone-runs"
_SHA = re.compile(r"[0-9a-f]{40}")
_RUN_ID = re.compile(r"arun_[0-9A-Z]{26}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_LEDGER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


class ZofVerificationError(Exception):
    """Safe to display. Upstream messages, credentials and response bodies stay private."""


class _TargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    method: str = Field(min_length=1)
    path: str = Field(min_length=1)
    status: int = Field(ge=100, le=599)
    time: AwareDatetime


class _TargetLog(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    schema_version: Literal["target-log/v1"]
    service: str = Field(min_length=1)
    source: str = Field(min_length=1)
    served_commit: str
    requests: list[_TargetRequest] = Field(default_factory=list)


@dataclass(frozen=True)
class _PaymentActivity:
    checkout_status: int
    ledger_path: str
    ledger_status: int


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


def _same_repo(value: Any, repo: str) -> bool:
    return (
        isinstance(value, str) and bool(_REPO.fullmatch(value)) and value.lower() == repo.lower()
    )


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
        if not _same_repo(repo, self.repo) or not _SHA.fullmatch(commit.lower()):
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
                    or not _same_repo(info.get("repo"), self.repo)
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
                try:
                    artifacts = _payment_artifacts(bundle, receipt, state)
                except ZofVerificationError:
                    artifacts = None  # The sealed bundle is authentic but lacks a usable record.
                if artifacts is None:
                    return replace(
                        receipt,
                        reason="The evidence does not establish a payment check on this revision.",
                    )
                results, witness = artifacts
                response = await client.get(f"{path}/artifacts/{results['artifact_id']}")
                if response.status_code in (404, 409, 410):
                    return replace(receipt, reason="The sealed payment results are unavailable.")
                items = _records(_read(response, sealed=True, expected=results["sha256"]))
                payment, activity = _payment_receipt(receipt, items, state)
                if activity is None:
                    return payment
                response = await client.get(f"{path}/artifacts/{witness['artifact_id']}")
                if _witnesses_payment(response, witness, commit, activity):
                    return payment
                return replace(
                    receipt,
                    reason="The target log does not verify this payment on the posted revision.",
                )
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
        or not _same_repo(change.get("repo"), receipt.repo)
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


def _payment_artifacts(
    bundle: dict, receipt: VerificationReceipt, state: str
) -> tuple[dict, dict] | None:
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
    evidence_refs = requirement.get("evidence_refs")
    if not isinstance(evidence_refs, list):
        return None
    # Counts for other scenarios in the same run can differ from the one-order retry.
    evidence = [
        e
        for e in _records(bundle.get("evidence"))
        if e.get("evidence_id") in evidence_refs
        and e.get("requirement_id") == requirement.get("requirement_id")
        and e.get("capability") == _CAPABILITY
    ]
    if len(evidence) != 1:
        return None
    record = evidence[0]
    target = record.get("target")
    if (
        (record.get("commit_witnessed") is not None and record["commit_witnessed"] is not True)
        or record.get("change_id") != receipt.run_id
        or record.get("verification_run_id") != receipt.verification_run_id
        or record.get("served_commit") != receipt.commit
        or not isinstance(target, dict)
        or not _same_repo(target.get("service"), receipt.repo)
        or target.get("commit") != receipt.commit
        or _record(record.get("execution")).get("status") != "completed"
    ):
        return None
    refs = _records(record.get("artifacts", []))
    manifest = _records(bundle.get("manifest", []))
    results = _sealed_ref(refs, manifest, "application/vnd.zof.agent-result.v1+json")
    witness = _sealed_ref(refs, manifest, "application/vnd.zof.target-log.v1+json")
    if (
        results is None
        or results.get("name") != f"{_AGENT}.results.json"
        or witness is None
        or type(witness.get("bytes")) is not int
        or witness["bytes"] <= 0
    ):
        return None
    return results, witness


def _sealed_ref(refs: list[dict], manifest: list[dict], media_type: str) -> dict | None:
    matches = [ref for ref in refs if ref.get("media_type") == media_type]
    if len(matches) != 1:
        return None
    ref = matches[0]
    artifact_id = ref.get("artifact_id")
    if (
        not re.fullmatch(r"art_[0-9A-HJKMNP-TV-Z]{26}", str(artifact_id))
        or not re.fullmatch(r"[0-9a-f]{64}", str(ref.get("sha256")))
        or [entry for entry in manifest if entry.get("artifact_id") == artifact_id] != [ref]
    ):
        return None
    return ref


def _witnesses_payment(
    response: httpx.Response, ref: dict, commit: str, activity: _PaymentActivity
) -> bool:
    if response.status_code in (404, 409, 410):
        return False
    response.raise_for_status()
    if len(response.content) != ref["bytes"]:
        return False
    try:
        log = _TargetLog.model_validate(_read(response, sealed=True, expected=ref["sha256"]))
    except (ZofVerificationError, ValidationError):
        return False
    # Dash names the artifact after the harness service, which can differ from the repository.
    if log.served_commit != commit or ref.get("name") != f"{log.service}.target-log.json":
        return False
    # The two payment attempts are internal to one public checkout. The following ledger
    # URL identifies its order. Both timestamps come from the target's own access log.
    checkout = None
    for request in log.requests:
        if request.method == "POST" and request.path == "/api/checkout":
            checkout = request
        elif request.method == "GET" and request.path.partition("?")[0] == "/api/lab/ledger":
            if (
                checkout is not None
                and checkout.status == activity.checkout_status
                and checkout.time <= request.time
                and request.path == activity.ledger_path
                and request.status == activity.ledger_status
            ):
                return True
            checkout = None
    return False


def _successful_status(status: Any) -> bool:
    return type(status) is int and 200 <= status < 300


def _payment_assertions_match(assertions: Any, charges: int) -> bool:
    # The store's final order response is recorded in its assertion, separately from
    # the successful internal retry. Multiple rows fail the single-charge assertions.
    if not isinstance(assertions, list) or not all(isinstance(a, dict) for a in assertions):
        return False
    single = charges == 1
    expected = {
        "ledger.charges_for_order": (1, charges, single),
        "store.outcome": ("paid", "paid", True),
        "store.charge_is_the_ledger_charge": (True, single, single),
    }
    for name, facts in expected.items():
        matches = [a for a in assertions if a.get("field") == name]
        if len(matches) != 1:
            return False
        for key, fact in zip(("expected", "actual", "passed"), facts, strict=True):
            value = matches[0].get(key)
            if type(value) is not type(fact) or value != fact:
                return False
    return True


def _payment_receipt(
    receipt: VerificationReceipt, items: list[dict], state: str
) -> tuple[VerificationReceipt, _PaymentActivity | None]:
    unknown = (
        replace(
            receipt, reason="The lost-response case has no conclusive, matching ledger evidence."
        ),
        None,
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
    charge_ids = {entry.charge_id for entry in entries}
    if len(charge_ids) != len(entries):
        return unknown
    counts = (
        output.get("expected_charges"),
        output.get("ledger_charges"),
        output.get("duplicate_charges"),
    )
    if any(type(n) is not int for n in counts) or counts != (1, len(rows), len(rows) - 1):
        return unknown
    ledger_path = f"/api/lab/ledger?order_id={order_id}"
    exchanges = [
        r
        for r in _records(output.get("requests", []))
        if (r.get("method"), r.get("path")) in (("POST", "/api/checkout"), ("GET", ledger_path))
    ]
    if len(exchanges) != 2 or [r["method"] for r in exchanges] != ["POST", "GET"]:
        return unknown
    checkout, ledger_read = exchanges
    if not _successful_status(checkout.get("status")) or not _successful_status(
        ledger_read.get("status")
    ):
        return unknown
    attempts = _records(checkout.get("attempts", []))
    passed = len(rows) == 1
    if (
        len(attempts) < 2
        or attempts[0].get("result") != "timeout"
        or output.get("fault_observed") is False
        or output.get("retry_observed") is False
        or any(
            type(a.get("amount_cents")) is not int or a["amount_cents"] != entries[0].amount_cents
            for a in attempts
        )
        or any(entry.amount_cents != entries[0].amount_cents for entry in entries)
        or len({entry.currency for entry in entries}) != 1
        or checkout.get("outcome") != "paid"
        or not _successful_status(attempts[-1].get("result"))
    ):
        return unknown
    for retry in attempts[1:]:
        if _successful_status(retry.get("result")) and (
            not isinstance(retry.get("charge_id"), str)
            or retry["charge_id"] not in charge_ids
            or (passed and retry.get("replayed") is not True)
        ):
            return unknown
    if case.get("status") != ("pass" if passed else "fail") or state != (
        "passed" if passed else "failed"
    ):
        return unknown
    if not _payment_assertions_match(case.get("assertions"), len(entries)):
        return unknown
    payment = replace(
        receipt,
        status="passed" if passed else "failed",
        ledger_charges=len(rows),
        duplicate_charges=len(rows) - 1,
        order_id=order_id,
        ledger_entries=tuple(entries),
    )
    return payment, _PaymentActivity(checkout["status"], ledger_path, ledger_read["status"])
