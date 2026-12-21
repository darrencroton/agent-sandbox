# agent-sandbox

Run an AI coding agent (Claude Code, Codex, OpenCode) or any other command inside an operating-system sandbox, so it can work without asking you to approve each action. The sandbox, not the agent, sets the limits: the agent can read your files but write only in the folder you choose and its own state, cannot read your credentials (other than its API keys and those you pass in), and can reach only the network domains you allow. Everything it starts — shells, scripts, subagents, Slurm jobs — is inside the same boundary.

It is a guard against mistakes and unauthorised actions reaching outside the work, not a defence against an agent deliberately working around it.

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

- **Write:** the workspace and everything beneath it; the agents' own state (`~/.claude`, `~/.claude.json`, `~/.codex`, OpenCode's data); a private `/tmp`; a private cache per workspace; on macOS, the workspace's tmux socket folder (`/tmp/asb` and the first six characters of the state folder's id). Nothing else, unless you add `writable` paths.
- **Read:** everything except credentials: `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh`, `~/.pypirc`. Environment variables that look like credentials (`*TOKEN*`, `*SECRET*`, `*_KEY`, `AWS_*`, ...) are withheld, except the agents' own API keys and those in `pass_env`.
- **Kept read-only,** so the agent cannot use them to run code outside the sandbox later:
  - the agents' configuration, instructions, skills, hooks, plugins and installed code, including wherever a link inside them points;
  - for every git repository in the workspace (a folder holding `.git`, to three folders deep) or containing it, and each of its submodules: its hooks (including a `core.hooksPath` folder and scripts a hook links to) and the config git reads (including includes; found with git, so git must be on `PATH`). A linked worktree, such as a campaign's node, is left as it is, so git can remove it: it shares its repository's hooks and config, except a relative `core.hooksPath` (husky's, say), which names the worktree's own copy;
  - the agents' project settings (`.claude/`, `.mcp.json`, `.codex/`, `.opencode/`, `opencode.json`) at the workspace's root and each repository's root.

  A write grant that would reach this tool, an agent's command, the Python that runs them, the configuration file or this tool's own state is refused.
- **Network:** HTTP(S) to the allowed domains only — each detected agent's API plus your `domains` — through a proxy outside the sandbox. No other TCP (but see [Limits](#limits) for Linux without network namespaces), no UDP (so no DNS), no raw sockets. On Linux, requests the proxy refuses are logged to `denied.log` in the state folder, not shown; on macOS they are refused without a log.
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
- `writable`: more writable paths. One that covers protected configuration unprotects it, for a session in which the agent should edit its own skills or settings; one inside it is writable while the rest stays protected, such as the project-manager toolkit's `ledger` folder in its checkout.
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

## Using it with other tools

Inside, `SANDBOX_RUNTIME=1` is set. Run a tool that has its own sandbox with that sandbox off: sandboxes do not nest, and the outer one confines it. Orchestration that launches further agents (subagents, delegates, tmux sessions) works, and they are inside too. tmux servers started inside are private, and cannot reach yours: on Linux they live in the session's private `/tmp`; on macOS in the workspace's own socket folder, the one place the policy lets a sandboxed process use Unix sockets, so a later session in the same workspace reaches them too. The workspace's sessions share their servers, so what one session's configuration grants, a session with a narrower one can reach through them. To watch them on macOS, attach from an `agent-sandbox` shell in that workspace, not from a shell outside: a session can run a command in the client attached to it, and a client outside is unsandboxed.

To run a long-lived orchestrator, such as a campaign or plan of the project-manager toolkit with no sandbox in its brief, start `agent-sandbox` with no command and run the orchestrator in that shell; restart it there too, so the sessions it started stay reachable. They belong to this sandbox: once it ends they lose their network (on Linux they cannot be reached either; on macOS a later session in the workspace can still reach them, without network), so end them first. On a remote host, run `agent-sandbox` inside tmux so a lost connection does not end it. Put every folder it writes (the repository, its worktrees, the campaign's records and results, and the toolkit's `ledger` folder unless `PM_LEDGER_DIR` moves it) in the workspace or `writable`, and the model hosts of any other harness in `domains`. Git cannot write a repository's config inside, so a setting it needs there, such as the `extensions.worktreeConfig` a sparse checkout needs, is made once outside.

## Limits

- **Protection is set when a session starts.** A repository, submodule, worktree or project settings file the agent creates during a session is not protected, nor is a bare repository; repositories are found to three folders deep.
- **Inside, git cannot write what is protected:** `git config` on a repository, or a first `git sparse-checkout` (which writes `extensions.worktreeConfig`), fails.
- **Linux without network namespaces:** Landlock confines TCP by port, not address, so the proxy's port and, when OpenCode is available, the eight ports set aside for its servers are open to any host and can be listened on. With network namespaces (detected automatically) the proxy is the only way out. Either way, socket files outside the hidden locations can be connected to. Ask your administrators whether network namespaces can be enabled.
- On Linux, `/tmp` inside is memory-backed and discarded at exit; on macOS the session's temp directory is kept with its state.
- On Linux, protected paths that do not exist yet are created empty first (`{}` for JSON), so the agent cannot create them with content: for example `~/.claude/agents/` or a project's `.claude/`.

Each workspace's session policies, denied-connection log (Linux), cache, macOS temp directory and Slurm job list are in `~/.local/state/agent-sandbox/<id>/`.

## Tests

```sh
python3 -m unittest discover -s tests
```

The boundary tests run for real where the host can sandbox: on Linux where `agent-sandbox check` succeeds, on macOS where `srt` is installed; elsewhere they are skipped. It has been used with Claude Code, Codex and OpenCode on a Linux HPC login node (a RHEL 9 kernel with Landlock ABI 6 backported, bubblewrap, Slurm, no network namespaces), and with Claude Code and Codex on macOS.
