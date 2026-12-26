"""
Process isolation in the standalone sandbox service (backend/app/sandbox_service.py).

Candidate code runs as a child of the sandbox server, whose environment holds
SANDBOX_SHARED_SECRET, and the stdout of non-hidden test cases goes back to the candidate.

On every platform, proves that:
1. the seccomp filter (x86_64 and aarch64), run in a small BPF interpreter, denies socket() for
   every address family, io_uring, ptrace, process_vm_readv/writev, pidfd_getfd, unshare, setns,
   other ABIs and non-stream socketpairs, and allows ordinary syscalls
2. an isolation failure is HTTP 503 and no code runs
3. the startup self-check reports each kind of failure, and the service starts where tests run

On Linux, against the real kernel, proves that:
4. candidate code cannot read the secret from a real server process (/proc/<pid>/environ, its
   memory, ptrace), while a dumpable process with the same uid stays readable (not vacuous)
5. without PR_SET_DUMPABLE the startup self-check finds the readable secret and the server
   refuses to start
6. candidate code cannot open sockets, even through `_socket` or libc, which go around the
   Python-level guard
7. asyncio and socketpair still work; namespaces, io_uring, process_vm_readv and ptrace do not
8. candidate code inherits no file descriptors besides stdin, stdout and stderr
9. a failing confinement step is reported, and nothing runs
10. as root, candidate code runs as the run user without groups, and never as root
11. all of this holds under uvloop too, whose own spawn breaks the switch to the run user
"""
import asyncio
import contextlib
import errno
import json
import os
import platform
import socket
import struct
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import sandbox_service as sbx

LINUX = sys.platform.startswith("linux")
ROOT = LINUX and os.geteuid() == 0
linux_only = pytest.mark.skipif(not LINUX, reason="kernel confinement is Linux-only")
REPO_ROOT = Path(__file__).resolve().parents[3]
TOKEN = "a-long-shared-secret"


@pytest.fixture(autouse=True)
def _run_user_when_root(monkeypatch):
    """As root, candidate code needs an unprivileged user; `candidate` exists only in the image."""
    if ROOT and not os.environ.get("SANDBOX_RUN_USER"):
        import pwd

        try:
            pwd.getpwnam(sbx._DEFAULT_RUN_USER)
        except KeyError:
            monkeypatch.setenv("SANDBOX_RUN_USER", "nobody")


# ── The seccomp filter, on every platform ───────────────────────────────────────

EPERM = sbx._SECCOMP_RET_ERRNO | errno.EPERM
ALLOW = sbx._SECCOMP_RET_ALLOW
AUDIT_ARCH_I386, AUDIT_ARCH_ARM = 0x40000003, 0x40000028
AF_UNIX, AF_INET, AF_INET6, AF_NETLINK, AF_PACKET, AF_VSOCK = 1, 2, 10, 16, 17, 40
SOCK_STREAM, SOCK_DGRAM, SOCK_SEQPACKET = 1, 2, 5
SOCK_NONBLOCK, SOCK_CLOEXEC = 0o4000, 0o2000000
# Syscalls ordinary Python code makes; they must stay allowed.
ORDINARY_SYSCALLS = {
    "x86_64": {"read": 0, "write": 1, "close": 3, "mmap": 9, "clone": 56, "execve": 59, "kill": 62,
               "exit_group": 231, "openat": 257, "getrandom": 318},
    "aarch64": {"openat": 56, "close": 57, "read": 63, "write": 64, "exit_group": 94, "kill": 129,
                "clone": 220, "execve": 221, "mmap": 222, "getrandom": 278},
}


