"""The Linux backend, `sandbox_linux.py`.

Its egress rules and its Slurm broker's handling of `sbatch` arguments run
anywhere (the broker against a fake `sbatch`); the boundary itself is checked
by one real run, gated on a host the launcher's `check` accepts.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import sandbox_linux as ls  # noqa: E402

LAUNCHER = _SCRIPTS_DIR / "sandbox_linux.py"
_CAN_SANDBOX = (
    sys.platform == "linux"
    and subprocess.run([sys.executable, "-I", str(LAUNCHER), "check"], capture_output=True).returncode == 0
)

FAKE_SBATCH_HELP = """\
Usage: sbatch [OPTIONS(0)...] script(0) [args(0)...]
  -A, --account=name          charge job to specified account
  -e, --error=err             file for batch script's standard error
      --export[=names]        specify environment variables to export
  -H, --hold                  submit job in held state
  -J, --job-name=jobname      name of job
  -o, --output=out            file for batch script's standard output
      --open-mode=append|truncate
      --parsable              outputs only the jobid and cluster name
  -t, --time=minutes          time limit
"""


class TestEgress(unittest.TestCase):
    def test_hosts_ports_wildcards_and_denies(self) -> None:
        egress = ls.Egress(["api.example.com", "*.github.com", "10.0.0.5:8443", "[::1]:80"], ["bad.github.com"])
        self.assertTrue(egress.permits("api.example.com", 443))
        self.assertTrue(egress.permits("API.Example.com.", 80))  # case and a trailing dot
        self.assertTrue(egress.permits("api.github.com", 443))
        self.assertFalse(egress.permits("github.com", 443))  # `*.` is subdomains only
        self.assertFalse(egress.permits("bad.github.com", 443))  # a deny wins
        self.assertTrue(egress.permits("10.0.0.5", 8443))
        self.assertFalse(egress.permits("10.0.0.5", 443))
        self.assertTrue(egress.permits("::1", 80))
        self.assertFalse(egress.permits("evil.com", 443))


class TestSbatchBroker(unittest.TestCase):
    """The broker against a fake `sbatch` that records its arguments and the
    wrapper it was given."""

    def setUp(self) -> None:
        # Resolved, as the launcher resolves write grants: on macOS the
        # temporary directory is under /var, a link to /private/var.
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)]))
        self.work = tmp / "work"
        self.work.mkdir()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        self.record = tmp / "sbatch-calls.json"
        (bin_dir / "help.txt").write_text(FAKE_SBATCH_HELP, encoding="utf-8")
        fake = bin_dir / "sbatch"
        fake.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            f"if sys.argv[1:] == ['--help']:\n    print(open({str(bin_dir / 'help.txt')!r}).read()); sys.exit(0)\n"
            f"json.dump({{'argv': sys.argv[1:], 'wrapper': sys.stdin.read()}}, open({str(self.record)!r}, 'w'))\n"
            "print('4242')\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.policy_path = tmp / "policy.json"
        self.broker = ls.Broker({"network": {}, "filesystem": {}}, self.policy_path, [str(self.work)])
        self.script = self.work / "job.sh"
        self.script.write_text(
            "#!/bin/bash\n#SBATCH --time=5\n#SBATCH --output=logs/%j.out\necho hi\n", encoding="utf-8"
        )

    def submit(self, *argv: str) -> tuple[int, str, str]:
        return self.broker.run("sbatch", list(argv), str(self.work))

    def test_a_script_is_submitted_wrapped_with_its_output_opened_inside(self) -> None:
        code, out, err = self.submit("-A", "proj", "job.sh", "arg1")
        self.assertEqual((code, out), (0, "Submitted batch job 4242\n"), err)
        call = json.loads(self.record.read_text(encoding="utf-8"))
        argv = call["argv"]
        self.assertEqual(argv[:4], ["--time=5", "-A", "proj", "--job-name=job.sh"])
        self.assertIn("--ignore-pbs", argv)
        self.assertIn("--output=/dev/null", argv)
        self.assertNotIn("--output=logs/%j.out", argv)  # Slurm never opens the job's own output path
        self.assertIn(" job --stdout logs/%j.out ", call["wrapper"])
        self.assertIn(f"-- /bin/bash {self.script.resolve()} arg1 3<<", call["wrapper"])
        self.assertEqual(self.broker.own_jobs(), ["4242"])

    def test_a_directive_job_name_is_kept(self) -> None:
        self.script.write_text("#!/bin/bash\n#SBATCH --job-name=fit\necho hi\n", encoding="utf-8")
        self.assertEqual(self.submit("job.sh")[0], 0)
        argv = json.loads(self.record.read_text(encoding="utf-8"))["argv"]
        self.assertIn("--job-name=fit", argv)
        self.assertNotIn("--job-name=job.sh", argv)

    def test_options_slurm_would_carry_out_on_the_host_are_refused_however_spelt(self) -> None:
        for argv in (
            ["--export=LD_PRELOAD=/x", "job.sh"],
            ["--expo=ALL", "job.sh"],  # an abbreviation, as getopt_long reads it
            ["--wrap=hostname"],
            ["--wait", "job.sh"],
            ["-Ho", "/home/x", "job.sh"],  # a bundled short option hiding -o
            ["/etc/profile"],  # a script outside the write grants
        ):
            with self.subTest(argv=argv):
                code, _out, err = self.submit(*argv)
                self.assertEqual(code, 1)
                self.assertIn("refused by the sandbox", err)
        self.assertFalse(self.record.exists())

    def test_an_abbreviated_output_option_is_still_translated(self) -> None:
        code, _out, err = self.submit("--outp=elsewhere.log", "job.sh")
        self.assertEqual(code, 0, err)
        call = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertNotIn("--outp=elsewhere.log", call["argv"])
        self.assertIn("--stdout elsewhere.log", call["wrapper"])

    def test_scancel_and_queries_see_only_this_sandboxs_jobs(self) -> None:
        self.broker.jobs_file.write_text("4242\n", encoding="utf-8")
        with mock.patch.dict(self.broker.real, {"scancel": "/bin/echo", "sacct": "/bin/echo", "scontrol": "/bin/echo"}):
            self.assertEqual(self.broker.run("scancel", ["4242_3"], str(self.work))[0], 0)
            self.assertEqual(self.broker.run("scontrol", ["show", "job", "4242"], str(self.work))[0], 0)
            for name, argv in (("scancel", ["999"]), ("scontrol", ["show", "job"]), ("sacct", ["-Xj999"])):
                with self.subTest(name=name, argv=argv):
                    code, _out, err = self.broker.run(name, argv, str(self.work))
                    self.assertEqual(code, 1, err)
            self.assertEqual(self.broker.run("sacct", ["-X"], str(self.work))[1], "-X --jobs=4242\n")


class TestPlan(unittest.TestCase):
    def test_a_read_only_entry_in_a_hidden_directory_is_not_bound_where_it_would_show(self) -> None:
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)]))
        hidden, work, secret = tmp / "hidden", tmp / "work", tmp / "secret.cfg"
        for path in (hidden / "hooks", work / "locked", work / "pinned" / "config"):
            path.mkdir(parents=True)
        secret.write_text("")
        policy = {
            "filesystem": {
                "denyRead": [str(hidden), str(secret), str(work / "pinned")],
                "allowWrite": [str(work), str(work / "pinned")],  # a write bind at a masked path is the one in effect
                "denyWrite": [str(p) for p in (hidden / "hooks", secret, work / "locked", work / "pinned" / "config")],
            }
        }
        binds = ls.Plan(policy, job=False, ctl=tmp).binds
        self.assertNotIn(str(hidden / "hooks"), binds)
        self.assertEqual(binds.count(str(secret)), 1)  # its mask only
        self.assertIn(str(work / "locked"), binds)
        self.assertIn(str(work / "pinned" / "config"), binds)


@unittest.skipUnless(_CAN_SANDBOX, "a Linux host the launcher's check accepts is required")
class TestBoundary(unittest.TestCase):
    """One real run: writes, egress, UDP and the private /tmp."""

    def test_the_boundary_holds(self) -> None:
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)]))
        work, locked = tmp / "work", tmp / "work" / "locked"
        locked.mkdir(parents=True)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        policy = tmp / "policy.json"
        policy.write_text(
            json.dumps(
                {
                    "network": {"allowedDomains": [f"127.0.0.1:{port}"], "deniedDomains": []},
                    "filesystem": {"allowWrite": [str(work)], "denyWrite": [str(locked)], "denyRead": []},
                }
            ),
            encoding="utf-8",
        )
        home_probe = Path.home() / f".agent-sandbox-probe-{os.getpid()}"
        self.addCleanup(lambda: home_probe.unlink() if home_probe.exists() else None)
        probe = f"""
