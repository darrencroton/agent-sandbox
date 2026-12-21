# agent-sandbox

Run an AI coding agent (Claude Code, Codex, OpenCode) or any other command inside an operating-system sandbox, so the agent can work without asking you to approve each action. The sandbox, not the agent, decides what it can touch: it can read your files but write only inside one folder you choose, it cannot read your credentials, and it can reach only the network domains you allow. Everything the agent starts — shells, scripts, subagents, Slurm jobs — is inside the same boundary.

```sh
cd ~/projects/my-analysis
agent-sandbox claude              # or: codex, opencode, or any command; no command starts your shell
```

No root, no daemon, no container image: a single command, standard-library Python (3.9 or newer). On Linux it uses bubblewrap, Landlock and seccomp; on macOS it uses [`srt`](https://github.com/anthropic-experimental/sandbox-runtime).

## Install

```sh
git clone <this repository> ~/agent-sandbox
ln -s ~/agent-sandbox/agent-sandbox ~/.local/bin/agent-sandbox
agent-sandbox check               # says whether this machine can sandbox, and why not
```

- **Linux:** `bwrap` (bubblewrap) on `PATH`, unprivileged user namespaces, and a kernel with Landlock ABI 6 (Linux 6.12, or a distribution kernel that backports it, as recent RHEL 9 kernels do).
- **macOS:** `npm install -g @anthropic-ai/sandbox-runtime`.

## What the agent can and cannot do

As enforced on Linux; on macOS, `srt` enforces the same policy for files and network.

| | Inside the sandbox |
|---|---|
| **Write** | The workspace and everything beneath it; the agents' own state (`~/.claude`, `~/.codex`, OpenCode's data); a private `/tmp`; a private cache per workspace. Nothing else. |
| **Kept read-only** | The agents' configuration, instructions, skills, hooks, plugins and installed code (including wherever a link inside them points); in every git repository in the workspace, its hooks (including a `core.hooksPath` folder) and every config file git reads there (including includes); at the workspace's and each repository's root, the agents' project settings (`.claude/`, `.mcp.json`, `.codex/`, `.opencode/`, `opencode.json`). A write grant that would reach this tool, an agent's command, the Python that runs them or the configuration file is refused. |
| **Read** | Everything else, except hidden credentials: `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh`, `~/.pypirc`. Environment variables that look like credentials (`*TOKEN*`, `*SECRET*`, `*_KEY`, `AWS_*`, ...) are withheld, except the agents' own API keys and those in `pass_env`. |
| **Network** | HTTP(S) to the allowed domains only, through a proxy outside the sandbox: each detected agent's API, plus your `domains`. No other TCP, no UDP (so no DNS), no raw sockets. Denied connections are logged to a file, not shown. |
| **Processes** | It cannot signal or inspect your other processes, reach your tmux servers, SSH agent, the desktop or system bus, or Docker, or inject input into your terminal. |
| **Slurm** (Linux, `--slurm`) | `sbatch`, `squeue`, `sacct`, `scancel`, `scontrol show`, `sinfo` and `sacctmgr show` work, for its own jobs only. Each job runs inside the same sandbox on its compute node. The script must be in the workspace, `srun`/`salloc` are unavailable, and options that would act outside the sandbox (`--export`, `--wrap`, `--uid`, ...) are refused with a reason. |

The workspace is the `-w` folder, else `workspace` from the configuration, else the current directory. It cannot be your home directory or above it. The session starts in the current directory when that is inside the workspace, otherwise in the workspace.

A known agent started by `agent-sandbox` gets its own approval prompts and sandbox turned off: `--permission-mode bypassPermissions` for Claude Code, `--dangerously-bypass-approvals-and-sandbox` for Codex, `--auto` for OpenCode. `--ask` keeps them on.

