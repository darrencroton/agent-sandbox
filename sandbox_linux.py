#!/usr/bin/env python3
"""agent-sandbox's Linux backend: what `srt` does on macOS.

    sandbox_linux.py run -s POLICY [--] COMMAND...   run COMMAND inside the sandbox POLICY describes
    sandbox_linux.py check                           print the host's sandbox capability, or why it has none

`job` (a Slurm job's entry on a compute node), `slurm-client` (the Slurm
commands inside the sandbox) and `_inner` (the in-sandbox second stage) are
internal. Standard library only; run it with `python3 -I`.

POLICY is an `srt` settings file (see the README), read once at start. The boundary, every layer of which applies to the process
and everything it starts:

- bubblewrap (`bwrap`): a user and mount namespace over a read-only view of
  `/`. Each existing `allowWrite` path is bound writable, each `denyWrite`
  path read-only over that (unless it lies in a hidden or private
  directory, which it would expose), each `denyRead` path hidden (a directory behind
  an empty tmpfs, a file behind `/dev/null`); mounts apply shallowest first,
  so the more specific entry wins. `/tmp` (writable), `/run/user/<uid>`, the
  tmux socket directory and munge's socket directory are private and empty, which hides
  the host's tmux servers, user bus and agent sockets and keeps any Slurm
  command from authenticating by itself. `allowRead` re-exposes a path
  beneath any hidden directory, and the working directory is always readable.
- Landlock (ABI 6 or newer, required): writes only beneath the writable
  binds; TCP connect only to the egress proxy's port and TCP bind nowhere;
  no signal to, ptrace of, or abstract-socket connection to anything outside.
- seccomp: no UDP, raw or packet socket (so no DNS from inside), no io_uring,
  and no TIOCSTI/TIOCLINUX terminal injection.
- Egress: this process runs an HTTP CONNECT and plain-HTTP proxy that admits
  only the policy's `allowedDomains` (minus `deniedDomains`), by host and
  port; `HTTP(S)_PROXY` inside point at it. When the host allows network
  namespaces, the sandbox gets its own network as well and reaches the proxy
  only through a relay to a Unix socket, so nothing but the proxy can be
  reached at all; without them, the Landlock port rule is what keeps every
  other TCP connection out.

An `allowUnixSockets` entry that does not exist yet (the run's tmux socket)
is created in a private directory bound at its parent, where the sandbox may
make sockets and nothing else, and hard-linked to its real path for the host.

With `"slurm": true` in the policy, `sbatch`, `squeue`, `scancel`, `sacct`,
`sinfo`, `scontrol show` and `sacctmgr show` inside are a client of a broker
in this process: `sbatch` takes only a script inside a write grant, and the
job runs under this same policy on its compute node (`job`); the rest see
and act on only the jobs submitted from sandboxes whose policy files share
its directory (their record is `slurm-jobs` there). Every other
Slurm command, and every one inside a job or without the key, fails at once.

Exit status: COMMAND's, 128+N when a signal N ended it, and 125 when the
sandbox could not be set up.
"""

from __future__ import annotations

import asyncio
import ctypes
import glob
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VERSION = "1"
SETUP_FAILED = 125
LANDLOCK_ABI_REQUIRED = 6
# Where the launcher's private directory (broker socket, Slurm shim, proxy
# socket) appears inside: under the private /tmp, so never on the host.
INSIDE_CTL = "/tmp/.agent-sandbox"
SLURM_COMMANDS = ("sbatch", "squeue", "scancel", "sacct", "sinfo", "scontrol", "sacctmgr")
# Slurm commands that start work directly; never available inside.
SLURM_UNBROKERED = ("srun", "salloc", "sinteractive", "sattach", "sbcast", "strigger")
NETNS_PROXY_PORT = 3128  # the in-sandbox relay's port, on the sandbox's own loopback
MUNGE_DIRS = ("/run/munge", "/var/run/munge")
# Signals the launcher forwards to the sandboxed process. bwrap starts with
# them ignored, so a signal to the whole group (a terminal's ^C, Slurm's
# SIGTERM at the time limit) cannot end bwrap first and SIGKILL the payload
# through --die-with-parent; `_inner` restores them before it execs.
FORWARDED = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1, signal.SIGUSR2)
# Variables that would point a sandboxed process at a host service (tmux inside uses the private /tmp).
DROPPED_ENV = ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "TMUX", "TMUX_PANE", "TMUX_TMPDIR")


class SetupError(Exception):
    """The sandbox could not be set up; nothing was started."""


def log(message: str, *, quiet: bool = False) -> None:
    """To stderr; a `quiet` one (the proxy's, while the command runs and may
    own the terminal) to the file AGENT_SANDBOX_LOG names, when set."""
    target = os.environ.get("AGENT_SANDBOX_LOG") if quiet else None
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    else:
        print(f"agent-sandbox: {message}", file=sys.stderr, flush=True)


# --- Landlock and seccomp (applied by `_inner`, inside bwrap) --------------------

_NR = {"x86_64": (444, 445, 446), "aarch64": (444, 445, 446)}  # create_ruleset, add_rule, restrict_self
_libc = ctypes.CDLL(None, use_errno=True)

FS_EXECUTE, FS_WRITE_FILE, FS_READ_FILE, FS_READ_DIR = 1, 2, 4, 8
FS_REMOVE_FILE, FS_MAKE_SOCK = 32, 512
FS_ALL = (1 << 16) - 1  # every filesystem right through ABI 5 (IOCTL_DEV)
FS_READ = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
FS_FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | (1 << 14) | (1 << 15)  # + TRUNCATE, IOCTL_DEV
NET_BIND_TCP, NET_CONNECT_TCP = 1, 2
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1, 2


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]