import os, socket, urllib.request
def attempt(name, action):
    try:
        action(); print(name, "allowed")
    except OSError:
        print(name, "denied")
attempt("work", lambda: open("{work}/f", "w").close())
attempt("locked", lambda: open("{locked}/f", "w").close())
attempt("parent", lambda: open("{tmp}/f", "w").close())
attempt("home", lambda: open("{home_probe}", "w").close())
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
attempt("sctp", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 132))
attempt("direct", lambda: socket.create_connection(("127.0.0.1", {port}), timeout=5))
for name in ("NO_PROXY", "no_proxy"):  # loopback is the test server, reached through the proxy
    os.environ.pop(name, None)
proxy = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": os.environ["HTTP_PROXY"]}}))
attempt("proxied", lambda: proxy.open("http://127.0.0.1:{port}/", timeout=10).read())
attempt("refused", lambda: proxy.open("http://127.0.0.1:{port + 1}/", timeout=10).read())
print("tmux-hidden", not os.path.exists("/tmp/tmux-{os.getuid()}/default"))
"""
        result = subprocess.run(
            [sys.executable, "-I", str(LAUNCHER), "run", "-s", str(policy), "--", sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            cwd=work,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "work allowed",
                "locked denied",
                # Under /tmp, the parent is in the sandbox's private /tmp: writable, never the host's.
                "parent allowed" if str(tmp.resolve()).startswith("/tmp/") else "parent denied",
                "home denied",
                "udp denied",
                "sctp denied",
                "direct denied",
                "proxied allowed",
                "refused denied",
                "tmux-hidden True",
            ],
        )
        self.assertFalse((tmp / "f").exists())


if __name__ == "__main__":
    unittest.main()
