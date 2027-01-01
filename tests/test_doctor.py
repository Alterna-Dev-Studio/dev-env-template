"""Exercise scripts/doctor against a throwaway HOME, template, copy and pytaiga-mcp fork.

Doctor must change nothing, so each run snapshots the HOME, the copy and the checkout
before and after. Every secret has a distinctive value that must never reach stdout or
stderr. Upstreams are local paths; nothing touches the network.

Run with: python3 -m unittest discover -s tests
"""
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ("doctor", "update-check", "update-from-template", "envtool", "setup", "taiga-mcp",
           "taiga-session")
SECRETS = ("pw-SECRET-1", "tok-SECRET-2", "cookie-SECRET-3", "auth-SECRET-4", "sess-SECRET-5",
           "env-SECRET-6")
# What doctor and the scripts it starts run; the rest of the PATH is hidden from them.
HOST_TOOLS = ("python3", "git", "sh", "sops", "age-keygen")
STUB_TOOLS = ("uv", "direnv", "sops", "age-keygen")
STRIPPED = ("SOPS_", "XDG_", "TAIGA_", "PANGOLIN_", "PYTAIGA_MCP_HOME", "DEV_ENV_", "GIT_", "CODEX_HOME",
            "CLAUDE_CONFIG_DIR", "PYTHONPATH", "DV_PIN_HOSTS", "SSL_CERT_FILE")


def snapshot(path):
    """Digest of every file under `path`, including .git (refs, index, config, FETCH_HEAD)."""
    return {p.relative_to(path): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path(path).rglob("*") if p.is_file()}


