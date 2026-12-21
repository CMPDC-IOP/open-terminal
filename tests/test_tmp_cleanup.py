"""Only exercise explicitly owned test directories, never the system temp tree."""

import asyncio
import importlib.util
import os
import stat
import sys
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from open_terminal.execution import manager
from open_terminal.execution import tmp_cleanup as cleanup
from open_terminal.execution.cgroups import CgroupTree
from open_terminal.utils import service_processes as helpers

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Docker cgroup execution requires Linux"
)
DEVICE = 73
MOUNT = "32 1 0:73 / /tmp rw,nosuid,nodev,relatime - tmpfs tmpfs rw,size=8192k"
FRESH = "43 32 0:74 / /tmp rw,nosuid,nodev - tmpfs open-terminal rw,size=8192k"


@pytest.mark.parametrize(
    "mounts",
    [
        "",
        MOUNT.replace("/tmp", "/tmp-other"),
        MOUNT.replace("0:73", "0:71"),
        MOUNT.replace("tmpfs tmpfs", "overlay overlay"),
        MOUNT.replace("/ /tmp", "/host/tmp /tmp"),
        MOUNT.replace("relatime", "noatime"),
        MOUNT.replace(" - ", " shared:3 - "),
        MOUNT + "\n" + MOUNT,
        MOUNT + "\n33 32 8:1 /data /tmp/data rw - ext4 /dev/sda1 rw",
        MOUNT + "\n34 1 0:73 / /home rw - tmpfs tmpfs rw",
    ],
)
def test_reject_ambiguous_shared_or_nested_mounts(mounts):
    with patch_mountinfo(mounts):
        assert not cleanup._tmp_mount(DEVICE, "tmpfs")


def patch_mountinfo(text):
    return patch.object(cleanup, "Path", return_value=Mock(read_text=Mock(return_value=text)))


@pytest.mark.parametrize("case", ["fresh", "nonempty", "failure", "unchanged", "relatime"])
def test_bootstrap_only_marks_fresh_strictatime_mount(monkeypatch, case):
    monkeypatch.setenv(cleanup._MOUNT_ID, "inherited")
    info = SimpleNamespace(st_mode=0o41777, st_uid=0, st_gid=0, st_dev=DEVICE)
    mount = Mock(side_effect=OSError("mount failed") if case == "failure" else None)
    entries = ["keep"] if case == "nonempty" else []
    fresh = FRESH.replace("rw,nosuid", "rw,relatime,nosuid") if case == "relatime" else FRESH
    after = MOUNT if case == "unchanged" else MOUNT + "\n" + fresh
    fake_os = Mock(environ=os.environ, major=os.major, minor=os.minor)
    fake_os.lstat.return_value = info
    fake_os.stat.return_value = info if case == "unchanged" else SimpleNamespace(st_dev=74)
    fake_os.scandir.return_value = nullcontext(iter(entries))
    monkeypatch.setattr(cleanup, "os", fake_os)
    monkeypatch.setattr(cleanup.subprocess, "run", mount)
    with patch.object(cleanup, "Path") as path:
        path.return_value.read_text.side_effect = [MOUNT, after]
        cleanup.prepare_tmp()
    if case == "nonempty":
        mount.assert_not_called()
    if case == "fresh":
        args = mount.call_args.args[0]
        assert {"strictatime", "size=8192k", "nosuid", "nodev"} <= set(
            args[args.index("-o") + 1].split(",")
        )
        assert os.environ[cleanup._MOUNT_ID] == "43"
    else:
        assert cleanup._MOUNT_ID not in os.environ


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    tree = CgroupTree(SimpleNamespace(cgroup_root=tmp_path))
    for group in (tree.compute_path, tree.helpers_path):
        group.mkdir()
        (group / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    runtime = SimpleNamespace(tree=tree, _lock=threading.RLock(), _stopping=False, _tasks={})
    monkeypatch.setattr(manager, "_runtime", lambda: runtime)
    return runtime


@pytest.mark.parametrize("group", ["compute", "helpers"])
def test_active_group_or_unreadable_state_never_scans(runtime, group, monkeypatch):
    events = runtime.tree.root / group / "cgroup.events"
    events.write_text("populated 1\n")
    monkeypatch.setattr(cleanup.os, "open", Mock(side_effect=AssertionError("unexpected scan")))
    assert cleanup.sweep("43") == 0
    events.unlink()
    with pytest.raises(FileNotFoundError):
        cleanup.sweep("43")


def test_idle_guard_counts_reservations_before_child_start(runtime):
    with cleanup._idle() as allowed:
        assert allowed
        assert helpers._pool._lock.locked()
    with helpers._pool.sync_slot(), cleanup._idle() as allowed:
        assert not allowed
    runtime._tasks["reserved"] = None
    with cleanup._idle() as allowed:
        assert not allowed


@pytest.fixture
def main(monkeypatch):
    # Load a fresh app so the real cgroup middleware registration is exercised.
    from open_terminal import env
    from open_terminal.utils import user_isolation

    monkeypatch.setattr(env, "API_KEY", "fixture")
    monkeypatch.setattr(env, "MULTI_USER", True)
    monkeypatch.setattr(user_isolation, "check_environment", lambda: None)
    monkeypatch.setenv("OPEN_TERMINAL_EXECUTION_MODE", "cgroup")
    monkeypatch.setenv(cleanup._MOUNT_ID, "43")
    spec = importlib.util.find_spec("open_terminal.main")
    module = importlib.util.module_from_spec(spec)
    with patch.object(cleanup, "Path") as path:
        path.return_value.read_text.return_value = "0::/bootstrap"
        spec.loader.exec_module(module)
    return module


def test_maintenance_retries_every_six_hours(main, monkeypatch):
    monkeypatch.setattr(main, "_cleanup_log_files", Mock())
    sweep = Mock(side_effect=[OSError("cannot confirm idle"), 1])
    monkeypatch.setattr(cleanup, "sweep", sweep)
    now = 0
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now))

    async def tick(seconds):
        nonlocal now
        assert sweep.call_count == now // 21600
        if now >= 43200:
            raise asyncio.CancelledError
        now += seconds

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=tick))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main._maintenance_loop())
    assert sweep.call_args_list == [call("43"), call("43")]


