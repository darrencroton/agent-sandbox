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

    def test_submodule_and_worktree_git_directories_are_protected_too(self) -> None:
        git = self.workspace / "repo" / ".git"
        submodule, nested, worktree = git / "modules" / "libs" / "sub", git / "modules" / "a", git / "worktrees" / "wt"
        for directory in (submodule / "hooks", nested / "modules" / "b", worktree):
            directory.mkdir(parents=True)
        for path in (submodule / "HEAD", nested / "HEAD", nested / "modules" / "b" / "HEAD", worktree / "commondir"):
            path.write_text("")
        hook = self.workspace / "repo" / "scripts" / "pre-commit"  # a hook linked to a script in the workspace
        hook.parent.mkdir()
        hook.write_text("")
        (git / "hooks" / "pre-commit").symlink_to(hook)
        fs = self.policy()
        for path in (
            git / "commondir",
            hook,
            submodule / "hooks",
            submodule / "config",
            submodule / "commondir",
            nested / "modules" / "b" / "config",
            worktree / "commondir",
            worktree / "config.worktree",
            worktree / "gitdir",
        ):
            self.assertIn(str(path), fs["denyWrite"])
        # Missing ones are made: a hooks folder empty, a `commondir` naming its own directory.
        self.assertIn(f"{nested}/hooks/", self.create)
        self.assertIn(f"{git}/commondir", self.create)

    def test_a_hidden_worktrees_hooks_and_a_shared_hooks_folders_links_are_protected(self) -> None:
        repo, shared = self.workspace / "repo", self.root / "shared-hooks"
        shared.mkdir()
        script = repo / "check.sh"
        script.write_text("")
        (shared / "pre-commit").symlink_to(script)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=GIT_ID)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(repo / ".worktrees" / "x")], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", ".githooks"], check=True)
        deny = self.policy()["denyWrite"]
        self.assertIn(str(repo / ".worktrees" / "x" / ".githooks"), deny)  # where git looks in that checkout
        subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", str(shared)], check=True)
        self.assertIn(str(script), self.policy()["denyWrite"])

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

    def test_missing_configuration_in_a_write_grant_is_made_empty(self) -> None:
        claude = self.home / ".claude"
        asb.ensure_exists([f"{claude}/agents/", f"{claude}/x.json", f"{claude}/CLAUDE.md"], [claude])
        self.assertTrue((claude / "agents").is_dir())
        self.assertEqual((claude / "x.json").read_text(), "{}\n")
        self.assertEqual((claude / "CLAUDE.md").read_text(), "")
        # Folders missing above an entry are made too, but only inside a write grant.
        asb.ensure_exists([f"{self.workspace}/tools/git/hooks/", f"{self.root}/elsewhere/x/"], [self.workspace])
        self.assertTrue((self.workspace / "tools" / "git" / "hooks").is_dir())
        asb.ensure_exists([f"{self.workspace}/repo/.git/commondir"], [self.workspace])
        self.assertEqual((self.workspace / "repo" / ".git" / "commondir").read_text(), ".\n")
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


if __name__ == "__main__":
    unittest.main()