@unittest.skipUnless(shutil.which("git"), "requires git")
class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(STRIPPED)}
        self.env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        self.template = self.tmp / "template"
        (self.template / "scripts").mkdir(parents=True)
        self.git(self.template, "init", "-q", "-b", "main")
        for name in SCRIPTS:
            shutil.copy2(ROOT / "scripts" / name, self.template / "scripts")
        if (ROOT / "scripts/pin-resolve").is_dir():
            shutil.copytree(ROOT / "scripts/pin-resolve", self.template / "scripts/pin-resolve",
                            ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "bin", self.template / "bin", symlinks=True)
        (self.template / "README.md").write_text("template\n")
        self.commit(self.template, "initial")
        self.watched = [self.home]
        self.mcp = self.make_fork()
        self.copy = self.linked_copy()
        self.watched.append(self.copy)
        self.path = self.minimal_path()
        self.env.update(TAIGA_API_URL="http://localhost:9/api/v1", TAIGA_USERNAME="jon",
                        TAIGA_PASSWORD="pw-SECRET-1")

    # Fixtures copied from test_update_check.py, so no test module imports another.

    def git(self, repo, *args, check=True):
        result = subprocess.run(["git", *args], cwd=repo, env=self.env, text=True, capture_output=True)
        if check and result.returncode:
            self.fail(f"git {args} failed: {result.stderr}")
        return result.stdout.strip()

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)

    def template_commit(self, name):
        (self.template / name).write_text(name + "\n")
        self.commit(self.template, "add " + name)
        return self.git(self.template, "rev-parse", "HEAD")

    def make_fork(self):
        """A bare pytaiga-mcp fork and a clone of it at PYTAIGA_MCP_HOME, both on main."""
        self.fork = self.tmp / "fork.git"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.fork))
        self.seed = self.tmp / "seed"
        (self.seed / "src").mkdir(parents=True)
        (self.seed / "pyproject.toml").write_text('[project]\nname = "pytaiga-mcp"\nversion = "2.1.6"\n')
        (self.seed / "uv.lock").write_text("lock 1\n")
        (self.seed / "src/server_workflow.py").write_text("workflow\n")
        (self.seed / "src/server_full.py").write_text("full\n")
        (self.seed / "src/__init__.py").write_text("")
        (self.seed / "src/config.py").write_text("PANGOLIN_SESSION_TOKEN\nPANGOLIN_RESOURCE_TOKEN\n")
        (self.seed / "src/pangolin_cookies.py").write_text("cookies\n")
        (self.seed / ".gitignore").write_text(".venv/\n")
        self.git(self.seed, "init", "-q", "-b", "main")
        self.commit(self.seed, "fork start")
        self.git(self.seed, "push", "-q", str(self.fork), "main")
        mcp = self.tmp / "mcp"
        self.git(self.tmp, "clone", "-q", str(self.fork), str(mcp))
        self.add_venv(mcp)
        self.env["PYTAIGA_MCP_HOME"] = str(mcp)
        self.watched.append(mcp)
        return mcp

    def add_venv(self, checkout):
        """What `dv taiga-mcp install` adds; this python really runs the checkout's files."""
        python = checkout / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)

    def fork_commit(self, name, text):
        (self.seed / name).write_text(text)
        self.commit(self.seed, "change " + name)
        self.git(self.seed, "push", "-q", str(self.fork), "main")
        return self.git(self.seed, "rev-parse", "HEAD")

    def copy_from_template(self):
        """What `gh repo create --template` makes: the template's files in a fresh history."""
        copy = self.tmp / "copy"
        shutil.copytree(self.template, copy, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        self.git(copy, "init", "-q", "-b", "main")
        self.commit(copy, "Initial commit")
        self.git(copy, "remote", "add", "origin", "git@github.com:someone/my-dev-env.git")
        return copy

    def linked_copy(self):
        """A copy that has run one `dv update` and merged it; its `template` remote is the template."""
        copy = self.copy_from_template()
        self.template_commit("new.txt")
        result = subprocess.run([str(copy / "scripts/update-from-template"), "--url", str(self.template)],
                                cwd=self.tmp, env=self.env, stdin=subprocess.DEVNULL, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.git(copy, "switch", "-q", "main")
        self.git(copy, "merge", "-q", "--ff-only", "template-sync")
        self.git(copy, "branch", "-q", "-d", "template-sync")
        return copy

    def minimal_path(self, without=()):
        """A bin dir with only HOST_TOOLS, plus stubs for required tools the host lacks."""
        bin_dir = self.tmp / "bin"
        if not bin_dir.exists():
            bin_dir.mkdir()
            for name in HOST_TOOLS:
                if found := shutil.which(name):
                    (bin_dir / name).symlink_to(found)
            for name in STUB_TOOLS:
                if not (bin_dir / name).exists():
                    (bin_dir / name).write_text("#!/bin/sh\nexit 0\n")
                    (bin_dir / name).chmod(0o755)
        for name in without:
            (bin_dir / name).unlink(missing_ok=True)
        return str(bin_dir)

    def stub(self, name):
        """Put an optional tool such as codex on the doctor's PATH."""
        path = Path(self.path) / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    def doctor(self, *args, command=None):
        """Run doctor, asserting it changed nothing watched and printed no secret or traceback."""
        before = [snapshot(path) for path in self.watched]
        result = subprocess.run(command or [str(self.copy / "scripts/doctor"), *args], cwd=self.tmp,
                                env={**self.env, "PATH": self.path}, stdin=subprocess.DEVNULL,
                                text=True, capture_output=True, timeout=120)
        for path, digest in zip(self.watched, before):
            self.assertEqual(snapshot(path), digest, f"doctor changed {path}")
        self.assertNotIn("Traceback", result.stderr)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        return result

    def row(self, result, name):
        """(label, summary) of the row called `name`."""
        for line in result.stdout.splitlines():
            if line.startswith(f"{name:<13} "):
                return line[14:25].strip(), line[26:]
        self.fail(f"no {name} row in:\n{result.stdout}")

    def labels(self, result):
        return {line[:13].strip(): line[14:25].strip() for line in result.stdout.splitlines()
                if line[:1].strip()}

    def register(self, mcp_json=None, claude=None, claude_local=None, codex=None):
        """Write client configs: .mcp.json in the copy, ~/.claude.json and ~/.codex/config.toml."""
        if mcp_json is not None:
            (self.copy / ".mcp.json").write_text(json.dumps({"mcpServers": mcp_json}))
        if claude is not None or claude_local is not None:
            data = {"oauthAccount": {"emailAddress": "someone@example.com"}, "mcpServers": claude or {},
                    "projects": {str(self.copy): {"mcpServers": claude_local or {}}}}
            self.claude_json = Path(self.env.get("CLAUDE_CONFIG_DIR") or self.home) / ".claude.json"
            self.claude_json.parent.mkdir(parents=True, exist_ok=True)
            self.claude_json.write_text(json.dumps(data))
        if codex is not None:
            config = Path(self.env.get("CODEX_HOME") or self.home / ".codex") / "config.toml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(codex)

    def vault(self, scope, values):
        """Store `values` in a vault scope of the copy, creating the identity and vault first."""
        if not (shutil.which("sops") and shutil.which("age-keygen")):
            self.skipTest("requires sops and age-keygen")
        envtool = str(self.copy / "scripts/envtool")
        if not (self.copy / ".sops.yaml").exists():
            subprocess.run([envtool, "init"], env=self.env, check=True, capture_output=True)
        code = ("import runpy, sys, json; tool = runpy.run_path(sys.argv[1]); "
                "data = tool['decrypt'](sys.argv[2]); data.update(json.loads(sys.argv[3])); "
                "tool['encrypt'](sys.argv[2], data)")
        subprocess.run(["python3", "-I", "-c", code, envtool, scope, json.dumps(values)], env=self.env,
                       check=True, capture_output=True)

    def without_taiga_env(self):
        for name in ("TAIGA_API_URL", "TAIGA_USERNAME", "TAIGA_PASSWORD"):
            self.env.pop(name, None)

    def launcher(self, *args, **extra):
        return {"type": "stdio", "command": str(self.copy / "scripts/taiga-mcp"), "args": list(args), **extra}

    def test_everything_current_is_ok_and_exits_0(self):
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.labels(result), {
            "tools": "ok", "launcher": "ok", "checkout": "ok", "taiga-mcp": "current",
            "capabilities": "ok", "template": "current", "clients": "ok", "credentials": "ok"})
        self.assertEqual(self.row(result, "tools")[1],
                         "git, uv, sops, age-keygen, direnv; codex absent, claude absent")
        self.assertEqual(self.row(result, "checkout")[1], f"{self.mcp} (.venv present)")
        self.assertEqual(self.row(result, "capabilities")[1],
                         "workflow, full, pangolin-session, pangolin-share-link, cookie-jar")
        head = self.git(self.template, "rev-parse", "HEAD")[:7]
        self.assertEqual(self.row(result, "template")[1], f"local {head}  remote {head}  {self.template} main")

    def test_a_missing_required_tool_fails_and_optional_tools_never_do(self):
        self.path = self.minimal_path(without=["uv"])
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        label, summary = self.row(result, "tools")
        self.assertEqual(label, "fail")
        self.assertTrue(summary.startswith("missing uv (found git, sops, age-keygen, direnv)"), summary)
        self.assertIn("next: uv: install uv: https://docs.astral.sh/uv/", result.stdout)

        self.path = self.minimal_path()
        (Path(self.path) / "uv").write_text("#!/bin/sh\n")
        (Path(self.path) / "uv").chmod(0o755)
        self.stub("claude")
        result = self.doctor()
        self.assertEqual(self.row(result, "tools"), ("ok", "git, uv, sops, age-keygen, direnv; codex absent, claude"))

    def test_a_checkout_the_launcher_refuses_fails_the_checkout_row(self):
        default = self.home / "work/utils/pytaiga-mcp"
        pinned = self.tmp / "pinned"
        (pinned / "src").mkdir(parents=True)
        (pinned / ".installed").write_text("ec361ec5b1e0f00d ab12cd34 mcp[cli]>=1.2,<2\n")
        cases = {
            str(self.tmp / "nowhere"): ("missing", ["next: dv taiga-mcp install"]),
            "rel/dir": ("unusable", [
                "note: PYTAIGA_MCP_HOME must be an absolute path, not rel/dir; dv taiga-mcp will not start",
                f"next: set PYTAIGA_MCP_HOME to an absolute path (export PYTAIGA_MCP_HOME={default})"
                " or unset it"]),
            str(pinned): ("unusable", ["note: install written by another project's pinned installer",
                                       "next: unset PYTAIGA_MCP_HOME or set it to a checkout from"
                                       " dv taiga-mcp install"]),
        }
        for home, (status, lines) in cases.items():
            with self.subTest(home):
                self.env["PYTAIGA_MCP_HOME"] = home
                result = self.doctor()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.row(result, "checkout")[0], "fail")
                self.assertEqual(self.row(result, "taiga-mcp"), (status, ""))
                self.assertIn("note: see the checkout row", result.stdout)
                for line in lines:
                    self.assertIn(" " * 14 + line, result.stdout)
                    # The fix is printed once, under the checkout row.
                    self.assertEqual(result.stdout.count(line), 1, line)

        self.env["PYTAIGA_MCP_HOME"] = str(self.mcp)
        shutil.rmtree(self.mcp / ".venv")
        result = self.doctor()
        self.assertEqual(self.row(result, "taiga-mcp")[0], "unusable")
        self.assertIn("next: dv taiga-mcp install", result.stdout)

    def test_a_checkout_behind_its_upstream_passes_the_update_check_lines_through(self):
        local = self.git(self.mcp, "rev-parse", "HEAD")
        remote = self.fork_commit("src/server_full.py", "full with a fix\n")
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "taiga-mcp"), (
            "behind", f"local {local[:7]} (2.1.6)  remote {remote[:7]} (2.1.6)  origin/main  {self.mcp}"))
        indent = " " * 14
        self.assertIn(f"{indent}note: same version 2.1.6, different commits: the version does not show"
                      f" which fixes you have\n{indent}note: 1 commit behind\n"
                      f"{indent}next: git -C {self.mcp} pull --ff-only && dv taiga-mcp install\n"
                      f"{indent}next: restart Claude Code / Codex\n", result.stdout)

    def test_a_template_behind_needs_dv_update(self):
        self.template_commit("later.txt")
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "template")[0], "behind")
        self.assertIn(" " * 14 + "next: dv update\n", result.stdout)

    def test_help_documents_the_flags_and_bad_arguments_are_usage_errors(self):
        result = self.doctor("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for text in ("--scope", "--project", "--timeout", "--proxy-address", "--resolver", "Exit codes",
                     "3 nothing fails"):
            self.assertIn(text, result.stdout)
        for args in (["--bogus"], ["--timeout", "0"], ["--timeout", "-1"], ["--timeout", "abc"],
                     ["--scope", "nope"]):
            with self.subTest(args):
                result = self.doctor(*args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")

        result = self.doctor(command=[str(self.copy / "bin/dv"), "doctor", "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("usage: doctor"), result.stdout)

    def test_without_git_the_update_checks_are_unknown_not_a_traceback(self):
        self.path = self.minimal_path(without=["git"])
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "tools")[0], "fail")
        for name in ("taiga-mcp", "template"):
            label, summary = self.row(result, name)
            self.assertEqual(label, "unknown", name)
            self.assertTrue(summary.startswith("FileNotFoundError: "), summary)

    def test_the_timeout_reaches_the_update_check(self):
        pidfile = self.tmp / "hang.pid"
        script = self.tmp / "hang"
        script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec {shutil.which('sleep')} 60\n")
        script.chmod(0o755)
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.ext.allow",
                        GIT_CONFIG_VALUE_0="always")
        self.git(self.mcp, "remote", "set-url", "origin", f"ext::{script}")

        started = time.monotonic()
        result = self.doctor("--timeout", "1")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "taiga-mcp")[0], "unavailable")
        self.assertIn(f"note: fetching ext::{script} timed out after 1 s", result.stdout)
        pid = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, 9)
        self.fail(f"the transport process {pid} outlived the timeout")


    def test_clients_lists_every_launcher_entry_in_source_order(self):
        launcher = self.copy / "scripts/taiga-mcp"
        self.register(mcp_json={"taiga-py": {"command": "scripts/taiga-mcp", "args": ["full"]},
                                "other": {"command": "npx", "args": ["x"]}},
                      claude={"taiga-py": self.launcher("workflow", "project/x",
                                                        env={"OTHER": "env-SECRET-6"})},
                      claude_local={"taiga-local": self.launcher("full")},
                      codex=f'[mcp_servers.taiga-py]\ncommand = "{launcher}"\nargs = ["full"]\n')
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        label, summary = self.row(result, "clients")
        self.assertEqual(label, "ok")
        self.assertEqual(summary, f"claude project taiga-py: {launcher} full")
        self.assertIn("\n" + " " * 26 + f"claude user taiga-py: {launcher} workflow project/x\n"
                      + " " * 26 + f"claude local taiga-local: {launcher} full\n"
                      + " " * 26 + f"codex user taiga-py: {launcher} full\n", result.stdout)
        self.assertIn("note: Claude reports taiga-py at both user and project scope", result.stdout)
        self.assertNotIn("npx", result.stdout)
        self.assertNotIn("someone@example.com", result.stdout)

    def test_a_broken_or_credential_bearing_entry_fails(self):
        self.register(claude={"gone": self.launcher("full", command=str(self.tmp / "old/scripts/taiga-mcp")),
                              "mode": self.launcher("stdio"),
                              "creds": self.launcher("full", env={"TAIGA_PASSWORD": "pw-SECRET-1",
                                                                  "PANGOLIN_SESSION_TOKEN": "tok-SECRET-2"})})
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "clients")[0], "fail")
        self.assertIn(f"note: claude user gone: {self.tmp / 'old/scripts/taiga-mcp'} is not an executable file",
                      result.stdout)
        self.assertIn(f"next: claude mcp remove -s user gone && claude mcp add -s user gone --"
                      f" {self.copy / 'scripts/taiga-mcp'} full", result.stdout)
        self.assertIn("note: claude user mode: the first argument must be workflow or full, not stdio",
                      result.stdout)
        self.assertIn("note: claude user creds: its env sets PANGOLIN_SESSION_TOKEN, TAIGA_PASSWORD",
                      result.stdout)
        self.assertIn("next: remove PANGOLIN_SESSION_TOKEN, TAIGA_PASSWORD from the claude user creds env",
                      result.stdout)

    def test_codex_without_a_taiga_py_entry_fails_and_a_malformed_config_is_unknown(self):
        self.stub("codex")
        self.register(codex='[mcp_servers.other]\ncommand = "npx"\n')
        result = self.doctor()
        self.assertEqual(self.row(result, "clients")[0], "fail", result.stdout)
        self.assertIn("next: dv taiga-mcp install", result.stdout)

        (Path(self.path) / "codex").unlink()
        self.register(codex='[mcp_servers.taiga-py\ncommand = "env-SECRET-6"\n')
        result = self.doctor()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "clients")[0], "unknown")
        self.assertRegex(result.stdout, r"note: .*/\.codex/config\.toml could not be parsed"
                                        r" \(line 1, column \d+\)")

    def test_claude_config_dir_and_codex_home_redirect_the_reads(self):
        self.register(claude={"in-home": self.launcher("full")})
        self.env.update(CLAUDE_CONFIG_DIR=str(self.home / "claude-config"),
                        CODEX_HOME=str(self.home / "codex-home"))
        self.register(claude={"in-dir": self.launcher("full")},
                      codex=f'[mcp_servers.taiga-py]\ncommand = "{self.copy / "scripts/taiga-mcp"}"\n'
                            'args = ["workflow"]\n')
        result = self.doctor()
        self.assertIn("claude user in-dir:", result.stdout)
        self.assertIn("codex user taiga-py:", result.stdout)
        self.assertNotIn("in-home", result.stdout)


    def test_the_environment_is_the_source_when_all_three_are_set_and_no_scope_is_named(self):
        self.env["PANGOLIN_SESSION_TOKEN"] = "tok-SECRET-2"
        self.env["PANGOLIN_DASHBOARD_URL"] = "https://pangolin.example"
        result = self.doctor()
        self.assertEqual(self.row(result, "credentials"), (
            "ok", "environment (TAIGA_API_URL, TAIGA_USERNAME, TAIGA_PASSWORD set); Pangolin: session"))
        self.assertIn("note: Taiga at http://localhost:9\n", result.stdout)
        self.assertNotIn("/api/v1", result.stdout)

        self.env["TAIGA_API_URL"] = "https://user:pw-SECRET-1@taiga.example/api/v1?x=env-SECRET-6"
        result = self.doctor()
        self.assertIn("note: Taiga at https://taiga.example\n", result.stdout)

    def test_a_vault_scope_missing_a_setting_fails_with_the_command_that_sets_it(self):
        self.vault("project/p", {"TAIGA_API_URL": "http://localhost:9/api/v1", "TAIGA_USERNAME": "jon"})
        self.watched.append(self.copy / "secrets")
        result = self.doctor("--scope", "project/p")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "credentials"), (
            "fail", "vault scope project/p (TAIGA_API_URL set, TAIGA_USERNAME set, TAIGA_PASSWORD missing);"
                    " Pangolin: none"))
        self.assertIn("next: dv set project/p TAIGA_PASSWORD\n", result.stdout)

        # Without --scope and without all three in the environment, the launcher uses profile.
        self.without_taiga_env()
        self.vault("profile", {"TAIGA_API_URL": "http://localhost:9/api/v1", "TAIGA_USERNAME": "jon",
                               "TAIGA_PASSWORD": "pw-SECRET-1"})
        self.env["TAIGA_USERNAME"] = "someone-else"
        result = self.doctor()
        self.assertEqual(self.row(result, "credentials")[1],
                         "vault scope profile (TAIGA_API_URL, TAIGA_USERNAME, TAIGA_PASSWORD set); Pangolin: none")

    def test_each_pangolin_kind_is_named_and_a_session_needs_a_dashboard(self):
        kinds = {
            "session": ({"PANGOLIN_SESSION_TOKEN": "tok-SECRET-2",
                         "PANGOLIN_DASHBOARD_URL": "https://pangolin.example"}, "ok"),
            "session without a dashboard": ({"PANGOLIN_SESSION_TOKEN": "tok-SECRET-2"}, "fail"),
            "share-link": ({"PANGOLIN_RESOURCE_TOKEN": "tok-SECRET-2"}, "ok"),
            "header tokens": ({"PANGOLIN_ACCESS_TOKEN_ID": "id", "PANGOLIN_ACCESS_TOKEN": "tok-SECRET-2"}, "ok"),
            "none": ({}, "ok"),
        }
        for name, (settings, level) in kinds.items():
            with self.subTest(name):
                env = {key: value for key, value in self.env.items() if not key.startswith("PANGOLIN_")}
                self.env = {**env, **settings}
                result = self.doctor()
                label, summary = self.row(result, "credentials")
                self.assertEqual(label, level, result.stdout)
                self.assertTrue(summary.endswith("Pangolin: " + name.removesuffix(" without a dashboard")),
                                summary)
                if level == "fail":
                    self.assertIn("note: PANGOLIN_SESSION_TOKEN needs PANGOLIN_DASHBOARD_URL", result.stdout)
                    self.assertIn("next: dv taiga-login profile", result.stdout)
                if name == "header tokens":
                    self.assertIn("REST scripts that use taiga-session refuse header tokens", result.stdout)

    def test_vault_scopes_come_from_file_names_and_show_the_clients_that_use_them(self):
        self.vault("profile", {})
        self.vault("project/x", {"TAIGA_PASSWORD": "pw-SECRET-1"})
        self.register(mcp_json={"taiga-py": {"command": "scripts/taiga-mcp", "args": ["full"]}},
                      claude={"taiga-x": self.launcher("workflow", "project/x"),
                              "taiga-y": self.launcher("workflow", "project/y")})
        result = self.doctor()
        self.assertIn("note: vault scopes: profile (claude project taiga-py), project/x (claude user taiga-x)\n",
                      result.stdout)
        self.assertIn("note: claude user taiga-y uses project/y, which has no vault file", result.stdout)

    def test_credentials_that_need_a_capability_the_checkout_lacks_fail_capabilities(self):
        self.env.update(PANGOLIN_SESSION_TOKEN="tok-SECRET-2", PANGOLIN_DASHBOARD_URL="https://p.example")
        (self.mcp / "src/config.py").write_text("PANGOLIN_RESOURCE_TOKEN\n")
        result = self.doctor()
        self.assertEqual(self.row(result, "capabilities"), (
            "fail", "workflow, full, pangolin-share-link, cookie-jar"))
        self.assertIn("note: the Pangolin session credentials need pangolin-session, which this checkout lacks",
                      result.stdout)
        self.assertIn(f"next: git -C {self.mcp} pull --ff-only && dv taiga-mcp install", result.stdout)

        self.git(self.mcp, "checkout", "--", "src/config.py")
        (self.mcp / "src/pangolin_cookies.py").unlink()
        result = self.doctor()
        self.assertEqual(self.row(result, "capabilities")[0], "fail", result.stdout)
        self.assertIn("need cookie-jar", result.stdout)

        for name in ("PANGOLIN_SESSION_TOKEN", "PANGOLIN_DASHBOARD_URL"):
            del self.env[name]
        self.env.update(PANGOLIN_ACCESS_TOKEN_ID="id", PANGOLIN_ACCESS_TOKEN="tok-SECRET-2")
        result = self.doctor()
        self.assertEqual(self.row(result, "capabilities")[0], "ok", result.stdout)

    def test_a_vault_without_its_identity_fails_with_envtools_message(self):
        self.vault("profile", {"TAIGA_API_URL": "http://localhost:9/api/v1"})
        (self.home / ".config/sops/age/keys.txt").unlink()
        self.without_taiga_env()
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        label, summary = self.row(result, "credentials")
        self.assertEqual(label, "fail")
        self.assertTrue(summary.startswith("vault scope profile: No age identity at "), summary)

    def test_selecting_credentials_fills_the_scrub_set(self):
        env = {**self.env, "PANGOLIN_SESSION_TOKEN": "tok-SECRET-2",
               "PANGOLIN_DASHBOARD_URL": "https://pangolin.example"}
        with mock.patch.dict(os.environ, env, clear=True):
            doctor = runpy.run_path(str(self.copy / "scripts/doctor"))
            out = io.StringIO()
            report = doctor["Report"](out)
            chosen = doctor["select_credentials"](None, report)
        self.assertEqual((chosen["source"], chosen["kind"]), ("environment", "session"))
        self.assertLessEqual({"pw-SECRET-1", "tok-SECRET-2"}, report.secrets)
        self.assertNotIn("https://pangolin.example", report.secrets)
        report.scrub("auth-SECRET-4")
        report.add(doctor["Row"]("x", "fail", "saw auth-SECRET-4 and pw-SECRET-1", notes=["tok-SECRET-2"]))
        self.assertEqual(out.getvalue().splitlines(),
                         ["x             fail        saw *** and ***", " " * 14 + "note: ***"])


if __name__ == "__main__":
    unittest.main()