@pytest.mark.parametrize("mount_id,age,removed", [("42", 8, 0), ("43", 7, 0), ("43", 8, 1)])
def test_sweep_checks_mount_and_seven_day_retention(runtime, monkeypatch, mount_id, age, removed):
    root = runtime.tree.root / "tmp"
    root.mkdir()
    file = root / "example"
    file.touch()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    device = os.fstat(fd).st_dev
    fresh = FRESH.replace("0:74", f"{os.major(device)}:{os.minor(device)}")
    now = file.stat().st_ctime_ns + age * 86400 * 10**9
    monkeypatch.setattr(cleanup, "time", SimpleNamespace(time_ns=lambda: now))
    if mount_id != "43":
        monkeypatch.setattr(
            cleanup, "_clean_files", Mock(side_effect=AssertionError("wrong mount"))
        )
    with patch_mountinfo(MOUNT + "\n" + fresh), patch.object(os, "open", return_value=fd):
        assert cleanup.sweep(mount_id) == removed
    assert file.exists() == (removed == 0)
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("path", ["/files/view", "/execute/job/status"])
def test_file_response_blocks_cleanup_until_stream_finishes(main, runtime, path):
    from open_terminal.utils.fs import UserFS

    root = runtime.tree.root
    (root / "example.txt").write_text("example")
    runner = SimpleNamespace(execution_info=None)
    main._processes["job"] = main.BackgroundProcess("job", "example", runner, status="done")
    main.app.dependency_overrides[main.get_filesystem] = lambda: UserFS(home=str(root))
    main.app.dependency_overrides[main.verify_api_key] = lambda: None

    async def send(message):
        if message["type"] == "http.response.body":
            assert b"example" in message["body"]
            with cleanup._idle() as allowed:
                assert not allowed
            raise asyncio.CancelledError

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "asgi": {"spec_version": "2.4"},
        "query_string": b"path=example.txt",
        "headers": [],
    }
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.app(scope, asyncio.Event().wait, send))
    with cleanup._idle() as allowed:
        assert allowed


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / "root"
    directory.mkdir()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield directory, fd
        assert os.fstat(fd).st_ino == directory.stat().st_ino
    finally:
        os.close(fd)


