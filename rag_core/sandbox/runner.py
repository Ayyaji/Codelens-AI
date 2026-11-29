"""Run untrusted student code with a timeout and resource limits.

The child does not inherit API keys. CPU, address space, file size, and the
number of processes are capped. Two Linux backends enforce the rest:

* ``codelens-sandbox`` (the production image) is a setuid-root helper. It
  chroots into a copy of the Python runtime that has no ``/proc`` and no
  application files, then switches to uid 10002. Docker's default capability
  set is enough for that. The container does not need to be privileged.
* Otherwise an unprivileged user, mount, PID, and network namespace is used.
  That is what local runs and pytest use. Docker's default seccomp profile
  blocks those mounts, which is why the image ships the helper.

Both backends exec the boot script below. The script installs a seccomp
filter that rejects network sockets, namespace changes, and ptrace before
the student's file runs. Nothing here uses exec or eval in the API process.
"""

from __future__ import annotations

import logging
import os
import signal
import stat
import subprocess
import sys
import tempfile

from rag_core.sandbox.isolate import exec_in_namespace

logger = logging.getLogger("codelens.sandbox")

DEFAULT_TIMEOUT = 2.0
MAX_TIMEOUT = 5.0
MAX_CODE_CHARS = 20_000
MAX_OUTPUT_CHARS = 8_000
MEMORY_BYTES = 768 * 1024 * 1024
MAX_PROCESSES = 16
MAX_FILES = 128
HELPER_PATH = os.environ.get("CODELENS_SANDBOX_HELPER", "/usr/local/libexec/codelens-sandbox")

# Self-contained on purpose: the boot file runs inside the jail, where the
# application package is not importable. Syscall numbers are the Linux x86_64
# and aarch64 ABIs (asm/unistd_64.h and asm-generic/unistd.h).
_BOOT = r'''
import os
import sys

def _fail(message):
    sys.stderr.write(message + "\n")
    sys.exit(1)

def _limits():
    cpu = int(sys.argv[1])
    mem = int(sys.argv[2])
    nproc = int(sys.argv[3])
    try:
        import resource
    except ImportError:
        _fail("Sandbox could not set resource limits.")
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    except (ValueError, OSError):
        _fail("Sandbox could not set the memory limit.")
    resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, 1_000_000))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (MAX_FILES, MAX_FILES))
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
    except (ValueError, OSError):
        _fail("Sandbox could not set the process limit.")

def _seccomp():
    import ctypes
    machine = os.uname().machine
    audit = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
    deny = {
        "x86_64": (
            41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55,
            101, 109, 112, 155, 161, 165, 166, 272, 288, 299, 307, 308,
            310, 311, 425, 426, 427, 428, 429, 430, 431, 432, 433, 438, 442,
        ),
        "aarch64": (
            39, 40, 41, 51, 97, 117, 154, 157, 198, 199, 200, 201, 202, 203,
            204, 205, 206, 207, 208, 209, 210, 211, 212, 242, 243, 268, 269,
            270, 271, 425, 426, 427, 428, 429, 430, 431, 432, 433, 438, 442,
        ),
    }
    if machine not in audit:
        _fail("Sandbox does not support this CPU.")
    libc = ctypes.CDLL(None, use_errno=True)

    class _Filter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_uint16),
            ("jt", ctypes.c_uint8),
            ("jf", ctypes.c_uint8),
            ("k", ctypes.c_uint32),
        ]

    class _Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_Filter))]

    instructions = [
        _Filter(0x20, 0, 0, 4),
        _Filter(0x15, 1, 0, audit[machine]),
        _Filter(0x06, 0, 0, 0x80000000),
        _Filter(0x20, 0, 0, 0),
    ]
    for number in deny[machine]:
        instructions.append(_Filter(0x15, 0, 1, number))
        instructions.append(_Filter(0x06, 0, 0, 0x00050000 | 1))
    instructions.append(_Filter(0x06, 0, 0, 0x7FFF0000))
    table = (_Filter * len(instructions))(*instructions)
    program = _Prog(len(instructions), table)
    libc.prctl.argtypes = [
        ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong
    ]
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        _fail("Sandbox could not lock privileges.")
    if libc.prctl(22, 2, ctypes.addressof(program), 0, 0) != 0:
        _fail("Sandbox could not install the syscall filter.")

if __name__ == "__main__":
    import runpy
    student = sys.argv[4]
    _limits()
    _seccomp()
    sys.argv = [student]
    runpy.run_path(student, run_name="__main__")
'''

