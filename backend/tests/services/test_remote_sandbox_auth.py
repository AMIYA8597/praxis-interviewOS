"""
Authentication between the API and the remote code sandbox (praxis-sandbox on Cloud Run).

The sandbox is deployed with --no-allow-unauthenticated, so besides the shared secret the API
must present a Google ID token for its own service account, fetched from the metadata server.
Pins that:
1. both credentials are sent, the ID token for the configured audience
2. the ID token is reused until shortly before it expires
3. without an ID token no code is sent anywhere (fail closed)
4. nothing changes for deployments that do not set SANDBOX_ID_TOKEN_AUDIENCE (docker-compose)
5. a shared secret stored with a trailing newline still works on both ends
"""
import base64
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from backend.app.services import coding_engine as ce

SANDBOX_URL = "https://praxis-sandbox-abc123-el.a.run.app"
METADATA_HOST = "metadata.google.internal"
IDENTITY_PATH = "/computeMetadata/v1/instance/service-accounts/default/identity"
OK_BODY = {"stdout": "ok\n", "stderr": "", "runtime_ms": 12, "timed_out": False, "error": False}


def _segment(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def _jwt(expires_at: float) -> str:
    return f"{_segment({'alg': 'RS256'})}.{_segment({'aud': SANDBOX_URL, 'exp': int(expires_at)})}.sig"


def _ok(_request):
    return httpx.Response(200, json=OK_BODY)


@pytest.fixture(autouse=True)
def _remote_sandbox_env(monkeypatch):
    monkeypatch.setenv("SANDBOX_SERVICE_URL", SANDBOX_URL)
    monkeypatch.setenv("SANDBOX_ID_TOKEN_AUDIENCE", SANDBOX_URL)
    monkeypatch.setenv("SANDBOX_SHARED_SECRET", "shared-secret-value\n")  # as stored by `echo ... |`
    monkeypatch.setattr(ce, "_id_token_cache", {})


async def test_remote_call_sends_id_token_and_shared_secret():
    token = _jwt(time.time() + 3600)
    with respx.mock as router:
        identity = router.get(host=METADATA_HOST, path=IDENTITY_PATH).mock(
            return_value=httpx.Response(200, text=token)
        )
        execute = router.post(f"{SANDBOX_URL}/execute").mock(side_effect=_ok)

        result = await ce._execute_code_subprocess("print('ok')", "", "python", 1000)

    assert result["stdout"] == "ok\n"
    assert result["error"] is False
    metadata_request = identity.calls.last.request
    assert metadata_request.headers["Metadata-Flavor"] == "Google"
    assert metadata_request.url.params["audience"] == SANDBOX_URL
    sandbox_request = execute.calls.last.request
    assert sandbox_request.headers["Authorization"] == f"Bearer {token}"
    assert sandbox_request.headers["X-Sandbox-Token"] == "shared-secret-value"


async def test_id_token_is_reused_until_close_to_expiry():
    with respx.mock as router:
        identity = router.get(host=METADATA_HOST, path=IDENTITY_PATH).mock(
            side_effect=lambda _request: httpx.Response(200, text=_jwt(time.time() + 3600))
        )
        execute = router.post(f"{SANDBOX_URL}/execute").mock(side_effect=_ok)

        await ce._execute_code_subprocess("print(1)", "", "python", 1000)
        await ce._execute_code_subprocess("print(1)", "", "python", 1000)
        assert identity.call_count == 1

        # A token inside the refresh margin is replaced before use.
        ce._id_token_cache[SANDBOX_URL] = ("nearly-expired", time.time() + 60)
        await ce._execute_code_subprocess("print(1)", "", "python", 1000)
        assert identity.call_count == 2

    assert execute.call_count == 3
    assert execute.calls.last.request.headers["Authorization"] != "Bearer nearly-expired"


@pytest.mark.parametrize(
    "metadata_failure",
    [httpx.Response(404), httpx.ConnectError("metadata server unreachable"), httpx.Response(200, text="")],
    ids=["http-error", "unreachable", "empty-token"],
)
async def test_without_id_token_no_code_is_sent(metadata_failure, monkeypatch):
    spawn = AsyncMock(side_effect=AssertionError("candidate code must not run on the API host"))
    monkeypatch.setattr(ce.asyncio, "create_subprocess_exec", spawn)
    with respx.mock(assert_all_called=False) as router:
        identity = router.get(host=METADATA_HOST, path=IDENTITY_PATH)
        if isinstance(metadata_failure, Exception):
            identity.mock(side_effect=metadata_failure)
        else:
            identity.mock(return_value=metadata_failure)
        execute = router.post(f"{SANDBOX_URL}/execute").mock(side_effect=_ok)

        result = await ce._execute_code_subprocess("print(1)", "", "python", 1000)

    assert identity.called
    assert result["error"] is True
    assert "unavailable" in result["stderr"]
    assert not execute.called
    spawn.assert_not_called()


async def test_no_id_token_without_audience(monkeypatch):
    monkeypatch.delenv("SANDBOX_ID_TOKEN_AUDIENCE")
    with respx.mock(assert_all_called=False) as router:
        identity = router.get(host=METADATA_HOST, path=IDENTITY_PATH)
        execute = router.post(f"{SANDBOX_URL}/execute").mock(side_effect=_ok)

        result = await ce._execute_code_subprocess("print('ok')", "", "python", 1000)

    assert result["error"] is False
    assert not identity.called
    assert "Authorization" not in execute.calls.last.request.headers
    assert execute.calls.last.request.headers["X-Sandbox-Token"] == "shared-secret-value"


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.%%%.c", f"a.{_segment([1, 2])}.c", f"a.{_segment({})}.c"])
def test_unreadable_token_expiry_is_none(token):
    assert ce._jwt_expiry(token) is None


def test_sandbox_accepts_secret_stored_with_trailing_newline(monkeypatch):
    from backend.app import sandbox_service

    monkeypatch.setenv("SANDBOX_SHARED_SECRET", "a-long-shared-secret\n")
    resp = TestClient(sandbox_service.app).post(
        "/execute",
        json={"code": "print('sandbox-ok')", "time_limit_ms": 10000},
        headers={"X-Sandbox-Token": "a-long-shared-secret"},
    )
    assert resp.status_code == 200
    assert resp.json()["stdout"].strip() == "sandbox-ok"


def test_sandbox_treats_blank_secret_as_unset(monkeypatch):
    from backend.app import sandbox_service

    monkeypatch.setenv("SANDBOX_SHARED_SECRET", " \n")
    resp = TestClient(sandbox_service.app).post(
        "/execute", json={"code": "print(1)"}, headers={"X-Sandbox-Token": "anything"}
    )
    assert resp.status_code == 503
