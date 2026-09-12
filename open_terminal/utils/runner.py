import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping

from open_terminal import execution as execution_runtime
from open_terminal.env import sanitized_environ
from open_terminal.utils.compute_environment import (
    compute_thread_environment,
    with_compute_thread_defaults,
)

try:
    import fcntl
    import pty
    import struct
    import termios

    _PTY_AVAILABLE = True
except ImportError:
    _PTY_AVAILABLE = False  # Windows

try:
    from winpty import PTY, PtyProcess as WinPtyProcess

    _WINPTY_AVAILABLE = True
except ImportError:
    _WINPTY_AVAILABLE = False


async def read_pty(fd: int) -> bytes:
    """Wait for descriptor readiness without occupying a worker thread."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            return os.read(fd, 4096)
        except BlockingIOError:
            ready = loop.create_future()
            def readable():
                if not ready.done():
                    ready.set_result(None)
            loop.add_reader(fd, readable)
            try:
                await ready
            finally:
                loop.remove_reader(fd)
        except OSError:
            return b""


async def write_pty(fd: int, data: bytes):
    loop = asyncio.get_running_loop()
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(fd, remaining)
            remaining = remaining[written:]
        except BlockingIOError:
            ready = loop.create_future()
            def writable():
                if not ready.done():
                    ready.set_result(None)
            loop.add_writer(fd, writable)
            try:
                await ready
            finally:
                loop.remove_writer(fd)


class ProcessRunner(ABC):
    """Unified interface for running a subprocess via PTY or pipes."""

    @abstractmethod
    async def read_output(self, log_file) -> None:
        """Read output from the process and write entries to *log_file*."""

    @abstractmethod
    def write_input(self, data: bytes) -> None:
        """Send *data* to the process's stdin / PTY."""

    @abstractmethod
    async def kill(self, force: bool = False) -> None:
        """Terminate (SIGTERM) or kill (SIGKILL) the process."""

    @abstractmethod
    async def wait(self) -> int:
        """Wait for the process to exit and return the exit code."""

    @abstractmethod
    def close(self) -> None:
        """Release file descriptors and other resources."""

    @property
    @abstractmethod
    def pid(self) -> int:
        """PID of the child process."""

    @property
    def execution_info(self) -> dict | None:
        """Managed execution lifetime metadata, when this runner has it."""
        return None


