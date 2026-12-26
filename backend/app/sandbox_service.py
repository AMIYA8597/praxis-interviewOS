"""
Standalone Sandbox Execution Service.

Runs candidate-submitted code for the API (POST /execute, authenticated by X-Sandbox-Token).
Candidate code is hostile. On Linux the kernel, not Python, confines every run:

- Its own user. The image runs this server as root only so that each run can start as the
  unprivileged `candidate` user (SANDBOX_RUN_USER): no capabilities, no supplementary groups, no
  home. Candidate code never runs as root; if that user is missing, nothing runs.
- An unreadable server. Before the first run the server sets PR_SET_DUMPABLE=0. Its memory and
  /proc/<pid>/environ, which holds SANDBOX_SHARED_SECRET, then belong to root and are closed to
  ptrace-style access, even from a process with the same uid (as when the server is not root,
  e.g. in tests).
- No network. A seccomp filter, installed with no_new_privs right before exec, makes socket(2)
  fail with EPERM for every address family and blocks io_uring, which can create sockets without
  socket(2). socketpair(2) still works for AF_UNIX stream pairs (asyncio's self-pipe). So neither
  the internet nor the metadata server is reachable, whether through `socket`, `import _socket`,
  ctypes or another binary. The filter also denies ptrace, process_vm_readv/writev, pidfd_getfd,
  unshare and setns.
- Limits: 64 MiB of address space, no further processes or threads, 64 open files, a wall-clock
  time limit, and per run a fresh, empty working directory and a minimal environment.

At startup a probe goes through the same path. The service refuses to start unless the probe runs
unprivileged, cannot open a socket, and finds no readable copy of the secret in any
/proc/<pid>/environ.

Elsewhere (Windows, macOS: development only) just the minimal environment, the time limit, the
rlimits the platform has and a Python-level socket guard apply.
"""
import asyncio
import contextlib
import ctypes
import errno
import functools
import hmac
import json
import logging
import os
import platform
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

try:  # POSIX only
    import pwd
    import resource
except ImportError:  # Windows: development only, see the module docstring
    pwd = resource = None

logger = logging.getLogger(__name__)

_DEFAULT_TIME_LIMIT_MS = 2000
_DEFAULT_MEMORY_LIMIT_KB = 65536  # 64 MB
_IS_LINUX = sys.platform.startswith("linux")
_DEFAULT_RUN_USER = "candidate"  # created by docker/Dockerfile.sandbox


class SandboxIsolationError(RuntimeError):
    """Candidate code cannot be confined as designed, so it must not run."""


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Refuse to start rather than run candidate code unconfined.
    try:
        await _isolation_self_check()
    except SandboxIsolationError as e:
        logger.critical("sandbox_isolation_self_check_failed: %s", e)
        raise
    yield


app = FastAPI(title="PRAXIS Sandbox Service", version="1.0.0", lifespan=_lifespan)


class ExecuteRequest(BaseModel):
    code: str
    stdin_data: str = ""
    language: str = "python"
    time_limit_ms: int = Field(default=_DEFAULT_TIME_LIMIT_MS, ge=100, le=10000)


class ExecuteResponse(BaseModel):
    stdout: str
    stderr: str
    runtime_ms: int
    timed_out: bool
    error: bool


# A Python-level guard, kept for a clear error message and for platforms without the seccomp
# filter. It is not a boundary: `import _socket` or ctypes go around it.
_EGRESS_BLOCKER = """
import socket

def _block_connect(*args, **kwargs):
    raise PermissionError("Network egress is disabled in this sandbox environment")

socket.socket.connect = _block_connect
socket.socket.connect_ex = lambda *a, **kw: 111
socket.create_connection = _block_connect
"""


# ── Linux confinement ─────────────────────────────────────────────────────────

# prctl(2) options (linux/prctl.h)
_PR_GET_DUMPABLE = 3
_PR_SET_DUMPABLE = 4
_PR_SET_SECCOMP = 22
_PR_SET_NO_NEW_PRIVS = 38

