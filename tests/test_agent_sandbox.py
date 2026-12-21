"""The front end, `agent-sandbox`: the policy it builds and the command it runs."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPT = Path(__file__).resolve().parents[1] / "agent-sandbox"
sys.path.insert(0, str(_SCRIPT.parent))  # sandbox_linux, as the front end imports it
_loader = importlib.machinery.SourceFileLoader("agent_sandbox", str(_SCRIPT))
_spec = importlib.util.spec_from_loader("agent_sandbox", _loader)
asb = importlib.util.module_from_spec(_spec)
_loader.exec_module(asb)


GIT_ID = {
    **os.environ,
    "GIT_AUTHOR_NAME": "a",
    "GIT_AUTHOR_EMAIL": "a@b",
    "GIT_COMMITTER_NAME": "a",
    "GIT_COMMITTER_EMAIL": "a@b",
}


class FakeHome(unittest.TestCase):
    """A home with an agent's configuration, a skills folder of links into a
    checkout, and a workspace holding a git repository."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.checkout = self.root / "checkout" / "skills" / "review"
        self.checkout.mkdir(parents=True)
        (self.home / ".claude" / "skills").mkdir(parents=True)
        (self.home / ".claude" / "skills" / "review").symlink_to(self.checkout)
        (self.home / ".claude" / "settings.json").write_text("{}")
        self.workspace = self.home / "work"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace / "repo")], check=True)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def policy(self, config: dict | None = None) -> dict:
        policy, self.create = asb.build_policy(config or {}, self.workspace, ["claude"], slurm=False, private=[])
        literal = lambda entries: [e["path"] if isinstance(e, dict) else e for e in entries]  # noqa: E731
        return {key: literal(entries) for key, entries in policy["filesystem"].items()}


