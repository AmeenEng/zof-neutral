import asyncio
import json
import traceback
from dataclasses import replace
from functools import partial
from uuid import UUID

import httpx
import pytest

from omnigent.zof import copilot_client as copilot

SETTINGS = copilot.ZofCopilotSettings(
    "https://copilot.example.test", "unit-service-token", "company-1"
)
TURN = {
    "conversation_id": "neutral:abc",
    "actor_id": "user-1",
    "message": "hello",
    "context": {"source": "zof-neutral"},
}
SSE = {"content-type": "text/event-stream; charset=utf-8"}
NOT_CONFIGURED = "Zof isn't set up on this server yet."
UNAUTHORIZED = (
    "Zof couldn't sign in to the Zof service. An admin needs to check the Zof service token."
)
UNAVAILABLE = "Zof is unavailable right now. Try again in a minute."


@pytest.fixture
def serve(monkeypatch):
    client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(
            httpx, "AsyncClient", partial(client, transport=httpx.MockTransport(handler))
        )

    return install


def test_load_settings_none_when_url_unset(monkeypatch):
    monkeypatch.delenv("ZOF_COPILOT_URL", raising=False)
    assert copilot.load_settings() is None
    monkeypatch.setenv("ZOF_COPILOT_URL", SETTINGS.url)
    monkeypatch.setenv("ZOF_COPILOT_SERVICE_TOKEN", SETTINGS.service_token)
    monkeypatch.setenv("ZOF_TENANT_ID", SETTINGS.tenant_id)
    assert copilot.load_settings() == SETTINGS
    monkeypatch.setenv("ZOF_TENANT_ID", " ")
    assert copilot.load_settings() is None
    assert SETTINGS.service_token not in repr(SETTINGS)


def test_trim_message_marks_trim():
    assert copilot.trim_message("short text") == "short text"
    message = "á" * 9000
    trimmed = copilot.trim_message(message)
    prefix, note = trimmed.split("\n")
    assert len(trimmed) == 8000
    assert (
        note == f"[Trimmed: {len(message) - len(prefix)} characters left out to fit Zof's limit.]"
    )


async def test_headers_and_body_and_sync_answer(serve):
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(
            200, json={"content": "Hello", "toolCalls": [], "messageId": "sample"}
        )

    serve(handler)
    for _ in range(2):
        assert await copilot.chat_sync(SETTINGS, **TURN) == "Hello"
    for request in captured:
        assert request.method == "POST"
        assert str(request.url) == SETTINGS.url + "/api/v1/chat/sync"
        assert json.loads(request.content) == {
            "conversationId": "neutral:abc",
            "message": "hello",
            "context": TURN["context"],
        }
        assert request.headers["x-zof-service-token"] == SETTINGS.service_token
        assert request.headers["x-zof-tenant-id"] == SETTINGS.tenant_id
        assert request.headers["x-zof-actor-id"] == TURN["actor_id"]
        assert UUID(hex=request.headers["x-zof-correlation-id"]).version == 4
        assert "x-zof-actor-role" not in request.headers
    assert (
        captured[0].headers["x-zof-correlation-id"] != captured[1].headers["x-zof-correlation-id"]
    )


@pytest.mark.parametrize(
    ("status", "body", "kind", "message"),
    [
        (401, {"error": "upstream-private"}, "unauthorized", UNAUTHORIZED),
        (503, {"code": "not_configured"}, "not_configured", NOT_CONFIGURED),
        (503, {"code": "busy"}, "unavailable", UNAVAILABLE),
        (500, {}, "unavailable", UNAVAILABLE),
        (502, {}, "unavailable", UNAVAILABLE),
        (200, {"answer": "wrong wire field"}, "unavailable", UNAVAILABLE),
    ],
)
async def test_status_mapping(serve, status, body, kind, message):
    serve(lambda request: httpx.Response(status, json=body))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message, str(caught.value)) == (
        kind,
        message,
        message,
    )


@pytest.mark.parametrize(("status", "kind"), [(401, "unauthorized"), (503, "not_configured")])
async def test_missing_token_uses_service_auth_status(serve, monkeypatch, status, kind):
    monkeypatch.setenv("ZOF_COPILOT_URL", SETTINGS.url)
    monkeypatch.setenv("ZOF_TENANT_ID", SETTINGS.tenant_id)
    monkeypatch.delenv("ZOF_COPILOT_SERVICE_TOKEN", raising=False)
    settings = copilot.load_settings()
    assert settings is not None

    def handler(request):
        assert not request.headers["x-zof-service-token"]
        return httpx.Response(status, json={"code": kind})

    serve(handler)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(settings, **TURN)
    assert caught.value.kind == kind