However it is started inside (by you, a shell or a toolkit), Codex runs without its shared background server (`--no-daemon`) and with the workspace's projects trusted for the session, because it cannot save that decision; OpenCode (its interface, `run`, `models` and its other client commands, each with a fresh server of its own) runs with a private server inside, never the shared one outside: on Linux without network namespaces, `opencode serve` on one of eight ports set aside for the session (with a fresh password, since a login node's loopback is shared), stopped when OpenCode exits; elsewhere its own `--standalone` server. A command meant for a server already running (`reload`, `machine`, or `api` watching a session's events) needs `--server` with that server's address. Read-only wrappers first on `PATH` add these. If your shell's startup files put another folder first, add this as their last line so a shell inside finds the wrappers:

```sh
[ -n "$AGENT_SANDBOX_BIN" ] && PATH="$AGENT_SANDBOX_BIN:$PATH"
```

## Configuration

Optional, in `~/.config/agent-sandbox/config.json`:

```json
{
  "workspace": "~/projects",
  "domains": ["github.com", "pypi.org", "files.pythonhosted.org"],
  "writable": ["~/.claude/skills"],
  "hidden": ["~/private"],
  "readable": [],
  "pass_env": ["HF_TOKEN"],
  "agents": ["claude", "codex"],
  "slurm": false,
  "local_binding": false
}
```

- `domains`: extra allowed hosts. `example.com` is that host; `*.example.com` its subdomains; `host:port` one port.
- `writable`: extra writable paths. One that covers protected configuration unprotects it, for a session in which the agent should edit its own skills or settings.
- `hidden` / `readable`: hide more paths, or un-hide one of the defaults.
- `pass_env`: credential-like environment variables to pass in.
- `agents`: whose domains and state to include (default: each of `claude`, `codex`, `opencode` found on `PATH`).
- `local_binding`: let the agent use any local TCP. On Linux, OpenCode does not need it (it has its own network or the set-aside ports). On Linux without network namespaces it opens every TCP destination, past the domain allowlist. On macOS OpenCode needs it, and it also reaches services listening on the computer, so OpenCode is refused there until you set it to `true`.

`--print-policy` shows the policy a session would get, without running anything.

## Using it with other tools

Inside, `SANDBOX_RUNTIME=1` is set. A tool that has its own sandbox should be run with that sandbox off, because sandboxes do not nest; the outer one confines it. Orchestration that launches further agents (subagents, delegates, tmux sessions) works, and they are inside too. On Linux, tmux servers started inside are private to the session; on macOS the policy allows no Unix sockets, so tmux does not start inside.

## Limits

- **What the agent writes is untrusted outside the sandbox.** A script, Makefile or virtual environment it leaves in the workspace runs with your full rights if you run it later. Repositories and project settings that exist when a session starts are protected (to three folders deep); a repository the agent creates, or one it renames and replaces, is not, nor is a project settings file (`.mcp.json`, `opencode.json`) it creates where none existed.
- **Agent state is writable.** Transcripts and memory are read as context by later sessions, including unsandboxed ones. New top-level files in `~/.claude` are writable; keep hook and status-line scripts in `~/.claude/hooks`, or outside the agent's home.
- **Credentials the agent needs are readable.** An allowed domain that accepts uploads is a way to send data out, so allow only what the work needs.
- **Linux without network namespaces:** Landlock confines TCP by port, not address, so the proxy's port number and, when OpenCode is available, the eight set aside for its servers (random per session) are also open to any host, and can be listened on, and socket files outside the hidden locations can be connected to, such as a service's socket in the workspace. With network namespaces (detected automatically), the sandbox has its own network and the proxy is its only way out over the network; socket files remain as above. Ask your administrators whether network namespaces can be enabled.
- Claude Code asks you to trust the folder each session, because `~/.claude.json` (which can define commands it runs) is read-only.
- On Linux, `/tmp` inside is memory-backed and discarded at exit; put large files in the workspace. On macOS the session's temp directory is kept with its state.
- On Linux, protected entries that do not exist yet are created empty first (`{}` for JSON, folders empty), so the agent cannot create them with content: for example `~/.claude/agents/` or a project's `.claude/`.

Each workspace's session policies, denied-connection log, cache, macOS temp directory and Slurm job list are kept in `~/.local/state/agent-sandbox/<id>/`.

## Tests

```sh
python3 -m unittest discover -s tests
```

The boundary test runs for real where `agent-sandbox check` succeeds. Tested on an AlmaLinux 9 HPC login node (kernel 5.14 with Landlock ABI 6, bubblewrap 0.6.3, Slurm 25.11, no network namespaces) with Claude Code, Codex and OpenCode. The macOS path uses `srt` with the same policy, but this repository has not been tested on macOS.
