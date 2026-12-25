"""
Regression tests for the repository audit fixes.

Each test pins one defect that was found and fixed, so it cannot silently return:

* rate limiter keyed on an unverified JWT `sub` (bypass) and one shared bucket per IP
* standalone sandbox accepted unauthenticated code execution
* coding engine fell back to running candidate code on the API host
* empty test suite reported as a pass
* banned users kept access through the candidate-id cache
* worker RLS identity used the candidate id instead of the owning profile
* Supabase signed URLs were missing the /storage/v1 prefix
* long UTF-8 text uploads were rejected when a character straddled 64 KiB
"""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx
import respx
from fastapi.testclient import TestClient
from starlette.requests import Request

from packages.config.settings import settings


# ── Rate limiter ────────────────────────────────────────────────────────────────

def _request(path="/api/v1/sessions", headers=None, client=("10.0.0.5", 1234)):
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
        "query_string": b"",
        "server": ("testserver", 80),
        "scheme": "http",
    }
    return Request(scope)


def test_rate_limit_buckets_are_per_route_family():
    from backend.app.rate_limiter import DEFAULT_BUCKET, resolve_limit

    assert resolve_limit("/api/v1/sessions/abc/turns")[0] == "/api/v1/sessions"
    assert resolve_limit("/api/v1/auth/signup")[0] != resolve_limit("/api/v1/sessions")[0]
    assert resolve_limit("/something/else")[0] == DEFAULT_BUCKET


def test_rate_limit_identity_ignores_jwt_claims(monkeypatch):
    """A client must not be able to choose its own bucket by minting `sub` values."""
    from backend.app.rate_limiter import client_identifier

    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 0)
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig"  # sub=x, unverified
    assert client_identifier(_request(headers={"Authorization": f"Bearer {token}"})) == "10.0.0.5"


def test_forwarded_for_ignored_without_trusted_proxy(monkeypatch):
    from backend.app.rate_limiter import client_identifier

    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 0)
    req = _request(headers={"X-Forwarded-For": "203.0.113.9"})
    assert client_identifier(req) == "10.0.0.5"


def test_trusted_proxy_hop_selects_client_from_the_right(monkeypatch):
    """The load balancer appends the real client; entries further left are client-controlled."""
    from backend.app.rate_limiter import client_identifier

    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 1)
    req = _request(headers={"X-Forwarded-For": "198.51.100.7, 35.1.2.3"})
    assert client_identifier(req) == "35.1.2.3"


# ── Sandbox service ─────────────────────────────────────────────────────────────

def test_sandbox_service_rejects_missing_or_wrong_token(monkeypatch):
    from backend.app import sandbox_service

    monkeypatch.setenv("SANDBOX_SHARED_SECRET", "a-long-shared-secret")
    client = TestClient(sandbox_service.app)
    assert client.post("/execute", json={"code": "print(1)"}).status_code == 401
    wrong = client.post("/execute", json={"code": "print(1)"}, headers={"X-Sandbox-Token": "nope"})
    assert wrong.status_code == 401


def test_sandbox_service_fails_closed_without_configured_secret(monkeypatch):
    from backend.app import sandbox_service

    monkeypatch.delenv("SANDBOX_SHARED_SECRET", raising=False)
    resp = TestClient(sandbox_service.app).post(
        "/execute", json={"code": "print(1)"}, headers={"X-Sandbox-Token": "anything"}
    )
    assert resp.status_code == 503


def test_sandbox_service_executes_with_valid_token(monkeypatch):
    from backend.app import sandbox_service

    monkeypatch.setenv("SANDBOX_SHARED_SECRET", "a-long-shared-secret")
    resp = TestClient(sandbox_service.app).post(
        "/execute",
        json={"code": "print('sandbox-ok')", "time_limit_ms": 10000},
        headers={"X-Sandbox-Token": "a-long-shared-secret"},
    )
    assert resp.status_code == 200
    assert resp.json()["stdout"].strip() == "sandbox-ok"


# ── Coding engine ───────────────────────────────────────────────────────────────

async def test_remote_sandbox_failure_never_runs_code_locally(monkeypatch):
    from backend.app.services import coding_engine as ce

    monkeypatch.setenv("SANDBOX_SERVICE_URL", "http://127.0.0.1:9")  # closed port: connection refused
    spawn = AsyncMock(side_effect=AssertionError("candidate code must not run on the API host"))
    monkeypatch.setattr(ce.asyncio, "create_subprocess_exec", spawn)

    result = await ce._execute_code_subprocess("print('x')", "", "python", 1000)

    assert result["error"] is True
    assert result["timed_out"] is False
    spawn.assert_not_called()


