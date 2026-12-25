"""
Phase 64 — Coding Interview Engine.

Problem + editor + test execution + runtime limits.

Execution is sandboxed:
- Zero secrets in environment (minimal env only)
- Network egress blocked
- Execution in clean, empty isolated temporary directory
- Supports remote standalone sandbox service (via SANDBOX_SERVICE_URL), authenticated with
  SANDBOX_SHARED_SECRET and, for a private Cloud Run sandbox, a Google ID token
  (SANDBOX_ID_TOKEN_AUDIENCE)
- Resource limits (memory, execution timeout, subprocess controls)
- Supports hidden test cases
"""
import asyncio
import base64
import functools
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_DEFAULT_TIME_LIMIT_MS = 2000
_DEFAULT_MEMORY_LIMIT_KB = 65536  # 64 MB

_EGRESS_BLOCKER = """
import socket

def _block_connect(*args, **kwargs):
    raise PermissionError("Network egress is disabled in this sandbox environment")

socket.socket.connect = _block_connect
socket.socket.connect_ex = lambda *a, **kw: 111
socket.create_connection = _block_connect
"""


def _sandbox_preexec(memory_limit_kb: int) -> None:
    """
    Called in the child process before exec — enforces resource limits on Linux.
    Gracefully skipped on Windows (no `resource` module).
    Limits:
      - RLIMIT_AS: virtual address space (memory)
      - RLIMIT_NPROC: number of subprocesses (blocks fork bombs)
      - RLIMIT_NOFILE: open file descriptors
    """
    try:
        import resource as _resource  # Unix only
        mem_bytes = memory_limit_kb * 1024
        _resource.setrlimit(_resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        _resource.setrlimit(_resource.RLIMIT_NPROC, (1, 1))  # no child processes
        _resource.setrlimit(_resource.RLIMIT_NOFILE, (64, 64))  # limit open files
    except (ImportError, ValueError, OSError):
        pass  # Windows or privilege issue — timeout is still the last-resort guard


def _get_minimal_env(temp_dir: str) -> dict[str, str]:
    """
    Produce a strictly sanitized minimal environment.
    Guarantees no application secrets, database credentials, or API keys are inherited.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONHASHSEED": "0",
        "PYTHONUNBUFFERED": "1",
        "HOME": temp_dir,
        "TMPDIR": temp_dir,
        "TMP": temp_dir,
        "TEMP": temp_dir,
        "USERPROFILE": temp_dir,
        "PYTHONPATH": temp_dir,
    }
    if sys.platform == "win32":
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
            if k in os.environ:
                env[k] = os.environ[k]
    return env


# Supported languages and their execution configs
_LANGUAGE_CONFIGS = {
    "python": {
        "extension": ".py",
        "command": [sys.executable, "-u"],
    },
}


_DEVELOPMENT_ENVS = {"development", "dev", "local", "test"}


def _local_execution_allowed() -> bool:
    """Running candidate code on the API host is only acceptable for local development.

    Production-like environments must use the isolated SANDBOX_SERVICE_URL service.
    ALLOW_LOCAL_CODE_EXECUTION=true is an explicit, deliberate override for ops.
    """
    if os.environ.get("ALLOW_LOCAL_CODE_EXECUTION", "").strip().lower() == "true":
        return True
    return os.environ.get("APP_ENV", "development").strip().lower() in _DEVELOPMENT_ENVS


def _unavailable_result(message: str) -> dict:
    return {
        "stdout": "",
        "stderr": message,
        "runtime_ms": 0,
        "timed_out": False,
        "error": True,
    }


# A sandbox deployed on Cloud Run with --no-allow-unauthenticated only admits callers that
# present a Google ID token for an identity holding roles/run.invoker on it. On Cloud Run the
# API gets one for its own service account from the metadata server (no key files).
_METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)
_ID_TOKEN_REFRESH_MARGIN_S = 300  # tokens live an hour; refresh well before Cloud Run would reject one
_id_token_cache: dict[str, tuple[str, float]] = {}


def _jwt_expiry(token: str) -> Optional[float]:
    """The `exp` claim of a JWT, read without verification: only used to decide when to refresh."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


async def _fetch_id_token(audience: str) -> Optional[str]:
    """Google ID token for `audience` from the metadata server, cached until near expiry; None on failure."""
    cached = _id_token_cache.get(audience)
    if cached and cached[1] - _ID_TOKEN_REFRESH_MARGIN_S > time.time():
        return cached[0]
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(
                _METADATA_IDENTITY_URL,
                params={"audience": audience},
                headers={"Metadata-Flavor": "Google"},
            )
        resp.raise_for_status()
    except Exception as e:
        logger.error("sandbox_id_token_unavailable", extra={"error_type": type(e).__name__})
        return None
    token = resp.text.strip()
    if not token:
        return None
    expires_at = _jwt_expiry(token)
    if expires_at is not None:
        _id_token_cache[audience] = (token, expires_at)
    return token


async def _execute_remote(sandbox_url: str, code: str, stdin_data: str, language: str, time_limit_ms: int) -> dict:
    headers = {}
    # Ignore surrounding whitespace (the sandbox does too): a Secret Manager value created with
    # `echo` ends in a newline, which is not a valid HTTP header value.
    token = os.environ.get("SANDBOX_SHARED_SECRET", "").strip()
    if token:
        headers["X-Sandbox-Token"] = token
    audience = os.environ.get("SANDBOX_ID_TOKEN_AUDIENCE", "").strip()
    if audience:
        id_token = await _fetch_id_token(audience)
        if not id_token:
            # The private sandbox would reject the call anyway; fail closed without sending code.
            return _unavailable_result("Code execution service is unavailable. Please retry.")
        headers["Authorization"] = f"Bearer {id_token}"
    try:
        async with httpx.AsyncClient(timeout=time_limit_ms / 1000.0 + 3.0) as client:
            resp = await client.post(
                f"{sandbox_url.rstrip('/')}/execute",
                json={
                    "code": code,
                    "stdin_data": stdin_data,
                    "language": language,
                    "time_limit_ms": time_limit_ms,
                },
                headers=headers,
            )
    except Exception as e:
        logger.warning("remote_sandbox_unreachable", extra={"error_type": type(e).__name__})
        return _unavailable_result("Code execution service is unavailable. Please retry.")

    if resp.status_code != 200:
        logger.error("remote_sandbox_rejected", extra={"status": resp.status_code})
        return _unavailable_result("Code execution service is unavailable. Please retry.")
    try:
        body = resp.json()
    except ValueError:
        return _unavailable_result("Code execution service returned an invalid response.")
    if not isinstance(body, dict) or "timed_out" not in body:
        return _unavailable_result("Code execution service returned an invalid response.")
    return {
        "stdout": str(body.get("stdout", ""))[:10000],
        "stderr": str(body.get("stderr", ""))[:2000],
        "runtime_ms": int(body.get("runtime_ms", 0) or 0),
        "timed_out": bool(body.get("timed_out")),
        "error": bool(body.get("error")),
    }


async def _execute_code_subprocess(
    code: str,
    stdin_data: str,
    language: str,
    time_limit_ms: int,
) -> dict:
    """
    Execute code in a sandboxed subprocess with timeout, minimal environment,
    empty temp dir, and network egress blocked.
    If SANDBOX_SERVICE_URL is configured, dispatches to the standalone sandbox service.
    """
    sandbox_url = os.environ.get("SANDBOX_SERVICE_URL")
    if sandbox_url:
        # Once a remote sandbox is configured it is the ONLY place candidate code may run.
        # Any failure is reported as an error verdict; we never fall back to executing the
        # code on the API host (which holds the process's secrets and filesystem).
        return await _execute_remote(sandbox_url, code, stdin_data, language, time_limit_ms)

    if not _local_execution_allowed():
        logger.error("local_code_execution_refused", extra={"reason": "no SANDBOX_SERVICE_URL in non-development env"})
        return _unavailable_result("Code execution sandbox is not configured.")

    config = _LANGUAGE_CONFIGS.get(language)
    if config is None:
        return {
            "stdout": "",
            "stderr": f"Language '{language}' not supported.",
            "runtime_ms": 0,
            "timed_out": False,
            "error": True,
        }

    with tempfile.TemporaryDirectory(prefix="praxis_sandbox_", ignore_cleanup_errors=True) as tmp_dir:
        # Write network guard to prevent network egress from the candidate script
        guard_file = os.path.join(tmp_dir, "sitecustomize.py")
        with open(guard_file, "w", encoding="utf-8") as f:
            f.write(_EGRESS_BLOCKER)

        code_file = os.path.join(tmp_dir, f"solution{config['extension']}")
        with open(code_file, "w", encoding="utf-8") as f:
            f.write(code)

        minimal_env = _get_minimal_env(tmp_dir)
        cmd = config["command"] + [code_file]
        start = time.perf_counter()
        proc = None
        try:
            preexec = functools.partial(_sandbox_preexec, _DEFAULT_MEMORY_LIMIT_KB)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=tmp_dir,
                env=minimal_env,
                preexec_fn=preexec if sys.platform != "win32" else None,
            )
            stdout_data, stderr_data = await asyncio.wait_for(
                proc.communicate(input=stdin_data.encode()),
                timeout=time_limit_ms / 1000.0,
            )
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return {
                "stdout": stdout_data.decode(errors="replace")[:10000],
                "stderr": stderr_data.decode(errors="replace")[:2000],
                "runtime_ms": elapsed_ms,
                "timed_out": False,
                "error": proc.returncode != 0,
            }
        except asyncio.TimeoutError:
            if proc is not None:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass
            return {
                "stdout": "",
                "stderr": "Time limit exceeded.",
                "runtime_ms": time_limit_ms,
                "timed_out": True,
                "error": False,
            }
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass


