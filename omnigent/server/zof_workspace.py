"""Read an authenticated Console CLI conversation without releasing its contents into a room."""

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from typing import Any

import httpx
from httpx_sse import EventSource

from omnigent.zof.copilot_client import ZofCopilotError, _bounded_content, _untraced_send

ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_LINK_OR_HTML = re.compile(r"[<>]|//|\bwww\.|\b(?:https?|mailto|data|javascript):\S|\]\(", re.I)
_SAVED_TEST_URL = re.compile(r"/(?:tests\?test=|run/new\?save=1&test_id=)c[a-z0-9]{24}")
_LIST_SAVED_TESTS = re.compile(
    r"(?:@zof[:,]?\s+)?(?:please )?"
    r"(?:(?:(?:list|show(?: me)?|name) |what are (?:the (?:exact )?names of )?)"
    r"(?:(?:all|the|my|our) )*saved tests|(?:what|which) saved tests do (?:we|i) have)"
    r"(?: in (?:my|our|the) (?:zof )?workspace)?[.?!]?",
    re.I,
)


def _with_source_titles(answer: str, row: dict[str, Any], question: str) -> str:
    citations, sources = row.get("citations"), row.get("sources")
    if not isinstance(citations, list) or not isinstance(sources, list):
        return answer
    cited = {n for n in citations if type(n) is int and n > 0}
    list_requested = _LIST_SAVED_TESTS.fullmatch(" ".join(question.split())) is not None
    returned: set[int] = set()
    titles: dict[int, str] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        n = source.get("n")
        if type(n) is not int or n < 1:
            continue
        if n in titles:
            titles[n] = ""
            continue
        titles[n] = ""
        if n not in cited:
            url = source.get("url")
            if (
                not list_requested
                or not isinstance(url, str)
                or not _SAVED_TEST_URL.fullmatch(url)
            ):
                continue
            returned.add(n)
        title = source.get("title")
        if (
            "hidden" in source
            or not isinstance(title, str)
            or not title.strip()
            or len(title) > 240
            or not title.isprintable()
            or title.lstrip().startswith("/")
            or _LINK_OR_HTML.search(title)
        ):
            continue
        titles[n] = title
    remaining = 8
    for heading, numbers in (("Sources", cited), ("Saved tests returned by Console", returned)):
        visible = [titles[n] for n in sorted(numbers & titles.keys()) if titles[n]][:remaining]
        if visible:
            answer += f"\n\n{heading}\n- " + "\n- ".join(visible)
            remaining -= len(visible)
    return answer


class WorkspaceUnavailable(Exception):
    """Private upstream details must never become an MCP, transcript or HTTP error."""


