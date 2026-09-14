"""Per-user OS account provisioning for multi-user mode.

When ``OPEN_TERMINAL_MULTI_USER=true``, each distinct ``X-User-Id`` is mapped
to a dedicated Linux account. Commands run as that user. The file API accesses
its workspace through Unix group permissions.
"""

import grp
import hashlib
import logging
import os
import platform
import pwd
import re
import shutil
import stat
import subprocess
import sys

from open_terminal.utils.identity_paths import repair_home
from open_terminal.utils.identity_store import (
    IdentityConflictError,
    IdentityRecord,
    IdentityStoreError,
    get_identity_store,
)

log = logging.getLogger(__name__)
MAX_USER_ID_LENGTH = 256


class ProvisioningError(RuntimeError):
    """Transient failure while preparing an OS account."""


def _run_privileged(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a command with appropriate privilege escalation.

    When the process is already running as root (UID 0), the command is
    executed directly.  Otherwise ``sudo`` is prepended.
    """
    if os.getuid() == 0:
        return subprocess.run(cmd, check=True, capture_output=True)
    return subprocess.run(["sudo", *cmd], check=True, capture_output=True)


def check_environment() -> None:
    """Validate that the host supports multi-user mode.

    Raises ``RuntimeError`` at startup when the platform is not Linux or
    the required privilege escalation tools are not available.
    """
    if platform.system() != "Linux":
        raise RuntimeError(
            "OPEN_TERMINAL_MULTI_USER requires Linux "
            f"(current platform: {platform.system()})"
        )
    if shutil.which("useradd") is None:
        raise RuntimeError(
            "OPEN_TERMINAL_MULTI_USER requires useradd to be installed"
        )
    if os.getuid() != 0 and shutil.which("sudo") is None:
        raise RuntimeError(
            "OPEN_TERMINAL_MULTI_USER requires either running as root "
            "or sudo to be installed. Use the standard image, run with "
            "user: '0:0', or use Terminals for container-per-user isolation."
        )
    store = get_identity_store()
    try:
        if os.geteuid() != 0:
            _run_privileged([
                sys.executable, "-I", "-m", "open_terminal.utils.identity_store",
                "--initialize", str(store.path.parent), str(os.geteuid()), str(os.getegid()),
            ])
        store._ensure_directory()
    except (OSError, subprocess.CalledProcessError, IdentityStoreError) as exc:
        raise RuntimeError(
            f"OPEN_TERMINAL_MULTI_USER cannot write the identity registry at {store.path}: {exc}"
        ) from exc


def sanitize_username(user_id: str) -> str:
    """Convert an arbitrary user ID into a valid Linux username.

    Uses the first 8 lowercase alphanumeric characters of the user ID,
    optionally prefixed by ``OPEN_TERMINAL_USER_PREFIX``.  Prepends ``u``
    only when the result starts with a digit (Linux usernames must begin
    with a letter or underscore).  Falls back to a short hash when the ID
    contains fewer than 4 usable characters.
    """
    from open_terminal.env import USER_PREFIX

    cleaned = re.sub(r"[^a-z0-9]", "", user_id.lower())
    if len(cleaned) >= 4:
        name = cleaned[:8]
    else:
        # Fallback: hash-based name for very short / non-alphanumeric IDs
        name = hashlib.sha256(user_id.encode()).hexdigest()[:8]
    name = f"{USER_PREFIX}{name}"
    # Linux usernames must start with a letter or underscore
    if name[0].isdigit():
        name = f"u{name}"
    return name


def _select_username(user_id: str, bound: dict[str, str], home_root):
    base = sanitize_username(user_id)
    if base not in bound and base != "user":
        try:
            account = pwd.getpwnam(base)
        except KeyError:
            return base, None
        try:
            group = grp.getgrgid(account.pw_gid)
        except KeyError:
            pass
        else:
            if (
                account.pw_dir == str(home_root / base)
                and account.pw_uid >= 1000
                and account.pw_uid not in (os.getuid(), os.geteuid())
                and account.pw_gid >= 1000
                and group.gr_name == base
            ):
                return base, account

    # Keep compatibility with the original suffix on the first collision.
    suffix = int(hashlib.sha256(user_id.encode()).hexdigest()[:4], 16)
    for offset in range(0x10000):
        candidate = f"{base}{(suffix + offset) % 0x10000:04x}"
        if candidate not in bound and not os.path.lexists(home_root / candidate):
            try:
                pwd.getpwnam(candidate)
            except KeyError:
                return candidate, None
    raise IdentityConflictError(f"no alternate workspace account available for {base!r}")


def _ensure_group(record: IdentityRecord) -> None:
    try:
        group = grp.getgrnam(record.username)
        if group.gr_gid != record.gid:
            raise IdentityConflictError(
                f"group {record.username!r} exists with GID {group.gr_gid}, "
                f"expected {record.gid}"
            )
        return
    except KeyError:
        pass
    try:
        group = grp.getgrgid(record.gid)
        raise IdentityConflictError(
            f"GID {record.gid} exists as group {group.gr_name!r}, "
            f"expected {record.username!r}"
        )
    except KeyError:
        pass
    try:
        _run_privileged(["groupadd", "-g", str(record.gid), "--", record.username])
    except subprocess.CalledProcessError as exc:
        raise ProvisioningError(
            f"groupadd failed for {record.username!r} (gid {record.gid}): "
            f"exit {exc.returncode}"
        ) from exc


def _ensure_account(
    record: IdentityRecord, home: str, account: pwd.struct_passwd | None
) -> pwd.struct_passwd:
    if account is None:
        try:
            foreign = pwd.getpwuid(record.uid)
        except KeyError:
            pass
        else:
            raise IdentityConflictError(f"UID {record.uid} is already used by account {foreign.pw_name!r}")
        _ensure_group(record)
        try:
            # The descriptor-anchored repair creates and initializes the directory.
            _run_privileged([
                "useradd", "-M", "-d", home, "-u", str(record.uid),
                "-g", str(record.gid), "-s", "/bin/bash", "--", record.username,
            ])
            account = pwd.getpwnam(record.username)
        except (KeyError, subprocess.CalledProcessError) as exc:
            raise ProvisioningError(f"could not create account {record.username!r}") from exc
    if (account.pw_uid, account.pw_gid) != (record.uid, record.gid):
        raise IdentityConflictError(
            f"account {record.username!r} exists with UID/GID "
            f"{account.pw_uid}/{account.pw_gid}, registry requires "
            f"{record.uid}/{record.gid}; refusing to proceed"
        )
    if account.pw_dir != home:
        raise IdentityConflictError(f"account {record.username!r} has an unexpected home directory")
    _ensure_group(record)
    return account


def _workspace_gid(home: str, pw: pwd.struct_passwd, group: grp.struct_group) -> int:
    if os.geteuid() == 0:
        return pw.pw_gid
    server = pwd.getpwuid(os.geteuid())
    if pw.pw_gid not in os.getgroups():
        if server.pw_name not in group.gr_mem and server.pw_gid != pw.pw_gid:
            _run_privileged(["usermod", "-aG", group.gr_name, server.pw_name])
        try:
            os.setgroups(os.getgrouplist(server.pw_name, server.pw_gid))
        except PermissionError:
            log.warning("Cannot refresh supplementary groups for paths outside %s", home)

    # Local volumes with working supplementary groups keep their existing layout.
    # AUTH_SYS preserves the primary GID even when NFS replaces supplementary groups.
    if pw.pw_gid in os.getgroups():
        mount = home if os.path.lexists(home) else os.path.dirname(home)
        fs_type = subprocess.check_output(["stat", "-f", "-c", "%T", "--", mount], text=True).strip()
        if fs_type not in ("nfs", "nfs4"):
            return pw.pw_gid

    gid = os.getegid()
    members = {account.pw_name for account in pwd.getpwall() if account.pw_gid == gid}
    for entry in grp.getgrall():
        if entry.gr_gid == gid:
            members.update(entry.gr_mem)
    sock = "/var/run/docker.sock"
    if members - {server.pw_name, "root"} or (os.path.exists(sock) and os.stat(sock).st_gid == gid):
        raise RuntimeError(f"Workspace access to {home} requires a dedicated primary group for the server")
    return gid


def _prepare_docker_membership(username: str, pw: pwd.struct_passwd) -> None:
    # If the Docker socket is mounted, add the new user to its group
    # so docker commands work without sudo (mirrors entrypoint.sh).
    docker_socket = "/var/run/docker.sock"
    if os.path.exists(docker_socket):
        sock_gid = os.stat(docker_socket).st_gid
        try:
            sock_group = grp.getgrgid(sock_gid).gr_name
            if sock_gid in os.getgrouplist(username, pw.pw_gid):
                return
            _run_privileged(["usermod", "-aG", sock_group, username])
            log.info("Added %s to Docker socket group '%s'", username, sock_group)
        except (KeyError, subprocess.CalledProcessError) as exc:
            log.warning("Could not add %s to Docker socket group: %s", username, exc)


def _home_stat(home: str) -> os.stat_result | None:
    try:
        info = os.stat(home, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise IdentityStoreError(f"Expected a workspace directory at {home}")
    return info


def _home_ready(home: str, uid: int, gid: int) -> bool:
    info = _home_stat(home)
    return info is not None and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o2770)


def ensure_os_user(user_id: str) -> IdentityRecord:
    """Bind the full user ID and prepare its workspace before returning."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise IdentityStoreError("X-User-Id must be a non-empty string")
    if len(user_id) > MAX_USER_ID_LENGTH:
        raise IdentityStoreError("X-User-Id exceeds 256 characters")

    store = get_identity_store()
    with store.operation():
        record = store.get(user_id)
        if record is None:
            username, existing = _select_username(user_id, store.usernames(), store.home_root)
            home = _home_stat(str(store.home_root / username))
            record = store.allocate(
                user_id, username,
                adopt_uid=existing.pw_uid if existing else None,
                adopt_gid=existing.pw_gid if existing else None,
                legacy_uid=home.st_uid if home is not None and existing is None else None,
            )

        home = str(store.home_root / record.username)
        _home_stat(home)
        try:
            account = pwd.getpwnam(record.username)
        except KeyError:
            account = None
            if record.state != "provisioning":
                record = store.mark(user_id, "provisioning")
        try:
            account = _ensure_account(record, home, account)
            group = grp.getgrgid(account.pw_gid)
            gid = _workspace_gid(home, account, group)
            if not _home_ready(home, record.uid, gid):
                if record.state != "provisioning":
                    record = store.mark(user_id, "provisioning")
                if os.geteuid() == 0:
                    repair_home(store.home_root, record.username, record.uid, record.gid, gid)
                else:
                    _run_privileged([
                        sys.executable, "-I", "-m", "open_terminal.utils.identity_paths",
                        str(store.home_root), record.username, str(record.uid), str(record.gid), str(gid),
                    ])
                if not _home_ready(home, record.uid, gid):
                    raise ProvisioningError(f"ownership repair did not persist for {home}")
            _prepare_docker_membership(record.username, account)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ProvisioningError(f"could not prepare workspace for {record.username!r}") from exc
        return record if record.state == "ready" else store.mark(user_id, "ready")


def resolve_user(user_id: str) -> tuple[str, str]:
    """Map an upstream user ID to its prepared OS user and home."""
    record = ensure_os_user(user_id)
    return record.username, str(get_identity_store().home_root / record.username)