@pytest.mark.parametrize(
    "settings",
    [
        replace(SETTINGS, tenant_id=" "),
        replace(SETTINGS, service_token="private-fixture\n"),
        replace(SETTINGS, service_token="private-fixture\0"),
        replace(SETTINGS, service_token="private-fíxture"),
        replace(SETTINGS, url="http://copilot.example.test"),
        replace(SETTINGS, url="https://user:private@copilot.example.test"),
        replace(SETTINGS, url=SETTINGS.url + "?key=private"),
        replace(SETTINGS, url=SETTINGS.url + "#" + SETTINGS.service_token),
        replace(SETTINGS, url=SETTINGS.url + "/" + SETTINGS.service_token),
    ],
)
async def test_bad_settings_send_nothing(serve, settings):
    serve(lambda request: pytest.fail("sent a request with invalid settings"))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(settings, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("not_configured", NOT_CONFIGURED)


async def test_no_forwarding_service_token_on_redirect(serve):
    calls = []

    def redirect(request):
        calls.append(request.url)
        return httpx.Response(307, headers={"location": "https://second.example.test/other"})

    serve(redirect)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert len(calls) == 1
    assert caught.value.kind == "unavailable"


async def test_connection_error_is_safe(serve):
    def fail(request):
        raise httpx.ConnectError("upstream-private", request=request)

    serve(fail)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("unavailable", UNAVAILABLE)
    assert "upstream-private" not in "".join(traceback.format_exception(caught.value))


def test_advisory_notice():
    assert (
        copilot.ADVISORY_NOTICE == "_Zof Copilot answer: advisory, not a recorded test verdict._"
    )


async def test_stream_chat_yields_deltas(serve):
    def handler(request):
        assert request.url.path == "/api/v1/chat"
        assert request.headers["accept"] == "text/event-stream"
        return httpx.Response(
            200,
            headers=SSE,
            content=(
                ': heartbeat\r\n\r\nid: 1\r\nevent: token\r\ndata: {"text":"Hel"}\r\n\r\n'
                'event: tool_call_result\ndata: {"output":"not answer text"}\n\n'
                'event: token\ndata: {"text":"lo"}\n\n'
                'event: message_complete\ndata: {"fullText":"Hello"}\n\n'
                "event: done\ndata: {}\n\n"
            ),
        )

    serve(handler)
    assert [delta async for delta in copilot.stream_chat(SETTINGS, **TURN)] == ["Hel", "lo"]


@pytest.mark.parametrize("ending", ["disconnect", "eof", "error", "bad-token"])
async def test_stream_chat_midstream_disconnect_raises_unavailable(serve, ending):
    async def chunks():
        yield b'event: token\ndata: {"text":"Hel"}\n\n'
        if ending == "disconnect":
            raise httpx.ReadError("upstream-private")
        if ending == "error":
            yield b'event: error\ndata: {"message":"upstream-private"}\n\n'
            yield b"event: done\ndata: {}\n\n"
        if ending == "bad-token":
            yield b"event: token\ndata: {}\n\nevent: done\ndata: {}\n\n"

    serve(lambda request: httpx.Response(200, headers=SSE, content=chunks()))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "Hel"
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await anext(stream)
    assert (caught.value.kind, caught.value.user_message) == ("unavailable", UNAVAILABLE)


async def test_whole_turn_deadline_survives_partial_progress(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.05)

    async def chunks():
        yield b'event: token\ndata: {"text":"first"}\n\n'
        # Heartbeats can satisfy every socket read timeout without finishing the turn.
        while True:
            await asyncio.sleep(0.005)
            yield b": heartbeat\n\n"

    serve(lambda request: httpx.Response(200, headers=SSE, content=chunks()))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "first"
    async with asyncio.timeout(2):
        with pytest.raises(copilot.ZofCopilotError) as caught:
            await anext(stream)
    assert caught.value.kind == "unavailable"


async def test_sync_deadline(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.01)

    async def stall(request):
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"content": "late"})

    serve(stall)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable"


@pytest.mark.parametrize("stream", [False, True])
async def test_wire_limit_counts_utf16_and_note_counts_characters(serve, stream):
    original = "😀" * 4300
    captured = []

    def handler(request):
        captured.append(json.loads(request.content)["message"])
        if stream:
            return httpx.Response(200, headers=SSE, content="event: done\ndata: {}\n\n")
        return httpx.Response(200, json={"content": "ok"})

    serve(handler)
    turn = {**TURN, "message": original}
    if stream:
        assert [chunk async for chunk in copilot.stream_chat(SETTINGS, **turn)] == []
    else:
        await copilot.chat_sync(SETTINGS, **turn)
    assert len(captured[0].encode("utf-16-le")) // 2 <= 8000
    prefix, note = captured[0].split("\n")
    assert prefix == original[: len(prefix)]
    assert (
        note == f"[Trimmed: {len(original) - len(prefix)} characters left out to fit Zof's limit.]"
    )
    assert copilot.message_units("😀a") == 3


