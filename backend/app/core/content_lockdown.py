"""Temporary fail-closed content containment; independent of database access."""
from starlette.responses import JSONResponse


class PrivateContentLockdownMiddleware:
    def __init__(self, app, *, enabled: bool = False):
        self.app = app
        self.enabled = enabled

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return
        if scope.get("method") in {"GET", "HEAD"} and scope.get("path") in {"/health", "/"}:
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            {"detail": "Temporarily unavailable for maintenance"},
            status_code=503,
            headers={"Cache-Control": "private, no-store", "Retry-After": "300"},
        )
        await response(scope, receive, send)
