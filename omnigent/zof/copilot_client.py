"""HTTP client shared by the Zof chat harness and the advisory tool."""

import asyncio
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import unquote
from uuid import uuid4

import httpx
from httpx_sse import EventSource

MAX_MESSAGE_CHARS = 8000
MAX_RESPONSE_BYTES = 1024 * 1024
TURN_TIMEOUT_S = 45.0
ADVISORY_NOTICE = "_Zof Copilot answer: advisory, not a recorded test verdict._"

ErrorKind = Literal["not_configured", "unauthorized", "unavailable"]
_MESSAGES = {
    "not_configured": "Zof isn't set up on this server yet.",
    "unauthorized": (
        "Zof couldn't sign in to the Zof service. An admin needs to check the Zof service token."
    ),
    "unavailable": "Zof is unavailable right now. Try again in a minute.",
}


class ZofCopilotError(Exception):
    def __init__(self, kind: ErrorKind):
        self.kind = kind
        self.user_message = _MESSAGES[kind]
        super().__init__(self.user_message)


@dataclass(frozen=True)
class ZofCopilotSettings:
    url: str = field(repr=False)
    service_token: str = field(repr=False)
    tenant_id: str


def load_settings() -> ZofCopilotSettings | None:
    url = os.environ.get("ZOF_COPILOT_URL", "").strip()
    tenant = os.environ.get("ZOF_TENANT_ID", "").strip()
    if not url or not tenant:
        return None
    return ZofCopilotSettings(url, os.environ.get("ZOF_COPILOT_SERVICE_TOKEN", ""), tenant)


def message_units(text: str) -> int:
    """Count UTF-16 units, matching the service's JavaScript message limit."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def trim_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    if limit < 0:
        raise ValueError("limit must be nonnegative")
    end = min(len(text), limit)
    units = message_units(text[:end])
    if end == len(text) and units <= limit:
        return text
    while True:
        note = f"\n[Trimmed: {len(text) - end} characters left out to fit Zof's limit.]"
        if not end or units + len(note) <= limit:
            return text[:end] + note[:limit]
        end -= 1
        units -= 2 if ord(text[end]) > 0xFFFF else 1


def _endpoint(settings: ZofCopilotSettings, *, stream: bool) -> httpx.URL:
    token = settings.service_token
    if token and (not token.isascii() or not token.isprintable() or token != token.strip()):
        # httpcore can include malformed header values in its own debug logs.
        raise ZofCopilotError("not_configured")
    try:
        url = httpx.URL(settings.url)
    except (httpx.InvalidURL, ValueError):
        raise ZofCopilotError("not_configured") from None
    loopback_http = url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
    if (
        not settings.tenant_id.strip()
        or not url.host
        or (url.scheme != "https" and not loopback_http)
        or url.userinfo
        or "?" in str(url)
        or "#" in str(url)
        or (token and token in unquote(str(url)))
    ):
        raise ZofCopilotError("not_configured")
    suffix = "/api/v1/chat" if stream else "/api/v1/chat/sync"
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/") + suffix.encode("ascii"))


def _untraced_send() -> AbstractContextManager[None]:
    try:
        from opentelemetry.instrumentation.utils import suppress_http_instrumentation
    except ImportError:
        return nullcontext()
    return suppress_http_instrumentation()


async def _bounded_content(response: httpx.Response) -> AsyncGenerator[bytes, None]:
    # Identity transfer bounds decoded bytes before HTTPX or the SSE parser can expand them.
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise ZofCopilotError("unavailable")
    remaining = MAX_RESPONSE_BYTES
    length = response.headers.get("content-length", "")
    if length.isdigit() and int(length) > remaining:
        raise ZofCopilotError("unavailable")
    async for chunk in response.aiter_bytes():
        remaining -= len(chunk)
        if remaining < 0:
            raise ZofCopilotError("unavailable")
        yield chunk


@asynccontextmanager
async def _response(
    settings: ZofCopilotSettings,
    *,
    stream: bool,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> AsyncIterator[httpx.Response]:
    endpoint = _endpoint(settings, stream=stream)
    headers = {
        "accept": "text/event-stream" if stream else "application/json",
        "accept-encoding": "identity",
        "x-zof-service-token": settings.service_token,
        "x-zof-tenant-id": settings.tenant_id,
        "x-zof-actor-id": actor_id,
        "x-zof-correlation-id": uuid4().hex,
    }
    body = {
        "conversationId": conversation_id,
        "message": trim_message(message),
        "context": context,
    }
    try:
        async with (
            httpx.AsyncClient(
                timeout=TURN_TIMEOUT_S, trust_env=False, follow_redirects=False
            ) as client,
            AsyncExitStack() as stack,
        ):
            with _untraced_send():
                response = await stack.enter_async_context(
                    client.stream("POST", endpoint, headers=headers, json=body)
                )
            if response.status_code == 401:
                raise ZofCopilotError("unauthorized")
            if not response.is_success and response.status_code != 503:
                raise ZofCopilotError("unavailable")
            content = await stack.enter_async_context(aclosing(_bounded_content(response)))
            bounded = httpx.Response(
                response.status_code, headers=response.headers, content=content
            )
            if bounded.status_code == 503:
                await bounded.aread()
                details = bounded.json()
                if isinstance(details, dict) and details.get("code") == "not_configured":
                    raise ZofCopilotError("not_configured")
                raise ZofCopilotError("unavailable")
            yield bounded
    except (httpx.HTTPError, ValueError):
        # Transport and response errors may contain headers or private provider details.
        raise ZofCopilotError("unavailable") from None


async def chat_sync(
    settings: ZofCopilotSettings,
    *,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> str:
    try:
        async with asyncio.timeout(TURN_TIMEOUT_S):
            async with _response(
                settings,
                stream=False,
                conversation_id=conversation_id,
                actor_id=actor_id,
                message=message,
                context=context,
            ) as response:
                await response.aread()
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get("content"), str):
                    return payload["content"]
                raise ZofCopilotError("unavailable")
    except TimeoutError:
        raise ZofCopilotError("unavailable") from None


async def _deltas(response: httpx.Response) -> AsyncGenerator[str, None]:
    async with aclosing(EventSource(response).aiter_sse()) as events:
        async for event in events:
            if event.event == "done":
                return
            if event.event == "error":
                raise ZofCopilotError("unavailable")
            if event.event == "token":
                data = event.json()
                if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                    raise ZofCopilotError("unavailable")
                yield data["text"]
    raise ZofCopilotError("unavailable")  # EOF without Dash's terminal event.


async def stream_chat(
    settings: ZofCopilotSettings,
    *,
    conversation_id: str,
    actor_id: str,
    message: str,
    context: dict[str, Any],
) -> AsyncGenerator[str, None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TURN_TIMEOUT_S

    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout_at(deadline):
                response = await stack.enter_async_context(
                    _response(
                        settings,
                        stream=True,
                        conversation_id=conversation_id,
                        actor_id=actor_id,
                        message=message,
                        context=context,
                    )
                )
            async with aclosing(_deltas(response)) as deltas:
                while True:
                    # Keep the timeout outside the consumer's work on the previous delta.
                    async with asyncio.timeout_at(deadline):
                        if loop.time() >= deadline:
                            raise TimeoutError
                        delta = await anext(deltas, None)
                    if delta is None:
                        return
                    yield delta
    except TimeoutError:
        raise ZofCopilotError("unavailable") from None