def idle():
    return nullcontext(True)


def future_cutoff():
    # ctime cannot be backdated, so advance only the sweep's cutoff.
    return time.time_ns() + 60_000_000_000


def test_nested_files_and_directory_retention(root):
    directory, fd = root
    nested = directory / "one" / "two"
    nested.mkdir(parents=True)
    (directory / "empty").mkdir()
    for parent in (directory, nested.parent, nested):
        (parent / "old").touch()
    assert cleanup._clean_files(fd, future_cutoff(), idle) == 3
    assert not list(directory.rglob("old"))
    assert nested.is_dir() and (directory / "empty").is_dir()


@pytest.mark.parametrize("attribute", ["atime", "mtime", "ctime"])
def test_every_timestamp_must_be_strictly_older(root, attribute):
    directory, fd = root
    path = directory / "file"
    path.touch()
    past, future = 1_000_000_000, future_cutoff()
    os.utime(
        path,
        ns=(future if attribute == "atime" else past, future if attribute == "mtime" else past),
    )
    stamp = getattr(path.stat(), f"st_{attribute}_ns")
    assert cleanup._clean_files(fd, stamp - 1, idle) == 0
    assert cleanup._clean_files(fd, stamp, idle) == 0
    assert path.exists()
    assert cleanup._clean_files(fd, stamp + 1, idle) == 1
    assert not path.exists()


def test_links_and_special_files_are_preserved(root, tmp_path):
    directory, fd = root
    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "file"
    external.write_text("keep")
    target = directory / "ordinary"
    target.touch()
    for name, dest in (
        ("file", external),
        ("dir", outside),
        ("internal", target),
        ("broken", outside / "missing"),
    ):
        (directory / name).symlink_to(dest)
    os.mkfifo(directory / "pipe")
    assert cleanup._clean_files(fd, future_cutoff(), idle) == 1
    assert not target.exists()
    assert external.read_text() == "keep"
    assert all((directory / name).is_symlink() for name in ("file", "dir", "internal", "broken"))
    assert stat.S_ISFIFO((directory / "pipe").lstat().st_mode)


@pytest.mark.parametrize("outside", [True, False])
def test_hardlinks_are_preserved(root, tmp_path, outside):
    directory, fd = root
    original = (tmp_path if outside else directory) / "original"
    original.touch()
    link = directory / "link"
    link.hardlink_to(original)
    assert cleanup._clean_files(fd, future_cutoff(), idle) == 0
    assert original.samefile(link) and original.stat().st_nlink == 2


@pytest.mark.parametrize("admitted", [0, 1])
def test_stops_on_lost_idleness(root, admitted):
    directory, fd = root
    for name in ("one", "two", "three"):
        (directory / name).touch()
    checks = iter([True] * admitted + [False])
    assert cleanup._clean_files(fd, future_cutoff(), lambda: nullcontext(next(checks))) == admitted
    assert len(list(directory.iterdir())) == 3 - admitted


def test_rechecks_file_after_admission(root):
    directory, fd = root
    path = directory / "file"
    path.touch()
    cutoff = future_cutoff()

    def accessed():
        os.utime(path, ns=(cutoff, cutoff - 1))
        return idle()

    assert cleanup._clean_files(fd, cutoff, accessed) == 0
    assert path.exists()


def test_too_deep_directory_does_not_abort_sibling_cleanup(root):
    directory, fd = root
    stale = directory / "stale"
    stale.touch()
    branch = directory
    for index in range(40):
        branch /= f"d{index}"
        branch.mkdir()
    deep = branch / "keep"
    deep.touch()
    assert cleanup._clean_files(fd, future_cutoff(), idle) == 1
    assert not stale.exists()
    assert deep.exists()


def test_vanished_entry_does_not_abort_sibling_cleanup(root, monkeypatch):
    directory, fd = root
    vanished = directory / "vanished"
    sibling = directory / "sibling"
    vanished.touch()
    sibling.touch()
    real_stat = os.stat

    def racing_stat(path, *args, **kwargs):
        if path == vanished.name and kwargs.get("dir_fd") == fd:
            vanished.unlink()
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", racing_stat)
    assert cleanup._clean_files(fd, future_cutoff(), idle) == 1
    assert not vanished.exists()
    assert not sibling.exists()
