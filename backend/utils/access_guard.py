"""Everything needs the admin token unless it is listed here, so a new route is private by default.

Accepted: the X-Admin-Token header, or HTTP Basic with the token as the password (any user name), which lets the
existing web pages work through the browser's own login prompt.
"""
from __future__ import annotations

import base64
import binascii
import secrets
from typing import Callable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

# /webhook checks LINE's own signature; LINE's servers download report images without credentials.
PUBLIC = {("GET", "/health"), ("HEAD", "/health"), ("GET", "/webhook_ping"), ("POST", "/webhook")}
PUBLIC_IMAGES = "/static/reports/"


def is_public(method: str, path: str) -> bool:
    return (method, path) in PUBLIC or (method in ("GET", "HEAD") and path.startswith(PUBLIC_IMAGES))


def _basic_password(value: str) -> str:
    scheme, _, encoded = value.partition(" ")
    if scheme.lower() != "basic":
        return ""
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8").partition(":")[2]
    except (binascii.Error, ValueError):
        return ""


class AdminOnlyMiddleware:
    def __init__(self, app, get_token: Callable[[], str]):
        self.app = app
        self.get_token = get_token

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or is_public(scope.get("method", "WEBSOCKET"), scope["path"]):
            return await self.app(scope, receive, send)
        refusal = self._refusal(scope)
        if refusal is None:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        status, message = refusal
        headers = {"WWW-Authenticate": 'Basic realm="tw-bloomberg", charset="UTF-8"'} if status == 401 else None
        await JSONResponse({"detail": message}, status_code=status, headers=headers)(scope, receive, send)

    def _refusal(self, scope) -> tuple[int, str] | None:
        token = self.get_token()
        if not token:
            return 503, "ADMIN_API_TOKEN not configured"
        headers = Headers(scope=scope)
        if self._same(headers.get("x-admin-token", ""), token):
            return None
        if not self._same(_basic_password(headers.get("authorization", "")), token):
            return 401, "Login required"
        # The browser attaches Basic credentials by itself, also to requests started by another site: refuse those.
        origin = headers.get("origin")
        if origin and urlsplit(origin).netloc != headers.get("host"):
            return 403, "Cross-site request refused"
        return None

    @staticmethod
    def _same(given: str, token: str) -> bool:
        return secrets.compare_digest(given.encode("utf-8"), token.encode("utf-8"))
