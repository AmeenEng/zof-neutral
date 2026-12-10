"""Contract tests for the server's payment verification client."""

import hashlib
import json

import httpx
import pytest

from omnigent.server.zof_verification import (
    LedgerEntry,
    ZofVerificationClient,
    ZofVerificationError,
    verification_repository,
)

SHA = "a" * 40
REPO = "sample/payments"
RUN = "arun_" + "A" * 26
ENGINE = "vr_" + "B" * 26
ART = "art_" + "C" * 26
LOG = "art_" + "F" * 26
EV = "ev_" + "D" * 26
REQ = "req_" + "E" * 26
CAP = "payments.idempotency"
AGENT = "idempotency-testing-agent"
RUNS = "/v1/standalone-runs"
PATH = f"{RUNS}/{RUN}"


def client(handler):
    return ZofVerificationClient(
        "https://verification.example",
        "fixture-credential",
        REPO,
        transport=httpx.MockTransport(handler),
    )


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def hashed(raw):
    return hashlib.sha256(raw).hexdigest()


def sealed(raw):
    return httpx.Response(200, content=raw, headers={"X-Content-SHA256": hashed(raw)})


def run_view(state):
    return {
        "run_id": RUN,
        "standalone": {
            "repo": REPO,
            "commit": SHA,
            "mode": "verification_only",
            "capability": CAP,
            "agent_slug": AGENT,
            "status": state,
        },
        "verification_run_id": ENGINE,
        "evidence_url": PATH + "/evidence-bundle",
    }


def recorded_log():
    return {
        "schema_version": "target-log/v1",
        "service": "checkout-fixture",
        "served_commit": SHA,
        "source": "fixture access log",
        "requests": [
            {
                "method": "POST",
                "path": "/api/checkout",
                "status": 200,
                "time": "2026-01-01T00:00:01Z",
            },
            {
                "method": "GET",
                "path": "/api/lab/ledger?order_id=order1",
                "status": 200,
                "time": "2026-01-01T00:00:02Z",
            },
        ],
    }


def records(charges):
    passed = charges == 1
    outcome = {
        "agent_slug": AGENT,
        "status": "pass" if passed else "fail",
        "assertions": [
            {
                "field": "ledger.charges_for_order",
                "expected": 1,
                "actual": charges,
                "passed": passed,
            },
            {"field": "store.outcome", "expected": "paid", "actual": "paid", "passed": True},
            {
                "field": "store.charge_is_the_ledger_charge",
                "expected": True,
                "actual": passed,
                "passed": passed,
            },
        ],
        "output": {
            "check": "lost-response",
            "order_ids": ["order1"],
            "expected_charges": 1,
            "ledger_charges": charges,
            "duplicate_charges": charges - 1,
            "ledger": {
                "order1": [
                    {
                        "order_id": "order1",
                        "kind": "charge",
                        "charge_id": f"charge-{i}",
                        "amount_cents": 4900,
                        "currency": "usd",
                    }
                    for i in range(charges)
                ]
            },
            "requests": [
                {
                    "method": "POST",
                    "path": "/api/checkout",
                    "status": 200,
                    "outcome": "paid",
                    "attempts": [
                        {"result": "timeout", "amount_cents": 4900},
                        {
                            "result": 201,
                            "amount_cents": 4900,
                            "replayed": passed,
                            "charge_id": f"charge-{charges - 1}",
                        },
                    ],
                },
                {"method": "GET", "path": "/api/lab/ledger?order_id=order1", "status": 200},
            ],
        },
    }
    items = [
        {
            "agent_slug": AGENT,
            "status": "pass" if passed else "fail",
            "output": {"check": "concurrent", "duplicate_charges": 0 if passed else 4},
        },
        outcome,
    ]
    artifact = {
        "artifact_id": ART,
        "sha256": hashed(encoded(items)),
        "name": AGENT + ".results.json",
        "media_type": "application/vnd.zof.agent-result.v1+json",
    }
    log_bytes = encoded(recorded_log())
    witness = {
        "artifact_id": LOG,
        "sha256": hashed(log_bytes),
        "bytes": len(log_bytes),
        "name": "checkout-fixture.target-log.json",
        "media_type": "application/vnd.zof.target-log.v1+json",
    }
    bundle = {
        "schema_version": "evidence-bundle/v1",
        "verification_run_id": ENGINE,
        "change": {"id": RUN, "repo": REPO, "head_sha": SHA},
        "manifest": [artifact, witness],
        "result": {
            "change_id": RUN,
            "verification_run_id": ENGINE,
            "commit": SHA,
            "status": "VERIFIED" if passed else "FAILED",
            "requirements": [
                {
                    "requirement_id": REQ,
                    "capability": CAP,
                    "status": "ESTABLISHED" if passed else "FAILED",
                    "evidence_refs": [EV],
                }
            ],
        },
        "evidence": [
            {
                "evidence_id": EV,
                "requirement_id": REQ,
                "capability": CAP,
                "change_id": RUN,
                "verification_run_id": ENGINE,
                "target": {"service": REPO.upper(), "commit": SHA},
                "execution": {"status": "completed"},
                "served_commit": SHA,
                "artifacts": [artifact, witness],
            }
        ],
    }
    return items, bundle