class PtyRunner(ProcessRunner):
    """Spawn a command under a pseudo-terminal (Unix)."""

    def __init__(
        self,
        command: str,
        cwd: str | None,
        env: dict[str, str] | None,
        run_as_user: str | None = None,
        *,
        managed_launch=None,
    ):
        self._run_as_user = run_as_user
        self._managed = managed_launch is not None
        if not self._managed and execution_runtime.enabled():
            raise ValueError("Hard execution requires a prepared launch")
        if run_as_user and not self._managed:
            # Build the inner command: optionally cd first, then run the command.
            inner = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
            # Install explicit overrides after sudo switches to the target user.
            inner_env = dict(env or {})
            inner_env.update(compute_thread_environment(sanitized_environ(env)))
            token = inner_env.pop("OPEN_WEBUI_TOKEN", None)
            sudo = ["sudo", "-H", "-u", run_as_user]
            if token is not None:
                sudo.append("--preserve-env=OPEN_WEBUI_TOKEN")
            command = shlex.join([
                *sudo, "--", "env", "--",
                *(f"{key}={value}" for key, value in inner_env.items()),
                "bash", "-c", inner,
            ])
            cwd = None  # Popen runs as parent user — can't chdir into chmod 700 dirs
            env = {
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG": "C.UTF-8",
                "TERM": os.environ.get("TERM", "xterm-256color"),
            }
            if token is not None:
                env["OPEN_WEBUI_TOKEN"] = token
        elif not self._managed:
            env = with_compute_thread_defaults(sanitized_environ(env))

        master_fd, slave_fd = pty.openpty()
        try:
            # Set a reasonable default window size (80x24).
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            os.set_blocking(master_fd, False)
            stdio = {"stdin": slave_fd, "stdout": slave_fd, "stderr": slave_fd}
            if managed_launch is not None:
                self._process = execution_runtime.spawn_prepared(managed_launch, **stdio)
            else:
                self._process = subprocess.Popen(
                    command, shell=True, cwd=cwd, env=env, start_new_session=True, **stdio,
                )
        except BaseException:
            os.close(master_fd)
            raise
        finally:
            os.close(slave_fd)
        self._master_fd = master_fd

    async def read_output(self, log_file) -> None:
        while True:
            try:
                data = await read_pty(self._master_fd)
                if not data:
                    break
            except OSError:
                break  # EIO when child exits
            if log_file:
                await log_file.write(
                    json.dumps(
                        {
                            "type": "output",
                            "data": data.decode(errors="replace"),
                            "ts": time.time(),
                        }
                    )
                    + "\n"
                )

    def write_input(self, data: bytes) -> None:
        os.write(self._master_fd, data)

    def _signal_group(self, sig: int) -> None:
        """Send *sig* to the child's entire process group.

        Falls back to signalling just the leader if the group is already gone.
        """
        try:
            os.killpg(self._process.pid, sig)
        except (ProcessLookupError, PermissionError):
            try:
                self._process.send_signal(sig)
            except ProcessLookupError:
                pass

    async def kill(self, force: bool = False) -> None:
        if self._managed:
            await execution_runtime.async_call(execution_runtime.stop, self._process, force=force)
            return
        if force and self._run_as_user and os.geteuid() != 0:
            # sudo cannot forward SIGKILL. Signal the workspace members of the
            # group as their owner before killing the server-owned wrapper.
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    ["sudo", "-n", "-u", self._run_as_user, "--", "/bin/kill", "-KILL", "--", f"-{self.pid}"],
                    stderr=subprocess.DEVNULL, timeout=2,
                )
            except subprocess.TimeoutExpired:
                pass  # Still stop the wrapper; the caller checks for actual exit.
            if self._process.returncode is not None:
                return  # The logger already reaped the wrapper while sudo was running.
        self._signal_group(signal.SIGKILL if force else signal.SIGTERM)

    async def wait(self) -> int:
        while self._process.poll() is None:
            await asyncio.sleep(0.05)
        return self._process.returncode

    def close(self, *, reason: str = "completed") -> None:
        try:
            if self._managed:
                execution_runtime.stop(self._process, reason=reason)
        finally:
            if self._master_fd is not None:
                fd, self._master_fd = self._master_fd, None
                try:
                    os.close(fd)
                except OSError:
                    pass

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def execution_info(self) -> dict | None:
        if self._managed:
            return execution_runtime.describe(self._process)
        return None


