"""Cleanup of the private /tmp created by Docker cgroup bootstrap."""

import logging
import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from open_terminal.utils.service_processes import _pool

from . import manager

log = logging.getLogger("uvicorn.error")
_MOUNT_ID = "OPEN_TERMINAL_TMP_MOUNT_ID"
_MAX_DEPTH = 32
_active_requests = 0


class RequestActivityMiddleware:
    """Count HTTP requests through the last byte of a streamed response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _active_requests
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        with _pool._lock:
            _active_requests += 1
        try:
            await self.app(scope, receive, send)
        finally:
            with _pool._lock:
                _active_requests -= 1


@contextmanager
def _idle():
    """Block new task, helper and HTTP admissions during the final check and unlink."""
    runtime = manager._runtime()
    tree = runtime.tree
    with runtime._lock, _pool._lock:
        yield (
            not _active_requests
            and not _pool._active
            and not runtime._stopping
            and not runtime._tasks
            and tree.is_empty(tree.compute_path)
            and tree.is_empty(tree.helpers_path)
        )


def _tmp_mount(device: int, source: str):
    """Check the visible mount, including aliases and nested mounts."""
    expected = f"{os.major(device)}:{os.minor(device)}"
    found = None
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        fields = before.split()
        dev, root, path, flags = fields[2:6]
        if path.startswith("/tmp/") or (dev == expected and path != "/tmp"):
            return None
        if path != "/tmp":
            continue
        if dev != expected:
            # Only the original empty mount may sit below our own tmpfs.
            if source == "open-terminal" and after.startswith("tmpfs tmpfs "):
                continue
            return None
        fs, name, options = after.split()
        if found or root != "/" or len(fields) != 6 or (fs, name) != ("tmpfs", source):
            return None
        prohibited = {"ro", "noatime"}
        if source == "open-terminal":
            prohibited.add("relatime")
        if prohibited.intersection(flags.split(",")):
            return None
        found = fields[0], flags, options
    return found


def prepare_tmp():
    """Run before dropping CAP_SYS_ADMIN. Never clean an inherited filesystem."""
    os.environ.pop(_MOUNT_ID, None)
    try:
        info = os.lstat("/tmp")
        if info.st_mode != (stat.S_IFDIR | 0o1777) or info.st_uid or info.st_gid:
            return
        mount = _tmp_mount(info.st_dev, "tmpfs")
        if not mount:
            return
        with os.scandir("/tmp") as entries:
            if next(entries, None) is not None:
                return
        # A bind of an entire tmpfs looks like a private mount. Use a fresh
        # filesystem with the same size, inode limit and access restrictions.
        _, flags, options = mount
        options = f"{flags},{options},strictatime"
        subprocess.run(
            ["mount", "-t", "tmpfs", "-o", options, "open-terminal", "/tmp"],
            check=True,
            timeout=5,
        )
        device = os.stat("/tmp").st_dev
        fresh = _tmp_mount(device, "open-terminal")
        if fresh and device != info.st_dev and fresh[0] != mount[0]:
            os.environ[_MOUNT_ID] = fresh[0]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("Skipping /tmp cleanup: %s", exc)


def _expired(info, cutoff_ns):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and max(info.st_atime_ns, info.st_mtime_ns, info.st_ctime_ns) < cutoff_ns
    )


def _candidates(fd, device, cutoff_ns, depth=0):
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    continue
                if stat.S_ISDIR(info.st_mode) and depth < _MAX_DEPTH:
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                    try:
                        if os.path.samestat(info, os.fstat(child)):
                            yield from _candidates(child, device, cutoff_ns, depth + 1)
                    finally:
                        os.close(child)
                elif _expired(info, cutoff_ns):
                    yield fd, entry.name, info
            except OSError:
                continue


def _clean_files(root_fd, cutoff_ns, idle):
    removed = 0
    for fd, name, info in _candidates(root_fd, os.fstat(root_fd).st_dev, cutoff_ns):
        with idle() as allowed:
            if not allowed:
                break
            try:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if os.path.samestat(info, current) and _expired(current, cutoff_ns):
                    os.unlink(name, dir_fd=fd)
                    removed += 1
            except OSError:
                continue
    return removed


def container_mount_id() -> str | None:
    """Accept the bootstrap mount only inside the Docker cgroup namespace."""
    mount_id = os.environ.pop(_MOUNT_ID, None)
    if not mount_id or not Path("/.dockerenv").is_file():
        return None
    try:
        if Path("/proc/1/cgroup").read_text().strip() == "0::/bootstrap":
            log.info("Scheduled /tmp cleanup every 6 hours with 7 days retention")
            return mount_id
    except OSError as exc:
        log.warning("Skipping /tmp cleanup: %s", exc)
    return None


def sweep(mount_id: str) -> int:
    with _idle() as idle:
        if not idle:
            return 0
    fd = os.open("/tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mount = _tmp_mount(os.fstat(fd).st_dev, "open-terminal")
        if not mount or mount[0] != mount_id:
            return 0
        cutoff = time.time_ns() - 7 * 24 * 60 * 60 * 1_000_000_000
        return _clean_files(fd, cutoff, _idle)
    finally:
        os.close(fd)