class _PathAttr(ctypes.Structure):
    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int32)]


class _NetAttr(ctypes.Structure):
    _fields_ = [("access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


def landlock_abi() -> int:
    """The kernel's Landlock ABI version; 0 when Landlock is unavailable."""
    numbers = _NR.get(os.uname().machine)
    if numbers is None:
        return 0
    version = _libc.syscall(numbers[0], None, 0, 1)  # LANDLOCK_CREATE_RULESET_VERSION
    return max(version, 0)


def _syscall(number: int, *args: Any) -> int:
    result = _libc.syscall(number, *args)
    if result < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return result


def apply_landlock(
    read: list[str], write: list[str], sockdirs: list[str], tcp_ports: list[int] | None, local_ports: list[int] = ()
) -> None:
    """Restrict this process: read and execute beneath `read`, everything
    beneath `write`, list and make or remove sockets in `sockdirs`; TCP
    connect only to `tcp_ports`, and bind and connect only on `local_ports`
    (None: TCP unrestricted); and no signal or abstract-socket contact
    outside the sandbox."""
    create, add, restrict = _NR[os.uname().machine]
    attr = _RulesetAttr(
        FS_ALL, 0 if tcp_ports is None else NET_BIND_TCP | NET_CONNECT_TCP, SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL
    )
    ruleset = _syscall(create, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    try:
        grants = [(p, FS_READ) for p in read] + [(p, FS_ALL) for p in write]
        grants += [(p, FS_READ_DIR | FS_MAKE_SOCK | FS_REMOVE_FILE) for p in sockdirs]
        for path, access in grants:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue  # gone since the plan was made: fails toward tighter
            try:
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    access &= FS_FILE_RIGHTS
                rule = _PathAttr(access, fd)
                _syscall(add, ruleset, 1, ctypes.byref(rule), 0)  # LANDLOCK_RULE_PATH_BENEATH
            finally:
                os.close(fd)
        if tcp_ports is not None:
            ports = [(NET_CONNECT_TCP, p) for p in tcp_ports] + [
                (NET_BIND_TCP | NET_CONNECT_TCP, p) for p in local_ports
            ]
            for access, port in ports:
                rule = _NetAttr(access, port)
                _syscall(add, ruleset, 2, ctypes.byref(rule), 0)  # LANDLOCK_RULE_NET_PORT
        if _libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
            raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
        _syscall(restrict, ruleset, 0)
    finally:
        os.close(ruleset)


# seccomp: (audit arch, socket, ioctl, io_uring_setup) per machine.
_SECCOMP_ARCH = {"x86_64": (0xC000003E, 41, 16, 425), "aarch64": (0xC00000B7, 198, 29, 425)}


def seccomp_program(machine: str) -> list[tuple[int, int, int, int]]:
    """The BPF program `apply_seccomp` loads, as (code, jt, jf, k) tuples:
    sockets only of the Unix and netlink families, or TCP over IPv4/IPv6
    (Landlock's port rule governs TCP alone, so SCTP, MPTCP, UDP and raw
    sockets are refused); EPERM too for io_uring_setup, ioctl
    TIOCSTI/TIOCLINUX, a foreign architecture and the x32 ABI; everything
    else allowed."""
    arch, nr_socket, nr_ioctl, nr_uring = _SECCOMP_ARCH[machine]
    ld, jeq, jge, and_, ret = 0x20, 0x15, 0x35, 0x54, 0x06
    allow, deny = 0x7FFF0000, 0x00050000 | 1  # SECCOMP_RET_ALLOW, SECCOMP_RET_ERRNO | EPERM
    lines: list[tuple[str, Any, Any, Any, Any]] = [
        ("", ld, 0, 0, 4),  # arch
        ("", jeq, 0, "deny", arch),
        ("", ld, 0, 0, 0),  # nr
        ("", jge, "deny", 0, 0x40000000),
        ("", jeq, "socket", 0, nr_socket),
        ("", jeq, "ioctl", 0, nr_ioctl),
        ("", jeq, "deny", 0, nr_uring),
        ("", ret, 0, 0, allow),
        ("socket", ld, 0, 0, 16),  # args[0] (low word): domain
        ("", jeq, "allow", 0, 1),  # AF_UNIX
        ("", jeq, "allow", 0, 16),  # AF_NETLINK
        ("", jeq, "type", 0, 2),  # AF_INET
        ("", jeq, "type", "deny", 10),  # AF_INET6
        ("type", ld, 0, 0, 24),  # args[1] (low word): type
        ("", and_, 0, 0, 0xF),
        ("", jeq, 0, "deny", 1),  # SOCK_STREAM only
        ("", ld, 0, 0, 32),  # args[2] (low word): protocol
        ("", jeq, "allow", 0, 0),  # the default, TCP
        ("", jeq, "allow", "deny", 6),  # IPPROTO_TCP
        ("allow", ret, 0, 0, allow),
        ("ioctl", ld, 0, 0, 24),  # args[1] (low word): request
        ("", jeq, "deny", 0, 0x5412),  # TIOCSTI
        ("", jeq, "deny", 0, 0x541C),  # TIOCLINUX
        ("", ret, 0, 0, allow),
        ("deny", ret, 0, 0, deny),
    ]
    labels = {label: index for index, (label, *_rest) in enumerate(lines) if label}

    def offset(target: Any, index: int) -> int:
        return labels[target] - index - 1 if isinstance(target, str) else target

    return [(code, offset(jt, i), offset(jf, i), k) for i, (_label, code, jt, jf, k) in enumerate(lines)]


def apply_seccomp() -> None:
    program = seccomp_program(os.uname().machine)
    raw = b"".join(struct.pack("HBBI", *instruction) for instruction in program)
    buffer = ctypes.create_string_buffer(raw)

    class _Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = _Prog(len(program), ctypes.cast(buffer, ctypes.c_void_p))
    if _libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    if _libc.prctl(22, 2, ctypes.byref(prog), 0, 0) != 0:  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP failed")


# --- Host capability ---------------------------------------------------------------


def capability() -> tuple[str, bool]:
    """(a one-line description, whether network namespaces are available);
    SetupError naming what is missing when the host cannot sandbox."""
    if sys.platform != "linux":
        raise SetupError("this launcher is for Linux")
    if os.uname().machine not in _SECCOMP_ARCH:
        raise SetupError(f"unsupported architecture {os.uname().machine}")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise SetupError("bubblewrap (bwrap) is required; install it from the distribution's packages")
    abi = landlock_abi()
    if abi < LANDLOCK_ABI_REQUIRED:
        raise SetupError(
            f"Landlock ABI {LANDLOCK_ABI_REQUIRED} or newer is required (TCP rules and signal scoping); this kernel"
            f" offers {abi or 'none'}"
        )
    base = [bwrap, "--ro-bind", "/", "/", "--unshare-user"]
    probe = subprocess.run([*base, "true"], capture_output=True, text=True)
    if probe.returncode != 0:
        raise SetupError(f"bwrap cannot create a user namespace: {probe.stderr.strip() or probe.returncode}")
    netns = subprocess.run([*base, "--unshare-net", "true"], capture_output=True).returncode == 0
    version = subprocess.run([bwrap, "--version"], capture_output=True, text=True).stdout.strip()
    netns_text = "available" if netns else "unavailable (egress confined by Landlock port rules)"
    return (
        f"agent-sandbox linux backend {VERSION} ({version}, Landlock ABI {abi}, network namespaces {netns_text})",
        netns,
    )


# --- The policy as a mount and Landlock plan ---------------------------------------


def _entry_paths(entry: Any) -> list[str]:
    """The existing real paths a policy entry names now: `~` expanded, a
    glob expanded (a `**` glob is not supported and names none), symbolic
    links resolved."""
    text = _expand(entry)
    if not isinstance(entry, dict) and re.search(r"[*?\[\]]", text):
        if "**" in text:
            log(f"ignoring {text!r}: a '**' pattern is not supported on Linux")
            return []
        matches = glob.glob(text)
    else:
        matches = [text] if os.path.lexists(text) else []
    return [os.path.realpath(match) for match in matches if os.path.exists(match)]


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


class Plan:
    """What `run` sets up for a policy: bwrap's arguments and the Landlock
    rules `_inner` applies."""

    def __init__(self, policy: dict[str, Any], *, job: bool, ctl: Path) -> None:
        network, filesystem = policy.get("network", {}), policy.get("filesystem", {})
        self.binds: list[str] = ["--ro-bind", "/", "/"]
        self.binds += ["--dev-bind", "/dev", "/dev"] if job else ["--dev", "/dev"]
        self.write: list[str] = ["/dev", "/tmp"]  # /tmp is private
        self.sockdirs: list[str] = []
        self.links: list[tuple[str, str]] = []  # (private socket path, host path) for `run`
        # Private and empty inside: host sockets (tmux, user bus, agents) and,
        # with munge's socket gone, any Slurm RPC that is not the broker's: a
        # direct `sbatch` or `srun` would start work outside the sandbox.
        hidden = {os.path.realpath(p) for p in ("/tmp", f"/run/user/{os.getuid()}", _tmux_dir(), *MUNGE_DIRS)}
        tmp = os.path.realpath("/tmp")  # private already covers what lies beneath it
        hidden = sorted(p for p in hidden if os.path.isdir(p) and (p == tmp or not _under(p, tmp)))
        for path in hidden:
            self.binds += ["--tmpfs", path]
        if job:  # the job's node-local scratch, writable
            for path in {os.path.realpath(os.environ[v]) for v in ("JOBFS", "TMPDIR") if os.environ.get(v)}:
                if os.path.isdir(path) and not any(_under(h, path) for h in hidden):
                    self.binds += ["--bind", path, path]
                    self.write.append(path)
        sockets = [] if job else [_expand(e) for e in network.get("allowUnixSockets", [])]
        for path in sockets:
            _remove_stale_socket(path)
        self.binds += ["--ro-bind", str(ctl), INSIDE_CTL]

        write_roots = [p for e in filesystem.get("allowWrite", []) for p in _entry_paths(e)]
        # (depth, order, path); order: deny-read, re-allow, write, deny-write.
        # The working directory is always readable, as under srt.
        cwd = os.path.realpath(os.getcwd())
        operations: list[tuple[int, int, str]] = [(cwd.count("/"), 1, cwd)]
        for order, key in enumerate(("denyRead", "allowRead", "allowWrite", "denyWrite")):
            for entry in filesystem.get(key, []):
                paths = _entry_paths(entry)
                if key == "denyWrite" and not paths:
                    paths = self._placeholder(entry, write_roots)
                operations += [(path.count("/"), order, path) for path in paths]
        denied_dirs: list[str] = list(hidden)  # allowRead re-exposes a path beneath any of these
        masked: list[str] = list(hidden)  # every mask, files too: what a deny-write bind must not show
        # Host folders bound writable; a job's scratch is bound before the policy's masks, so one beneath
        # a deny-read path is hidden.
        policy_masks = [path for _depth, order, path in operations if order == 0]
        host_writes = [
            p for p in self.write if p not in ("/dev", "/tmp") and not any(_under(p, m) for m in policy_masks)
        ]
        for _depth, order, path in sorted(set(operations)):
            is_dir = os.path.isdir(path)
            if order == 1 and not any(_under(path, d) for d in denied_dirs):
                continue  # readable already: no bind
            uncovers = [h for h in hidden if _under(h, path)] if order else []  # a deny-read mask only hides
            if uncovers and (order == 3 or path == cwd):
                continue  # a bind here would uncover a private directory; the root is read-only anyway
            # The mount in effect is the deepest, and at one path a write bind, applied after the mask.
            covering = [
                (len(p), kind) for kind, paths in enumerate((masked, host_writes)) for p in paths if _under(path, p)
            ]
            if order == 3 and covering and max(covering)[1] == 0:
                continue  # hidden, or private: a read-only bind would only show it, and nothing writes to the host here
            if uncovers:
                raise SetupError(f"{path} would expose {', '.join(uncovers)}, which the sandbox keeps private")
            if order == 2:
                _refuse_host_code(path)
            if order == 0:
                self.binds += ["--tmpfs", path] if is_dir else ["--ro-bind", "/dev/null", path]
                masked.append(path)
                if is_dir:
                    denied_dirs.append(path)
            elif order == 1:
                self.binds += ["--ro-bind", path, path]
            elif order == 2:
                self.binds += ["--bind", path, path]
                self.write.append(path)
                host_writes.append(path)
            else:
                self.binds += ["--ro-bind", path if os.path.exists(path) else "/dev/null", path]

        for text in sockets:
            if os.path.exists(text):
                real = os.path.realpath(text)
                self.binds += ["--bind", real, real]
            else:
                parent = os.path.dirname(text)
                private = tempfile.mkdtemp(prefix=".agent-sandbox-sock-", dir=os.path.dirname(parent) or "/")
                self.binds += ["--bind", private, parent]
                self.sockdirs.append(parent)
                self.links.append((os.path.join(private, os.path.basename(text)), text))

    @staticmethod
    def _placeholder(entry: Any, write_roots: list[str]) -> list[str]:
        """A `denyWrite` path that does not exist but lies in a write grant,
        where the sandbox could create it: bwrap mounts an empty read-only
        file there, which leaves an empty file behind on the host."""
        if re.search(r"[*?\[\]]", str(entry)) and not isinstance(entry, dict):
            return []
        text = _expand(entry)
        parent = os.path.realpath(os.path.dirname(text))
        if os.path.isdir(parent) and any(_under(parent, root) for root in write_roots):
            return [os.path.join(parent, os.path.basename(text))]
        return []


def _refuse_host_code(path: str) -> None:
    """SetupError when a write bind would reach code the host runs: this
    launcher's directory, the Python installation that runs it, or bwrap.
    Checked on the resolved path, as mounted."""
    for root, reach in (
        (str(Path(__file__).resolve().parent), "any"),
        (os.path.realpath(sys.base_prefix), "any"),
        (os.path.realpath(shutil.which("bwrap") or "/"), "above"),
        (os.path.abspath(shutil.which("bwrap") or "/"), "above"),  # as PATH spells it: a symlink is replaceable
        (os.path.abspath(sys.executable), "above"),
    ):
        if _under(root, path) or (reach == "any" and _under(path, root)):
            raise SetupError(f"the write grant {path} reaches {root}, which the host runs")


def _expand(entry: Any) -> str:
    """A policy entry's path text, `~` expanded."""
    text = entry.get("path", "") if isinstance(entry, dict) else str(entry)
    return str(Path.home()) + text[1:] if text == "~" or text.startswith("~/") else text


def _remove_stale_socket(path: str) -> None:
    """Unlink `path` when it is a socket nothing listens on (a link a killed
    launcher left), so the sandbox can make it afresh."""
    try:
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.connect(path)
    except ConnectionRefusedError:
        os.unlink(path)
    except OSError:
        pass


def _tmux_dir() -> str:
    return os.path.join(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}")


# --- Egress proxy ------------------------------------------------------------------


def _split_hostport(text: str, default: int | None) -> tuple[str, int | None]:
    text = text.strip().lower()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, ""
    return host.rstrip("."), int(port) if port.isdigit() else default


class Egress:
    """`srt`'s domain rules: `host`, `*.host` (subdomains, not the apex) or an
    IP literal, each with an optional `:port` (none: every port);
    `deniedDomains` wins over `allowedDomains`."""

    def __init__(self, allowed: list[str], denied: list[str]) -> None:
        self.allowed = [_split_hostport(rule, None) for rule in allowed]
        self.denied = [_split_hostport(rule, None) for rule in denied]

    @staticmethod
    def _match(rules: list[tuple[str, int | None]], host: str, port: int) -> bool:
        for pattern, rule_port in rules:
            if rule_port is not None and rule_port != port:
                continue
            if pattern == host or (pattern.startswith("*.") and host.endswith(pattern[1:])):
                return True
        return False

    def permits(self, host: str, port: int) -> bool:
        host = host.lower().strip("[]").rstrip(".")
        return not self._match(self.denied, host, port) and self._match(self.allowed, host, port)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


def make_proxy_handler(egress: Egress):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            line, _, rest = head.partition(b"\r\n")
            method, target, version = line.decode("latin-1").split(" ", 2)
            if method.upper() == "CONNECT":
                host, port = _split_hostport(target, 443)
            else:
                url = urlsplit(target)
                if url.scheme != "http" or not url.hostname:
                    raise ValueError(f"not a proxy request: {line[:100]!r}")
                host, port = url.hostname, url.port or 80
                path = url.path or "/"
                first = f"{method} {path}{'?' + url.query if url.query else ''} {version}".encode("latin-1")
            if port is None or not egress.permits(host, port):
                log(f"egress denied: {host}:{port}", quiet=True)
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(host, port), 30)
            if method.upper() == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                upstream_writer.write(first + b"\r\n" + rest)
            await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, OSError) as exc:
            try:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                writer.close()
            except OSError:
                pass
            if not isinstance(exc, asyncio.IncompleteReadError):
                log(f"proxy: {exc}", quiet=True)

    return handle


# --- Slurm broker ------------------------------------------------------------------

# `sbatch` options the broker refuses: each would let Slurm itself, outside
# the sandbox, read or write a path or set the job's environment, or (`wrap`,
# `wait`) bypass the script rule or submit a job the broker cannot record.
SBATCH_REFUSED = {
    "export",
    "export-file",
    "get-user-env",
    "container",
    "container-id",
    "bb",
    "bbf",
    "uid",
    "gid",
    "nodefile",
    "wrap",
    "wait",
}
# `sbatch` options the broker carries out inside the job's sandbox instead.
SBATCH_TRANSLATED = {"output", "error", "input", "parsable", "open-mode"}


def sbatch_options(help_text: str) -> tuple[dict[str, bool], dict[str, str]]:
    """({long name: takes a separate value}, {short letter: long name}) from
    `sbatch --help`."""
    takes: dict[str, bool] = {"wrap": True, "container": True, "container-id": True}
    short: dict[str, str] = {}
    for match in re.finditer(r"^\s+(?:-([A-Za-z]),\s+)?--([A-Za-z][\w-]*)(\[?=)?", help_text, re.M):
        letter, name, value = match.groups()
        takes.setdefault(name, value == "=")
        if letter:
            short[letter] = name
    return takes, short


def parse_sbatch(argv: list[str], takes: dict[str, bool], short: dict[str, str]):
    """Split `sbatch` arguments into ([(long name, value or None, tokens)],
    script or None, script arguments)."""
    options: list[tuple[str, str | None, list[str]]] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--" or not token.startswith("-") or token == "-":
            i += token == "--"
            break
        if token.startswith("--"):
            name, eq, value = token[2:].partition("=")
            name = _canonical(name, takes)
            if not eq and takes.get(name) and i + 1 < len(argv):
                value, tokens, i = argv[i + 1], [token, argv[i + 1]], i + 2
            else:
                tokens, i = [token], i + 1
            options.append((name, value if (eq or len(tokens) == 2) else None, tokens))
        else:
            name = short.get(token[1], token[1])
            if not takes.get(name) and len(token) > 2:
                raise ValueError(f"give short options one at a time: {token!r}")
            if takes.get(name) and len(token) == 2 and i + 1 < len(argv):
                options.append((name, argv[i + 1], [token, argv[i + 1]]))
                i += 2
            else:
                options.append((name, token[2:] or None, [token]))
                i += 1
    rest = argv[i:]
    return options, (rest[0] if rest else None), rest[1:]


def _canonical(name: str, takes: dict[str, bool]) -> str:
    """`name` as getopt_long reads it: itself when known, else the one option
    it abbreviates. ValueError when it abbreviates several and one of them is
    an option the broker refuses or carries out itself."""
    if name in takes:
        return name
    matches = [option for option in takes if option.startswith(name)]
    if len(matches) == 1:
        return matches[0]
    if any(m in SBATCH_REFUSED or m in SBATCH_TRANSLATED for m in matches):
        raise ValueError(f"--{name} is ambiguous; spell the option out")
    return name


def script_directives(text: str) -> list[str]:
    """The `#SBATCH` option tokens at the head of a batch script, as `sbatch`
    reads them: up to the first line that is neither blank nor a comment."""
    tokens: list[str] = []
    for line in text.splitlines()[1:]:
        if line.strip() and not line.lstrip().startswith("#"):
            break
        if line.startswith("#SBATCH"):
            tokens += shlex.split(line[len("#SBATCH") :], comments=True)
    return tokens


_SLURM_PATH_OPTION = re.compile(
    r"^(-[oeiF]|--(output|error|input|export|export-file|get-user-env|container|bbf?|nodefile)\b)"
)


class Broker:
    """Runs Slurm commands on the host for the sandbox: see the module docstring."""

    def __init__(self, policy: dict[str, Any], policy_path: Path, write_roots: list[str]) -> None:
        self.real = {name: shutil.which(name) for name in SLURM_COMMANDS}
        self.write_roots = write_roots
        self.jobs_file = Path(policy_path).parent / "slurm-jobs"  # shared by the policies kept together
        job_policy = json.loads(json.dumps(policy))
        job_policy.setdefault("network", {}).pop("allowUnixSockets", None)
        job_policy["slurm"] = False
        self.job_policy = json.dumps(job_policy, separators=(",", ":"))
        help_text = subprocess.run([self.real["sbatch"], "--help"], capture_output=True, text=True).stdout
        self.takes, self.short = sbatch_options(help_text)

    def own_jobs(self) -> list[str]:
        try:
            return self.jobs_file.read_text(encoding="utf-8").split()
        except FileNotFoundError:
            return []

    def run(self, name: str, argv: list[str], cwd: str) -> tuple[int, str, str]:
        if not os.path.isdir(cwd):
            return (
                1,
                "",
                f"{name}: the working directory {cwd} is private to the sandbox; run it from one the host sees\n",
            )
        try:
            if name == "sbatch":
                return self._sbatch(argv, cwd)
            return self._query(name, argv, cwd)
        except ValueError as exc:
            return 1, "", f"{name}: refused by the sandbox: {exc}\n"

    def _exec(self, argv: list[str], cwd: str, script: str = "") -> tuple[int, str, str]:
        env = {k: v for k, v in os.environ.items() if k != "SBATCH_WAIT"}  # `--wait`, refused, by another name
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, input=script, env=env)
        return result.returncode, result.stdout, result.stderr

    def _query(self, name: str, argv: list[str], cwd: str) -> tuple[int, str, str]:
        real = self.real.get(name)
        if real is None:
            raise ValueError(f"{name} is not installed on the host")
        if name == "sinfo":
            return self._exec([real, *argv], cwd)
        own = set(self.own_jobs())
        if name in ("scontrol", "sacctmgr"):
            words = [a for a in argv if not a.startswith("-")]
            if not words or words[0] not in ("show", "list"):
                raise ValueError(f"only `{name} show ...` is available inside")
            entity, _, attached = (words[1] if len(words) > 1 else "").lower().partition("=")
            # `job`, `jobid`, `step` and the abbreviations scontrol accepts for them
            if name == "scontrol" and re.match(r"(j|s$|st)", entity):
                # `entity=ids` is the whole selector when given, an empty one included; else the next words
                selector = attached if "=" in (words[1] if len(words) > 1 else "") else " ".join(words[2:])
                ids = [i for i in re.split(r"[\s,]+", selector) if i]
                if not ids or any(re.split(r"[_.]", i)[0] not in own for i in ids):
                    raise ValueError("scontrol show job takes only job ids this sandbox submitted")
            return self._exec([real, *argv], cwd)
        if name == "scancel":
            ids = [a for a in argv if not a.startswith("-")]
            flags = [a for a in argv if a.startswith("-")]
            allowed = re.compile(r"^(-[bfQvH]+|--(batch|full|quiet|verbose|hurry)|(-s|--signal=?).*)$")
            if any(not allowed.match(flag) for flag in flags):
                raise ValueError("scancel takes job ids and --signal, --batch, --full, --quiet, --hurry only")
            signal_values = {argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-s", "--signal")}
            ids = [a for a in ids if a not in signal_values]
            if not ids or any(re.split(r"[_.]", job)[0] not in own for job in ids):
                raise ValueError("scancel takes only job ids this sandbox submitted")
            return self._exec([real, *argv], cwd)
        if any(re.match(r"^(-[A-Za-z]*j|--jo)", a) for a in argv):
            raise ValueError(f"{name} already shows only this sandbox's jobs; drop -j/--jobs")
        if name == "squeue":
            code, out, _err = self._exec([real, "--me", "-h", "-o", "%i"], cwd)
            live = {re.split(r"[_.]", line.strip())[0] for line in out.splitlines()} if code == 0 else set()
            own &= live
        if not own:
            return 0, "", ""
        recent = sorted(own, key=int)[-1000:]
        return self._exec([real, *argv, f"--jobs={','.join(recent)}"], cwd)

    def _sbatch(self, argv: list[str], cwd: str) -> tuple[int, str, str]:
        if argv and set(argv) <= {"--version", "-V", "--help", "--usage"}:
            return self._exec([self.real["sbatch"], *argv], cwd)
        options, script, script_args = parse_sbatch(argv, self.takes, self.short)
        if script is None:
            raise ValueError("a batch script file is required (stdin and --wrap are not available)")
        real = os.path.realpath(os.path.join(cwd, script))
        if not any(_under(real, root) for root in self.write_roots) or not os.path.isfile(real):
            raise ValueError(f"the script {script} is not a file inside the sandbox's write grants")
        text = Path(real).read_text(encoding="utf-8", errors="replace")
        if not text.startswith("#!"):
            raise ValueError(f"{script} has no #! line")
        # As the kernel reads a `#!` line: the interpreter, then the rest as one argument.
        interpreter, _, argument = text.splitlines()[0][2:].strip().partition(" ")
        payload = [interpreter, *([argument.strip()] if argument.strip() else []), real, *script_args]
        dir_options, extra, _ = parse_sbatch(script_directives(text), self.takes, self.short)
        if extra is not None:
            raise ValueError(f"unparsed #SBATCH token {extra!r}")
        options = dir_options + options  # the command line's come last, and win
        given = {name: value for name, value, _tokens in options}
        kept: list[str] = []
        io = {"output": None, "error": None, "input": None, "open-mode": None}
        for name, value, tokens in options:
            if name in SBATCH_REFUSED or name.startswith("export"):
                raise ValueError(f"--{name} is not available inside (set variables in the job script)")
            if name in io:
                io[name] = value
            elif name not in SBATCH_TRANSLATED:
                kept += tokens
        if ":" in kept or any(_SLURM_PATH_OPTION.match(t) for t in kept):
            raise ValueError("an option the sandbox cannot carry out was found among the arguments")
        if "job-name" not in given:  # Slurm's default, which a script on stdin would otherwise lose
            kept.append(f"--job-name={os.path.basename(script)}")
        stdout = io["output"] or ("slurm-%A_%a.out" if "array" in given else "slurm-%j.out")
        inner = [
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "job",
            "--stdout",
            stdout,
            "--stderr",
            io["error"] or "",
            "--stdin",
            io["input"] or "/dev/null",
            "--open-mode",
            io["open-mode"] or "truncate",
            "--",
            *payload,
        ]
        wrapper = (
            "#!/bin/bash\n"
            f"exec {shlex.join(inner)} 3<<'AGENT_SANDBOX_POLICY_EOF'\n{self.job_policy}\nAGENT_SANDBOX_POLICY_EOF\n"
        )
        # On stdin, so no file exists that the sandbox could change before Slurm reads it.
        code, out, err = self._exec(
            [self.real["sbatch"], *kept, "--ignore-pbs", "--parsable", "--output=/dev/null", "--error=/dev/null"],
            cwd,
            wrapper,
        )
        job_id = out.strip().split(";")[0]
        if code == 0 and job_id.isdigit():
            with self.jobs_file.open("a", encoding="utf-8") as handle:
                handle.write(job_id + "\n")
            if "parsable" not in given:
                out = f"Submitted batch job {job_id}\n"
        return code, out, err

    def make_handler(self):
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request = json.loads(await reader.readline())
                name = os.path.basename(str(request["name"]))
                argv, cwd = [str(a) for a in request["argv"]], str(request["cwd"])
                if name not in SLURM_COMMANDS:
                    reply = (1, "", f"{name}: not a Slurm command the sandbox provides\n")
                else:
                    reply = await asyncio.to_thread(self.run, name, argv, cwd)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                reply = (1, "", f"slurm broker: {exc}\n")
            writer.write(json.dumps({"rc": reply[0], "stdout": reply[1], "stderr": reply[2]}).encode() + b"\n")
            await writer.drain()
            writer.close()

        return handle


def slurm_client(name: str, argv: list[str]) -> int:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(f"{INSIDE_CTL}/slurm.sock")
    except OSError as exc:
        print(f"{name}: the sandbox's Slurm broker is unavailable ({exc})", file=sys.stderr)
        return 1
    request = {"name": os.path.basename(name), "argv": argv, "cwd": os.getcwd()}
    client.sendall(json.dumps(request).encode() + b"\n")
    reply = json.loads(client.makefile("rb").readline())
    sys.stdout.write(reply["stdout"])
    sys.stderr.write(reply["stderr"])
    return int(reply["rc"])


# --- run, job and the inner stage --------------------------------------------------


class Services:
    """The proxy, broker and socket links, on an event loop in a thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def call(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(30)

    def stop(self) -> None:
        # Connections still open at exit are abandoned, not reported; anything else still is.
        def quiet(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            if not str(context.get("message", "")).startswith("Task was destroyed but it is pending"):
                loop.default_exception_handler(context)

        self.loop.call_soon_threadsafe(self.loop.set_exception_handler, quiet)
        self.loop.call_soon_threadsafe(self.loop.stop)


def _link_sockets(links: list[tuple[str, str]], stop: threading.Event) -> None:
    """Hard-link each private socket to its host path once the sandbox makes it."""
    pending = list(links)
    while pending and not stop.wait(0.02):
        for private, host in list(pending):
            if os.path.exists(private) and stat.S_ISSOCK(os.lstat(private).st_mode):
                try:
                    if os.path.lexists(host):
                        os.unlink(host)  # a stale socket left by a killed launcher
                    os.link(private, host)
                except OSError as exc:
                    log(f"could not link the sandbox's socket {private} to {host}: {exc}")
                pending.remove((private, host))


def launch(policy_path: Path, command: list[str], *, job: dict[str, str] | None = None) -> int:
    _description, netns = capability()
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    network = policy.get("network", {})
    ctl = Path(tempfile.mkdtemp(prefix="agent-sandbox-ctl-"))
    plan: Plan | None = None
    services = Services()
    stop_links = threading.Event()
    child: subprocess.Popen | None = None
    try:
        plan = Plan(policy, job=job is not None, ctl=ctl)
        egress = Egress(network.get("allowedDomains", []), network.get("deniedDomains", []))
        local = bool(network.get("allowLocalBinding"))

        env = {k: v for k, v in os.environ.items() if k not in DROPPED_ENV}
        if netns:
            services.call(asyncio.start_unix_server(make_proxy_handler(egress), str(ctl / "proxy.sock")))
            proxy_url, tcp_ports = f"http://127.0.0.1:{NETNS_PROXY_PORT}", None
        else:

            async def serve_tcp():
                return await asyncio.start_server(make_proxy_handler(egress), "127.0.0.1", 0)

            port = services.call(serve_tcp()).sockets[0].getsockname()[1]
            proxy_url, tcp_ports = f"http://127.0.0.1:{port}", None if local else [port]
            if local:
                log("WARNING: allowLocalBinding without network namespaces leaves every TCP connection open")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = proxy_url
        env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        env["SANDBOX_RUNTIME"] = "1"
        if not any(_under(os.path.realpath(env.get("TMPDIR") or "/tmp"), root) for root in plan.write):
            env["TMPDIR"] = "/tmp"

        # Every Slurm command found on PATH is covered: by the broker's client
        # when the policy asks for Slurm (outside a job), otherwise by a stub
        # that fails at once (with munge hidden, the real one would hang).
        brokered = bool(policy.get("slurm")) and job is None and shutil.which("sbatch") is not None
        if brokered:
            write_roots = [p for e in policy.get("filesystem", {}).get("allowWrite", []) for p in _entry_paths(e)]
            broker = Broker(policy, policy_path, write_roots)
            services.call(asyncio.start_unix_server(broker.make_handler(), str(ctl / "slurm.sock")))
        client = shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), "slurm-client"])
        (ctl / "slurm-client").write_text(f'#!/bin/sh\nexec {client} "$0" "$@"\n', encoding="utf-8")
        reason = "inside a Slurm job" if job is not None else "here: submit work with sbatch"
        (ctl / "slurm-stub").write_text(
            f'#!/bin/sh\necho "${{0##*/}}: not available inside the sandbox ({reason})" >&2\nexit 1\n', encoding="utf-8"
        )
        for name in (*SLURM_COMMANDS, *SLURM_UNBROKERED):
            found = shutil.which(name)
            shim = "slurm-client" if brokered and name in SLURM_COMMANDS else "slurm-stub"
            if found:  # every spelling of the command resolves to its real path
                plan.binds += ["--ro-bind", str(ctl / shim), os.path.realpath(found)]
        for shim in ("slurm-client", "slurm-stub"):
            (ctl / shim).chmod(0o555)

        inner = {
            "read": ["/"],
            "write": plan.write,
            "sockdirs": plan.sockdirs,
            "tcp_ports": tcp_ports,
            # A local server's own ports (`localPorts`): where the port rule is the boundary, one port each.
            "local_ports": [int(p) for p in policy.get("localPorts", [])],
            "relay": str(Path(INSIDE_CTL) / "proxy.sock") if netns else None,
            "job": job,
        }
        argv = [
            shutil.which("bwrap") or "bwrap",
            "--unshare-user",
            "--unshare-ipc",
            "--die-with-parent",
            *(["--unshare-net"] if netns else []),
            *plan.binds,
            "--chdir",
            os.getcwd(),
            "--",
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "_inner",
            json.dumps(inner),
            "--",
            *command,
        ]
        threading.Thread(target=_link_sockets, args=(plan.links, stop_links), daemon=True).start()
        started: list[int] = []

        def on_signal(sig: int, _frame: Any) -> None:
            if started:
                _forward(started[0], sig)
            elif sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                raise SystemExit(128 + sig)  # before bwrap exists: stop setting up

        for number in FORWARDED:
            signal.signal(number, on_signal)
        # bwrap must start with the signals ignored, which only an exec can pass on.
        ignore = f'trap "" {" ".join(sig.name[3:] for sig in FORWARDED)}; exec "$0" "$@"'
        child = subprocess.Popen(["/bin/sh", "-c", ignore, *argv], env=env)
        started.append(child.pid)
        code = child.wait()
        return 128 - code if code < 0 else code
    finally:
        stop_links.set()
        if child is not None and child.poll() is None:
            child.kill()
        services.stop()
        for private, host in plan.links if plan else ():
            try:
                if os.path.lexists(host) and os.lstat(host).st_ino == os.lstat(private).st_ino:
                    os.unlink(host)
            except OSError:
                pass
            shutil.rmtree(os.path.dirname(private), ignore_errors=True)
        shutil.rmtree(ctl, ignore_errors=True)


def _forward(bwrap_pid: int, sig: int) -> None:
    """Send `sig` to the sandboxed process: bwrap's child, which it execs
    the command as (there is no pid namespace). Before that child exists, a
    terminating signal ends bwrap instead, so a cancellation is never lost."""
    try:
        children = Path(f"/proc/{bwrap_pid}/task/{bwrap_pid}/children").read_text().split()
        for pid in children:
            os.kill(int(pid), sig)
        if not children and sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            os.kill(bwrap_pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass


def _relay(socket_path: str) -> None:
    """Inside a network namespace: forward the sandbox's loopback proxy port
    to the host proxy's Unix socket. Dies with its parent."""
    _libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_unix_connection(socket_path)
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))

    async def main() -> None:
        server = await asyncio.start_server(handle, "127.0.0.1", NETNS_PROXY_PORT)
        await server.serve_forever()

    asyncio.run(main())