class TestPolicy(FakeHome):
    def test_the_workspace_and_agent_state_are_writable_and_configuration_is_not(self) -> None:
        fs = self.policy()
        home = str(self.home)
        self.assertIn(str(self.workspace), fs["allowWrite"])
        self.assertIn(f"{home}/.claude", fs["allowWrite"])
        self.assertIn(f"{home}/.claude.json", fs["allowWrite"])  # Claude's own state: trust, MCP servers
        for path in (f"{home}/.claude/settings.json", f"{home}/.claude/skills", str(self.checkout)):
            self.assertIn(path, fs["denyWrite"])
        self.assertIn(f"{home}/.ssh", fs["denyRead"])

    def test_a_repositorys_git_dir_is_pinned_and_its_hooks_and_config_read_only(self) -> None:
        fs = self.policy()
        git = self.workspace / "repo" / ".git"
        self.assertIn(str(git), fs["allowWrite"])
        self.assertIn(f"{git}/hooks", fs["denyWrite"])
        self.assertIn(f"{git}/config", fs["denyWrite"])

    def test_where_git_reads_hooks_and_config_and_project_agent_settings_are_read_only(self) -> None:
        repo = self.workspace / "repo"
        for key, value in (("core.hooksPath", ".githooks"), ("include.path", "../../local.cfg")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.local.json").write_text("{}")
        fs = self.policy()
        for path in (repo / ".githooks", self.workspace / "local.cfg", repo / ".claude"):
            self.assertIn(str(path), fs["denyWrite"])
        # Missing ones are made first, so the agent cannot create them with content.
        self.assertIn(f"{repo}/.githooks/", self.create)
        self.assertIn(str(self.workspace / "local.cfg"), self.create)

    def test_submodules_hooks_and_config_and_linked_scripts_are_protected(self) -> None:
        git = self.workspace / "repo" / ".git"
        submodule, nested = git / "modules" / "libs" / "sub", git / "modules" / "a"
        for directory in (submodule / "hooks", nested / "modules" / "b"):
            directory.mkdir(parents=True)
        for path in (submodule / "HEAD", nested / "HEAD", nested / "modules" / "b" / "HEAD"):
            path.write_text("")
        hook = self.workspace / "repo" / "scripts" / "pre-commit"  # a hook linked to a script in the workspace
        hook.parent.mkdir()
        hook.write_text("")
        (git / "hooks" / "pre-commit").symlink_to(hook)
        fs = self.policy()
        for path in (hook, submodule / "hooks", submodule / "config", nested / "modules" / "b" / "config"):
            self.assertIn(str(path), fs["denyWrite"])
        self.assertIn(f"{nested}/hooks/", self.create)  # a missing hooks folder is made, empty

    def test_a_linked_worktree_is_left_removable_and_a_shared_hooks_folders_links_are_protected(self) -> None:
        repo, shared, node = self.workspace / "repo", self.root / "shared-hooks", self.workspace / "nodes" / "n1"
        shared.mkdir()
        script = repo / "check.sh"
        script.write_text("")
        (shared / "pre-commit").symlink_to(script)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=GIT_ID)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(node)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", str(shared)], check=True)
        fs = self.policy()
        self.assertIn(str(script), fs["denyWrite"])
        # Nothing in the worktree or its git directory is mounted, so `git worktree remove` works inside.
        self.assertEqual([p for p in fs["denyWrite"] if p.startswith((str(node), f"{repo}/.git/worktrees"))], [])
        # A submodule's checkout, whose `.git` file names a directory under `modules/`, is a repository.
        (repo / "sub" / ".claude").mkdir(parents=True)
        (repo / "sub" / ".git").write_text("gitdir: ../.git/modules/sub\n")
        self.assertIn(str(repo / "sub" / ".claude"), self.policy()["denyWrite"])

    def test_a_workspace_inside_a_repository_protects_the_hooks_and_config_git_reads_from_it(self) -> None:
        repo = self.home / "project"
        workspace = repo / "scripts"
        workspace.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (workspace / "check.sh").write_text("")
        (repo / ".git" / "hooks" / "pre-commit").symlink_to(workspace / "check.sh")  # its default hooks folder
        _write, deny, _create = asb.scan_workspace(workspace, [])
        self.assertIn(str(workspace / "check.sh"), deny)
        for key, value in (("core.hooksPath", "scripts/hooks"), ("include.path", "../scripts/local.cfg")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
        _write, deny, create = asb.scan_workspace(workspace, [])
        for path in (workspace / "hooks", workspace / "local.cfg"):
            self.assertIn(str(path), deny)
        self.assertIn(f"{workspace}/hooks/", create)

    def test_links_anywhere_in_a_protected_folder_protect_their_targets(self) -> None:
        nested = self.home / ".claude" / "hooks" / "team"
        nested.mkdir(parents=True)
        target = self.workspace / "start.sh"
        target.write_text("")
        (nested / "start.sh").symlink_to(target)
        self.assertIn(str(target), self.policy()["denyWrite"])

    def test_credential_variables_are_withheld_unless_an_agent_or_the_user_needs_them(self) -> None:
        environ = {"AWS_SECRET_ACCESS_KEY": "x", "GITHUB_TOKEN": "x", "ANTHROPIC_API_KEY": "x", "HOME": "/h"}
        withheld = asb.withheld_env(environ, ["claude"], {"pass_env": ["GITHUB_TOKEN"]})
        self.assertEqual(withheld, ["AWS_SECRET_ACCESS_KEY"])

    def test_writable_lifts_protection_and_readable_unhides(self) -> None:
        fs = self.policy({"writable": [str(self.home / ".claude" / "skills")], "readable": ["~/.ssh"]})
        self.assertNotIn(f"{self.home}/.claude/skills", fs["denyWrite"])
        self.assertIn(f"{self.home}/.claude/settings.json", fs["denyWrite"])
        self.assertNotIn(f"{self.home}/.ssh", fs["denyRead"])

    def test_a_writable_folder_inside_protected_configuration_leaves_the_rest_protected(self) -> None:
        ledger = self.checkout / "ledger"
        (ledger / "host").mkdir(parents=True)
        (self.checkout / "scripts").mkdir()
        (self.checkout / "SKILL.md").write_text("")
        config = {"writable": [str(ledger / "host")]}
        with mock.patch.object(asb, "LINUX", True):  # the write mount goes over the read-only one
            self.assertIn(str(self.checkout), self.policy(config)["denyWrite"])
        with mock.patch.object(asb, "LINUX", False):  # srt's deny would win, so entry by entry
            fs = self.policy(config)
        for path in (self.checkout / "SKILL.md", self.checkout / "scripts"):
            self.assertIn(str(path), fs["denyWrite"])
        for path in (self.checkout, ledger, ledger / "host"):
            self.assertNotIn(str(path), fs["denyWrite"])
        self.assertIn(str(ledger / "host"), fs["allowWrite"])
        self.assertIn(f"{self.home}/.claude/settings.json", fs["denyWrite"])  # elsewhere, unchanged

    def test_a_protected_folder_inside_another_write_grant_stays_protected_whole_on_macos(self) -> None:
        skill = self.home / ".claude" / "skills" / "direct"  # in ~/.claude, Claude's writable state
        (skill / "ledger").mkdir(parents=True)
        with mock.patch.object(asb, "LINUX", False):
            fs = self.policy({"writable": [str(skill / "ledger")]})
        self.assertIn(f"{self.home}/.claude/skills", fs["denyWrite"])  # else a new skill could be made there
        ledger = self.checkout / "sub" / "ledger"
        ledger.mkdir(parents=True)
        (self.checkout / "SKILL.md").write_text("")
        for grant, expected in (
            (self.checkout, [str(self.checkout)]),  # the workspace is the checkout itself: whole
            (self.checkout / "sub", [str(self.checkout / "SKILL.md"), str(self.checkout / "sub")]),  # on the way
        ):
            with self.subTest(grant=grant.name):
                self.assertEqual(asb.carve_out([str(self.checkout)], [ledger], [str(grant), str(ledger)]), expected)

    def test_missing_configuration_in_a_write_grant_is_made_empty(self) -> None:
        claude = self.home / ".claude"
        asb.ensure_exists([f"{claude}/agents/", f"{claude}/x.json", f"{claude}/CLAUDE.md"], [claude])
        self.assertTrue((claude / "agents").is_dir())
        self.assertEqual((claude / "x.json").read_text(), "{}\n")
        self.assertEqual((claude / "CLAUDE.md").read_text(), "")
        # Folders missing above an entry are made too, but only inside a write grant.
        asb.ensure_exists([f"{self.workspace}/tools/git/hooks/", f"{self.root}/elsewhere/x/"], [self.workspace])
        self.assertTrue((self.workspace / "tools" / "git" / "hooks").is_dir())
        self.assertFalse((self.root / "elsewhere").exists())

    def test_a_malformed_configuration_is_refused(self) -> None:
        path = self.root / "config.json"
        for text in ('{"writable": "~/x"}', '{"domains": [1]}', '{"workspace": 3}', '{"slurm": "yes"}', "[]"):
            with self.subTest(text=text), self.assertRaises(asb.Refusal):
                path.write_text(text)
                asb.load_config(path)
        path.write_text('{"workspace": "~/w", "domains": ["x.org"], "slurm": true}')
        self.assertEqual(asb.load_config(path)["domains"], ["x.org"])


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux front end")
class TestRefusals(FakeHome):
    def main(self, config: dict) -> int:
        path = self.root / "config.json"
        path.write_text(json.dumps({"agents": [], **config}))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code = asb.main(["-c", str(path), "-w", str(self.workspace), "--print-policy"])
        self.message = stderr.getvalue()
        return code

    def test_a_host_that_cannot_sandbox_is_refused_with_its_reason(self) -> None:
        import sandbox_linux

        with mock.patch.object(sandbox_linux, "capability", side_effect=sandbox_linux.SetupError("no bwrap")):
            self.assertEqual(self.main({}), 2)
        self.assertIn("no bwrap", self.message)

    def test_a_write_grant_that_reaches_this_tools_state_is_refused(self) -> None:
        import sandbox_linux

        state = self.home / ".local" / "state" / "agent-sandbox"
        for patcher in (
            mock.patch.object(asb, "STATE", state),
            mock.patch.object(sandbox_linux, "capability", return_value=("", False)),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for writable in (self.home / ".local", state / "abc"):
            self.assertEqual(self.main({"writable": [str(writable)]}), 2)
            self.assertIn(str(state), self.message)
        self.assertEqual(self.main({}), 0)


class TestWorkspace(FakeHome):
    def test_home_and_its_ancestors_are_refused(self) -> None:
        for workspace in (self.home, self.root):
            with self.subTest(workspace=workspace), self.assertRaises(asb.Refusal):
                asb.choose_workspace(str(workspace), {})

    def test_the_session_starts_in_the_workspace_unless_already_inside_it(self) -> None:
        inside = self.workspace / "repo"
        with mock.patch.object(Path, "cwd", return_value=inside):
            self.assertEqual(asb.choose_workspace(str(self.workspace), {}), (self.workspace, inside))
        with mock.patch.object(Path, "cwd", return_value=self.root):
            self.assertEqual(asb.choose_workspace(str(self.workspace), {}), (self.workspace, self.workspace))


class TestCommand(unittest.TestCase):
    def test_a_known_agent_starts_with_its_approvals_off(self) -> None:
        cases = {
            ("claude", "-p", "x"): ["claude", "--permission-mode", "bypassPermissions"],
            ("codex", "exec", "x"): ["codex", "--dangerously-bypass-approvals-and-sandbox", "exec"],
            ("opencode", "run", "x"): ["opencode", "run", "--auto", "x"],
            ("opencode",): ["opencode", "--auto"],
            ("opencode", "mini"): ["opencode", "mini", "--auto"],
            ("opencode", "serve", "--port", "0"): ["opencode", "serve", "--port", "0"],
        }
        for command, prefix in cases.items():
            with self.subTest(command=command):
                built, _env = asb.command_line(list(command), [], ask=False)
                self.assertEqual(built[: len(prefix)], prefix)
        self.assertEqual(asb.command_line(["codex"], [], ask=True)[0], ["codex"])
        self.assertEqual(
            asb.codex_trust(["/w", "/w", "/v"]), 'projects={"/w"={trust_level="trusted"},"/v"={trust_level="trusted"}}'
        )

    def test_wrappers_add_what_an_agent_needs_inside_unless_given(self) -> None:
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        fake = directory / "real"
        fake.mkdir()
        for name in ("codex", "opencode"):
            (fake / name).write_text('#!/bin/sh\necho "$@"\n')
            (fake / name).chmod(0o755)
        environ = {
            "PATH": f"{fake}:/usr/bin:/bin",
            "AGENT_SANDBOX_CODEX_TRUST": "T",
            "AGENT_SANDBOX_OPENCODE_PORTS": "",
        }
        with mock.patch.dict(os.environ, environ):
            asb.write_wrappers(directory / "bin", ["codex", "opencode"])
            run = lambda *a: subprocess.run(
                [str(directory / "bin" / a[0]), *a[1:]], capture_output=True, text=True
            ).stdout.strip()  # noqa: E731
            self.assertEqual(run("codex", "exec", "x"), "--no-daemon -c T exec x")
            self.assertEqual(run("codex", "--no-daemon", "x"), "--no-daemon x")
            # No ports set aside: OpenCode's own private server, never the shared one.
            self.assertEqual(run("opencode", "run", "x"), "run --standalone x")
            self.assertEqual(run("opencode"), "--standalone")
            self.assertEqual(run("opencode", "models"), "models --standalone")
            self.assertEqual(run("opencode", "mcp", "list"), "mcp list --standalone")
            self.assertEqual(run("opencode", "session", "--standalone", "list"), "session list --standalone")
            self.assertEqual(run("opencode", "run", "--", "Explain", "--help"), "run --standalone -- Explain --help")
            for passed in (("plugin", "add", "x"), ("reload",), ("--print-logs", "reload"), ("models", "--help")):
                self.assertEqual(run("opencode", *passed), " ".join(passed))
            os.environ["AGENT_SANDBOX_OPENCODE_PORTS"] = str(asb.set_aside(1)[0])
            port = os.environ["AGENT_SANDBOX_OPENCODE_PORTS"]
            self.assertEqual(run("opencode", "serve", "--port", "0"), f"serve --port {port}")
            self.assertEqual(run("opencode", "serve", "--port=4096"), "serve --port=4096")

    def test_loopback_is_own_network_or_set_aside_ports_on_linux_and_consent_on_macos(self) -> None:
        with mock.patch.object(asb, "LINUX", True):
            self.assertTrue(asb.local_binding({}, ["opencode"], netns=True))
            self.assertFalse(asb.local_binding({}, ["opencode"], netns=False))  # set-aside ports instead
        with mock.patch.object(asb, "LINUX", False):
            with self.assertRaises(asb.Refusal):
                asb.local_binding({}, ["opencode"], netns=False)
        self.assertTrue(asb.local_binding({"local_binding": True}, ["opencode"], netns=False))
        self.assertFalse(asb.local_binding({}, ["claude"], netns=False))


class TestTmuxSockets(unittest.TestCase):
    """macOS: the session's own tmux socket folder, the one place a sandboxed
    process may bind or connect to a Unix socket."""

    def test_the_folder_is_per_workspace_and_leaves_room_for_any_tmux_server_name(self) -> None:
        folder = asb.tmux_socket_dir("ca83e56f36ab02e7")
        self.assertEqual(folder, asb.tmux_socket_dir("ca83e56f99999999"))  # the same workspace's later session
        self.assertNotEqual(folder, asb.tmux_socket_dir("0123456f36ab02e7"))
        self.assertEqual(folder.parent, Path(os.path.realpath("/tmp")))  # tmux resolves it before use
        # The longest uid (10 digits) and the project-manager toolkit's longest
        # server name (64 characters) still fit a socket path's 103 bytes.
        socket_file = f"{folder}/tmux-4294967295/{'n' * 64}"
        self.assertLessEqual(len(socket_file.encode()), 103)

    def test_a_private_folder_is_made_or_accepted_and_anything_else_refused(self) -> None:
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        made = root / "made"
        asb.make_private_dir(made)
        self.assertEqual(made.stat().st_mode & 0o777, 0o700)
        asb.make_private_dir(made)  # a later session's: accepted as it is
        loose, link, file = root / "loose", root / "link", root / "file"
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        link.symlink_to(made)
        file.write_text("")
        for path in (loose, link, file):
            with self.subTest(path=path.name), self.assertRaises(asb.Refusal):
                asb.make_private_dir(path)

    def test_the_folder_is_claimed_by_its_workspace_and_refused_to_another(self) -> None:
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        folder = root / "asb000000"
        asb.claim_socket_dir(folder, Path("/w/one"))
        asb.claim_socket_dir(folder, Path("/w/one"))  # the same workspace's later session
        with self.assertRaises(asb.Refusal):
            asb.claim_socket_dir(folder, Path("/w/two"))  # a workspace whose short name collides


_CAN_SANDBOX_MACOS = (
    sys.platform == "darwin"
    and all(shutil.which(tool) for tool in ("srt", "tmux"))
    and os.environ.get("SANDBOX_RUNTIME") != "1"
)


@unittest.skipUnless(_CAN_SANDBOX_MACOS, "macOS with srt and tmux, outside any sandbox, is required")
class TestMacBoundary(unittest.TestCase):
    """One real macOS session through the launcher: writes, hidden files,
    credentials, egress, Unix sockets and tmux. A fake home and no agents,
    so it touches nothing of the user's and needs no outside network."""

    def test_the_boundary_holds(self) -> None:
        import http.server
        import socket
        import threading

        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        home, work = tmp / "home", tmp / "home" / "work"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "id").write_text("secret")
        work.mkdir()
        config = tmp / "config.json"
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)  # cleanups run last first: shut down, then close
        self.addCleanup(server.shutdown)
        other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=other.serve_forever, daemon=True).start()  # listening, but not allowed
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        port = server.server_address[1]
        config.write_text(json.dumps({"agents": [], "domains": [f"127.0.0.1:{port}"]}))
        host_socket = socket.socket(socket.AF_UNIX)  # a service of the host's, outside the sandbox
        host_socket.bind(str(tmp / "host.sock"))
        host_socket.listen()
        self.addCleanup(host_socket.close)
        state_id = asb.hashlib.sha256(str(work).encode()).hexdigest()[:16]
        sockets = asb.tmux_socket_dir(state_id)
        if sockets.exists():  # another workspace's, sharing the short name
            self.skipTest(f"{sockets} exists already")

        def remove_if_ours() -> None:  # never another workspace's, claimed meanwhile
            owner = sockets / asb.SOCKET_DIR_OWNER
            if owner.exists() and owner.read_text(encoding="utf-8").strip() == str(work):
                subprocess.run(
                    ["tmux", "-S", f"{sockets}/tmux-{os.getuid()}/probe", "kill-server"], capture_output=True
                )
                shutil.rmtree(sockets, True)

        self.addCleanup(remove_if_ours)
        probe = f"""
import os, shutil, socket, subprocess, urllib.request
def attempt(name, action):
    try:
        action(); print(name, "allowed")
    except OSError:
        print(name, "denied")
def bind(path):
    socket.socket(socket.AF_UNIX).bind(path)
attempt("work", lambda: open("{work}/f", "w").close())
attempt("parent", lambda: open("{tmp}/f", "w").close())
attempt("ssh", lambda: open("{home}/.ssh/id").read())
print("token", os.environ.get("PROBE_TOKEN"))
print("host-tmux", os.environ.get("TMUX"), os.environ.get("TMUX_PANE"))
print("tmux-dir", os.environ.get("TMUX_TMPDIR"))
attempt("socket-dir-claim", lambda: open(os.environ["TMUX_TMPDIR"] + "/workspace", "w").close())
attempt("socket-in-tmux-dir", lambda: bind(os.environ["TMUX_TMPDIR"] + "/s"))
attempt("socket-in-work", lambda: bind("{work}/s"))
attempt("host-socket", lambda: socket.socket(socket.AF_UNIX).connect("{tmp}/host.sock"))
os.symlink("{tmp}/host.sock", os.environ["TMUX_TMPDIR"] + "/link")  # Seatbelt resolves it
attempt("host-socket-by-link", lambda: socket.socket(socket.AF_UNIX).connect(os.environ["TMUX_TMPDIR"] + "/link"))
attempt("host-socket-hard-linked", lambda: os.link("{tmp}/host.sock", os.environ["TMUX_TMPDIR"] + "/hard"))
attempt("direct", lambda: socket.create_connection(("127.0.0.1", {port}), timeout=5))
for name in ("NO_PROXY", "no_proxy"):  # loopback is the test server, reached through the proxy
    os.environ.pop(name, None)
proxy = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": os.environ["HTTP_PROXY"]}}))
attempt("proxied", lambda: proxy.open("http://127.0.0.1:{port}/", timeout=10).read())
attempt("refused", lambda: proxy.open("http://127.0.0.1:{other.server_address[1]}/", timeout=10).read())
started = subprocess.run(["tmux", "-L", "probe", "new-session", "-d", "sleep 30"]).returncode == 0
listed = subprocess.run(["tmux", "-L", "probe", "list-sessions"], capture_output=True).returncode == 0
subprocess.run(["tmux", "-L", "probe", "kill-server"], capture_output=True)
print("tmux", started and listed)
"""
        environ = {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(tmp / "xdg-config"),
            "XDG_STATE_HOME": str(tmp / "xdg-state"),
            "PROBE_TOKEN": "withheld",
            "TMUX": "/private/tmp/tmux-0/default,1,0",
            "TMUX_PANE": "%1",
            "TMUX_TMPDIR": str(tmp),
        }
        result = subprocess.run(
            [sys.executable, str(_SCRIPT), "-c", str(config), "-w", str(work), "--"]
            + [sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            cwd=work,
            env=environ,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "work allowed",
                "parent denied",
                "ssh denied",
                "token None",
                "host-tmux None None",
                f"tmux-dir {sockets}",
                "socket-dir-claim denied",
                "socket-in-tmux-dir allowed",
                "socket-in-work denied",
                "host-socket denied",
                "host-socket-by-link denied",
                "host-socket-hard-linked denied",
                "direct denied",
                "proxied allowed",
                "refused denied",
                "tmux True",
            ],
        )
        self.assertFalse((tmp / "f").exists())


if __name__ == "__main__":
    unittest.main()
