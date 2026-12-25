"""Bound both declared and streamed request sizes before multipart files grow."""

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import settings


class RequestSizeMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = settings.MAX_REQUEST_SIZE
        lengths = Headers(scope=scope).getlist("content-length")
        size = None
        if lengths:
            try:
                if (
                    len(lengths) != 1
                    or not lengths[0].isascii()
                    or not lengths[0].isdecimal()
                ):
                    raise ValueError
                size = int(lengths[0])
            except ValueError:
                response = JSONResponse(
                    {"success": False, "message": "Invalid Content-Length header."},
                    status_code=400,
                )
                await response(scope, receive, send)
                return
            if size > limit:
                response = JSONResponse(
                    {
                        "success": False,
                        "message": "Request payload is too large.",
                        "meta": {"max_size": limit, "received": size},
                    },
                    status_code=413,
                )
                await response(scope, receive, send)
                return

        state = scope.setdefault("state", {})
        state["request_size"] = size
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(413, "Request payload is too large.")
                if not message.get("more_body", False):
                    state["request_size"] = received
            return message

        await self.app(scope, limited_receive, send)
