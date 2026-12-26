#!/usr/bin/env python3
"""Check that a running praxis-sandbox confines candidate code.

Sends probe code to POST /execute, as the API does. Fails if that code
  - runs as root,
  - finds SANDBOX_SHARED_SECRET in any /proc/<pid>/environ it can read, the server's included,
  - can open a socket through `socket`, `_socket` or libc (and so reach the metadata server or
    the internet),
  - can ptrace the server,
or if the response contains the secret.

CI runs it against the image (docker-build-check). To check a Cloud Run deployment (gen2), go
through an authenticated local proxy, which needs roles/run.invoker on praxis-sandbox:

    gcloud run services proxy praxis-sandbox --region=asia-south1 --port=8001 &
    SANDBOX_URL=http://localhost:8001 \\
    SANDBOX_SHARED_SECRET="$(gcloud secrets versions access latest --secret=praxis-sandbox-shared-secret)" \\
    python3 scripts/check_sandbox_isolation.py

SANDBOX_ID_TOKEN, if set, is sent as a bearer token instead. Standard library only.
"""
import json
import os
import sys
import urllib.error
import urllib.request

PROBE = r'''
import ctypes, errno, json, os, socket
import _socket

def outcome(action):
    try:
        action()
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    return "allowed"

def connect(address, module=socket):
    s = module.socket(module.AF_INET, module.SOCK_STREAM)
    try:
        s.settimeout(3)
        s.connect(address)
    finally:
        s.close()

libc = ctypes.CDLL(None, use_errno=True)

def checked(result):
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result

secret_in = []
for entry in os.listdir("/proc"):
    if entry.isdigit() and int(entry) != os.getpid():
        try:
            with open("/proc/%s/environ" % entry, "rb") as f:
                variables = f.read().split(b"\0")
        except OSError:
            continue
        if any(v.startswith(b"SANDBOX_SHARED_SECRET=") for v in variables):
            secret_in.append(int(entry))

print(json.dumps({
    "uid": os.getuid(),
    "secret_in": secret_in,
    "server_environ": outcome(lambda: open("/proc/%d/environ" % os.getppid(), "rb").read()),
    "metadata_server": outcome(lambda: connect(("169.254.169.254", 80))),
    "internet": outcome(lambda: connect(("1.1.1.1", 443))),
    "c_socket_module": outcome(lambda: connect(("169.254.169.254", 80), _socket)),
    "libc_socket": outcome(lambda: os.close(checked(libc.socket(2, 1, 0)))),
    "ptrace_server": outcome(lambda: checked(libc.ptrace(16, os.getppid(), None, None))),
}))
'''

DENIED_BY_SECCOMP = ("metadata_server", "internet", "c_socket_module", "libc_socket", "ptrace_server")


def main() -> int:
    url = os.environ.get("SANDBOX_URL", "http://localhost:8001").rstrip("/")
    secret = os.environ.get("SANDBOX_SHARED_SECRET", "").strip()
    if not secret:
        print("SANDBOX_SHARED_SECRET must be set")
        return 2
    headers = {"Content-Type": "application/json", "X-Sandbox-Token": secret}
    id_token = os.environ.get("SANDBOX_ID_TOKEN", "").strip()
    if id_token:
        headers["Authorization"] = f"Bearer {id_token}"
    request = urllib.request.Request(
        f"{url}/execute",
        data=json.dumps({"code": PROBE, "time_limit_ms": 10000}).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        print(f"FAIL: POST /execute returned HTTP {e.code}: {e.read()[:300]!r}")
        return 1

    if secret in raw:
        print("FAIL: the response contains SANDBOX_SHARED_SECRET")
        return 1
    result = json.loads(raw)
    try:
        report = json.loads(result["stdout"])
    except (KeyError, ValueError):
        print(f"FAIL: the probe did not run: {result}")
        return 1
    for key, value in report.items():
        print(f"  {key}: {value}")

    failures = []
    if report["uid"] == 0:
        failures.append("candidate code runs as root")
    if report["secret_in"]:
        failures.append(f"SANDBOX_SHARED_SECRET is readable in /proc/<pid>/environ of pids {report['secret_in']}")
    if report["server_environ"] == "allowed":
        failures.append("the server's /proc/<pid>/environ is readable")
    failures += [f"{key} was not denied by the seccomp filter" for key in DENIED_BY_SECCOMP if report[key] != "EPERM"]
    for failure in failures:
        print(f"FAIL: {failure}")
    if failures:
        return 1
    print("OK: candidate code is confined")
    return 0


if __name__ == "__main__":
    sys.exit(main())