async def test_done_finishes_before_http_eof(serve):
    async def chunks():
        yield b"event: done\ndata: {}\n\n"
        pytest.fail("read beyond terminal event")

    response = httpx.Response(200, headers=SSE, content=chunks())
    serve(lambda request: response)
    assert [chunk async for chunk in copilot.stream_chat(SETTINGS, **TURN)] == []
    assert response.is_closed


async def test_deadline_does_not_cancel_consumer_or_restart_per_delta(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.05)
    body = (
        'event: token\ndata: {"text":"one"}\n\n'
        'event: token\ndata: {"text":"two"}\n\n'
        "event: done\ndata: {}\n\n"
    )
    serve(lambda request: httpx.Response(200, headers=SSE, content=body))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "one"
    deadline_elapsed = asyncio.Event()
    asyncio.get_running_loop().call_later(copilot.TURN_TIMEOUT_S, deadline_elapsed.set)
    await asyncio.wait_for(deadline_elapsed.wait(), timeout=1.0)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await anext(stream)
    assert caught.value.kind == "unavailable"


async def test_copilot_requests_are_untraced_but_stream_consumer_is_traced(monkeypatch):
    instrumentation = pytest.importorskip("opentelemetry.instrumentation.httpx")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    requests = []

    async def local_send(_transport, request):
        requests.append(request)
        if request.url.path == "/api/v1/chat":
            return httpx.Response(
                200,
                headers=SSE,
                content='event: token\ndata: {"text":"ok"}\n\nevent: done\ndata: {}\n\n',
            )
        return httpx.Response(200, json={"content": "ok"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_send)
    monkeypatch.setenv(
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST",
        "x-zof-service-token,x-zof-actor-id",
    )
    instrumentor = instrumentation.HTTPXClientInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
        async for delta in copilot.stream_chat(SETTINGS, **TURN):
            assert delta == "ok"
            async with httpx.AsyncClient(trust_env=False) as caller:
                await caller.get(
                    "https://example.test/control", headers={"x-zof-actor-id": "control"}
                )
    finally:
        instrumentor.uninstrument()

    assert [request.url.path for request in requests] == [
        "/api/v1/chat/sync",
        "/api/v1/chat",
        "/control",
    ]
    assert ["traceparent" in request.headers for request in requests] == [False, False, True]
    [control] = exporter.get_finished_spans()
    assert control.attributes is not None
    assert control.attributes["http.request.header.x_zof_actor_id"] == ("control",)
    assert SETTINGS.service_token not in str(control.attributes)
    assert TURN["actor_id"] not in str(control.attributes)


@pytest.mark.parametrize("mode", ["sync", "503", "stream"])
async def test_response_limit_stops_before_reading_another_chunk(serve, monkeypatch, mode):
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", 128, raising=False)
    first = b'event: token\ndata: {"text":"ok"}\n\n' if mode == "stream" else b'{"content":"'
    second = b"event: tool_call_result\ndata: " if mode == "stream" else b""
    consumed = []

    async def chunks():
        yield first
        consumed.append("second")
        # An ignored SSE event can be oversized before it even has a full data line.
        yield second + b"x" * (128 - len(first) - len(second) + 1)
        pytest.fail("read past the response limit")

    response = httpx.Response(503 if mode == "503" else 200, headers=SSE, content=chunks())
    serve(lambda request: response)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        if mode == "stream":
            stream = copilot.stream_chat(SETTINGS, **TURN)
            assert await anext(stream) == "ok"
            await anext(stream)
        else:
            await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable" and str(caught.value) == UNAVAILABLE
    assert consumed == ["second"] and response.is_closed


@pytest.mark.parametrize("headers", [{"content-encoding": "gzip"}, {"content-length": "129"}])
async def test_response_headers_can_refuse_before_the_body(serve, monkeypatch, headers):
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", 128, raising=False)

    async def chunks():
        pytest.fail("read a refused body")
        yield b""

    response = httpx.Response(200, headers=headers, content=chunks())

    def local_send(request):
        assert request.headers["accept-encoding"] == "identity"
        return response

    serve(local_send)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable" and response.is_closed


async def test_complete_response_at_limit(serve, monkeypatch):
    payload = b'{"content":"ok"}'
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", len(payload), raising=False)
    serve(lambda request: httpx.Response(200, content=payload))
    assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
