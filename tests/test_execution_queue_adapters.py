"""Queue-aware execution adapters use the async admission APIs."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import nbformat
import pytest
from fastapi import HTTPException, Request
from jupyter_client.manager import AsyncKernelManager
from jupyter_client.provisioning.local_provisioner import LocalProvisioner

from open_terminal import execution
from open_terminal.utils import notebooks, runner


def test_create_runner_prepares_async_then_spawns_the_prepared_launch(monkeypatch):
    monkeypatch.setattr(execution, "enabled", lambda: True)
    monkeypatch.setenv("SERVICE_SECRET", "must-not-leak")
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "17")
    process = Mock(pid=123)
    launch = SimpleNamespace(abort=Mock())
    observed = {}

    async def prepare_async(owner, username, argv, **kwargs):
        observed["prepare"] = (owner, username, argv, kwargs)
        return launch

    def spawn_prepared(prepared, **kwargs):
        observed["spawn"] = (prepared, kwargs)
        return process

    monkeypatch.setattr(execution, "prepare_async", prepare_async)
    monkeypatch.setattr(execution, "spawn_prepared", spawn_prepared)
    monkeypatch.setattr(execution, "stop", Mock())

    instance = asyncio.run(
        runner.create_runner(
            "echo ready",
            "/home/alice",
            {"EXPLICIT": "yes", "OMP_NUM_THREADS": "8"},
            run_as_user="alice",
            owner="full-owner-identifier",
        )
    )
    try:
        owner, username, argv, kwargs = observed["prepare"]
        assert (owner, username, argv) == (
            "full-owner-identifier",
            "alice",
            ["/bin/bash", "-c", "echo ready"],
        )
        assert kwargs["cwd"] == "/home/alice"
        assert kwargs["env"]["EXPLICIT"] == "yes"
        assert kwargs["env"]["OMP_NUM_THREADS"] == "8"
        assert kwargs["env"]["OPENBLAS_NUM_THREADS"] == "1"
        assert "SERVICE_SECRET" not in kwargs["env"]
        prepared, popen_kwargs = observed["spawn"]
        assert prepared is launch
        assert set(popen_kwargs) == {"stdin", "stdout", "stderr"}
    finally:
        instance.close()


def test_notebook_kernel_prestart_prepares_async(monkeypatch):
    monkeypatch.setattr(execution, "enabled", lambda: True)
    launch = SimpleNamespace(argv=["managed-launch"], kwargs={}, abort=Mock())
    prepare_async = Mock()

    async def prepare(owner, username, argv, **kwargs):
        prepare_async(owner, username, argv, **kwargs)
        return launch

    async def base_pre(self, **kwargs):
        return ["python", "-m", "ipykernel_launcher"], {"env": {"CUSTOM": "yes"}}

    monkeypatch.setattr(execution, "prepare_async", prepare)
    monkeypatch.setattr(notebooks, "_transfer_connection_file", lambda *args: None)
    monkeypatch.setattr(AsyncKernelManager, "_async_pre_start_kernel", base_pre)
    manager_class = notebooks._user_kernel_manager_class(
        "alice", "/home/alice", "/home/alice/work", "/tmp/kernel.json", owner="owner-id"
    )
    monkeypatch.setattr(
        manager_class,
        "kernel_spec",
        SimpleNamespace(env={"CUSTOM": "yes"}, metadata={}),
    )
    manager = manager_class()
    manager.provisioner = LocalProvisioner()

    command, kwargs = asyncio.run(manager._async_pre_start_kernel())

    assert command == ["managed-launch"]
    assert kwargs["env"]["CUSTOM"] == "yes"
    assert prepare_async.call_args.args[:2] == ("owner-id", "alice")
    assert prepare_async.call_args.kwargs["cwd"] == "/home/alice/work"
    assert prepare_async.call_args.kwargs["env"]["CUSTOM"] == "yes"


def test_interactive_terminal_uses_async_spawn(monkeypatch):
    from open_terminal import env

    monkeypatch.setattr(env, "API_KEY", "fixture-key")
    monkeypatch.setattr(env, "MULTI_USER", False)
    monkeypatch.setattr(env, "ENABLE_TERMINAL", True)
    from open_terminal import main

    monkeypatch.setattr(execution, "enabled", lambda: True)
    process = Mock(pid=123)
    spawn_async = Mock()
    queue_requests = []

    @contextmanager
    def queue_request(request):
        queue_requests.append(request)
        yield

    async def spawn(owner, username, argv, **kwargs):
        spawn_async(owner, username, argv, **kwargs)
        return process

    monkeypatch.setattr(
        main,
        "get_filesystem",
        lambda request: SimpleNamespace(username="alice", home="/home/alice"),
    )
    monkeypatch.setattr(main, "_terminal_sessions", {})
    monkeypatch.setattr(execution, "queue_request", queue_request)
    monkeypatch.setattr(execution, "spawn_async", spawn)
    monkeypatch.setattr(execution, "stop", Mock())
    request = Request({"type": "http", "headers": [(b"x-user-id", b"owner-id")]})

    async def scenario():
        result = await main.create_terminal(request)
        try:
            assert spawn_async.call_args.args == ("owner-id", "alice", ["/bin/bash", "-il"])
            assert spawn_async.call_args.kwargs["cwd"] == "/home/alice"
            assert queue_requests == [request]
        finally:
            await main._cleanup_session(result["id"])

    asyncio.run(scenario())


def test_notebook_queue_admission_error_is_not_converted_to_server_error(
    monkeypatch, tmp_path
):
    from open_terminal.utils.fs import UserFS

    notebook = tmp_path / "notebook.ipynb"
    notebook.write_text(nbformat.writes(nbformat.v4.new_notebook()))

    class Client:
        def create_kernel_manager(self):
            pass

        async def async_start_new_kernel(self, **kwargs):
            raise HTTPException(429, "Compute queue is full")

        async def _async_cleanup_kernel(self):
            pass

    monkeypatch.setattr(
        notebooks, "_new_notebook_client", lambda *args, **kwargs: (Client(), None)
    )
    monkeypatch.setattr(notebooks, "MULTI_USER", False)
    request = Request({"type": "http", "headers": []})

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            notebooks.create_session(
                notebooks.CreateSessionRequest(path=str(notebook)),
                request,
                UserFS(home=str(tmp_path)),
            )
        )

    assert error.value.status_code == 429
