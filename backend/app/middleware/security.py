"""Security headers + request body size limit middleware."""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import settings

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-XSS-Protection": "1; mode=block",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if settings.ENABLE_SECURITY_HEADERS:
            for header, value in _SECURITY_HEADERS.items():
                response.headers.setdefault(header, value)
            if settings.environment in ("staging", "production"):
                response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


def _body_limit(request: Request) -> int:
    path = request.url.path
    # Cover uploads carry an image; the endpoint enforces its own (larger) cap.
    if path.startswith("/api/visuals/") and path.endswith("/cover/upload"):
        return settings.MAX_COVER_UPLOAD_BYTES
    return settings.MAX_REQUEST_BYTES


class RequestSizeLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        content_length = request.headers.get("content-length")
        limit = _body_limit(request)
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "success": False,
                            "error": {
                                "code": "request_too_large",
                                "message": f"Request body exceeds {limit} bytes.",
                            },
                        },
                    )
            except ValueError:
                pass
        return await call_next(request)
