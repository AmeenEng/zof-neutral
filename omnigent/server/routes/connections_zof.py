"""Settings-only connection to the person's Zof Console account."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from omnigent.db.account_authority import account_generation
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider, auth_mode
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.zof_console_connection import (
    BEARER,
    CLIENT,
    SCOPE,
    ZofConsoleConnection,
    ZofConsoleConnectionError,
    current_owner,
    resolve_zof_console_grant,
)
from omnigent.stores.credential_store.sqlalchemy_store import CredentialChanged

PREFIX = "/v1/connections/zof"
COOKIE = "zof_console_attempt"


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def browser_write(request: Request) -> None:
    require_json_content_type(request)
    require_trusted_origin(request)
    origin = request.headers.get("origin")
    configured = urlsplit(os.environ.get("OMNIGENT_ACCOUNTS_BASE_URL", ""))
    same = {
        f"{request.base_url.scheme}://{request.base_url.netloc}",
        f"{configured.scheme}://{configured.netloc}",
    }
    if not origin or origin not in same or origin == "omnigent://internal":
        raise HTTPException(403, "A same-origin browser request is required")


def unavailable() -> HTTPException:
    return HTTPException(503, "Zof Console connection unavailable")


def create_zof_connection_router(auth_provider: AuthProvider | None) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    async def human(request: Request, response: Response) -> str:
        response.headers["Cache-Control"] = "no-store"
        actor = require_user(request, auth_provider)
        if (
            not actor
            or auth_mode(auth_provider) != "accounts"
            or not isinstance(auth_provider, UnifiedAuthProvider)
            or is_agent_connection(request)
            or not auth_provider.has_browser_session(request, actor)
        ):
            raise HTTPException(403, "Sign in using your Neutral browser session")
        if not account_generation(actor):
            raise HTTPException(403, "Sign in again")
        return actor

    def connection(request: Request) -> ZofConsoleConnection:
        link = request.app.state.zof_console_connection
        if link is None:
            raise unavailable()
        return link

    @router.get("/status")
    async def status(request: Request, actor: str = Depends(human)) -> dict[str, Any]:
        if request.app.state.zof_console_connection is None:
            return {"enabled": False, "connected": False}
        try:
            grant = await resolve_zof_console_grant(request, actor)
        except ZofConsoleConnectionError as e:
            if e.code == "unavailable":
                raise unavailable() from None
            return {"enabled": True, "connected": False}
        account = {"userId": grant.user_id, "companyId": grant.company_id}
        if grant.company_name is not None:
            account["companyName"] = grant.company_name
        return {"enabled": True, "connected": True, "account": account}

    @router.post("/connect", dependencies=[Depends(browser_write)])
    async def connect(
        request: Request, response: Response, _body: EmptyBody, actor: str = Depends(human)
    ) -> dict[str, Any]:
        link = connection(request)
        before = await link.get(actor)
        owner = await current_owner(request, actor)
        if (
            before
            and before.metadata.get("owner") == owner
            and before.metadata.get("origin") == link.origin
        ):
            if before.metadata.get("state") == "connected":
                try:
                    await resolve_zof_console_grant(request, actor)
                except ZofConsoleConnectionError as error:
                    if error.code == "unavailable":
                        raise unavailable() from None
                    rejected = before.metadata["revision"]
                    before = await link.get(actor)
                    if (
                        before is None
                        or before.metadata.get("state") != "revoking"
                        or before.metadata.get("previous_revision") != rejected
                    ):
                        raise HTTPException(409, "Connection changed; reopen settings") from None
                else:
                    raise HTTPException(409, "Disconnect the current Zof account first")
            if before.metadata["state"] == "polling" and before.metadata["lease"] > time.time():
                raise HTTPException(409, "Finishing the current device exchange; retry shortly")
            if before.metadata["state"] in {"verifying", "revoking"}:
                try:
                    before = await link.disconnect_grant(actor, owner, before)
                except CredentialChanged:
                    raise HTTPException(409, "Connection changed; reopen settings") from None
        try:
            code, payload = await link.fetch(
                "/api/auth/device/authorize", body={"client_id": CLIENT, "scope": SCOPE}
            )
        except ZofConsoleConnectionError:
            raise unavailable() from None
        expires, interval = payload.get("expires_in"), payload.get("interval")
        device, user_code = payload.get("device_code"), payload.get("user_code")
        if (
            code != 200
            or payload.get("verification_uri") != link.origin + "/device"
            or not isinstance(device, str)
            or not 1 <= len(device) <= 512
            or not device.isascii()
            or not device.isprintable()
            or not isinstance(user_code, str)
            or not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", user_code)
            or type(expires) is not int
            or not 0 < expires <= 3600
            or type(interval) is not int
            or not 0 < interval <= expires
        ):
            raise unavailable()
        nonce = secrets.token_urlsafe(32)
        try:
            await link.replace(
                actor,
                before,
                state="pending",
                owner=owner,
                secret={"device": device},
                attempt=hashlib.sha256(nonce.encode()).hexdigest(),
                deadline=time.time() + expires,
            )
        except CredentialChanged:
            raise HTTPException(409, "Connection changed; reopen settings") from None
        response.set_cookie(
            COOKIE,
            nonce,
            max_age=expires,
            httponly=True,
            samesite="strict",
            path=request.app.state.base_path + PREFIX,
            secure=request.headers["origin"].startswith("https://"),
        )
        return {
            "userCode": user_code,
            "verificationUri": link.origin + "/device",
            "expiresIn": expires,
            "interval": interval,
        }

    @router.post("/poll", dependencies=[Depends(browser_write)])
    async def poll(
        request: Request, _body: EmptyBody, actor: str = Depends(human)
    ) -> dict[str, str]:
        link = connection(request)
        owner = await current_owner(request, actor)
        row = await link.get(actor)
        nonce = request.cookies.get(COOKIE, "")
        if (
            not row
            or not nonce
            or row.metadata.get("origin") != link.origin
            or row.metadata.get("owner") != owner
            or row.metadata.get("attempt") != hashlib.sha256(nonce.encode()).hexdigest()
        ):
            return {"status": "expired"}
        m = row.metadata
        if m["state"] == "connected":
            try:
                await resolve_zof_console_grant(request, actor)
                return {"status": "connected"}
            except ZofConsoleConnectionError as error:
                if error.code == "unavailable":
                    raise unavailable() from None
                return {"status": "denied"}
        if m["state"] not in {"pending", "polling", "verifying"} or m["deadline"] <= time.time():
            return {"status": "expired"}
        if m["state"] == "polling" and m["lease"] > time.time():
            return {"status": "pending"}
        details = {"attempt": m["attempt"], "deadline": m["deadline"]}
        try:
            if m["state"] == "verifying":
                bearer = await link.stored_secret(actor, row, "bearer")
            else:
                device = await link.stored_secret(actor, row, "device")
                row = await link.replace(
                    actor,
                    row,
                    state="polling",
                    owner=owner,
                    secret={"device": device},
                    lease=time.time() + 35,
                    **details,
                )
                code, payload = await link.fetch(
                    "/api/auth/device/token",
                    body={
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "client_id": CLIENT,
                        "device_code": device,
                    },
                )
                if code == 400 and isinstance(oauth_error := payload.get("error"), str):
                    result = {
                        "authorization_pending": "pending",
                        "slow_down": "slow_down",
                        "access_denied": "denied",
                        "expired_token": "expired",
                        "invalid_grant": "expired",
                    }.get(oauth_error)
                    if result is not None:
                        pending = result in {"pending", "slow_down"}
                        await link.replace(
                            actor,
                            row,
                            state="pending" if pending else "disconnected",
                            owner=owner,
                            secret={"device": device} if pending else {},
                            **details,
                        )
                        return {"status": result}
                if code != 200:
                    raise unavailable()
                bearer = payload.get("access_token")
                if not isinstance(bearer, str) or not BEARER.fullmatch(bearer):
                    await link.replace(actor, row, state="disconnected", owner=owner, secret={})
                    return {"status": "denied"}
                valid = (
                    payload.get("token_type") == "Bearer"
                    and payload.get("scope") == SCOPE
                    and type(payload.get("expires_in")) is int
                    and payload["expires_in"] > 0
                )
                # The exchange is single-use. Persist its result before the next
                # remote call so a failed identity check or revoke can be retried.
                try:
                    row = await link.replace(
                        actor,
                        row,
                        state="verifying" if valid else "revoking",
                        owner=owner,
                        secret={"bearer": bearer},
                        **details,
                    )
                except (CredentialChanged, ZofConsoleConnectionError):
                    await link.revoke(bearer)
                    raise
                if not valid:
                    await link.disconnect_grant(actor, owner, row)
                    return {"status": "denied"}
            try:
                uid, cid, _ = await link.identity(bearer)
            except ZofConsoleConnectionError as error:
                await link.disconnect_grant(actor, owner, row)
                if error.code == "revoked":
                    return {"status": "denied"}
                raise
            await link.replace(
                actor,
                row,
                state="connected",
                owner=owner,
                secret={"bearer": bearer},
                attempt=m["attempt"],
                user_id=uid,
                company_id=cid,
            )
        except CredentialChanged:
            latest = await link.get(actor)
            if (
                latest
                and latest.metadata.get("attempt") == m["attempt"]
                and latest.metadata["state"]
                in {
                    "pending",
                    "polling",
                    "verifying",
                    "connected",
                }
            ):
                return {"status": "pending"}
            return {"status": "expired"}
        return {"status": "connected"}

    @router.post("/disconnect", dependencies=[Depends(browser_write)])
    async def disconnect(
        request: Request, response: Response, _body: EmptyBody, actor: str = Depends(human)
    ) -> dict[str, bool]:
        link = connection(request)
        owner = await current_owner(request, actor)
        row = await link.get(actor)
        same_link = (
            row
            and row.metadata.get("owner") == owner
            and row.metadata.get("origin") == link.origin
        )
        try:
            state = row.metadata["state"] if same_link and row else None
            if row and state == "polling" and row.metadata["lease"] > time.time():
                raise HTTPException(409, "Finishing the current device exchange; retry shortly")
            if row and state in {"connected", "verifying", "revoking"}:
                await link.disconnect_grant(actor, owner, row)
            else:
                await link.replace(actor, row, state="disconnected", owner=owner, secret={})
        except CredentialChanged:
            raise HTTPException(409, "Connection changed; reopen settings") from None
        except ZofConsoleConnectionError:
            raise unavailable() from None
        response.delete_cookie(COOKIE, path=request.app.state.base_path + PREFIX)
        return {"connected": False}

    return router