# seccomp and classic BPF (linux/seccomp.h, linux/filter.h, linux/audit.h)
_SECCOMP_MODE_FILTER = 2
_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO = 0x00050000
_BPF_LD_W_ABS = 0x20  # BPF_LD | BPF_W | BPF_ABS
_BPF_AND_K = 0x54  # BPF_ALU | BPF_AND | BPF_K
_BPF_JEQ_K = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_BPF_JGE_K = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_BPF_RET_K = 0x06  # BPF_RET | BPF_K
_SECCOMP_DATA_NR = 0  # offsetof(struct seccomp_data, nr)
_SECCOMP_DATA_ARCH = 4
_SECCOMP_DATA_ARGS = 16  # args[i] is 8 bytes; little-endian, so its low 32 bits come first
_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
_X32_SYSCALL_BIT = 0x40000000  # x86_64: syscall numbers of the x32 ABI
_AF_UNIX = 1
_SOCK_STREAM = 1
_SOCK_TYPE_MASK = 0xF  # the socket type without SOCK_CLOEXEC / SOCK_NONBLOCK

# arch/x86/entry/syscalls/syscall_64.tbl and include/uapi/asm-generic/unistd.h
_SYSCALL_NUMBERS = {
    "x86_64": {
        "socket": 41, "socketpair": 53, "ptrace": 101, "unshare": 272, "setns": 308,
        "process_vm_readv": 310, "process_vm_writev": 311, "io_uring_setup": 425,
        "io_uring_enter": 426, "io_uring_register": 427, "pidfd_getfd": 438,
    },
    "aarch64": {
        "unshare": 97, "ptrace": 117, "socket": 198, "socketpair": 199, "setns": 268,
        "process_vm_readv": 270, "process_vm_writev": 271, "io_uring_setup": 425,
        "io_uring_enter": 426, "io_uring_register": 427, "pidfd_getfd": 438,
    },
}
# These fail with EPERM. socket: no network for any address family (also AF_UNIX, netlink,
# packet and vsock); io_uring can create sockets without it. The rest reach into other processes
# or change namespaces.
_DENIED_SYSCALLS = (
    "socket", "io_uring_setup", "io_uring_enter", "io_uring_register",
    "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd", "unshare", "setns",
)


def _seccomp_filter(machine: str) -> bytes:
    """The seccomp program (an array of struct sock_filter) applied to candidate code."""
    numbers = _SYSCALL_NUMBERS.get(machine)
    if numbers is None:
        raise SandboxIsolationError(f"no seccomp filter for CPU architecture {machine!r}")
    allow, deny = "allow", "deny"  # jump targets, resolved below; 0 means the next instruction
    insns = [
        (_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_ARCH),
        # Other ABIs (i386, arm32 compat) number syscalls differently: deny all of them.
        (_BPF_JEQ_K, 0, deny, _AUDIT_ARCH[machine]),
        (_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_NR),
    ]
    if machine == "x86_64":
        insns.append((_BPF_JGE_K, deny, 0, _X32_SYSCALL_BIT))
    insns += [(_BPF_JEQ_K, deny, 0, numbers[name]) for name in _DENIED_SYSCALLS]
    insns += [
        (_BPF_JEQ_K, 0, allow, numbers["socketpair"]),
        (_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_ARGS),  # domain
        (_BPF_JEQ_K, 0, deny, _AF_UNIX),
        (_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_ARGS + 8),  # type
        (_BPF_AND_K, 0, 0, _SOCK_TYPE_MASK),
        (_BPF_JEQ_K, allow, deny, _SOCK_STREAM),
    ]
    targets = {allow: len(insns), deny: len(insns) + 1}
    insns += [(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW), (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | errno.EPERM)]
    program = bytearray()
    for pc, (code, jt, jf, k) in enumerate(insns):
        jt, jf = (targets[j] - pc - 1 if isinstance(j, str) else j for j in (jt, jf))
        program += struct.pack("=HBBI", code, jt, jf, k)
    return bytes(program)


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


@functools.lru_cache(maxsize=None)
def _libc_prctl():
    fn = ctypes.CDLL(None, use_errno=True).prctl
    fn.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    fn.restype = ctypes.c_int
    return fn


def _prctl(option: int, arg2: int = 0, arg3: int = 0) -> int:
    result = _libc_prctl()(option, arg2, arg3, 0, 0)
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result