@pytest.mark.asyncio
async def test_start_pins_harness_revision_and_passes_idempotency_key():
    calls = []

    def post(request):
        calls.append(request)
        assert request.url.path == RUNS
        assert request.headers["Idempotency-Key"] == "post-1"
        assert request.headers["authorization"] == "Bearer fixture-credential"
        assert json.loads(request.content) == {
            "repo": REPO,
            "commit": SHA,
            "environment": "test",
            "agent_slug": AGENT,
            "capability": CAP,
            "trigger": "api",
        }
        return httpx.Response(202, json={"run_id": RUN})

    api = client(post)
    assert await api.start(REPO, SHA.upper(), idempotency_key="post-1") == RUN
    for repo, sha in [("sample/other", SHA), (REPO, "main"), (REPO, SHA[:7])]:
        with pytest.raises(ZofVerificationError):
            await api.start(repo, sha, idempotency_key="post-1")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_verifier_credentials_stay_out_of_http_tracing():
    tracing = pytest.importorskip("opentelemetry.instrumentation.utils")
    observed = []

    def handle(request):
        observed.append((request.method, tracing.is_http_instrumentation_enabled()))
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": RUN})
        return httpx.Response(200, json=run_view("running"))

    api = client(handle)
    before = tracing.is_http_instrumentation_enabled()
    run_id = await api.start(REPO, SHA, idempotency_key="post-1")
    await api.status(REPO, SHA, run_id)
    assert observed == [("POST", False), ("GET", False)]
    assert tracing.is_http_instrumentation_enabled() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("charges", [1, 2])
