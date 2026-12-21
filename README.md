# agent-sandbox

Run an AI coding agent (Claude Code, Codex, OpenCode) or any other command inside an operating-system sandbox, so it can work without asking you to approve each action. The sandbox, not the agent, sets the limits: the agent can read your files but write only in the folder you choose and its own state, cannot read your credentials (other than its API keys and those you pass in), and can reach only the network domains you allow. Everything it starts — shells, scripts, subagents, Slurm jobs — is inside the same boundary.

No root, daemon or container image: one command and standard-library Python 3.9 or newer. On Linux it uses bubblewrap, Landlock and seccomp; on macOS, [`srt`](https://github.com/anthropic-experimental/sandbox-runtime).

## Install

```sh
git clone <this repository> ~/agent-sandbox
ln -s ~/agent-sandbox/agent-sandbox ~/.local/bin/agent-sandbox
agent-sandbox check               # can this machine sandbox? if not, why not
```

- **Linux:** `bwrap` (bubblewrap) on `PATH`, unprivileged user namespaces, and Landlock ABI 6 (Linux 6.12, or a distribution kernel that backports it, as recent RHEL 9 kernels do).
- **macOS:** `npm install -g @anthropic-ai/sandbox-runtime`.

## Use

```sh
cd ~/projects/my-analysis
agent-sandbox claude              # or codex, opencode, any command; with none, your shell
```

| Option | Effect |
|---|---|
| `-w DIR` | The workspace: the folder the agent may write. Default: `workspace` from the configuration, else the current directory. It cannot be your home directory or above it. |
| `--ask` | Keep the agent's own approval prompts. |
| `--slurm` | Let the agent submit and manage its own Slurm jobs (Linux). |
| `--print-policy` | Print the policy the session would get, and exit. |
| `-c FILE` | Another configuration file. |

The session starts in the current directory when that is inside the workspace, otherwise in the workspace. A known agent starts with its own approvals and sandbox off, because the sandbox is the boundary: `--permission-mode bypassPermissions` for Claude Code, `--dangerously-bypass-approvals-and-sandbox` for Codex, `--auto` for OpenCode.

## What the agent can and cannot do

As enforced on Linux; on macOS, `srt` enforces the same policy for files and network.

- **Write:** the workspace and everything beneath it; the agents' own state (`~/.claude`, `~/.codex`, OpenCode's data); a private `/tmp`; a private cache per workspace. Nothing else, unless you add `writable` paths.
- **Read:** everything except credentials: `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh`, `~/.pypirc`. Environment variables that look like credentials (`*TOKEN*`, `*SECRET*`, `*_KEY`, `AWS_*`, ...) are withheld, except the agents' own API keys and those in `pass_env`.
- **Kept read-only,** so the agent cannot use them to run code outside the sandbox later:
  - the agents' configuration, instructions, skills, hooks, plugins and installed code, including wherever a link inside them points;
  - for every git repository in the workspace (a folder holding `.git`, to three folders deep) or containing it, and each of its submodules and linked worktrees: its hooks (including a `core.hooksPath` folder and scripts a hook links to), the config git reads (including includes), and where its git directory points (found with git, so git must be on `PATH`);
  - the agents' project settings (`.claude/`, `.mcp.json`, `.codex/`, `.opencode/`, `opencode.json`) at the workspace's root and each repository's root.

  A write grant that would reach this tool, an agent's command, the Python that runs them, the configuration file or this tool's own state is refused.
- **Network:** HTTP(S) to the allowed domains only — each detected agent's API plus your `domains` — through a proxy outside the sandbox. No other TCP (but see [Limits](#limits) for Linux without network namespaces), no UDP (so no DNS), no raw sockets. Requests the proxy refuses are logged to `denied.log` in the state folder, not shown.
- **Processes:** it cannot signal or trace your other processes, reach your tmux servers, SSH agent, desktop or system bus, or Docker, or inject input into your terminal.
- **Slurm** (Linux, `--slurm`): `sbatch`, `squeue`, `sacct`, `scancel`, `scontrol show`, `sinfo` and `sacctmgr show` work, acting only on jobs submitted from this workspace, and each job runs inside the same sandbox on its compute node. The script must be in a writable folder, `srun` and `salloc` are unavailable, and options that would act outside the sandbox (`--export`, `--wrap`, `--uid`, ...) are refused with a reason.

## Configuration

Optional, in `~/.config/agent-sandbox/config.json`:

```json
{
  "workspace": "~/projects",
  "domains": ["github.com", "pypi.org", "files.pythonhosted.org"],
  "writable": ["~/scratch"],
  "hidden": ["~/private"],
  "readable": [],
  "pass_env": ["HF_TOKEN"],
  "agents": ["claude", "codex"],
  "slurm": false,
  "local_binding": false
}
```