@functools.lru_cache(maxsize=None)
def _seccomp_program(machine: str) -> tuple:
    """The filter as the kernel takes it, built once and kept alive for the life of the process."""
    program = _seccomp_filter(machine)
    buffer = ctypes.create_string_buffer(program, len(program))
    return buffer, _SockFprog(len(program) // 8, ctypes.addressof(buffer))


def _harden_server_process() -> None:
    """Make this process's memory and /proc/<pid>/environ unreadable from candidate code.

    A non-dumpable process's /proc/<pid> entries belong to root, and the kernel refuses
    ptrace-style access to it (environ, mem, ptrace, process_vm_readv, pidfd_getfd) without
    CAP_SYS_PTRACE, even to processes with the same uid. Idempotent; checked before every run.
    """
    try:
        _prctl(_PR_SET_DUMPABLE, 0)
        dumpable = _prctl(_PR_GET_DUMPABLE)
    except OSError as e:
        raise SandboxIsolationError(f"cannot make the server non-dumpable: {e}") from e
    if dumpable != 0:
        raise SandboxIsolationError("the server process is still dumpable")


@dataclass(frozen=True)
class _RunUser:
    name: str
    uid: int
    gid: int


def _run_user() -> _RunUser | None:
    """The user candidate code runs as when the server is root; None keeps the server's own uid."""
    if os.geteuid() != 0:
        return None
    name = os.environ.get("SANDBOX_RUN_USER", "").strip() or _DEFAULT_RUN_USER
    try:
        entry = pwd.getpwnam(name)
    except KeyError:
        raise SandboxIsolationError(
            f"run user {name!r} does not exist; candidate code never runs as root"
        ) from None
    if entry.pw_uid == 0 or entry.pw_gid == 0:
        raise SandboxIsolationError(f"run user {name!r} has uid or gid 0")
    return _RunUser(name, entry.pw_uid, entry.pw_gid)


@dataclass(frozen=True)
class _Confinement:
    run_as: _RunUser | None
    seccomp_fprog: int  # address of the struct sock_fprog to install


def _prepare_confinement() -> _Confinement | None:
    """What the child needs, prepared in the server so that the child only makes syscalls.

    None off Linux. Raises SandboxIsolationError if candidate code cannot be confined.
    """
    if not _IS_LINUX:
        return None
    _harden_server_process()
    _, fprog = _seccomp_program(platform.machine())
    return _Confinement(_run_user(), ctypes.addressof(fprog))


def _set_rlimits(memory_limit_kb: int) -> None:
    mem_bytes = memory_limit_kb * 1024
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))  # no further processes or threads
    # Last: the child is still a copy of the server, far larger than this, until exec.
    resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))


def _confine_child(confinement: _Confinement, report_fd: int) -> None:
    """preexec_fn on Linux: runs in the forked child right before exec, in this order.

    Any failure aborts the spawn, so no code runs; the failing step goes to report_fd.
    """
    step = "report pipe"
    try:
        os.set_inheritable(report_fd, False)  # closed by exec: candidate code never gets it
        step = "dumpable"
        # Until exec, this child still holds a copy of the server's memory, secret included.
        _prctl(_PR_SET_DUMPABLE, 0)
        run_as = confinement.run_as
        if run_as is not None:
            step = f"switch to user {run_as.name}"
            os.setgroups([])
            os.setresgid(run_as.gid, run_as.gid, run_as.gid)
            os.setresuid(run_as.uid, run_as.uid, run_as.uid)
            _prctl(_PR_SET_DUMPABLE, 0)  # a uid change resets it to fs.suid_dumpable
        step = "no_new_privs"
        _prctl(_PR_SET_NO_NEW_PRIVS, 1)
        step = "seccomp"
        _prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, confinement.seccomp_fprog)
        # Last, so nothing above runs out of address space; after the uid change, because
        # RLIMIT_NPROC counts the processes of the (new) user.
        step = "rlimits"
        _set_rlimits(_DEFAULT_MEMORY_LIMIT_KB)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.write(report_fd, f"{step}: {exc}".encode("utf-8", "replace")[:500])
        raise


def _best_effort_rlimits(memory_limit_kb: int) -> None:
    """preexec_fn on other POSIX systems (macOS development): the rlimits the platform has."""
    mem_bytes = memory_limit_kb * 1024
    for limit, value in ((resource.RLIMIT_AS, mem_bytes), (resource.RLIMIT_NPROC, 1), (resource.RLIMIT_NOFILE, 64)):
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(limit, (value, value))