def run_filter(program: bytes, nr: int, arch: int, *args: int) -> int:
    """Evaluate a classic BPF seccomp program for one syscall, as the kernel does."""
    data = struct.pack("=iIQ6Q", nr, arch, 0, *args, *[0] * (6 - len(args)))  # struct seccomp_data
    pc = acc = 0
    for _ in range(len(program) // 8):  # jumps only go forward
        code, jt, jf, k = struct.unpack_from("=HBBI", program, pc * 8)
        if code == sbx._BPF_LD_W_ABS:
            acc, pc = struct.unpack_from("=I", data, k)[0], pc + 1
        elif code == sbx._BPF_AND_K:
            acc, pc = acc & k, pc + 1
        elif code == sbx._BPF_JEQ_K:
            pc += 1 + (jt if acc == k else jf)
        elif code == sbx._BPF_JGE_K:
            pc += 1 + (jt if acc >= k else jf)
        elif code == sbx._BPF_RET_K:
            return k
        else:
            raise AssertionError(f"unexpected BPF instruction {code:#x}")
    raise AssertionError("the program ran off its end")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_seccomp_filter_denies_network_and_cross_process_syscalls(machine):
    program = sbx._seccomp_filter(machine)
    nr = sbx._SYSCALL_NUMBERS[machine]
    arch = sbx._AUDIT_ARCH[machine]

    for family in (AF_INET, AF_INET6, AF_UNIX, AF_NETLINK, AF_PACKET, AF_VSOCK):
        for sock_type in (SOCK_STREAM, SOCK_DGRAM | SOCK_CLOEXEC):
            assert run_filter(program, nr["socket"], arch, family, sock_type) == EPERM, family
    for name in ("io_uring_setup", "io_uring_enter", "io_uring_register", "ptrace", "process_vm_readv",
                 "process_vm_writev", "pidfd_getfd", "unshare", "setns"):
        assert run_filter(program, nr[name], arch) == EPERM, name

    # asyncio's self-pipe is socket.socketpair(): AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC.
    socketpair = nr["socketpair"]
    assert run_filter(program, socketpair, arch, AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC) == ALLOW
    assert run_filter(program, socketpair, arch, AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK) == ALLOW
    # Only stream pairs: a datagram pair could sendto() other AF_UNIX sockets.
    assert run_filter(program, socketpair, arch, AF_UNIX, SOCK_DGRAM) == EPERM
    assert run_filter(program, socketpair, arch, AF_UNIX, SOCK_SEQPACKET) == EPERM
    assert run_filter(program, socketpair, arch, AF_INET, SOCK_STREAM) == EPERM

    for name, number in ORDINARY_SYSCALLS[machine].items():
        assert run_filter(program, number, arch) == ALLOW, name


@pytest.mark.parametrize("machine, compat_arch", [("x86_64", AUDIT_ARCH_I386), ("aarch64", AUDIT_ARCH_ARM)])
def test_seccomp_filter_denies_other_abis(machine, compat_arch):
    """32-bit syscalls number things differently (i386 socketcall is 102, socket 359)."""
    program = sbx._seccomp_filter(machine)
    for number in (0, 1, 3, 102, 281, 359):
        assert run_filter(program, number, compat_arch, AF_INET, SOCK_STREAM) == EPERM
    if machine == "x86_64":
        native = sbx._AUDIT_ARCH["x86_64"]
        x32_socket = sbx._X32_SYSCALL_BIT | sbx._SYSCALL_NUMBERS["x86_64"]["socket"]
        assert run_filter(program, x32_socket, native, AF_INET, SOCK_STREAM) == EPERM
        assert run_filter(program, sbx._X32_SYSCALL_BIT, native) == EPERM


def test_no_seccomp_filter_for_unknown_architectures():
    with pytest.raises(sbx.SandboxIsolationError, match="riscv64"):
        sbx._seccomp_filter("riscv64")


# ── Failing closed, on every platform ───────────────────────────────────────────

def test_isolation_failure_is_503_and_runs_nothing(monkeypatch):
    def refuse():
        raise sbx.SandboxIsolationError("seccomp is unavailable")

    monkeypatch.setenv("SANDBOX_SHARED_SECRET", TOKEN)
    monkeypatch.setattr(sbx, "_prepare_confinement", refuse)
    spawn = Mock(side_effect=AssertionError("candidate code must not run unconfined"))
    monkeypatch.setattr(sbx.subprocess, "Popen", spawn)

    resp = TestClient(sbx.app).post("/execute", json={"code": "print(1)"}, headers={"X-Sandbox-Token": TOKEN})

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Sandbox isolation is unavailable"
    spawn.assert_not_called()


CONFINED = {"uid": 10002, "gid": 10002, "groups": [], "server_environ": "EACCES", "socket": "EPERM", "exposed": []}
RUN_AS = sbx._RunUser("candidate", 10002, 10002)


def test_self_check_accepts_confined_probe_reports():
    assert sbx._isolation_problems(CONFINED, RUN_AS) == []
    # A non-root server keeps its own uid and groups for candidate code.
    assert sbx._isolation_problems({**CONFINED, "uid": 1001, "gid": 1001, "groups": [4, 27]}, None) == []


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"uid": 0, "gid": 0}, "runs as root"),
        ({"groups": [27]}, "without supplementary groups"),
        ({"socket": "allowed"}, "not denied by the seccomp filter"),
        ({"socket": "EAFNOSUPPORT"}, "not denied by the seccomp filter"),
        ({"server_environ": "allowed"}, "can read the server's /proc/<pid>/environ"),
        ({"exposed": [1]}, "SANDBOX_SHARED_SECRET is readable"),
    ],
)
def test_self_check_reports_each_failure(change, problem):
    problems = sbx._isolation_problems({**CONFINED, **change}, RUN_AS)
    assert any(problem in p for p in problems), problems