class ConsoleTurns:
    """The two fixed CLI writes record a question and answer. No other actions are exposed."""

    def __init__(self, client: httpx.AsyncClient, origin: str, bearer: str):
        self.client = client
        self.origin = origin
        self._headers = {"authorization": f"Bearer {bearer}", "accept-encoding": "identity"}

    @asynccontextmanager
    async def _request(
        self, path: str, *, body: dict[str, Any] | None = None, stream: bool = False
    ) -> AsyncIterator[httpx.Response]:
        media = "text/event-stream" if stream else "application/json"
        try:
            with _untraced_send():
                async with self.client.stream(
                    "POST" if body is not None else "GET",
                    self.origin + path,
                    json=body,
                    headers={**self._headers, "accept": media},
                    follow_redirects=False,
                ) as response:
                    if (
                        not response.is_success
                        or response.headers.get("content-type", "").split(";")[0].strip().lower()
                        != media
                    ):
                        raise WorkspaceUnavailable
                    async with aclosing(_bounded_content(response)) as chunks:
                        bounded = httpx.Response(
                            response.status_code, headers=response.headers, content=chunks
                        )
                        yield bounded
        except (ZofCopilotError, httpx.HTTPError, ValueError, RecursionError, TimeoutError):
            raise WorkspaceUnavailable from None

    async def _json(self, path: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._request(path, body=body) as response:
            await response.aread()
            value = response.json()
            if not isinstance(value, dict):
                raise WorkspaceUnavailable
            return value

    async def _complete(self, conversation: str, question: str) -> tuple[str, str]:
        body = {"conversationId": conversation, "message": question, "stream": True}
        run = status = None
        digest = None
        async with (
            self._request("/api/copilot/chat", body=body, stream=True) as response,
            aclosing(EventSource(response).aiter_sse()) as events,
        ):
            async for event in events:
                if not event.data:
                    continue
                row = event.json()
                if not isinstance(row, dict) or row.get("v") != 1:
                    raise WorkspaceUnavailable
                kind = row.get("type")
                if kind == "start":
                    if run is not None or row.get("conversationId") != conversation:
                        raise WorkspaceUnavailable
                    run = row.get("runId")
                if (
                    not isinstance(run, str)
                    or not run
                    or row.get("runId") != run
                    or kind == "error"
                ):
                    raise WorkspaceUnavailable
                if kind == "final":
                    status, text = row.get("status"), row.get("text")
                    if (
                        digest is not None
                        or status not in ("complete", "no_answer")
                        or not isinstance(text, str)
                        or not text.strip()
                    ):
                        raise WorkspaceUnavailable
                    digest = hashlib.sha256(text.encode()).hexdigest()
                if kind == "done":
                    if (
                        digest is not None
                        and isinstance(status, str)
                        and row.get("reason") == status
                    ):
                        return digest, status
                    break
        raise WorkspaceUnavailable

    async def _history(self, conversation: str, before: str | None = None) -> dict[str, Any]:
        if not ID.fullmatch(conversation):
            raise WorkspaceUnavailable
        path = f"/api/copilot/conversations/{conversation}/messages"
        if before is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", before):
                raise WorkspaceUnavailable
            path += "?before=" + before
        return await self._json(path)

    async def ask(self, question: str, recheck: Callable[[], Awaitable[None]]) -> tuple[str, str]:
        """Verify the exact persisted answer after the stream finishes."""
        async with asyncio.timeout(120):
            created = await self._json("/api/copilot/conversations", body={"title": "Zof Neutral"})
            conv = created.get("id")
            if not isinstance(conv, str) or not ID.fullmatch(conv):
                raise WorkspaceUnavailable
            await recheck()
            digest, status = await self._complete(conv, question)
            await recheck()
            page = await self._history(conv)
            match page:
                case {
                    "messages": [
                        {"role": "user", "text": q},
                        {
                            "role": "assistant",
                            "id": mid,
                            "text": a,
                            "status": saved_status,
                        },
                    ],
                    "nextCursor": None,
                } if (
                    q == question
                    and saved_status == status
                    and isinstance(a, str)
                    and isinstance(mid, str)
                    and ID.fullmatch(mid)
                    and hashlib.sha256(a.encode()).hexdigest() == digest
                ):
                    return conv, mid
        raise WorkspaceUnavailable

    async def read(self, conversation: str, message_id: str, *, question: str = "") -> str:
        async with asyncio.timeout(15):
            cursor = None
            # A new question has its own conversation. Its owner can later continue it in Console.
            for _ in range(5):
                page = await self._history(conversation, cursor)
                rows = page.get("messages")
                if not isinstance(rows, list):
                    break
                matches = [
                    row for row in rows if isinstance(row, dict) and row.get("id") == message_id
                ]
                if matches:
                    match matches:
                        case [
                            {
                                "role": "assistant",
                                "text": str(answer),
                                "status": "complete" | "no_answer",
                            }
                        ] if answer.strip():
                            return _with_source_titles(answer, matches[0], question)
                    break
                cursor = page.get("nextCursor")
                if not isinstance(cursor, str):
                    break
        raise WorkspaceUnavailable
