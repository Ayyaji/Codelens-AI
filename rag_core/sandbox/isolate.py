"""Unprivileged user, mount, PID, and network namespace for student code.

Used when the setuid helper is not installed (local runs and pytest). Docker's
default seccomp profile blocks these mounts unless the process holds
CAP_SYS_ADMIN, so the production image uses ``codelens-sandbox`` instead.
Both paths exec the same boot script, which applies the resource limits and
the syscall filter.

This function runs in the forked child. It never returns: on success it
execs Python inside the jail, and on failure it exits.
"""

from __future__ import annotations

import ctypes
import os
import signal
import stat

libc = ctypes.CDLL(None, use_errno=True)
libc.unshare.argtypes = [ctypes.c_int]
libc.unshare.restype = ctypes.c_int
libc.mount.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_ulong,
    ctypes.c_void_p,
]
libc.mount.restype = ctypes.c_int
libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]
libc.umount2.restype = ctypes.c_int
libc.syscall.argtypes = [ctypes.c_long, ctypes.c_char_p, ctypes.c_char_p]
libc.syscall.restype = ctypes.c_long
libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
libc.prctl.restype = ctypes.c_int

# Linux clone(2) / unshare(2) flags.
_CLONE_NEWNS = 0x00020000
_CLONE_NEWPID = 0x20000000
_CLONE_NEWNET = 0x40000000
_CLONE_NEWUSER = 0x10000000

_MS_NOSUID = 2
_MS_NODEV = 4
_MS_NOEXEC = 8
_MS_RDONLY = 1
_MS_BIND = 4096
_MS_REC = 16384
_MS_PRIVATE = 1 << 18
_MS_REMOUNT = 32
_MNT_DETACH = 2

_PR_SET_PDEATHSIG = 1

# pivot_root(2) has no libc wrapper on some builds. Numbers are the Linux ABI.
_PIVOT_ROOT = {"x86_64": 155, "aarch64": 41}


class SandboxSetupError(OSError):
    """The jail could not be built. Student code was not executed."""


def _mount(source, target, fstype, flags: int) -> None:
    src = source.encode() if isinstance(source, str) else None
    tgt = target.encode() if isinstance(target, str) else target
    typ = fstype.encode() if isinstance(fstype, str) else None
    if libc.mount(src, tgt, typ, ctypes.c_ulong(flags), None) != 0:
        err = ctypes.get_errno()
        label = fstype or source or target
        raise SandboxSetupError(err, f"mount {label} on {target}: {os.strerror(err)}")


def _write(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def _decode_mount_point(raw: str) -> str:
    out = []
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and index + 3 < len(raw):
            digits = raw[index + 1 : index + 4]
            if digits.isdigit():
                out.append(chr(int(digits, 8)))
                index += 4
                continue
        out.append(raw[index])
        index += 1
    return "".join(out)


def _mount_points_under(root: str) -> list[str]:
    points = []
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        for line in handle:
            parts = line.split()
            if len(parts) < 5:
                continue
            point = _decode_mount_point(parts[4])
            if point == root or point.startswith(root.rstrip("/") + "/"):
                points.append(point)
    return points


def _bind_readonly(source: str, target: str) -> None:
    os.makedirs(target, exist_ok=True)
    _mount(source, target, None, _MS_BIND | _MS_REC)
    flags = _MS_BIND | _MS_REMOUNT | _MS_RDONLY | _MS_NOSUID | _MS_NODEV
    for point in _mount_points_under(target):
        if libc.mount(None, point.encode(), None, ctypes.c_ulong(flags), None) != 0:
            err = ctypes.get_errno()
            raise SandboxSetupError(err, f"remount {point} read-only: {os.strerror(err)}")


def _bind_device(source: str, target: str) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if not os.path.lexists(target):
        open(target, "a", encoding="utf-8").close()
    _mount(source, target, None, _MS_BIND)


def _link_runtime(jail: str, name: str) -> None:
    """Expose /bin, /lib, or /lib64 inside the jail without copying them."""
    host = "/" + name
    dest = os.path.join(jail, name)
    if os.path.lexists(dest):
        return
    if os.path.islink(host):
        os.symlink(os.readlink(host), dest)
        return
    if os.path.isdir(host):
        _bind_readonly(host, dest)


def _runtime_python() -> str:
    import sys

    candidate = os.path.realpath(os.path.join(sys.base_prefix, "bin", "python3"))
    if os.path.exists(candidate):
        return candidate
    return os.path.realpath(sys.executable)


def _prepare_jail(jail: str, boot_path: str, main_path: str) -> str:
    os.makedirs(jail, exist_ok=True)
    # pivot_root requires the new root to be a mount point of its own.
    _mount(jail, jail, None, _MS_BIND)
    for name in ("work", "tmp", "proc", "dev", "oldroot"):
        os.makedirs(os.path.join(jail, name), exist_ok=True)
    os.chmod(os.path.join(jail, "tmp"), 0o1777)
    _bind_readonly("/usr", os.path.join(jail, "usr"))
    for name in ("bin", "lib", "lib64"):
        if os.path.lexists("/" + name):
            _link_runtime(jail, name)
    for device in ("null", "zero", "urandom"):
        source = "/dev/" + device
        if os.path.exists(source):
            _bind_device(source, os.path.join(jail, "dev", device))
    for name, source in (("boot.py", boot_path), ("main.py", main_path)):
        dest = os.path.join(jail, "work", name)
        with open(source, "rb") as incoming, open(dest, "wb") as outgoing:
            outgoing.write(incoming.read())
        os.chmod(dest, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    proc_flags = _MS_NOSUID | _MS_NODEV | _MS_NOEXEC | _MS_RDONLY
    try:
        _mount("proc", os.path.join(jail, "proc"), "proc", proc_flags)
    except SandboxSetupError:
        _mount("proc", os.path.join(jail, "proc"), "proc", proc_flags & ~_MS_RDONLY)
    return _runtime_python()


def _map_user(host_uid: int, host_gid: int) -> None:
    if libc.unshare(_CLONE_NEWUSER) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"user namespace: {os.strerror(err)}")
    _write("/proc/self/setgroups", "deny")
    _write("/proc/self/uid_map", f"0 {host_uid} 1\n")
    _write("/proc/self/gid_map", f"0 {host_gid} 1\n")
    os.setgid(0)
    os.setuid(0)
    if os.geteuid() != 0:
        raise SandboxSetupError(1, "user namespace did not become root inside the jail")


def _pivot_into(jail: str) -> None:
    os.chdir(jail)
    machine = os.uname().machine
    number = _PIVOT_ROOT.get(machine)
    if number is None:
        raise SandboxSetupError(1, f"no pivot_root syscall number for {machine}")
    result = libc.syscall(number, ctypes.c_char_p(b"."), ctypes.c_char_p(b"oldroot"))
    if result != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"pivot_root: {os.strerror(err)}")
    os.chroot(".")
    os.chdir("/")
    if libc.umount2(b"/oldroot", _MNT_DETACH) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"detach old root: {os.strerror(err)}")
    try:
        os.rmdir("/oldroot")
    except OSError:
        # An empty mount point is not the host filesystem. The old root is detached.
        pass