async def test_local_execution_refused_outside_development(monkeypatch):
    from backend.app.services import coding_engine as ce

    monkeypatch.delenv("SANDBOX_SERVICE_URL", raising=False)
    monkeypatch.delenv("ALLOW_LOCAL_CODE_EXECUTION", raising=False)
    monkeypatch.setenv("APP_ENV", "production")

    result = await ce._execute_code_subprocess("print(1)", "", "python", 1000)

    assert result["error"] is True
    assert "not configured" in result["stderr"]


async def test_empty_test_suite_is_not_a_pass():
    from backend.app.services import coding_engine as ce

    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0)))
    db.commit = AsyncMock()

    res = await ce.run_code_against_tests(db, "session-1", "print(1)", [], "python", 1000)

    assert res["verdict"] == "error"
    assert res["tests_total"] == 0


# ── Account ban vs. candidate-id cache ──────────────────────────────────────────

async def test_ban_invalidates_candidate_cache(monkeypatch):
    from backend.app.api import admin

    invalidated = []

    async def fake_invalidate(redis, user_id):
        invalidated.append(user_id)

    monkeypatch.setattr(admin, "invalidate_candidate_cache", fake_invalidate)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(rowcount=1))
    db.add = MagicMock()
    db.commit = AsyncMock()

    target = uuid.uuid4()
    await admin.ban_user(
        admin.BanRequest(user_id=target, reason="abuse"),
        admin={"sub": str(uuid.uuid4())},
        db=db,
        redis=MagicMock(),
    )

    # Without this the cached candidate id keeps a banned user authenticated for the cache TTL.
    assert invalidated == [str(target)]


# ── Worker RLS identity ─────────────────────────────────────────────────────────

async def test_worker_rls_identity_is_the_owning_profile():
    from backend.app import worker_tasks as wt

    conn = AsyncMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=conn)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.begin.return_value = begin_cm

    async with wt.user_db_conn(engine, "profile-123"):
        pass

    params = conn.execute.await_args.args[1]
    # auth.uid() and the policies compare against candidates.profile_id, never the candidate id.
    assert json.loads(params["claims"]) == {"sub": "profile-123"}


def test_rls_identity_is_reapplied_on_every_transaction(monkeypatch):
    """A handler that commits mid-request starts a new transaction; the claims must follow it."""
    from backend.app import dependencies as deps

    captured = {}
    monkeypatch.setattr(deps.event, "listen", lambda target, name, fn: captured.update(name=name, fn=fn))
    session = MagicMock()

    deps._bind_rls_identity(session, '{"sub": "profile-9"}')
    assert captured["name"] == "after_begin"

    pg_conn = MagicMock()
    pg_conn.dialect.name = "postgresql"
    captured["fn"](session, MagicMock(), pg_conn)
    sql, params = pg_conn.execute.call_args.args[0], pg_conn.execute.call_args.args[1]
    assert "set_config('request.jwt.claims'" in str(sql)
    assert params == {"claims": '{"sub": "profile-9"}'}


def test_rls_identity_hook_is_a_noop_on_sqlite():
    from backend.app import dependencies as deps

    captured = {}
    original = deps.event.listen
    try:
        deps.event.listen = lambda target, name, fn: captured.update(fn=fn)
        deps._bind_rls_identity(MagicMock(), '{"sub": "x"}')
    finally:
        deps.event.listen = original

    sqlite_conn = MagicMock()
    sqlite_conn.dialect.name = "sqlite"
    captured["fn"](MagicMock(), MagicMock(), sqlite_conn)
    sqlite_conn.execute.assert_not_called()


# ── Supabase signed URLs ────────────────────────────────────────────────────────

@respx.mock
async def test_supabase_signed_url_includes_storage_prefix():
    from backend.app.core.storage import SupabaseStorage

    respx.post("https://proj.supabase.co/storage/v1/object/sign/documents/a/b.pdf").mock(
        return_value=httpx.Response(200, json={"signedURL": "/object/sign/documents/a/b.pdf?token=t"})
    )
    storage = SupabaseStorage("https://proj.supabase.co", "service-key", "documents")

    url = await storage.sign_url("a/b.pdf")

    assert url == "https://proj.supabase.co/storage/v1/object/sign/documents/a/b.pdf?token=t"


# ── Upload sniffing ─────────────────────────────────────────────────────────────

def test_long_utf8_text_is_not_rejected_at_a_chunk_boundary():
    from backend.app.core.uploads import TXT, sniff_mime

    # 'a' + 70k two-byte characters: a multi-byte character straddles byte 65536.
    body = ("a" + "é" * 70_000).encode("utf-8")
    assert sniff_mime(body) == TXT