def _read_report(fd: int) -> str:
    try:
        return os.read(fd, 1024).decode("utf-8", "replace")
    except OSError:
        return ""


def _get_minimal_env(temp_dir: str) -> dict[str, str]:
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


def _spawn(cmd: list[str], workdir: str, confinement: _Confinement | None) -> subprocess.Popen:
    """Start a run with the standard library's subprocess, never the event loop's own spawn.

    subprocess changes directory, then calls preexec_fn, then closes inherited descriptors and
    executes, nothing else. Event loops differ: uvloop calls preexec_fn first and then its own
    child setup, including setuid(<the server's uid>), which fails once the child has switched
    to the run user.
    """
    options: dict = {}
    report_r = report_w = -1
    if confinement is not None:
        report_r, report_w = os.pipe()
        options = {"preexec_fn": functools.partial(_confine_child, confinement, report_w), "pass_fds": (report_w,)}
    elif sys.platform != "win32":
        options = {"preexec_fn": functools.partial(_best_effort_rlimits, _DEFAULT_MEMORY_LIMIT_KB)}
    try:
        try:
            return subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=_get_minimal_env(workdir),
                **options,
            )
        finally:
            if report_w >= 0:
                os.close(report_w)  # the child's copy closes at exec, or when it exits on failure
    except (OSError, subprocess.SubprocessError) as e:
        if confinement is None:
            raise
        raise SandboxIsolationError(f"could not start a confined run: {_read_report(report_r) or e}") from e
    finally:
        if report_r >= 0:
            os.close(report_r)


def _run(workdir: str, confinement: _Confinement | None, stdin_data: str, time_limit_ms: int) -> dict:
    """Run solution.py in `workdir` once. Blocks: the event loop calls it in a worker thread."""
    start = time.perf_counter()
    proc = _spawn([sys.executable, "-u", "solution.py"], workdir, confinement)
    try:
        stdout_data, stderr_data = proc.communicate(stdin_data.encode(), timeout=time_limit_ms / 1000.0)
    except subprocess.TimeoutExpired:
        return {
            "stdout": "",
            "stderr": "Time limit exceeded.",
            "runtime_ms": time_limit_ms,
            "timed_out": True,
            "error": False,
        }
    finally:
        if proc.poll() is None:
            # Kill and reap the child so it does not linger as a zombie process.
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            with contextlib.suppress(OSError):
                pipe.close()
    return {
        "stdout": stdout_data.decode(errors="replace")[:10000],
        "stderr": stderr_data.decode(errors="replace")[:2000],
        "runtime_ms": int((time.perf_counter() - start) * 1000),
        "timed_out": False,
        "error": proc.returncode != 0,
    }


async def execute_code_locally(
    code: str,
    stdin_data: str = "",
    language: str = "python",
    time_limit_ms: int = _DEFAULT_TIME_LIMIT_MS,
) -> dict:
    """Run candidate code once.

    Raises SandboxIsolationError when it cannot be confined; the code then never runs.
    """
    if language != "python":
        return {
            "stdout": "",
            "stderr": f"Language '{language}' not supported.",
            "runtime_ms": 0,
            "timed_out": False,
            "error": True,
        }

    confinement = _prepare_confinement()
    with tempfile.TemporaryDirectory(prefix="praxis_sandbox_", ignore_cleanup_errors=True) as tmp_dir:
        guard_file = os.path.join(tmp_dir, "sitecustomize.py")
        with open(guard_file, "w", encoding="utf-8") as f:
            f.write(_EGRESS_BLOCKER)

        code_file = os.path.join(tmp_dir, "solution.py")
        with open(code_file, "w", encoding="utf-8") as f:
            f.write(code)

        if confinement is not None and confinement.run_as is not None:
            # The run user owns its working directory, which is also its HOME and TMPDIR.
            for path in (tmp_dir, guard_file, code_file):
                os.chown(path, confinement.run_as.uid, confinement.run_as.gid)

        return await asyncio.to_thread(_run, tmp_dir, confinement, stdin_data, time_limit_ms)


# ── Startup self-check ────────────────────────────────────────────────────────

