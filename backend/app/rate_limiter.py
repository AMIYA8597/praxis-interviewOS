import time

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from packages.config.settings import settings

# Per-route limits: (requests_per_minute, burst). The burst value is reserved for a
# token-bucket upgrade; enforcement today is a fixed per-minute counter.
ROUTE_LIMITS = {
    "/api/v1/auth/signup": (5, 5),
    "/api/v1/resumes": (10, 5),
    "/api/v1/jobs/analyze": (10, 5),
    "/api/v1/sessions": (20, 10),
    "/api/v1/interview-engines": (20, 10),
    "/api/v1/prepare-me": (15, 8),
    "/api/v1/preparation": (20, 10),
    "/api/v1/exports": (5, 3),
    "/api/v1/admin": (30, 15),
    "/api/v1/health": (120, 60),
}
DEFAULT_LIMIT_RPM = 60
DEFAULT_BUCKET = "default"


def resolve_limit(path: str) -> tuple[str, int]:
    """Return (bucket, requests_per_minute) for a request path.

    Each route family gets its own counter so that, e.g., heavy session traffic
    cannot exhaust the budget of the auth routes.
    """
    for prefix, (rpm, _burst) in ROUTE_LIMITS.items():
        if path.startswith(prefix):
            return prefix, rpm
    return DEFAULT_BUCKET, DEFAULT_LIMIT_RPM


def client_identifier(request: Request) -> str:
    """Identify the caller by IP address.

    The JWT `sub` is deliberately NOT used: it is unverified at this layer, so a
    client could mint a fresh value per request and never hit a limit.

    Behind `TRUSTED_PROXY_COUNT` trusted load-balancer hops the real client is the
    X-Forwarded-For entry that the nearest trusted proxy appended, i.e. the
    N-th entry from the right. Entries further left are client-controlled.
    Without this, every caller behind a load balancer shares the balancer's
    socket address and therefore one global bucket.
    """
    trusted = settings.TRUSTED_PROXY_COUNT
    if trusted > 0:
        forwarded = request.headers.get("X-Forwarded-For", "")
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if len(hops) >= trusted:
            return hops[-trusted]
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not settings.ENABLE_RATE_LIMIT:
            return await call_next(request)

        redis = getattr(request.app.state, "redis_pool", None)
        if not redis:
            return await call_next(request)

        bucket, limit_rpm = resolve_limit(request.url.path)
        identifier = client_identifier(request)

        current_minute = int(time.time() / 60)
        key = f"ratelimit:{bucket}:{identifier}:{current_minute}"

        try:
            pipe = redis.pipeline()
            pipe.incr(key)
            pipe.expire(key, 120)
            result = await pipe.execute()

            count = result[0]
            if count > limit_rpm:
                return JSONResponse(
                    status_code=429,
                    content={"code": "rate_limit_exceeded", "message": "Too many requests"},
                    headers={"Retry-After": "60"},
                )
        except Exception:
            # Fail open if Redis is unreachable during rate check
            pass

        return await call_next(request)
