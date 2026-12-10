"""The Console device grant of one authenticated Neutral account."""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal, TypeGuard
from uuid import uuid4

import httpx
from starlette.exceptions import HTTPException
from starlette.requests import Request

from omnigent.db.account_authority import account_generation
from omnigent.entities import ProviderConnection
from omnigent.errors import OmnigentError
from omnigent.stores.credential_store import build_secret_cipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialChanged, CredentialStore
from omnigent.zof.copilot_client import _untraced_send
from omnigent.zof.human_input import browser_identity

CLIENT = "zof-neutral"
SCOPE = "copilot:read"
PROVIDER = "zof-console"
BEARER = re.compile(r"zofneutral_[a-zA-Z0-9_-]{43}\Z")


def _valid_id(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and value.isprintable()
        and value == value.strip()
    )


class ZofConsoleConnectionError(HTTPException):
    def __init__(self, code: Literal["not_linked", "revoked", "unavailable"]):
        self.code = code
        super().__init__(503 if code == "unavailable" else 403, "Zof Console connection " + code)


@dataclass(frozen=True)
class ZofConsoleGrant:
    origin: str
    user_id: str
    company_id: str
    generation: str
    bearer: str = field(repr=False)
    company_name: str | None = None


def console_origin(value: str) -> str:
    """Credentials may only reach the operator's bare, pinned Console origin."""
    url = httpx.URL(value)
    if (
        not url.host
        or url.userinfo
        or url.path not in {"", "/"}
        or "?" in value
        or "#" in value
        or not (
            url.scheme == "https" or (url.scheme == "http" and url.host in {"127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Invalid ZOF_CONSOLE_ORIGIN")
    return str(url).rstrip("/")


class ZofConsoleConnection:
    def __init__(
        self,
        store: CredentialStore,
        origin: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.store = store
        self.origin = console_origin(origin)
        self.transport = transport

    async def get(self, actor: str, *, secret: bool = False) -> ProviderConnection | None:
        try:
            return await asyncio.to_thread(self.store.get, actor, PROVIDER, with_secret=secret)
        except Exception:  # noqa: BLE001 — storage and cipher failures never disclose credential material
            raise ZofConsoleConnectionError("unavailable") from None

    async def stored_secret(self, actor: str, row: ProviderConnection, key: str) -> str:
        loaded = await self.get(actor, secret=True)
        if loaded is None or loaded.metadata != row.metadata:
            raise CredentialChanged
        value = (loaded.secret or {}).get(key)
        if not isinstance(value, str) or not value:
            raise ZofConsoleConnectionError("unavailable")
        return value

    async def disconnect_grant(
        self, actor: str, owner: str, row: ProviderConnection
    ) -> ProviderConnection:
        bearer = await self.stored_secret(actor, row, "bearer")
        # Claim before network I/O. An in-flight poll cannot publish a grant
        # while we revoke it. A timeout leaves the encrypted bearer for retry.
        claimed = await self.replace(
            actor, row, state="revoking", owner=owner, secret={"bearer": bearer}
        )
        await self.revoke(bearer)
        return await self.replace(actor, claimed, state="disconnected", owner=owner, secret={})

    async def replace(
        self,
        actor: str,
        before: ProviderConnection | None,
        *,
        state: str,
        owner: str,
        secret: dict[str, Any],
        **metadata: Any,
    ) -> ProviderConnection:
        try:
            return await asyncio.to_thread(
                self.store.upsert,
                actor,
                PROVIDER,
                expected=before,
                secret=secret,
                metadata={
                    **metadata,
                    "state": state,
                    "owner": owner,
                    "origin": self.origin,
                    "revision": uuid4().hex,
                },
            )
        except CredentialChanged:
            raise
        except OmnigentError:
            raise ZofConsoleConnectionError("revoked") from None
        except Exception:  # noqa: BLE001 — storage and cipher failures never disclose credential material
            raise ZofConsoleConnectionError("unavailable") from None

    async def fetch(
        self, path: str, *, body: dict[str, str] | None = None, bearer: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if bearer is not None:
            if not BEARER.fullmatch(bearer):
                raise ZofConsoleConnectionError("revoked")
            headers["Authorization"] = "Bearer " + bearer
        try:
            with _untraced_send():
                async with (
                    asyncio.timeout(12),
                    httpx.AsyncClient(
                        transport=self.transport,
                        trust_env=False,
                        follow_redirects=False,
                        timeout=10,
                    ) as client,
                    client.stream(
                        "GET" if body is None else "POST",
                        self.origin + path,
                        headers=headers,
                        json=body,
                    ) as response,
                ):
                    if (
                        response.headers.get("content-encoding", "identity").strip().lower()
                        != "identity"
                    ):
                        raise ZofConsoleConnectionError("unavailable")
                    data = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=16_384):
                        data.extend(chunk)
                        if len(data) > 32_768:
                            raise ZofConsoleConnectionError("unavailable")

                    payload = json.loads(data)
        except (TimeoutError, httpx.HTTPError, ValueError, UnicodeError):
            raise ZofConsoleConnectionError("unavailable") from None
        if not isinstance(payload, dict):
            raise ZofConsoleConnectionError("unavailable")
        return response.status_code, payload

    async def identity(self, bearer: str) -> tuple[str, str, str | None]:
        status, data = await self.fetch("/api/cli/session", bearer=bearer)
        if status in (401, 403):
            raise ZofConsoleConnectionError("revoked")
        if status != 200:
            raise ZofConsoleConnectionError("unavailable")
        if data.get("scopes") != [SCOPE]:
            raise ZofConsoleConnectionError("revoked")
        user, tenant = data.get("user"), data.get("tenant")
        if not isinstance(user, dict) or not isinstance(tenant, dict):
            raise ZofConsoleConnectionError("unavailable")
        uid, cid = user.get("id"), tenant.get("id")
        if not _valid_id(uid) or not _valid_id(cid):
            raise ZofConsoleConnectionError("unavailable")
        name = tenant.get("name")
        return (
            uid,
            cid,
            name
            if isinstance(name, str) and 0 < len(name) <= 256 and name.isprintable()
            else None,
        )

    async def revoke(self, bearer: str) -> None:
        status, data = await self.fetch("/api/auth/device/revoke", body={}, bearer=bearer)
        if status != 401 and not (status == 200 and data.get("ok") is True):
            raise ZofConsoleConnectionError("unavailable")


def build_zof_console_connection(db_uri: str) -> ZofConsoleConnection | None:
    origin = os.getenv("ZOF_CONSOLE_ORIGIN", "").strip()
    if not origin:
        return None
    cipher = build_secret_cipher()
    if cipher is None:
        return None
    return ZofConsoleConnection(CredentialStore(db_uri, cipher), origin)


async def current_owner(request: Request, actor_id: str) -> str:
    store = request.app.state.permission_store
    try:
        account = await asyncio.to_thread(store.get_user, actor_id) if store else None
    except Exception:  # noqa: BLE001 — normalize storage failures at this boundary
        raise ZofConsoleConnectionError("unavailable") from None
    captured = account_generation(actor_id)
    if (
        not account
        or not account.account_generation
        or (captured is not None and captured != account.account_generation)
    ):
        raise ZofConsoleConnectionError("revoked")
    return browser_identity(actor_id, account.account_generation)


async def resolve_zof_console_grant(request: Request, actor_id: str) -> ZofConsoleGrant:
    """Resolve only after the caller verifies the originating turn and its audience."""
    link: ZofConsoleConnection | None = getattr(request.app.state, "zof_console_connection", None)
    if link is None:
        raise ZofConsoleConnectionError("unavailable")
    owner = await current_owner(request, actor_id)
    row = await link.get(actor_id)
    if row is None:
        raise ZofConsoleConnectionError("not_linked")
    meta = row.metadata
    if (
        meta.get("owner") != owner
        or meta.get("origin") != link.origin
        or meta.get("state") != "connected"
    ):
        raise ZofConsoleConnectionError("revoked")
    try:
        bearer = await link.stored_secret(actor_id, row, "bearer")
    except CredentialChanged:
        raise ZofConsoleConnectionError("revoked") from None
    try:
        user, company, name = await link.identity(bearer)
        if (user, company) != (meta.get("user_id"), meta.get("company_id")):
            raise ZofConsoleConnectionError("revoked")
    except ZofConsoleConnectionError as error:
        if error.code == "revoked":
            with suppress(CredentialChanged):
                await link.replace(
                    actor_id,
                    row,
                    state="revoking",
                    owner=owner,
                    secret={"bearer": bearer},
                    previous_revision=meta["revision"],
                )
        raise
    latest = await link.get(actor_id)
    if (
        latest is None
        or latest.metadata != meta
        or await current_owner(request, actor_id) != owner
    ):
        raise ZofConsoleConnectionError("revoked")
    return ZofConsoleGrant(link.origin, user, company, meta["revision"], bearer, name)