- `domains`: more allowed hosts. `example.com` is that host, `*.example.com` its subdomains, `host:port` one port.
- `writable`: more writable paths. One that covers protected configuration unprotects it, for a session in which the agent should edit its own skills or settings.
- `hidden` / `readable`: hide more paths, or un-hide one of the defaults.
- `pass_env`: credential-like environment variables to pass in.
- `agents`: whose domains and state to include (default: each of `claude`, `codex`, `opencode` found on `PATH`).
- `slurm`: as `--slurm`, for every session.
- `local_binding`: allow any local TCP. OpenCode does not need it on Linux, where it has its own network or ports set aside; there, without network namespaces, it would open every TCP destination, past the domain allowlist. On macOS OpenCode needs it, and it also lets the agent reach services listening on your computer, so OpenCode is refused there until you set `local_binding`, and needs `true` to work.

## Agents inside

However they are started inside — by you, a shell or a toolkit — read-only wrappers first on `PATH` run Codex and OpenCode the way the sandbox needs:

- **Codex** runs without its shared background server (`--no-daemon`), with the workspace's projects trusted for the session, a decision it cannot save inside.
- **OpenCode** never uses its shared server, which runs outside. Its interface, `run`, `models` and its other client commands each get a private server: on Linux without network namespaces, `opencode serve` on one of eight ports set aside for the session, with a fresh password (a login node's loopback is shared), stopped when OpenCode exits; elsewhere, its own `--standalone` server. A command given `--server` uses that server instead; one meant for a server already running (`reload`, `machine`, or `api` watching a session's events) needs it.

If your shell's startup files put another folder first on `PATH`, end them with this line, so a shell inside still finds the wrappers:

```sh
[ -n "$AGENT_SANDBOX_BIN" ] && PATH="$AGENT_SANDBOX_BIN:$PATH"
```

Claude Code asks you to trust the folder each session, because `~/.claude.json` (which can define commands it runs) is read-only.

## Using it with other tools

Inside, `SANDBOX_RUNTIME=1` is set. Run a tool that has its own sandbox with that sandbox off: sandboxes do not nest, and the outer one confines it. Orchestration that launches further agents (subagents, delegates, tmux sessions) works, and they are inside too. On Linux, tmux servers started inside are private to the session; on macOS the policy allows no Unix sockets, so tmux does not start inside.

## Limits

- **What the agent writes is untrusted outside the sandbox.** A script, Makefile or virtual environment it leaves in the workspace runs with your full rights if you run it later, as does anything a protected hook runs from the workspace (such as the `pre-commit` framework's `.pre-commit-config.yaml`).
- **Only what exists when a session starts is protected.** The agent can create a repository anywhere in the workspace, even inside an existing one, and git run in that folder later uses its hooks and config. A repository it renames and replaces, a submodule or worktree it adds or initialises, a bare repository, or a project settings file (`.mcp.json`, `opencode.json`) it creates where none existed is not protected either.
- **A protected path that is itself a symbolic link** (such as `~/.claude/settings.json` linked from a dotfiles folder) keeps its target read-only, but the agent can replace the link with a file of its own, which tools outside the sandbox then read. Keep such configuration as real files, or check the links after a session.
- **Agent state is writable.** Transcripts and memory are read as context by later sessions, including unsandboxed ones. New top-level files in `~/.claude` are writable: keep hook and status-line scripts in `~/.claude/hooks`, or outside the agent's home.
- **Credentials the agent needs are readable.** An allowed domain that accepts uploads is a way to send data out, so allow only what the work needs.
- **Linux without network namespaces:** Landlock confines TCP by port, not address, so the proxy's port and, when OpenCode is available, the eight set aside for its servers (random per session) are open to any host and can be listened on; and socket files outside the hidden locations can be connected to, such as a service's socket in the workspace. With network namespaces (detected automatically), the sandbox has its own network and the proxy is its only way out; socket files remain as above. Ask your administrators whether network namespaces can be enabled.
- On Linux, `/tmp` inside is memory-backed and discarded at exit, so put large files in the workspace. On macOS the session's temp directory is kept with its state.
- On Linux, protected paths that do not exist yet are created empty first (`{}` for JSON, folders empty), so the agent cannot create them with content: for example `~/.claude/agents/`, a project's `.claude/`, or a git directory's `commondir`, naming the directory itself. Git then ignores that repository's `core.worktree` and `core.bare`, which matters only when it is reached with `--git-dir`, and `git count-objects -v` reports some of its files as garbage.

Each workspace's session policies, denied-connection log, cache, macOS temp directory and Slurm job list are in `~/.local/state/agent-sandbox/<id>/`.

## Tests

```sh
python3 -m unittest discover -s tests
```

The boundary test runs for real where `agent-sandbox check` succeeds. Tested on an AlmaLinux 9 HPC login node (kernel 5.14 with Landlock ABI 6, bubblewrap 0.6.3, Slurm 25.11, no network namespaces) with Claude Code, Codex and OpenCode. The macOS path uses `srt` with the same policy but has not been tested on macOS.
