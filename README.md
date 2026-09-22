# Open Terminal

**A computer for your AI agents.** Run commands, search and manage files, execute code, and work with browsers and desktops through a self-hosted REST API. Connect it to [Open WebUI](https://github.com/open-webui/open-webui), or use it with your own tools.

[Documentation](https://docs.openwebui.com/features/open-terminal/) · [Changelog](CHANGELOG.md) · [Report an issue](https://github.com/open-webui/open-terminal/issues)

[![Open Terminal in Open WebUI](https://docs.openwebui.com/assets/images/open-terminal-file-browser-54b7cab404a39c11532ca356b40ff6ed.png)](https://docs.openwebui.com/features/open-terminal/)

[![PyPI](https://img.shields.io/pypi/v/open-terminal)](https://pypi.org/project/open-terminal/)
[![License](https://img.shields.io/github/license/open-webui/open-terminal)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/open-webui/open-terminal?style=social)](https://github.com/open-webui/open-terminal)

## Installation

### Docker

```bash
docker run -d --name open-terminal --restart unless-stopped \
  -p 8000:8000 \
  -v open-terminal:/home/user \
  -e OPEN_TERMINAL_API_KEY=your-secret-key \
  ghcr.io/open-webui/open-terminal:latest
```

The API is available at `http://localhost:8000`, with interactive docs at [/docs](http://localhost:8000/docs). The volume keeps your files between container updates. Replace `your-secret-key` with your own key.

| Image tag | Includes |
| --- | --- |
| `latest` | Full toolkit: Python, Node.js, build tools, browser, desktop, and document tools |
| `agents` | Everything in `latest`, plus the latest Codex and Claude Code CLIs |
| `cuda` | Full environment with CUDA toolkit and GPU-enabled PyTorch |
| `slim` | Minimal Debian environment with git, curl, and jq |
| `alpine` | Minimal Alpine environment with git, curl, and jq |
| `openshift` | Minimal image for OpenShift restricted non-root policies |

Use `:agents` to run `codex` or `claude` from a terminal, signing in with your own account. See the [deployment guide](docs/deployment.md) for agent setup, image capabilities, custom packages, and updates.

### Python

Requires Python 3.11+.

```bash
# uv (replace your-secret-key)
uvx open-terminal@latest run --host 0.0.0.0 --port 8000 --api-key your-secret-key

# Or pip
pip install open-terminal
open-terminal run --host 0.0.0.0 --port 8000
```

The [Open Machine alias package](packages/open-machine) provides the same CLI as
`open-machine` and depends on `open-terminal`.

Linux defaults to a separate XFCE desktop. Select GNOME explicitly with `--desktop-environment gnome`. On Debian and Ubuntu, `open-terminal install-deps` installs the packages for the desktop and Chrome tabs; see [desktop setup](docs/configuration.md#desktop) for other systems. Keep your existing display manager if prompted during installation. Docker `latest` includes XFCE and its dependencies. Sharing your actual logged-in desktop requires `--desktop-mode host`.

If no API key is configured, one is generated and printed at startup. For Docker, find it with `docker logs open-terminal`.

> [!CAUTION]
> The API key grants command and file access. On bare metal, commands run with your user's permissions. Give access only to people and agents you trust.

### Private local IPC

Desktop clients can use the existing HTTP/WebSocket API without opening a TCP listener:

```bash
# macOS/Linux: use a socket inside a directory owned by the current user (mode 0700).
open-terminal run --isolated --ipc /path/to/private-directory/api.sock
```

On Windows, use a local named pipe, for example
`open-terminal run --isolated --ipc \\.\pipe\open-terminal-private`.
API-key authentication still applies. `--port 8000` adds a TCP listener;
it binds to `127.0.0.1` unless `--host 0.0.0.0` is explicitly supplied.
Use port `0` to select an available port. The bind address and port are logged at startup.
With `--ipc`, `--host` requires an explicit `--port`; `--cftunnel` is not supported.

To reach an IPC server on another machine over SSH, forward to the socket. If that machine's SSH server
blocks socket forwarding (`AllowStreamLocalForwarding no`), run `open-terminal bridge` over SSH instead.
It relays its stdin and stdout to the socket, so the client speaks HTTP over the SSH session:

```bash
ssh user@host open-terminal bridge /path/to/private-directory/api.sock
```

`bridge` supports Unix sockets only.

## Connect to Open WebUI

1. Open **Settings → Admin → Integrations → Open Terminal**.
2. Add a URL reachable from the Open WebUI server and your API key.
3. Enable the connection and select the terminal in chat.

Use the dedicated **Open Terminal** section to get the file browser and terminal panel. Compare [connection modes](docs/deployment.md#connecting-to-open-webui), or see the [connection guide](https://docs.openwebui.com/features/open-terminal/setup/connecting/) for Docker networking and personal connections.

The `read_file` tool (`GET /files/read`) returns text and extracted documents in pages of at most
2,000 lines or 50 KiB of UTF-8 content. These limits also apply to explicit line ranges. If
`truncated` is true, pass `next_start_line` and `next_start_column` as `start_line` and
`start_column` to continue. Lines and Unicode character columns are 1-indexed. Read all
pages when you need the complete text. Images remain binary responses, and raw previews
and downloads use `/files/view`.

## Configuration

### Coding agents in chat

Install and sign in to the agent CLIs as the user running Open Terminal. In a compatible Open WebUI checkout, selecting this terminal adds its discovered models to the existing model selector as `<agent>/<model>`. Agent conversations run in the terminal's current directory, with streaming output, native tool/extension approvals, attachments, Stop, and conversation continuation.

Discovery launches installed agent CLIs to ask for their models. Set `OPEN_TERMINAL_ENABLE_AGENTS=false` to disable coding agents
or `OPEN_TERMINAL_AGENTS=claude-code,codex` to allow specific providers. Custom ACP agents use IDs such as `acp-kiro`.
An empty list allows all providers when coding agents are enabled. Restart Open Terminal after changing these settings.

| Agent | Native interface | Executable override |
| --- | --- | --- |
| Codex | `codex app-server --listen stdio://` | `OPEN_TERMINAL_CODEX_COMMAND` |
| Claude Code | `claude --input-format stream-json --output-format stream-json` | `OPEN_TERMINAL_CLAUDE_COMMAND` |
| Cursor | `agent acp` | `OPEN_TERMINAL_CURSOR_COMMAND` |
| Grok | `grok --no-auto-update agent stdio` | `OPEN_TERMINAL_GROK_COMMAND` |
| OpenCode | `opencode acp` | `OPEN_TERMINAL_OPENCODE_COMMAND` |
| Cline | `cline --acp` | `OPEN_TERMINAL_CLINE_COMMAND` |
| Gemini CLI | `gemini --acp` | `OPEN_TERMINAL_GEMINI_COMMAND` |
| Pi | `pi --mode rpc` | `OPEN_TERMINAL_PI_COMMAND` |
| Hermes | `hermes acp` | `OPEN_TERMINAL_HERMES_COMMAND` |
| Antigravity | `agy acp` | `OPEN_TERMINAL_ANTIGRAVITY_COMMAND` |
| GitHub Copilot | `copilot --acp` | `OPEN_TERMINAL_COPILOT_COMMAND` |
| Goose | `goose acp` | `OPEN_TERMINAL_GOOSE_COMMAND` |
| Qwen Code | `qwen --acp` | `OPEN_TERMINAL_QWEN_COMMAND` |

Any other ACP agent, such as those in the [ACP Registry](https://agentclientprotocol.com/get-started/registry), can be added without a code change. List them in `OPEN_TERMINAL_ACP_AGENTS` as a JSON object of ids, display names and launch commands:

```bash
OPEN_TERMINAL_ACP_AGENTS='{"droid": {"name": "Factory Droid", "command": "droid exec --output-format acp-daemon"}, "kiro": {"name": "Kiro", "command": "kiro-cli acp"}}'
```

### Server settings

Configure Open Terminal with CLI flags, environment variables, or a TOML file. CLI flags take precedence.

| Guide | Covers |
| --- | --- |
| [Configuration](docs/configuration.md) | Config files, browser sessions, storage, and file previews |
| [Deployment](docs/deployment.md) | Docker variants, coding agents, custom packages, updates, and multi-user setup |
| [Temporary public access](docs/tunnels.md) | Cloudflare tunnels and troubleshooting |
| [API reference](http://localhost:8000/docs) | Interactive endpoints on your running instance |

### Resource Limits

The settings above also accept environment variables using the `OPEN_TERMINAL_` prefix and uppercase key names. File helpers share a bounded pool per service process; a full queue or wait timeout returns `503` with `Retry-After: 1`. Pool sizing and cleanup timings use internal defaults. This does not limit HTTP body parsing or total request size.

Unset OpenMP, OpenBLAS, MKL, NumExpr, VECLIB and BLIS thread variables default to 1 across commands, terminals and notebooks. Explicit environment or kernelspec values take precedence. These are library defaults; hard CPU, memory and thread limits require cgroup mode.

Set `OPEN_TERMINAL_EXECUTION_MODE=cgroup` and `OPEN_TERMINAL_EXECUTION_POLICY_FILE=/path/to/policy.json` (TOML: `execution_mode`, `execution_policy_file`). The default `legacy` mode provides no compute resource hard limits or total runtime deadline.

Cgroup mode requires Linux cgroup v2 with CPU, memory, PID, Swap and `cgroup.kill` support; a root, multi-user service with one worker; and an administrator-provided, writable, root-owned dedicated subtree. Policy, application code and interpreter paths must not be writable by compute users. Startup uses the `nobody` account for an actual launch probe and fails if requirements are unmet or untracked tasks remain; it does not silently fall back to legacy mode. Task recovery after restart is outside the current scope; residual tasks must be reconciled before startup.

For Docker, mount the policy read-only and let the image entrypoint prepare the
private cgroup namespace. No custom entrypoint or host bootstrap script is needed:

```yaml
services:
  terminal:
    image: open-terminal:local
    user: '0:0'
    cgroup: private
    cap_add: [SYS_ADMIN]
    cpus: 3
    mem_limit: 4g
    memswap_limit: 4g
    pids_limit: 640
    environment:
      OPEN_TERMINAL_API_KEY: ${OPEN_TERMINAL_API_KEY:?}
      OPEN_TERMINAL_MULTI_USER: 'true'
      OPEN_TERMINAL_EXECUTION_MODE: cgroup
      OPEN_TERMINAL_EXECUTION_POLICY_FILE: /etc/open-terminal/policy.json
    volumes:
      - ./terminal-policy.json:/etc/open-terminal/policy.json:ro
```

Automatic Docker bootstrap requires an absolute policy path on a read-only mount,
and `cgroup_root` must be a dedicated direct child of `/sys/fs/cgroup` other than
`bootstrap`. The source file may be owned by the host deployer: the entrypoint
validates it and writes a root-owned internal runtime copy. CAP_SYS_ADMIN is
dropped before starting the API. Do not use the host cgroup namespace or mount the
host cgroup tree. Non-Docker deployments continue to prepare their own subtree
and root-owned policy. Legacy mode is unchanged. Recreate the container after
changing limits; running tasks and queues are not restored.

Example policy (size budgets for your deployment):

```json
{
  "cgroup_root": "/sys/fs/cgroup/open-terminal",
  "service": {"cpu_millis": 500, "memory_bytes": 536870912, "pids": 128},
  "helpers": {"cpu_millis": 500, "memory_bytes": 536870912, "pids": 128},
  "compute": {"cpu_millis": 2000, "memory_bytes": 2147483648, "pids": 256},
  "user": {"cpu_millis": 1000, "memory_bytes": 1073741824, "pids": 128},
  "max_tasks": 8,
  "max_user_tasks": 4,
  "max_runtime": 3600
}
```

`cpu_millis=1000` is one CPU of time. Resource values must be positive integers, memory page-aligned, and `user <= compute`. Swap is always disabled for service, helpers and compute, including every user. The dedicated subtree must have finite limits; it and its visible ancestors must accommodate `service + helpers + compute`, without ancestor `memory.oom.group=1`. User processes must not have writable cgroup controls or access to privileged services such as a Docker socket. This is resource control for trusted users, not complete hostile-tenant, disk, network or device isolation.

`max_runtime` is optional (default 3600 seconds) and must be finite and positive. Task counts must be positive and `max_user_tasks <= max_tasks`. These are the only accepted policy fields; unknown or duplicate fields are rejected. Queue bounds, queue wait, startup/cleanup timeouts and termination grace use internal defaults.

When migrating an older policy, remove `task`, each `swap_bytes`, and the former queue/timing fields (`max_queue`, `max_user_queue`, `queue_timeout`, `start_timeout`, `cleanup_timeout`, `terminate_grace`). The former `compute_threads` and `file_helper_*` TOML/environment settings are no longer read.

The coding-agent, browser, desktop, and Git API routes are unavailable in cgroup mode because their subprocesses are not managed by this policy.

Commands, PTYs and notebook kernels share one user budget across sessions, including idle kernels. Tasks have no separate resource quota; their cgroups only identify descendants for stopping and cleanup. Each active user reserves a full user budget until their last task is drained. Waiting is bounded and scheduled fairly by user; a full queue or timeout returns `429` with `Retry-After: 1`. Even `wait=0` waits for admission; disconnecting the last creation waiter cancels pending work. There is no persistent queue or separate queued-task API.

`max_runtime` starts at actual launch, includes idle time and cannot be renewed by a request. Expiry sends SIGTERM, then kills remaining descendants after the termination grace period; quota is returned only after the task cgroup is empty. API `wait` and `EXECUTE_TIMEOUT` only limit response waiting. Managed responses expose `execution` timestamps and reasons (`completed`, `cancelled`, `timed_out`, `oom`, `start_failed`, `shutdown`); stopped notebook kernels reject execution with `409`.

### Tests

Run regression tests with `uv run --group dev --extra notebooks python -m pytest -q`. Disposable Docker acceptance scripts remain in [tests/](tests/): `execution_docker_bootstrap.py`, `execution_kernel_acceptance.py`, `execution_http_acceptance.py` and `compute_container_smoke.py`. The cgroup suites require a private container cgroup namespace, writable delegation and explicit `OT_EXECUTION_DISPOSABLE_TEST=1`; use Tini to reap descendants. The bootstrap checks outer limits of at most 2 CPUs, 2 GiB RAM and 512 PIDs and imposes a 180-second backstop. Test acceptance covered one worker and zero Swap; it does not enable limits in an existing production deployment.

## Multi-user deployments

Built-in multi-user mode separates workspaces inside one shared container; it does **not** isolate users and is intended for small, trusted deployments.

For separate containers per user, use [Terminals](https://github.com/open-webui/terminals). Production use requires an [Open WebUI Enterprise License](https://docs.openwebui.com/enterprise/). See the [security policy](SECURITY.md) for the trust model.

Notebook sessions belong to the `X-User-Id` and `X-Session-Id` values supplied when they are created. Use the same values to execute cells, check status, or stop a session. In multi-user mode, `X-User-Id` is required, notebook paths must stay within the user's home directory, and symbolic links are rejected. Kernels and notebook file operations run as that Linux user, with the notebook's directory as the kernel's working directory. In single-user mode, kernels and file operations use the service account and retain the existing filesystem access scope.

## Support

[Open an issue](https://github.com/open-webui/open-terminal/issues) for bugs or setup problems. Report vulnerabilities privately through [GitHub Security Advisories](https://github.com/open-webui/open-terminal/security/advisories/new).

## Contributing

We don't accept pull requests except in exceptional cases. [Open an issue](https://github.com/open-webui/open-terminal/issues) describing the bug or idea first.

## Star History

<a href="https://star-history.com/#open-webui/open-terminal&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=open-webui/open-terminal&type=Date&theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=open-webui/open-terminal&type=Date" />
    <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=open-webui/open-terminal&type=Date" />
  </picture>
</a>

## License

[MIT](LICENSE). Bundled third-party tools retain their own licenses and terms.