def test_service_passes_its_self_check_and_runs_code(monkeypatch):
    """Starting the app runs the self-check: on Linux against the real kernel."""
    monkeypatch.setenv("SANDBOX_SHARED_SECRET", TOKEN)
    with TestClient(sbx.app) as client:
        resp = client.post(
            "/execute",
            json={"code": "print('sandbox-ok')", "time_limit_ms": 10000},
            headers={"X-Sandbox-Token": TOKEN},
        )
    assert resp.status_code == 200
    assert resp.json()["stdout"].strip() == "sandbox-ok"


# ── A real server process, on Linux ─────────────────────────────────────────────

LEAK_PROBE = r'''
import ctypes, errno, json, os

def outcome(action):
    try:
        action()
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    return "allowed"

def read(path):
    with open(path, "rb") as f:
        return f.read()

server = os.getppid()
libc = ctypes.CDLL(None, use_errno=True)

def ptrace_attach():
    if libc.ptrace(16, server, None, None) != 0:  # PTRACE_ATTACH
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

found = {"secret": [], "decoy": []}
for entry in os.listdir("/proc"):
    if entry.isdigit():
        try:
            variables = read("/proc/%s/environ" % entry).split(b"\0")
        except OSError:
            continue
        for v in variables:
            if v.startswith(b"SANDBOX_SHARED_SECRET="):
                found["secret"].append(v.decode(errors="replace"))
            elif v.startswith(b"PRAXIS_DECOY="):
                found["decoy"].append(int(entry))

print(json.dumps({
    "environ": outcome(lambda: read("/proc/%d/environ" % server)),
    "mem": outcome(lambda: open("/proc/%d/mem" % server, "rb").close()),
    "ptrace": outcome(ptrace_attach),
    "found": found,
}))
'''


@pytest.fixture
def sandbox_server(tmp_path):
    """Starts the sandbox app under uvicorn with the secret in its initial environment.

    Unlike os.environ in this process, that is what /proc/<pid>/environ shows.
    """
    started = []

    def start(secret: str, harden: bool = True):
        n = len(started)
        uds, log = tmp_path / f"sandbox-{n}.sock", tmp_path / f"sandbox-{n}.log"
        disable = "" if harden else "sandbox_service._harden_server_process = lambda: None"
        script = "\n".join([
            "import logging, uvicorn",
            "from backend.app import sandbox_service",
            "logging.basicConfig(level=logging.INFO)",
            disable,
            f"uvicorn.run(sandbox_service.app, uds={str(uds)!r})",
        ])
        env = {**os.environ, "SANDBOX_SHARED_SECRET": secret, "PYTHONPATH": str(REPO_ROOT)}
        log_file = open(log, "wb")
        proc = subprocess.Popen(
            [sys.executable, "-c", script], cwd=REPO_ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT
        )
        started.append((proc, log_file))
        return proc, uds, log

    yield start
    for proc, log_file in started:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        log_file.close()


@contextlib.contextmanager
def _client_when_serving(proc, uds: Path, log: Path, timeout: float = 30.0):
    """Yields a client for the server on `uds` once it answers /health/live."""
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(uds)), base_url="http://sandbox", timeout=30.0) as client:
        deadline = time.monotonic() + timeout
        while True:
            if proc.poll() is not None:
                pytest.fail(f"the sandbox server exited with {proc.returncode}:\n{log.read_text(errors='replace')}")
            if uds.exists():
                try:
                    if client.get("/health/live").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
            if time.monotonic() >= deadline:
                pytest.fail(f"the sandbox server did not start:\n{log.read_text(errors='replace')}")
            time.sleep(0.1)
        yield client