# The boot script is text. MAX_FILES is the nofile limit baked into that text.
_BOOT = _BOOT.replace("MAX_FILES", str(MAX_FILES))


def _clip(data: bytes | str | None) -> str:
    if data is None:
        return ""
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + "\n...[truncated]"
    return text


def _empty(stderr: str, exit_code: int = 1) -> dict:
    return {"stdout": "", "stderr": stderr, "exit_code": exit_code, "timed_out": False}


def _clean_env(home: str) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": home,
        "TMPDIR": home,
    }


def _helper_ready(path: str = HELPER_PATH) -> bool:
    """True when the production helper is a root setuid binary we can execute."""
    try:
        info = os.stat(path)
    except OSError:
        return False
    mode = info.st_mode
    return stat.S_ISREG(mode) and bool(mode & stat.S_ISUID) and info.st_uid == 0 and os.access(path, os.X_OK)


def _launch(boot_path: str, main_path: str, cpu: int, mem: int, nproc: int, home: str) -> subprocess.Popen:
    env = _clean_env(home)
    if _helper_ready():
        argv = [HELPER_PATH, str(cpu), str(mem), str(nproc), boot_path, main_path]
        return subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=home,
            env=env,
            start_new_session=True,
        )

    def _preexec(
        exe: str = sys.executable,
        boot: str = boot_path,
        main: str = main_path,
        cpu_limit: int = cpu,
        mem_limit: int = mem,
        proc_limit: int = nproc,
    ) -> None:
        exec_in_namespace(exe, boot, main, cpu_limit, mem_limit, proc_limit)

    # Arguments are a fallback that exits. The preexec function execs the jail
    # and does not return. If it did, this command would not run student code.
    return subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stderr.write('Sandbox did not start.\\n'); sys.exit(1)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=home,
        env=env,
        start_new_session=True,
        preexec_fn=_preexec,
    )


def run_code(
    code: str,
    language: str = "python",
    stdin: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Execute Python and return stdout, stderr, exit_code, and timed_out.

    Other languages are rejected. They are never passed to a shell.
    """
    language = (language or "python").strip().lower()
    if language not in {"python", "py", "python3"}:
        return _empty(f"Unsupported language: {language}. Only python can be run here.")
    if code is None or not str(code).strip():
        return _empty("No code was provided.")
    if len(code) > MAX_CODE_CHARS:
        return _empty(f"Code exceeds the {MAX_CODE_CHARS} character limit.")

    timeout = min(max(float(timeout), 0.1), MAX_TIMEOUT)
    cpu_seconds = max(1, int(timeout + 0.999))

    with tempfile.TemporaryDirectory(prefix="codelens-") as tmp:
        student_path = os.path.join(tmp, "main.py")
        boot_path = os.path.join(tmp, "boot.py")
        with open(student_path, "w", encoding="utf-8") as handle:
            handle.write(code)
        with open(boot_path, "w", encoding="utf-8") as handle:
            handle.write(_BOOT)
        os.chmod(boot_path, stat.S_IRUSR | stat.S_IWUSR)
        os.chmod(student_path, stat.S_IRUSR | stat.S_IWUSR)

        try:
            proc = _launch(boot_path, student_path, cpu_seconds, MEMORY_BYTES, MAX_PROCESSES, tmp)
        except OSError as exc:
            logger.warning("sandbox failed to start: %s", exc)
            return _empty("Sandbox could not be started.")
        timed_out = False
        try:
            stdout, stderr = proc.communicate(stdin.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            # SIGTERM lets the setuid helper kill the student and delete the
            # job directory. SIGKILL follows if that does not finish quickly.
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    proc.kill()
                stdout, stderr = proc.communicate()
            stderr = (stderr or b"") + b"\nExecution timed out."
            logger.info("sandbox timeout after %.2fs", timeout)

    return {
        "stdout": _clip(stdout),
        "stderr": _clip(stderr),
        "exit_code": -1 if timed_out else proc.returncode,
        "timed_out": timed_out,
    }
