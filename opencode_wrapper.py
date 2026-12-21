#!/usr/bin/env python3
"""agent-sandbox's `opencode` inside the sandbox: OpenCode with a private server.

    opencode_wrapper.py REAL_OPENCODE [ARGS...]

OpenCode's interface, `run` and its other client commands (SERVER_COMMANDS)
talk to a server over local TCP. Where the
sandbox confines TCP by port (Linux without network namespaces), agent-sandbox
sets aside a few ports (AGENT_SANDBOX_OPENCODE_PORTS) that may be bound and
connected to. This starts `opencode serve` on a free one with a fresh
password, points OpenCode at it (`--server`), and stops it when OpenCode
exits (it is `serve --stdio`, which ends when its stdin closes); `--standalone` asks for the same thing. `serve` on port 0 or no port
gets a set-aside port. Without set-aside ports, OpenCode starts its own
private server (`--standalone`). It never uses the shared background server,
which runs outside the sandbox. Any other command, or `--server`, passes through.
"""

from __future__ import annotations

import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

READY_SECONDS = 30
# Subcommands that talk to a server (they take `--server`); the interface does too.
SERVER_COMMANDS = ("run", "mini", "models", "session", "stats", "auth", "machine", "reload", "api")


def _free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _serve_port(args: list[str], ports: list[int]) -> list[str]:
    """`serve` with a set-aside port in place of port 0 or none."""
    given = [i for i, a in enumerate(args) if a == "--port" or a.startswith("--port=")]
    value = (
        (args[given[0]].partition("=")[2] or (args[given[0] + 1] if given[0] + 1 < len(args) else "")) if given else "0"
    )
    if value != "0":
        return args
    port = next((p for p in ports if _free(p)), None)
    if port is None:
        return args
    if given:
        i = given[0]
        args = args[:i] + args[i + (1 if "=" in args[i] else 2) :]
    return [*args, "--port", str(port)]


def _start(real: str, port: int, env: dict[str, str], log) -> subprocess.Popen | None:
    """`opencode serve --stdio` on `port`, once it reports that address: its
    readiness and its own listener, not another's. It exits when its stdin,
    held by this process, closes, however this process ends."""
    server = subprocess.Popen(
        [real, "serve", "--stdio", "--hostname", "127.0.0.1", "--port", str(port)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=log,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # the terminal's ^C is the client's
    )
    deadline = time.monotonic() + READY_SECONDS
    while time.monotonic() < deadline and server.poll() is None:
        log.seek(0)
        if f'"http://127.0.0.1:{port}"' in log.read().decode(errors="replace"):
            return server
        time.sleep(0.1)
    server.kill()
    server.wait()
    return None


def main(real: str, args: list[str]) -> int:
    ports = [int(p) for p in os.environ.get("AGENT_SANDBOX_OPENCODE_PORTS", "").split(",") if p]
    if args[:1] == ["serve"] and ports:
        os.execv(real, [real, *_serve_port(args, ports)])
    if any(a == "--server" or a.startswith("--server=") for a in args):
        os.execv(real, [real, *args])
    if args[:1] and args[0] in SERVER_COMMANDS:
        at = 1
    elif not args or args[0].startswith("-") or os.path.isdir(args[0]):
        at = 0  # the interface
    else:  # another subcommand, as given
        os.execv(real, [real, *args])
    args = [a for a in args if a != "--standalone"]
    if not ports:
        os.execv(real, [real, *args[:at], "--standalone", *args[at:]])

    password = secrets.token_urlsafe(24)
    env = dict(os.environ, OPENCODE_PASSWORD=password, OPENCODE_SERVER_PASSWORD=password)
    with tempfile.TemporaryFile() as log:
        server = None
        for port in ports:
            log.truncate(0)
            server = _start(real, port, env, log) if _free(port) else None
            if server:
                break
        if not server:
            print("opencode: no OpenCode server could start on the ports agent-sandbox set aside", file=sys.stderr)
            return 1
        try:
            client = subprocess.Popen([real, *args[:at], "--server", f"http://127.0.0.1:{port}", *args[at:]], env=env)
            signal.signal(signal.SIGINT, signal.SIG_IGN)  # the client has it from the terminal
            for number in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, lambda sig, _frame: client.send_signal(sig))
            code = client.wait()
            return 128 - code if code < 0 else code
        finally:
            server.stdin.close()
            try:
                server.wait(5)
            except subprocess.TimeoutExpired:
                server.kill()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