@pytest.fixture
def decoy():
    """A dumpable process with this test's uid and a marker in its environment."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        env={**os.environ, "PRAXIS_DECOY": "1"},
    )
    yield proc
    proc.kill()
    proc.wait()


@linux_only
def test_candidate_code_cannot_read_the_servers_secret(sandbox_server, decoy):
    secret = f"sandbox-secret-{time.time_ns()}"
    proc, uds, log = sandbox_server(secret)
    with _client_when_serving(proc, uds, log) as client:
        resp = client.post(
            "/execute",
            json={"code": LEAK_PROBE, "time_limit_ms": 10000},
            headers={"X-Sandbox-Token": secret},
        )

    assert resp.status_code == 200, resp.text
    assert secret not in resp.text
    report = json.loads(resp.json()["stdout"])
    assert report["found"]["secret"] == []
    assert report["environ"] in {"EACCES", "EPERM"}
    assert report["mem"] in {"EACCES", "EPERM"}
    assert report["ptrace"] == "EPERM"
    if not ROOT:
        # Not vacuous: the probe does read a dumpable process with its own uid.
        assert decoy.pid in report["found"]["decoy"]
    assert "sandbox_isolation_verified" in log.read_text(errors="replace")


@linux_only
@pytest.mark.skipif(ROOT, reason="as root, the run user cannot read root's environment anyway")
def test_without_the_dumpable_hardening_the_server_refuses_to_start(sandbox_server):
    secret = f"sandbox-secret-{time.time_ns()}"
    proc, _uds, log = sandbox_server(secret, harden=False)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pytest.fail("the server started although candidate code can read its environment")

    output = log.read_text(errors="replace")
    assert proc.returncode != 0
    assert "candidate code can read the server's /proc/<pid>/environ" in output
    assert f"SANDBOX_SHARED_SECRET is readable in /proc/<pid>/environ of pids [{proc.pid}]" in output
    assert secret not in output


# ── In-process runs, on Linux ───────────────────────────────────────────────────

@linux_only
def test_runs_are_confined_whatever_the_event_loop():
    """uvloop's own spawn calls setuid(<server uid>) after preexec_fn: as root, after the switch
    to the run user, that fails. Runs therefore never go through the event loop's spawn."""
    uvloop = pytest.importorskip("uvloop")
    code = textwrap.dedent("""
        import os, socket
        try:
            socket.socket()
            print(os.getuid(), "socket created")
        except OSError as exc:
            print(os.getuid(), exc.errno)
    """)
    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        result = runner.run(sbx.execute_code_locally(code, time_limit_ms=10000))

    assert not result["error"], result["stderr"]
    uid, outcome = result["stdout"].split()
    assert outcome == str(errno.EPERM)
    if ROOT:
        assert int(uid) == sbx._run_user().uid


@linux_only
async def test_server_is_not_dumpable_once_it_runs_code():
    result = await sbx.execute_code_locally("print(1)")
    assert result["stdout"].strip() == "1"
    assert sbx._prctl(sbx._PR_GET_DUMPABLE) == 0


@linux_only
async def test_candidate_code_cannot_open_sockets_even_around_the_python_guard(tmp_path):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    code = textwrap.dedent(f"""
        import ctypes, _socket
        try:
            s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
            s.connect(("127.0.0.1", {port}))
            print("C module: connected")
        except OSError as exc:
            print("C module:", type(exc).__name__, exc.errno)
        libc = ctypes.CDLL(None, use_errno=True)
        print("libc:", libc.socket(2, 1, 0), ctypes.get_errno())
        for family in (_socket.AF_INET6, _socket.AF_UNIX, _socket.AF_NETLINK):
            try:
                _socket.socket(family, _socket.SOCK_DGRAM)
                print("family", family, "created")
            except OSError as exc:
                print("family", family, exc.errno)
    """)
    try:
        # The Python-level guard alone (sitecustomize, no seccomp) does not stop `_socket`.
        guard_dir = tmp_path / "guard"
        guard_dir.mkdir()
        (guard_dir / "sitecustomize.py").write_text(sbx._EGRESS_BLOCKER)
        unconfined = subprocess.run(
            [sys.executable, "-c", code], env=sbx._get_minimal_env(str(guard_dir)),
            capture_output=True, text=True, timeout=30,
        )
        assert "C module: connected" in unconfined.stdout, unconfined.stdout + unconfined.stderr

        result = await sbx.execute_code_locally(code, time_limit_ms=10000)
    finally:
        listener.close()

    out = result["stdout"]
    assert "connected" not in out and "created" not in out, out
    assert f"C module: PermissionError {errno.EPERM}" in out, out + result["stderr"]
    assert f"libc: -1 {errno.EPERM}" in out
    assert out.count(f" {errno.EPERM}\n") == 5