# Runs through execute_code_locally exactly like candidate code and prints one JSON line.
_ISOLATION_PROBE = r"""
import errno, json, os, socket

def outcome(action):
    try:
        action()
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    return "allowed"

def read_server_environ():
    with open("/proc/%d/environ" % os.getppid(), "rb") as f:
        f.read()

def open_socket():
    socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()

exposed = []
for entry in os.listdir("/proc"):
    if entry.isdigit() and int(entry) != os.getpid():
        try:
            with open("/proc/%s/environ" % entry, "rb") as f:
                variables = f.read().split(b"\0")
        except OSError:
            continue
        if any(v.startswith(b"SANDBOX_SHARED_SECRET=") for v in variables):
            exposed.append(int(entry))

print(json.dumps({
    "uid": os.getuid(),
    "gid": os.getgid(),
    "groups": os.getgroups(),
    "server_environ": outcome(read_server_environ),
    "socket": outcome(open_socket),
    "exposed": exposed,
}))
"""


def _isolation_problems(report: dict, run_as: _RunUser | None) -> list[str]:
    """What the probe found wrong; empty if the confinement holds."""
    problems = []
    if report.get("uid") == 0:
        problems.append("candidate code runs as root")
    if run_as is not None and (report.get("uid"), report.get("gid"), report.get("groups")) != (
        run_as.uid, run_as.gid, []
    ):
        problems.append(f"candidate code does not run as {run_as.name} without supplementary groups")
    if report.get("socket") != "EPERM":
        problems.append(f"socket(AF_INET) was not denied by the seccomp filter ({report.get('socket')})")
    if report.get("server_environ") == "allowed":
        problems.append("candidate code can read the server's /proc/<pid>/environ")
    if report.get("exposed"):
        problems.append(f"SANDBOX_SHARED_SECRET is readable in /proc/<pid>/environ of pids {report['exposed']}")
    return problems


async def _isolation_self_check() -> None:
    """Probe the confinement where the service runs; raises SandboxIsolationError unless it holds."""
    if not _IS_LINUX:
        logger.warning(
            "sandbox_isolation_unavailable: no kernel confinement for candidate code on %s; development only",
            sys.platform,
        )
        return
    result = await execute_code_locally(_ISOLATION_PROBE, time_limit_ms=10000)
    try:
        report = json.loads(result["stdout"])
    except ValueError:
        report = None
    if not isinstance(report, dict):
        raise SandboxIsolationError(f"the isolation probe failed: {result['stderr'][-500:]!r}")
    problems = _isolation_problems(report, _run_user())
    if problems:
        raise SandboxIsolationError("; ".join(problems))
    logger.info(
        "sandbox_isolation_verified: candidate code runs as uid %s without network access (seccomp, %s)",
        report["uid"],
        platform.machine(),
    )


# ── HTTP API ──────────────────────────────────────────────────────────────────

@app.get("/health/live")
async def health_live():
    return {"status": "ok", "service": "praxis-sandbox"}


def _configured_secret() -> str:
    # Surrounding whitespace is ignored, as on the API side: a Secret Manager value created
    # with `echo` ends in a newline that the API cannot send in a header.
    return os.environ.get("SANDBOX_SHARED_SECRET", "").strip()


def _authorized(presented: str | None) -> bool:
    """Constant-time check of the shared secret sent by the API as X-Sandbox-Token."""
    expected = _configured_secret()
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


@app.post("/execute", response_model=ExecuteResponse)
async def execute_endpoint(req: ExecuteRequest, x_sandbox_token: str | None = Header(default=None)):
    # Anyone who can reach this port could otherwise run arbitrary code in this container.
    # Fail closed: without a configured secret the service refuses all execution.
    if not _configured_secret():
        raise HTTPException(status_code=503, detail="Sandbox is not configured")
    if not _authorized(x_sandbox_token):
        raise HTTPException(status_code=401, detail="Invalid sandbox token")
    try:
        return await execute_code_locally(
            code=req.code,
            stdin_data=req.stdin_data,
            language=req.language,
            time_limit_ms=req.time_limit_ms,
        )
    except SandboxIsolationError as e:
        logger.error("sandbox_isolation_failed: %s", e)
        raise HTTPException(status_code=503, detail="Sandbox isolation is unavailable") from None


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s %(message)s")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8001")))
