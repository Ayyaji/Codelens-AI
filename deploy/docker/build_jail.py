#!/usr/bin/env python3
"""Copy a Python runtime into a chroot jail for codelens-sandbox.

The jail is the filesystem student code can see in production. It has the
interpreter, the standard library, the libraries those need, and device
nodes. It does not have the application tree, site-packages, or /proc.

Run as root during the image build:

    python deploy/docker/build_jail.py /opt/codelens-jail
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import sysconfig


def _ignore_stdlib(stdlib: str):
    root = os.path.abspath(stdlib)

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = {name for name in names if name == "__pycache__"}
        if os.path.abspath(directory) == root and "site-packages" in names:
            skipped.add("site-packages")
        return skipped

    return ignore


def _walk_parents(path: str) -> list[str]:
    path = os.path.abspath(path)
    parts = []
    while path != "/":
        parts.append(path)
        path = os.path.dirname(path)
    parts.reverse()
    return parts


def _mirror(src: str, jail: str, seen: set[str]) -> None:
    """Recreate src inside jail, keeping symlink components as symlinks."""
    src = os.path.abspath(src)
    if src in seen or src == "/":
        return
    for component in _walk_parents(src):
        if component in seen:
            continue
        seen.add(component)
        dest = jail + component
        parent = os.path.dirname(dest)
        if parent and not os.path.lexists(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.lexists(dest):
            continue
        if os.path.islink(component):
            os.symlink(os.readlink(component), dest)
            target = os.path.realpath(component)
            if target != component:
                _mirror(target, jail, seen)
            continue
        if os.path.isdir(component):
            os.makedirs(dest, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(component, dest, follow_symlinks=False)


def _ldd(path: str) -> list[str]:
    if os.path.islink(path):
        path = os.path.realpath(path)
    if not os.path.isfile(path):
        return []
    try:
        out = subprocess.check_output(["ldd", path], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, OSError):
        return []
    found = []
    for line in out.splitlines():
        line = line.strip()
        if "=>" in line:
            parts = line.split()
            try:
                arrow = parts.index("=>")
            except ValueError:
                continue
            if arrow + 1 < len(parts) and parts[arrow + 1].startswith("/"):
                found.append(parts[arrow + 1])
        elif line.startswith("/") and ".so" not in line.split()[0]:
            # The dynamic linker is reported as an absolute path with no arrow.
            found.append(line.split()[0])
        elif line.startswith("/"):
            found.append(line.split()[0])
    return found


def _mknod(path: str, major: int, minor: int) -> None:
    if os.path.lexists(path):
        return
    os.mknod(path, 0o666 | stat.S_IFCHR, os.makedev(major, minor))


def build(dest: str) -> None:
    if os.geteuid() != 0:
        raise SystemExit("build_jail.py must run as root so it can create device nodes.")
    jail = os.path.abspath(dest)
    if jail == "/" or ".." in jail.split(os.sep):
        raise SystemExit("refusing to build a jail at this path")
    if os.path.lexists(jail):
        shutil.rmtree(jail)
    os.makedirs(jail, mode=0o755)

    stdlib = sysconfig.get_path("stdlib")
    shutil.copytree(stdlib, jail + os.path.abspath(stdlib), symlinks=True, ignore=_ignore_stdlib(stdlib))

    seen: set[str] = set()
    # copytree already created the stdlib files. Mark those real directories
    # so _mirror does not try to recreate them, but still walk dependencies.
    for dirpath, dirnames, filenames in os.walk(jail, followlinks=False):
        rel = dirpath[len(jail) :] or "/"
        seen.add(rel if rel.startswith("/") else "/" + rel)
        for name in filenames:
            host_path = os.path.join(rel, name)
            seen.add(host_path)

    python = os.path.realpath(sys.executable)
    _mirror(python, jail, seen)
    # Also keep the name `python3` when the real binary has a version suffix.
    python3 = os.path.join(os.path.dirname(python), "python3")
    if os.path.islink(python3) or os.path.isfile(python3):
        _mirror(python3, jail, seen)

    queue = [python]
    dynload = os.path.join(stdlib, "lib-dynload")
    if os.path.isdir(dynload):
        for name in os.listdir(dynload):
            if name.endswith(".so"):
                queue.append(os.path.join(dynload, name))
    libs: set[str] = set()
    while queue:
        item = queue.pop()
        for dep in _ldd(item):
            if dep in libs:
                continue
            libs.add(dep)
            _mirror(dep, jail, seen)
            queue.append(dep)

    os.makedirs(jail + "/dev", exist_ok=True)
    _mknod(jail + "/dev/null", 1, 3)
    _mknod(jail + "/dev/zero", 1, 5)
    _mknod(jail + "/dev/urandom", 1, 9)

    work = jail + "/work"
    tmp = jail + "/tmp"
    os.makedirs(work, exist_ok=True)
    os.makedirs(tmp, exist_ok=True)
    os.chmod(jail, 0o755)
    os.chmod(work, 0o711)
    os.chmod(tmp, 0o1777)
    os.chmod(jail + "/dev", 0o755)
    for node in ("null", "zero", "urandom"):
        os.chmod(jail + "/dev/" + node, 0o666)

    path_file = jail + "/python-path"
    with open(path_file, "w", encoding="utf-8") as handle:
        handle.write(python + "\n")
    os.chmod(path_file, 0o644)
    if not os.path.exists(jail + python):
        raise SystemExit(f"interpreter was not copied to {jail + python}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: build_jail.py DEST")
    build(sys.argv[1])