async def test_reads_bound_sealed_case(charges):
    items, bundle = records(charges)
    state = "passed" if charges == 1 else "failed"
    if charges == 1:
        bundle["evidence"][0]["commit_witnessed"] = None
    bundle["bundle_sha256"] = hashed(encoded(bundle))
    calls = []

    def get(request):
        calls.append(request.url.path)
        assert request.url.host == "verification.example"
        assert request.headers["authorization"] == "Bearer fixture-credential"
        return {
            PATH: httpx.Response(200, json=run_view(state)),
            PATH + "/evidence-bundle": sealed(encoded(bundle)),
            PATH + "/artifacts/" + ART: sealed(encoded(items)),
            PATH + "/artifacts/" + LOG: sealed(encoded(recorded_log())),
        }[request.url.path]

    receipt = await client(get).status(REPO, SHA, RUN)
    assert receipt.status == state
    assert receipt.order_id == "order1"
    assert receipt.ledger_entries == tuple(
        LedgerEntry(f"charge-{i}", 4900, "USD") for i in range(charges)
    )
    assert receipt.ledger_charges == charges and receipt.duplicate_charges == charges - 1
    assert (
        receipt.bundle_sha256 == bundle["bundle_sha256"] and receipt.verification_run_id == ENGINE
    )
    assert calls == [
        PATH,
        PATH + "/evidence-bundle",
        PATH + "/artifacts/" + ART,
        PATH + "/artifacts/" + LOG,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "other-repo",
        "missing-repo",
        "missing-log",
        "two-logs",
        "missing-manifest",
        "invalid-manifest",
        "ambiguous-id",
        "different-ref",
    ],
)
async def test_target_log_must_belong_to_selected_evidence(fault):
    _, bundle = records(2)
    record = bundle["evidence"][0]
    witness = record["artifacts"][1]
    if fault == "other-repo":
        record["target"]["service"] = "other/payments"
    elif fault == "missing-repo":
        del record["target"]["service"]
    elif fault == "missing-log":
        record["artifacts"].remove(witness)
    elif fault == "two-logs":
        record["artifacts"].append(witness)
    elif fault == "missing-manifest":
        bundle["manifest"].remove(witness)
    elif fault == "invalid-manifest":
        bundle["manifest"] = None
    elif fault == "ambiguous-id":
        bundle["manifest"].append({**witness, "sha256": "0" * 64})
    else:
        bundle["manifest"][1] = {**witness, "name": "different.target-log.json"}
    bundle["bundle_sha256"] = hashed(encoded(bundle))

    def get(request):
        return {
            PATH: httpx.Response(200, json=run_view("failed")),
            PATH + "/evidence-bundle": sealed(encoded(bundle)),
        }[request.url.path]

    receipt = await client(get).status(REPO, SHA, RUN)
    assert receipt.status == "inconclusive" and receipt.bundle_sha256 == bundle["bundle_sha256"]
    assert receipt.ledger_charges is None and receipt.ledger_entries == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "other-sha",
        "wrong-schema",
        "other-service",
        "invalid-request",
        "no-checkout",
        "other-order",
        "different-checkout-status",
        "reversed",
        "earlier-ledger",
        "missing-source",
        "wrong-length",
        "wire-hash",
        "manifest-hash",
        "unavailable",
    ],
)
async def test_verifies_target_log_bytes_and_served_revision(fault):
    items, bundle = records(1)
    log = recorded_log()
    if fault == "other-sha":
        log["served_commit"] = "b" * 40
    elif fault == "wrong-schema":
        log["schema_version"] = "target-log/v2"
    elif fault == "other-service":
        log["service"] = "other-fixture"
    elif fault == "invalid-request":
        log["requests"][0]["time"] = "yesterday"
    elif fault == "no-checkout":
        log["requests"].pop(0)
    elif fault == "other-order":
        log["requests"][1]["path"] = "/api/lab/ledger?order_id=another"
    elif fault == "different-checkout-status":
        log["requests"][0]["status"] = 201
    elif fault == "reversed":
        log["requests"].reverse()
    elif fault == "earlier-ledger":
        log["requests"][1]["time"] = "2026-01-01T00:00:00Z"
    elif fault == "missing-source":
        del log["source"]
    raw = encoded(log)
    witness = bundle["manifest"][1]
    witness["bytes"] = len(raw) + (fault == "wrong-length")
    witness["sha256"] = "0" * 64 if fault == "manifest-hash" else hashed(raw)
    bundle["bundle_sha256"] = hashed(encoded(bundle))
    log_response = httpx.Response(404) if fault == "unavailable" else sealed(raw)
    if fault == "wire-hash":
        log_response.headers["X-Content-SHA256"] = "0" * 64

    def get(request):
        return {
            PATH: httpx.Response(200, json=run_view("passed")),
            PATH + "/evidence-bundle": sealed(encoded(bundle)),
            PATH + "/artifacts/" + ART: sealed(encoded(items)),
            PATH + "/artifacts/" + LOG: log_response,
        }[request.url.path]

    receipt = await client(get).status(REPO, SHA, RUN)
    assert receipt.status == "inconclusive" and receipt.verification_run_id == ENGINE
    assert receipt.bundle_sha256 == bundle["bundle_sha256"]
    assert receipt.ledger_charges is None and receipt.ledger_entries == ()


