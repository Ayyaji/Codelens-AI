"""The runner is a subprocess with a wall-clock timeout. It does not exec in-process."""

import errno
import os
import time
from pathlib import Path

from rag_core.sandbox.runner import MAX_PROCESSES, run_code


def test_python_stdout():
    result = run_code("print('hi')\n", "python")
    assert result["stdout"] == "hi\n"
    assert result["stderr"] == ""
    assert result["timed_out"] is False
    assert result["exit_code"] == 0


def test_timeout_kills_a_sleeping_process():
    start = time.perf_counter()
    result = run_code("import time\ntime.sleep(30)\n", "python", timeout=0.4)
    elapsed = time.perf_counter() - start
    assert result["timed_out"] is True
    assert elapsed < 3
    assert "timed out" in result["stderr"].lower()


def test_shell_is_not_used_for_other_languages():
    result = run_code("echo hi", "bash")
    assert result["stdout"] == ""
    assert result["timed_out"] is False
    assert "Unsupported language" in result["stderr"]


def test_parent_secrets_are_not_visible_to_student_code(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "super-secret-key")
    result = run_code("import os\nprint(os.environ.get('GROQ_API_KEY', 'missing'))\n")
    assert "super-secret-key" not in result["stdout"]
    assert result["stdout"].strip() == "missing"


def test_memory_limit_blocks_a_large_allocation():
    result = run_code("x = bytearray(900 * 1024 * 1024)\nprint('allocated')\n", timeout=3)
    assert result["timed_out"] is False
    assert "allocated" not in result["stdout"]
    assert "MemoryError" in result["stderr"]


def test_empty_code_is_rejected_without_a_process():
    result = run_code("   ", "python")
    assert result["timed_out"] is False
    assert "No code" in result["stderr"]
    assert os.environ.get("GROQ_API_KEY") is None or "super" not in result["stderr"]


def test_loop_and_stdin_still_work():
    code = "total = 0\nfor i in range(4):\n    total += i\nprint(total)\nprint(input())\n"
    result = run_code(code, stdin="line\n")
    assert result == {
        "stdout": "6\nline\n",
        "stderr": "",
        "exit_code": 0,
        "timed_out": False,
    }


def test_traceback_is_returned_to_the_caller():
    result = run_code("raise ValueError('student boom')\n")
    assert result["timed_out"] is False
    assert result["exit_code"] != 0
    assert result["stdout"] == ""
    assert "ValueError" in result["stderr"]
    assert "student boom" in result["stderr"]
    assert set(result) == {"stdout", "stderr", "exit_code", "timed_out"}


def test_student_code_cannot_read_proc_or_parent_secrets(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "codelens-groq-marker-9f3a")
    monkeypatch.setenv(
        "MONGODB_URI",
        "mongodb://codelens:codelens-mongo-marker-9f3a@10.1.1.1:27017/codelens",
    )
    code = """
import os, sys
print("ENV", os.environ.get("GROQ_API_KEY", "missing"))
try:
    names = os.listdir("/proc")
except OSError as exc:
    print("NOLIST", type(exc).__name__)
    names = []
pids = [name for name in names if name.isdigit()]
print("PIDS", len(pids))
chunks = []
for pid in pids:
    try:
        chunks.append(open("/proc/" + pid + "/environ", "rb").read())
    except OSError:
        pass
sys.stdout.buffer.write(b"DATA\\n" + b"\\n".join(chunks))
"""
    result = run_code(code)
    assert result["timed_out"] is False
    assert result["exit_code"] == 0
    assert "ENV missing" in result["stdout"]
    assert "codelens-groq-marker-9f3a" not in result["stdout"]
    assert "codelens-mongo-marker-9f3a" not in result["stdout"]
    assert "PIDS 1" in result["stdout"] or "NOLIST" in result["stdout"]


def test_student_code_cannot_open_an_outside_socket():
    code = """
import socket
try:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1)
    sock.connect(("1.1.1.1", 443))
    print("CONNECTED")
except OSError as exc:
    print("BLOCKED", type(exc).__name__)
"""
    result = run_code(code, timeout=3)
    assert result["timed_out"] is False
    assert "CONNECTED" not in result["stdout"]
    assert "BLOCKED" in result["stdout"]


def test_student_code_cannot_exceed_the_process_limit():
    code = """
import os
count = 0
error = 0
for _ in range(100):
    try:
        pid = os.fork()
    except OSError as exc:
        error = exc.errno
        break
    if pid == 0:
        os._exit(0)
    count += 1
print(count)
print(error)
"""
    result = run_code(code, timeout=3)
    count_text, error_text = result["stdout"].split()
    assert result["timed_out"] is False
    assert int(error_text) == errno.EAGAIN
    assert 1 <= int(count_text) < MAX_PROCESSES


def test_student_code_cannot_read_application_files():
    target = Path(__file__).resolve().parents[1] / "rag_core" / "config.py"
    code = (
        "path = %r\n"
        "try:\n"
        "    open(path).read(40)\n"
        "    print('READ')\n"
        "except OSError as exc:\n"
        "    print(type(exc).__name__)\n"
    ) % str(target)
    result = run_code(code)
    assert result["timed_out"] is False
    assert "READ" not in result["stdout"]
    assert result["stdout"].strip() in {"FileNotFoundError", "PermissionError"}