def _close_from(start: int) -> None:
    """Close fds from start upward.

    The subprocess error pipe stays open in this process until every copy is
    closed. The parent blocks in Popen until that happens, so the waiter and
    the student both drop it before any work that can wait on the parent.
    """
    try:
        limit = os.sysconf("SC_OPEN_MAX")
    except (ValueError, OSError):
        limit = 1024
    # A multi-million iteration is pointless; the Linux close_range syscall
    # handles a large upper bound in one call when Python exposes it.
    upper = min(max(int(limit), start), 1_048_576)
    os.closerange(start, upper)


def _exec_in_namespace(exe_hint: str, boot_path: str, main_path: str, cpu: int, mem: int, nproc: int) -> None:
    del exe_hint  # The jail selects the base interpreter so a repo venv is not required.
    host_uid = os.getuid()
    host_gid = os.getgid()
    jail = os.path.join(os.path.dirname(boot_path), "jail")
    _map_user(host_uid, host_gid)
    if libc.unshare(_CLONE_NEWNS) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"mount namespace: {os.strerror(err)}")
    _mount(None, "/", None, _MS_REC | _MS_PRIVATE)
    if libc.unshare(_CLONE_NEWNET) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"network namespace: {os.strerror(err)}")
    if libc.unshare(_CLONE_NEWPID) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"pid namespace: {os.strerror(err)}")

    pid = os.fork()
    if pid != 0:
        # Waiter stays outside the pid namespace so the student process is pid 1
        # in that namespace. When pid 1 exits, the kernel kills anything it forked.
        # Drop every fd, including the subprocess error pipe, before waiting.
        _close_from(0)
        while True:
            try:
                _waited, status = os.waitpid(pid, 0)
            except OSError as exc:
                if exc.errno == 4:  # EINTR
                    continue
                os._exit(1)
            break
        if os.WIFEXITED(status):
            os._exit(os.WEXITSTATUS(status))
        if os.WIFSIGNALED(status):
            os._exit(128 + os.WTERMSIG(status))
        os._exit(1)

    if libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise SandboxSetupError(err, f"parent-death signal: {os.strerror(err)}")
    # Keep stdin, stdout, and stderr. Close the error pipe before setup so
    # Popen can return while the jail is built.
    _close_from(3)
    python = _prepare_jail(jail, boot_path, main_path)
    _pivot_into(jail)
    os.chdir("/tmp")
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
    }
    argv = [
        python,
        "-I",
        "-B",
        "/work/boot.py",
        str(cpu),
        str(mem),
        str(nproc),
        "/work/main.py",
    ]
    os.execve(python, argv, env)
    raise SandboxSetupError(1, "exec of the jailed interpreter failed")


def exec_in_namespace(exe: str, boot_path: str, main_path: str, cpu: int, mem: int, nproc: int) -> None:
    """Replace this process with student code inside the namespace jail."""
    try:
        _exec_in_namespace(exe, boot_path, main_path, cpu, mem, nproc)
    except BaseException as exc:
        message = str(exc) or exc.__class__.__name__
        try:
            os.write(2, f"Sandbox setup failed: {message}\n".encode())
        except OSError:
            pass
    os._exit(1)