@pytest.mark.parametrize("status", [404, 409, 410, 503])
async def test_results_artifact_unavailable(status):
    _, bundle = records(1)
    bundle["bundle_sha256"] = hashed(encoded(bundle))

    def get(request):
        return {
            PATH: httpx.Response(200, json=run_view("passed")),
            PATH + "/evidence-bundle": sealed(encoded(bundle)),
            PATH + "/artifacts/" + ART: httpx.Response(status),
        }[request.url.path]

    if status == 503:
        with pytest.raises(ZofVerificationError):
            await client(get).status(REPO, SHA, RUN)
        return
    receipt = await client(get).status(REPO, SHA, RUN)
    assert receipt.status == "inconclusive" and receipt.bundle_sha256 == bundle["bundle_sha256"]
    assert receipt.verification_run_id == ENGINE and receipt.ledger_entries == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "wrong-commit", "wrong-engine", "wire-hash", "bundle-hash"]
)
async def test_unverifiable_retains_only_bound_bundle_provenance(fault):
    view = run_view("unverifiable")
    view["result"] = {"reason": "Untrusted upstream explanation"}
    _, bundle = records(1)
    bundle["result"].update(status="INCOMPLETE", requirements=[])
    if fault == "wrong-commit":
        bundle["change"]["head_sha"] = "b" * 40
    if fault == "wrong-engine":
        bundle["result"]["verification_run_id"] = "vr_" + "F" * 26
    bundle["bundle_sha256"] = "0" * 64 if fault == "bundle-hash" else hashed(encoded(bundle))
    response = sealed(json.dumps(bundle, indent=2).encode())
    if fault == "wire-hash":
        response.headers["X-Content-SHA256"] = "0" * 64
    seen = []

    def get(request):
        seen.append(request.url.path)
        return {PATH: httpx.Response(200, json=view), PATH + "/evidence-bundle": response}[
            request.url.path
        ]

    if fault:
        with pytest.raises(ZofVerificationError):
            await client(get).status(REPO, SHA, RUN)
    else:
        receipt = await client(get).status(REPO, SHA, RUN)
        assert receipt.status == "inconclusive"
        assert receipt.reason == "Verification could not establish this check."
        assert (
            receipt.verification_run_id == ENGINE
            and receipt.evidence_url == PATH + "/evidence-bundle"
        )
        assert (
            receipt.bundle_sha256
            == bundle["bundle_sha256"]
            != response.headers["X-Content-SHA256"]
        )
        assert receipt.ledger_charges is None and receipt.ledger_entries == ()
    assert seen == [PATH, PATH + "/evidence-bundle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["engine", "url", "unpublished"])
async def test_unverifiable_without_bundle_keeps_existing_receipt(missing):
    view = run_view("unverifiable")
    if missing == "engine":
        view["verification_run_id"] = None
    if missing == "url":
        view["evidence_url"] = "https://outside.example/receipt"
    seen = []

    def get(request):
        assert request.url.host == "verification.example"
        seen.append(request.url.path)
        if request.url.path == PATH:
            return httpx.Response(200, json=view)
        return httpx.Response(404)

    receipt = await client(get).status(REPO, SHA, RUN)
    assert (
        receipt.status == "inconclusive"
        and receipt.reason == "Verification could not establish this check."
    )
    assert (
        receipt.verification_run_id is None
        and receipt.bundle_sha256 is None
        and receipt.evidence_url is None
    )
    assert seen == ([PATH, PATH + "/evidence-bundle"] if missing == "unpublished" else [PATH])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "different-run",
        "other-evidence",
        "redirect",
        "tampered",
        "case-missing",
        "commit-declared",
        "other-revision",
        "receipt-mismatch",
        "case-mismatch",
        "missing-amount",
        "absent-retry",
        "unpaid",
        "unsuccessful-retry",
        "different-retry-charge",
        "not-replayed",
        "missing-replay",
        "store-charge-mismatch",
        "missing-store-charge",
        "wrong-asserted-count",
        "other-order-read",
        "unwitnessed",
        "no-target-log",
        "unsafe-id",
        "too-many-charges",
    ],
)
async def test_requires_run_revision_and_sealed_lost_response(fault):
    view = run_view("passed")
    items, bundle = records(1)
    if fault == "different-run":
        view["standalone"]["repo"] = "sample/another"
    if fault == "other-evidence":
        view["evidence_url"] = "https://outside.example/receipt"
    if fault == "commit-declared":
        bundle["commit_claim"] = "Commit declared, not verified"
    if fault == "other-revision":
        bundle["evidence"][0]["served_commit"] = "b" * 40
    if fault == "missing-amount":
        del items[-1]["output"]["ledger"]["order1"][0]["amount_cents"]
    if fault == "unsafe-id":
        items[-1]["output"]["ledger"]["order1"][0]["charge_id"] = "email@example.test"
    if fault == "absent-retry":
        items[-1]["output"]["requests"][0]["attempts"].pop()
    checkout, ledger_read = items[-1]["output"]["requests"]
    if fault == "unpaid":
        checkout["outcome"] = "unpaid"
    if fault == "unsuccessful-retry":
        checkout["attempts"][-1]["result"] = 503
    if fault == "different-retry-charge":
        checkout["attempts"][-1]["charge_id"] = "other-charge"
    if fault == "not-replayed":
        checkout["attempts"][-1]["replayed"] = False
    if fault == "missing-replay":
        del checkout["attempts"][-1]["replayed"]
    if fault == "store-charge-mismatch":
        items[-1]["assertions"][-1].update(actual=False, passed=False)
    if fault == "missing-store-charge":
        items[-1]["assertions"].pop()
    if fault == "wrong-asserted-count":
        items[-1]["assertions"][0]["actual"] = 2
    if fault == "other-order-read":
        ledger_read["path"] = "/api/lab/ledger?order_id=another"
    if fault == "too-many-charges":
        rows = items[-1]["output"]["ledger"]["order1"]
        rows.extend(dict(rows[0], charge_id=f"other-{i}") for i in range(16))
    if fault == "unwitnessed":
        bundle["evidence"][0]["commit_witnessed"] = False
    if fault == "no-target-log":
        del bundle["evidence"][0]["served_commit"]
    if fault == "case-missing":
        items.pop()
    if fault == "case-mismatch":
        items[-1]["output"]["ledger_charges"] = 2
    bundle["manifest"][0]["sha256"] = hashed(encoded(items))
    bundle["bundle_sha256"] = hashed(encoded(bundle))
    if fault == "tampered":
        bundle["commit_claim"] = "changed after sealing"
    seen = []

    def get(request):
        seen.append(request.url.path)
        assert request.url.host == "verification.example"
        if request.url.path == PATH:
            return (
                httpx.Response(302, headers={"Location": "https://outside.example"})
                if fault == "redirect"
                else httpx.Response(200, json=view)
            )
        if request.url.path.endswith("/evidence-bundle"):
            return sealed(encoded(bundle))
        if request.url.path == PATH + "/artifacts/" + LOG:
            return sealed(encoded(recorded_log()))
        return sealed(b"[]") if fault == "receipt-mismatch" else sealed(encoded(items))

    api = client(get)
    if fault in {"different-run", "redirect", "tampered", "receipt-mismatch"}:
        with pytest.raises(ZofVerificationError):
            await api.status(REPO, SHA, RUN)
    else:
        receipt = await api.status(REPO, SHA, RUN)
        assert receipt.status == "inconclusive"
        assert receipt.order_id is None and receipt.ledger_entries == ()
    if fault in {"different-run", "redirect", "other-evidence"}:
        assert seen == [PATH]
    assert PATH + "/artifacts/" + LOG not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected"),
    [("queued", "running"), ("running", "running"), ("timed_out", "inconclusive")],
)
async def test_running_and_timeout_need_no_artifact_requests(state, expected):
    def get(request):
        assert request.url.path == PATH
        return httpx.Response(200, json=run_view(state))

    assert (await client(get).status(REPO, SHA, RUN)).status == expected


def test_server_only_configuration(monkeypatch):
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", REPO)
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example")
    monkeypatch.delenv("ZOF_VERIFICATION_TOKEN", raising=False)
    assert verification_repository() is None
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "fixture-credential")
    assert verification_repository() == REPO


@pytest.mark.parametrize(
    "origin",
    [
        "http://verification.example",
        "https://user:secret@verification.example",
        "https://verification.example/path",
        "https://verification.example?tenant=wrong",
    ],
)
def test_rejects_invalid_service_origin(monkeypatch, origin):
    monkeypatch.setenv("ZOF_VERIFICATION_REPO", REPO)
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "fixture-credential")
    monkeypatch.setenv("ZOF_VERIFICATION_URL", origin)
    assert verification_repository() is None