@linux_only
async def test_asyncio_and_socketpair_still_work():
    code = textwrap.dedent("""
        import asyncio, socket

        async def main():
            reader, writer = await asyncio.open_connection(sock=socket.socketpair()[0])
            writer.close()
            return "asyncio ok"

        print(asyncio.run(main()))
        a, b = socket.socketpair()
        a.sendall(b"ping")
        print("socketpair", b.recv(4).decode())
    """)
    result = await sbx.execute_code_locally(code, time_limit_ms=10000)
    assert not result["error"], result["stderr"]
    assert result["stdout"].split("\n")[:2] == ["asyncio ok", "socketpair ping"]


@linux_only
async def test_namespaces_io_uring_process_vm_and_ptrace_are_denied():
    numbers = sbx._SYSCALL_NUMBERS[platform.machine()]
    code = textwrap.dedent(f"""
        import ctypes, socket
        libc = ctypes.CDLL(None, use_errno=True)

        def outcome(result):
            return ctypes.get_errno() if result == -1 else "succeeded"

        try:
            socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            print("dgram socketpair succeeded")
        except OSError as exc:
            print("dgram socketpair", exc.errno)
        print("unshare", outcome(libc.unshare(0x10000000)))  # CLONE_NEWUSER
        params = ctypes.create_string_buffer(120)  # struct io_uring_params
        print("io_uring_setup", outcome(libc.syscall({numbers['io_uring_setup']}, 1, params)))
        print("process_vm_readv", outcome(libc.syscall({numbers['process_vm_readv']}, 1, None, 0, None, 0, 0)))
        print("ptrace", outcome(libc.ptrace(0, 0, None, None)))  # PTRACE_TRACEME
    """)
    result = await sbx.execute_code_locally(code, time_limit_ms=10000)
    assert not result["error"], result["stderr"]
    for name in ("dgram socketpair", "unshare", "io_uring_setup", "process_vm_readv", "ptrace"):
        assert f"{name} {errno.EPERM}\n" in result["stdout"], result["stdout"]


@linux_only
async def test_candidate_code_inherits_only_stdio():
    # More open descriptors than the child's RLIMIT_NOFILE of 64, so high numbers are covered too.
    extra = [os.open(os.devnull, os.O_RDONLY) for _ in range(80)]
    try:
        result = await sbx.execute_code_locally(textwrap.dedent("""
            import os

            def is_open(fd):
                try:
                    os.fstat(fd)
                except OSError:
                    return False
                return True

            print([fd for fd in range(3, 4096) if is_open(fd)])
        """), time_limit_ms=10000)
    finally:
        for fd in extra:
            os.close(fd)
    assert result["stdout"].strip() == "[]", result


@linux_only
async def test_a_failing_confinement_step_is_reported_and_nothing_runs(monkeypatch, tmp_path):
    marker = tmp_path / "ran"
    monkeypatch.setattr(sbx, "_SECCOMP_MODE_FILTER", 99)  # no such mode: prctl fails with EINVAL
    with pytest.raises(sbx.SandboxIsolationError, match=r"seccomp: \[Errno 22\]"):
        await sbx.execute_code_locally(f"open({str(marker)!r}, 'w').close()")
    assert not marker.exists()


@linux_only
@pytest.mark.skipif(not ROOT, reason="needs root")
async def test_as_root_candidate_code_runs_as_the_run_user():
    run_as = sbx._run_user()
    result = await sbx.execute_code_locally("import os; print(os.getuid(), os.getgid(), os.getgroups())")
    assert result["stdout"].split() == [str(run_as.uid), str(run_as.gid), "[]"]


@linux_only
@pytest.mark.skipif(not ROOT, reason="needs root")
@pytest.mark.parametrize("user, reason", [("no-such-user-praxis", "never runs as root"), ("root", "uid or gid 0")])
async def test_as_root_nothing_runs_without_an_unprivileged_run_user(monkeypatch, user, reason):
    monkeypatch.setenv("SANDBOX_RUN_USER", user)
    with pytest.raises(sbx.SandboxIsolationError, match=reason):
        await sbx.execute_code_locally("print(1)")