def _expand_slurm_pattern(pattern: str) -> str:
    """Slurm's `%` file-name patterns that a job's environment can answer."""
    values = {
        "%": "%",
        "j": os.environ.get("SLURM_JOB_ID", ""),
        "x": os.environ.get("SLURM_JOB_NAME", ""),
        "A": os.environ.get("SLURM_ARRAY_JOB_ID", os.environ.get("SLURM_JOB_ID", "")),
        "a": os.environ.get("SLURM_ARRAY_TASK_ID", ""),
        "N": os.uname().nodename,
        "u": os.environ.get("USER", ""),
    }
    return re.sub(r"%([%jxAaNu])", lambda m: values[m.group(1)], pattern)


def inner(config: dict[str, Any], command: list[str]) -> int:
    """Inside bwrap: apply seccomp and Landlock, start the relay, then exec."""
    for number in FORWARDED:
        signal.signal(number, signal.SIG_DFL)
    apply_seccomp()
    apply_landlock(config["read"], config["write"], config["sockdirs"], config["tcp_ports"], config["local_ports"])
    if config["relay"]:
        if os.fork() == 0:
            _relay(config["relay"])
            os._exit(0)
        time.sleep(0.1)
    job = config["job"]
    if job is not None:  # Slurm's own files are /dev/null; these opens are the sandbox's
        mode = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if job["open_mode"] == "append" else os.O_TRUNC)
        out = os.open(_expand_slurm_pattern(job["stdout"]), mode, 0o644)
        err = os.open(_expand_slurm_pattern(job["stderr"]), mode, 0o644) if job["stderr"] else out
        stdin = os.open(_expand_slurm_pattern(job["stdin"]), os.O_RDONLY)
        for fd, target in ((stdin, 0), (out, 1), (err, 2)):
            os.dup2(fd, target)
    os.execvp(command[0], command)
    return 127


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    mode, rest = argv[0], argv[1:]
    try:
        if mode == "check":
            print(capability()[0])
            return 0
        if mode == "slurm-client":
            return slurm_client(rest[0], rest[1:])
        if mode == "_inner":
            return inner(json.loads(rest[0]), rest[2:])
        if mode == "run" and len(rest) >= 3 and rest[0] in ("-s", "--settings"):
            command = rest[3:] if rest[2] == "--" else rest[2:]
            if command:
                return launch(Path(rest[1]), command)
        if mode == "job":
            names = ("--stdout", "--stderr", "--stdin", "--open-mode")
            values = {name: rest[rest.index(name) + 1] for name in names}
            command = rest[rest.index("--") + 1 :]
            job = {
                "stdout": values["--stdout"],
                "stderr": values["--stderr"],
                "stdin": values["--stdin"],
                "open_mode": values["--open-mode"],
            }
            return launch(Path("/dev/fd/3"), command, job=job)
    except SetupError as exc:
        log(str(exc))
        return SETUP_FAILED
    except (OSError, ValueError, KeyError) as exc:
        log(f"could not set up the sandbox: {exc}")
        return SETUP_FAILED
    print("usage: sandbox_linux.py run -s POLICY [--] COMMAND... | check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