async def run_code_against_tests(
    db: AsyncSession,
    session_id: str,
    code: str,
    test_cases: list[dict],
    language: str = "python",
    time_limit_ms: int = _DEFAULT_TIME_LIMIT_MS,
) -> dict:
    """
    Execute code against all test cases. Persist results to coding_test_run_results.
    Returns verdict + per-test results (masking hidden test inputs/outputs).
    """
    # Get current run number
    run_row = await db.execute(text("""
        SELECT COALESCE(MAX(run_number), 0) FROM coding_test_run_results WHERE session_id = :sid
    """), {"sid": session_id})
    run_number = (run_row.scalar() or 0) + 1

    results = []
    passed = 0
    # With no tests nothing was verified, so an empty run must never report success.
    verdict = "passed" if test_cases else "error"

    for i, tc in enumerate(test_cases):
        stdin = tc.get("input") or ""
        expected = (tc.get("expected_output") or "").strip()
        is_hidden = bool(tc.get("is_hidden", False))

        exec_result = await _execute_code_subprocess(code, stdin, language, time_limit_ms)

        if exec_result["timed_out"]:
            tc_verdict = "tle"
            verdict = "tle"
        elif exec_result["error"]:
            tc_verdict = "error"
            if verdict not in ("tle",):
                verdict = "error"
        else:
            actual = exec_result["stdout"].strip()
            if actual == expected:
                tc_verdict = "passed"
                passed += 1
            else:
                tc_verdict = "failed"
                if verdict not in ("tle", "error"):
                    verdict = "failed"

        results.append({
            "test_case": i + 1,
            "verdict": tc_verdict,
            "is_hidden": is_hidden,
            "stdout": "[Hidden]" if is_hidden else exec_result["stdout"][:500],
            "stderr": "[Hidden]" if is_hidden and tc_verdict != "tle" else exec_result["stderr"][:200],
            "runtime_ms": exec_result["runtime_ms"],
            "expected": "[Hidden]" if is_hidden else (expected[:200] if expected else None),
        })

    now = datetime.now(timezone.utc)
    await db.execute(text("""
        INSERT INTO coding_test_run_results
        (session_id, run_number, code_snapshot, stdout, stderr,
         tests_passed, tests_failed, runtime_ms, verdict, ran_at)
        VALUES (:sid, :run, :code, :stdout, :stderr, :passed, :failed, :rt, :verdict, :now)
    """), {
        "sid": session_id, "run": run_number, "code": code[:50000],
        "stdout": results[0]["stdout"] if results else "",
        "stderr": results[0]["stderr"] if results else "",
        "passed": passed, "failed": len(test_cases) - passed,
        "rt": results[0]["runtime_ms"] if results else 0,
        "verdict": verdict, "now": now,
    })

    # Upsert coding_session_state (creates row on first run, increments on subsequent runs)
    await db.execute(text("""
        INSERT INTO coding_session_state
          (session_id, language, current_code, test_runs, tests_passed, tests_total, last_run_at)
        VALUES (:sid, :lang, :code, 1, :passed, :total, :now)
        ON CONFLICT (session_id) DO UPDATE SET
          current_code = EXCLUDED.current_code,
          test_runs    = coding_session_state.test_runs + 1,
          tests_passed = EXCLUDED.tests_passed,
          tests_total  = EXCLUDED.tests_total,
          last_run_at  = EXCLUDED.last_run_at
    """), {
        "sid": session_id, "lang": language,
        "code": code[:50000], "passed": passed,
        "total": len(test_cases), "now": now,
    })

    await db.commit()

    return {
        "run_number": run_number,
        "verdict": verdict,
        "tests_passed": passed,
        "tests_total": len(test_cases),
        "results": results,
    }


async def get_coding_state(db: AsyncSession, session_id: str) -> Optional[dict]:
    row = await db.execute(text("""
        SELECT language, current_code, test_runs, tests_passed, tests_total
        FROM coding_session_state WHERE session_id = :sid
    """), {"sid": session_id})
    r = row.fetchone()
    if not r:
        return None
    return dict(r._mapping)