class PipeRunner(ProcessRunner):
    """Spawn a command with stdin/stdout/stderr pipes (cross-platform fallback)."""

    def __init__(self, command: str, cwd: str | None, env: dict | None):
        self._process: asyncio.subprocess.Process = None  # type: ignore[assignment]
        self._command = command
        self._cwd = cwd
        self._env = with_compute_thread_defaults(sanitized_environ(env))

    async def start(self) -> None:
        if execution_runtime.enabled():
            raise RuntimeError("Hard execution requires the managed Unix PTY runner")
        self._process = await asyncio.create_subprocess_shell(
            self._command,
            start_new_session=os.name != "nt",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE,
            cwd=self._cwd,
            env=self._env,
        )

    async def read_output(self, log_file) -> None:
        async def read_stream(stream, label):
            async for line in stream:
                if log_file:
                    await log_file.write(
                        json.dumps(
                            {
                                "type": label,
                                "data": line.decode(errors="replace"),
                                "ts": time.time(),
                            }
                        )
                        + "\n"
                    )

        async with asyncio.TaskGroup() as readers:
            readers.create_task(read_stream(self._process.stdout, "stdout"))
            readers.create_task(read_stream(self._process.stderr, "stderr"))

    def write_input(self, data: bytes) -> None:
        self._process.stdin.write(data)

    async def drain_input(self) -> None:
        await self._process.stdin.drain()

    async def kill(self, force: bool = False) -> None:
        if os.name == "nt":
            if self._process.returncode is None:
                self._process.kill() if force else self._process.terminate()
            return
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(self._process.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            # No dedicated process group — fall back to the child directly.
            try:
                self._process.send_signal(sig)
            except ProcessLookupError:
                pass

    async def wait(self) -> int:
        # After a timeout cancels the readers, paused pipe transports can keep
        # wait() pending even after the child is killed. Drain before reaping.
        async def discard(stream):
            while await stream.read(4096):
                pass
        await asyncio.gather(discard(self._process.stdout), discard(self._process.stderr))
        await self._process.wait()
        return self._process.returncode

    def close(self) -> None:
        if self._process.stdin:
            self._process.stdin.close()

    @property
    def pid(self) -> int:
        return self._process.pid


def windows_command_shell(env: Mapping[str, str]) -> str:
    return env.get("COMSPEC", "cmd.exe")


class WinPtyRunner(ProcessRunner):
    """Spawn a command under a Windows pseudo-terminal (ConPTY via pywinpty)."""

    def __init__(self, command: str, cwd: str | None, env: dict | None):
        spawn_env = with_compute_thread_defaults(sanitized_environ(env))

        shell = windows_command_shell(spawn_env)
        executable = shutil.which(shell, path=spawn_env.get("PATH"))
        if executable is None:
            raise FileNotFoundError(shell)
        # PtyProcess.spawn applies C argv escaping to quotes inside the cmd.exe script.
        backend = os.environ.get("PYWINPTY_BACKEND")
        pty = PTY(80, 24, backend=int(backend) if backend is not None else None)
        env_block = "\0".join(f"{key}={value}" for key, value in spawn_env.items()) + "\0"
        cmdline = f' /s /c "{command}"' if command else None
        pty.spawn(executable, cmdline=cmdline, cwd=cwd or os.getcwd(), env=env_block)
        self._pty = WinPtyProcess(pty)

    async def read_output(self, log_file) -> None:
        loop = asyncio.get_event_loop()

        def _read_blocking():
            try:
                return self._pty.read(4096)
            except EOFError:
                return ""
            except Exception:
                return ""

        while True:
            data = await loop.run_in_executor(None, _read_blocking)
            if not data:
                if not self._pty.isalive():
                    break
                await asyncio.sleep(0.05)
                continue
            if log_file:
                await log_file.write(
                    json.dumps(
                        {
                            "type": "output",
                            "data": data,
                            "ts": time.time(),
                        }
                    )
                    + "\n"
                )

    def write_input(self, data: bytes) -> None:
        self._pty.write(data.decode(errors="replace"))

    async def kill(self, force: bool = False) -> None:
        self._pty.terminate(force=force)

    async def wait(self) -> int:
        while self._pty.isalive():
            await asyncio.sleep(0.1)
        return self._pty.exitstatus or 0

    def close(self) -> None:
        if self._pty.isalive():
            self._pty.terminate()

    @property
    def pid(self) -> int:
        return self._pty.pid

    def set_size(self, rows: int, cols: int) -> None:
        """Resize the pseudo-terminal window."""
        self._pty.setwinsize(rows, cols)


async def create_runner(
    command: str,
    cwd: str | None,
    env: dict[str, str] | None,
    run_as_user: str | None = None,
    owner: str | None = None,
) -> ProcessRunner:
    """Create a Unix PTY, WinPTY, or pipe runner with explicit environment overrides."""
    if execution_runtime.enabled():
        if not _PTY_AVAILABLE:
            raise RuntimeError("Hard execution requires the Unix PTY backend")
        launch = await execution_runtime.prepare_async(
            owner, run_as_user, ["/bin/bash", "-c", command],
            cwd=cwd, env=with_compute_thread_defaults(env or {}),
        )
        try:
            return await execution_runtime.async_call(
                PtyRunner, command, cwd, env, run_as_user=run_as_user,
                managed_launch=launch,
                cleanup=lambda instance: instance.close(reason="cancelled"),
            )
        except BaseException:
            await execution_runtime.async_call(launch.abort)
            raise
    if _PTY_AVAILABLE:
        return PtyRunner(command, cwd, env, run_as_user=run_as_user)
    if _WINPTY_AVAILABLE:
        return WinPtyRunner(command, cwd, env)
    runner = PipeRunner(command, cwd, env)
    await runner.start()
    return runner
