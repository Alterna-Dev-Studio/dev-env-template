"""Exercise update-from-template --check against throwaway template, copy and fork repositories.

Every check must leave the checked repositories byte-identical, so each test snapshots
them before and after. Upstreams are local paths; nothing touches the network.

Run with: python3 -m unittest discover -s tests
"""
import hashlib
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


def snapshot(path):
    """Digest of every file under `path`, including .git (refs, index, config, FETCH_HEAD)."""
    return {p.relative_to(path): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path(path).rglob("*") if p.is_file()}


@unittest.skipUnless(shutil.which("git"), "requires git")
class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("GIT_", "DEV_ENV_", "PYTAIGA_MCP_HOME"))}
        self.env.update(HOME=str(self.tmp), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        self.template = self.tmp / "template"
        self.template.mkdir()
        self.git(self.template, "init", "-q", "-b", "main")
        (self.template / "scripts").mkdir()
        for name in ("update-from-template", "update-check"):
            shutil.copy2(ROOT / "scripts" / name, self.template / "scripts")
        (self.template / "README.md").write_text("one\ntwo\nthree\n")
        self.commit(self.template, "initial")
        self.watched = []
        # A current Taiga MCP checkout, so template tests isolate the template's exit code.
        self.mcp = self.make_fork()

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
        """What `dv taiga-mcp install` adds: .venv/bin/python, here a stub that reports its start."""
        python = checkout / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\necho started \"$@\"\n")
        python.chmod(0o755)

    def fork_commit(self, name, text):
        (self.seed / name).write_text(text)
        self.commit(self.seed, "change " + name)
        self.git(self.seed, "push", "-q", str(self.fork), "main")
        return self.git(self.seed, "rev-parse", "HEAD")

    def copy_from_template(self):
        """What `gh repo create --template` makes: the template's files in a fresh history."""
        copy = self.tmp / "copy"
        shutil.copytree(self.template, copy, ignore=shutil.ignore_patterns(".git"))
        self.git(copy, "init", "-q", "-b", "main")
        self.commit(copy, "Initial commit")
        self.git(copy, "remote", "add", "origin", "git@github.com:someone/my-dev-env.git")
        return copy

    def linked_copy(self):
        """A copy that has run one `dv update` and merged it, so its history includes the template."""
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

    def check(self, repo, *args):
        """Run the check, asserting it leaves `repo` and every watched checkout unchanged."""
        paths = [repo, *self.watched]
        before = [snapshot(path) for path in paths]
        result = subprocess.run([str(repo / "scripts/update-from-template"), "--check", *args],
                                cwd=self.tmp, env=self.env, stdin=subprocess.DEVNULL, text=True,
                                capture_output=True)
        for path, digest in zip(paths, before):
            self.assertEqual(snapshot(path), digest, f"the check changed {path}")
        self.assertNotIn("Traceback", result.stderr)
        return result

    def line(self, result, component):
        for text in result.stdout.splitlines():
            if text.startswith(component + " "):
                return text.split()
        self.fail(f"no {component} line in:\n{result.stdout}")

    def run_suggested_update(self, result):
        """Run the taiga-mcp `next:` git commands in a shell, as a user pasting them would."""
        lines = [text.split("next: ", 1)[1] for text in result.stdout.splitlines()
                 if "next: git -C" in text]
        self.assertEqual(len(lines), 1, result.stdout)
        command = lines[0].removesuffix(" && dv taiga-mcp install")
        self.assertNotEqual(command, lines[0], "the update ends with dv taiga-mcp install")
        run = subprocess.run(["bash", "-c", command], cwd=self.tmp, env=self.env, text=True,
                             capture_output=True)
        self.assertEqual(run.returncode, 0, f"{command}\n{run.stderr}")

    def test_current_linked_copy_exits_0(self):
        copy = self.linked_copy()
        head = self.git(self.template, "rev-parse", "HEAD")[:7]

        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fields = self.line(result, "template")
        self.assertEqual(fields[1], "current")
        self.assertIn(f"local {head}  remote {head}", result.stdout)

    def test_template_two_commits_ahead_is_behind(self):
        copy = self.linked_copy()
        self.template_commit("a.txt")
        self.template_commit("b.txt")

        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "behind")
        self.assertIn("2 template commits", result.stdout)
        self.assertIn("next: dv update\n", result.stdout)

    def test_never_synced_copy_is_unlinked_and_names_its_start_commit(self):
        start = self.git(self.template, "rev-parse", "HEAD")
        copy = self.copy_from_template()
        self.template_commit("later.txt")

        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unlinked")
        self.assertIn(f"started from template commit {start[:7]}", result.stdout)
        self.assertIn("1 template commit since", result.stdout)
        self.assertIn("next: dv update\n", result.stdout)

    def test_unrelated_history_asks_for_a_base(self):
        copy = self.tmp / "copy"
        (copy / "scripts").mkdir(parents=True)
        for name in ("update-from-template", "update-check"):
            shutil.copy2(ROOT / "scripts" / name, copy / "scripts")
        (copy / "mine.txt").write_text("mine\n")
        self.git(copy, "init", "-q", "-b", "main")
        self.commit(copy, "started elsewhere")

        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unlinked")
        self.assertIn("no template commit matches this copy's first commit", result.stdout)
        self.assertIn("next: dv update --base COMMIT", result.stdout)

    def test_url_precedence(self):
        copy = self.copy_from_template()
        self.git(copy, "remote", "add", "template", str(self.template))
        result = self.check(copy)
        self.assertEqual(self.line(result, "template")[1], "unlinked", result.stdout + result.stderr)
        self.assertIn(str(self.template), self.line(result, "template"))

        self.git(copy, "remote", "remove", "template")
        self.env["DEV_ENV_TEMPLATE_URL"] = str(self.template)
        result = self.check(copy)
        self.assertEqual(self.line(result, "template")[1], "unlinked", result.stdout + result.stderr)
        self.assertIn(str(self.template), self.line(result, "template"))

        self.env["DEV_ENV_TEMPLATE_URL"] = str(self.tmp / "missing-env")
        self.git(copy, "remote", "add", "template", str(self.tmp / "missing-remote"))
        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(self.line(result, "template")[1], "unlinked", result.stdout + result.stderr)
        self.assertEqual(self.git(copy, "remote", "get-url", "template"), str(self.tmp / "missing-remote"))

        result = self.check(copy)
        self.assertEqual(self.line(result, "template")[1], "unavailable")
        self.assertIn(str(self.tmp / "missing-remote"), self.line(result, "template"))

    def test_dirty_copy_is_still_checked(self):
        copy = self.linked_copy()
        (copy / "README.md").write_text("dirty\n")
        (copy / "untracked.txt").write_text("new\n")

        result = self.check(copy, "--url", str(self.template))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "current")
        self.assertIn("uncommitted changes; dv update needs a clean tree", result.stdout)

    def test_unreachable_template_is_unavailable(self):
        copy = self.copy_from_template()

        result = self.check(copy, "--url", str(self.tmp / "nonexistent"))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unavailable")
        self.assertIn("next: check the URL/network, or pass --url\n", result.stdout)

    def test_stale_remote_tracking_ref_stays_stale(self):
        copy = self.linked_copy()
        stale = self.git(copy, "rev-parse", "refs/remotes/template/main")
        self.template_commit("newer.txt")

        result = self.check(copy)
        self.assertEqual(self.line(result, "template")[1], "behind", result.stdout + result.stderr)
        self.assertEqual(self.git(copy, "rev-parse", "refs/remotes/template/main"), stale)

    def test_credentials_in_the_url_are_not_printed(self):
        copy = self.copy_from_template()
        self.env["GIT_ALLOW_PROTOCOL"] = "file"  # refuse https without touching the network

        for url, shown in (("https://user:s3cret-token@example.invalid/none.git",
                            "https://example.invalid/none.git"),
                           ("https://example.invalid/none.git?token=s3cret-token#s3cret-token",
                            "https://example.invalid/none.git"),
                           ("ext::sh -c s3cret-token", "ext::(hidden)")):
            result = self.check(copy, "--url", url)
            self.assertNotIn("s3cret-token", result.stdout + result.stderr, url)
            self.assertEqual(self.line(result, "template")[1], "unavailable", url)
            self.assertIn(shown, self.line(result, "template"), url)

        # A helper that runs and fails can echo a later argument on stderr.
        self.env["GIT_ALLOW_PROTOCOL"] = "file:ext"
        result = self.check(copy, "--url", "ext::sh -c s3cret-token")
        self.assertNotIn("s3cret-token", result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unavailable")
        self.assertIn("ext::(hidden)", self.line(result, "template"))
        self.env["GIT_ALLOW_PROTOCOL"] = "file"

        self.git(self.mcp, "remote", "set-url", "origin",
                 "https://example.invalid/mcp.git?access_token=s3cret-token")
        result = self.check(copy)
        self.assertNotIn("s3cret-token", result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unavailable")

    def test_base_with_check_is_a_usage_error_and_help_documents_it(self):
        copy = self.copy_from_template()
        result = self.check(copy, "--base", "HEAD")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: update-from-template", result.stderr)

        result = subprocess.run([str(ROOT / "scripts/update-from-template"), "--help"], env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check", result.stdout)
        self.assertIn("Exit codes", result.stdout)

    def test_the_template_itself_is_compared_as_an_ordinary_checkout(self):
        self.template_commit("ahead.txt")
        upstream = self.tmp / "upstream.git"
        self.git(self.tmp, "clone", "-q", "--bare", str(self.template), str(upstream))
        self.git(self.template, "reset", "-q", "--hard", "HEAD~1")
        self.git(self.template, "remote", "add", "origin",
                 "git@github.com:Alterna-Dev-Studio/dev-env-template.git")

        result = self.check(self.template, "--url", str(upstream))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "behind")
        self.assertIn("this checkout is the template", result.stdout)
        self.assertIn("next: git pull --ff-only", result.stdout)

        self.template_commit("mine.txt")
        result = self.check(self.template, "--url", str(upstream))
        self.assertEqual(self.line(result, "template")[1], "diverged", result.stdout)
        self.assertEqual(result.returncode, 1)

    def test_mcp_same_version_different_commits_is_behind(self):
        copy = self.linked_copy()
        local = self.git(self.mcp, "rev-parse", "HEAD")
        remote = self.fork_commit("src/server_full.py", "full with a fix\n")

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "current")
        self.assertEqual(self.line(result, "taiga-mcp")[1], "behind")
        self.assertIn(f"local {local[:7]} (2.1.6)  remote {remote[:7]} (2.1.6)  origin/main  {self.mcp}",
                      result.stdout)
        self.assertIn("same version 2.1.6, different commits", result.stdout)
        self.assertIn(f"next: git -C {self.mcp} pull --ff-only && dv taiga-mcp install", result.stdout)
        self.assertIn("restart Claude Code / Codex", result.stdout)
        self.assertNotIn("uv.lock differs", result.stdout)

    def test_mcp_ahead_exits_0_and_diverged_exits_1(self):
        copy = self.linked_copy()
        (self.mcp / "local.txt").write_text("mine\n")
        self.commit(self.mcp, "local change")

        result = self.check(copy)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "ahead")

        self.fork_commit("src/server_full.py", "upstream change\n")
        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "diverged")
        self.assertIn("reconcile them by hand", result.stdout)

    def test_mcp_path_resolution_matches_the_launcher(self):
        copy = self.linked_copy()
        default = self.tmp / "work/utils/pytaiga-mcp"
        default.parent.mkdir(parents=True)
        self.git(self.tmp, "clone", "-q", str(self.fork), str(default))
        self.add_venv(default)
        self.watched.append(default)
        del self.env["PYTAIGA_MCP_HOME"]
        result = self.check(copy)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "current")
        self.assertIn(str(default), self.line(result, "taiga-mcp"))

        self.env["PYTAIGA_MCP_HOME"] = "~/mcp"
        result = self.check(copy)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "current", result.stdout)
        self.assertIn(str(self.mcp), self.line(result, "taiga-mcp"))

        self.env["PYTAIGA_MCP_HOME"] = "relative/dir"
        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unusable")
        self.assertIn("note: PYTAIGA_MCP_HOME must be an absolute path, not relative/dir", result.stdout)
        self.assertIn(f"next: set PYTAIGA_MCP_HOME to an absolute path"
                      f" (export PYTAIGA_MCP_HOME={default}) or unset it", result.stdout)

    def test_missing_mcp_checkout_needs_an_install(self):
        copy = self.linked_copy()
        self.env["PYTAIGA_MCP_HOME"] = str(self.tmp / "nowhere")

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "missing")
        self.assertIn("next: dv taiga-mcp install", result.stdout)

    def test_a_directory_that_is_not_a_checkout_is_unusable(self):
        copy = self.linked_copy()
        other = self.tmp / "other"
        other.mkdir()
        self.env["PYTAIGA_MCP_HOME"] = str(other)

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unusable")
        self.assertIn(f"note: {other} is not a pytaiga-mcp checkout", result.stdout)
        self.assertIn(f"next: move {other} aside and run dv taiga-mcp install,"
                      " or set PYTAIGA_MCP_HOME to a pytaiga-mcp checkout", result.stdout)

    def test_a_checkout_without_its_virtual_environment_is_unusable(self):
        copy = self.linked_copy()
        shutil.rmtree(self.mcp / ".venv")

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unusable")
        self.assertIn(f"note: {self.mcp / '.venv/bin/python'} is missing; dv taiga-mcp will not start",
                      result.stdout)
        self.assertIn("next: dv taiga-mcp install\n", result.stdout)

    def test_the_check_and_the_launcher_agree_on_whether_the_checkout_is_usable(self):
        """For each layout, the launcher starts in both modes exactly when the check does not ask for a fix."""
        copy = self.linked_copy()
        self.env.update(TAIGA_API_URL="http://taiga.invalid/api/v1", TAIGA_USERNAME="u",
                        TAIGA_PASSWORD="p")
        layouts = {"usable checkout": str(self.mcp), "relative path": "relative/dir",
                   "missing": str(self.tmp / "nowhere")}
        empty = self.tmp / "empty"
        empty.mkdir()
        layouts["empty directory"] = str(empty)
        afile = self.tmp / "a-file"
        afile.write_text("not a directory\n")
        layouts["a file"] = str(afile)
        pinned = self.tmp / "pinned"
        (pinned / "src/src").mkdir(parents=True)
        (pinned / "src/src/server.py").write_text("server\n")
        (pinned / "venv/bin").mkdir(parents=True)
        (pinned / "venv/bin/python").write_text("")
        (pinned / ".installed").write_text("ec361ec5b1e0f00d ab12cd34 mcp[cli]>=1.2,<2\n")
        layouts["pinned install"] = str(pinned)
        novenv = self.tmp / "novenv"
        self.git(self.tmp, "clone", "-q", str(self.fork), str(novenv))
        layouts["checkout without .venv"] = str(novenv)
        noworkflow = self.tmp / "noworkflow"
        self.git(self.tmp, "clone", "-q", str(self.fork), str(noworkflow))
        self.add_venv(noworkflow)
        (noworkflow / "src/server_workflow.py").unlink()
        layouts["checkout without server_workflow.py"] = str(noworkflow)
        exported = self.tmp / "exported"
        shutil.copytree(self.mcp, exported, ignore=shutil.ignore_patterns(".git"))
        layouts["copy without Git"] = str(exported)

        for name, home in layouts.items():
            with self.subTest(name):
                self.env["PYTAIGA_MCP_HOME"] = home
                starts = []
                for mode in ("workflow", "full"):
                    launch = subprocess.run([str(ROOT / "scripts/taiga-mcp"), mode], cwd=self.tmp,
                                            env=self.env, stdin=subprocess.DEVNULL, text=True,
                                            capture_output=True)
                    starts.append(launch.stdout.startswith("started"))
                status = self.line(self.check(copy), "taiga-mcp")[1]
                if all(starts):
                    self.assertNotIn(status, ("unusable", "missing"), f"{name}: the launcher starts")
                else:
                    self.assertIn(status, ("unusable", "missing"), f"{name}: the launcher refuses")

    def test_detached_mcp_checkout_is_compared_with_the_default_branch(self):
        copy = self.linked_copy()
        local = self.git(self.mcp, "rev-parse", "HEAD")
        self.git(self.mcp, "checkout", "-q", "--detach", "HEAD~0")
        self.fork_commit("src/server_full.py", "upstream change\n")

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "behind")
        self.assertIn("origin/main", self.line(result, "taiga-mcp"))
        self.assertIn(f"pinned at {local[:7]} (detached HEAD)", result.stdout)
        self.assertIn(f"git -C {self.mcp} switch main && git -C {self.mcp} pull --ff-only", result.stdout)

    def test_an_mcp_checkout_with_no_commits_is_unavailable(self):
        copy = self.linked_copy()
        empty = self.tmp / "empty-mcp"
        shutil.copytree(self.seed, empty, ignore=shutil.ignore_patterns(".git"))
        self.add_venv(empty)
        self.git(empty, "init", "-q", "-b", "main")
        self.git(empty, "remote", "add", "origin", str(self.fork))
        self.env["PYTAIGA_MCP_HOME"] = str(empty)
        self.watched.append(empty)

        result = self.check(copy)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unavailable")
        self.assertIn(f"note: {empty} has no commits", result.stdout)

    def test_another_projects_pinned_install_is_unusable(self):
        copy = self.linked_copy()
        pinned = self.tmp / "pinned"
        (pinned / "src").mkdir(parents=True)
        (pinned / ".installed").write_text("ec361ec5b1e0f00d ab12cd34 mcp[cli]>=1.2,<2\n")
        self.watched.append(pinned)
        self.env["PYTAIGA_MCP_HOME"] = str(pinned)

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        fields = self.line(result, "taiga-mcp")
        self.assertEqual(fields[1], "unusable")
        self.assertIn("ec361ec", fields)
        self.assertIn("another project's pinned installer", result.stdout)
        self.assertIn("next: unset PYTAIGA_MCP_HOME or set it to a checkout from dv taiga-mcp install",
                      result.stdout)

    def test_unreachable_mcp_origin_still_reports_the_template(self):
        copy = self.linked_copy()
        self.git(self.mcp, "remote", "set-url", "origin", str(self.tmp / "gone.git"))

        result = self.check(copy)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "current")
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unavailable")

    def test_needing_action_wins_over_not_compared(self):
        copy = self.linked_copy()
        self.template_commit("later.txt")
        self.git(self.mcp, "remote", "set-url", "origin", str(self.tmp / "gone.git"))

        result = self.check(copy)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "behind")
        self.assertEqual(self.line(result, "taiga-mcp")[1], "unavailable")

    def test_branch_without_upstream_is_compared_with_origin(self):
        copy = self.linked_copy()
        self.git(self.mcp, "switch", "-q", "-c", "local-work")
        remote = self.fork_commit("src/server_full.py", "upstream change\n")

        result = self.check(copy)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "behind", result.stdout + result.stderr)
        self.assertIn("branch local-work has no upstream; compared with origin/main", result.stdout)
        self.assertNotIn("pull --ff-only", result.stdout)
        self.assertIn(f"next: git -C {self.mcp} fetch origin main && git -C {self.mcp} merge --ff-only"
                      " origin/main && dv taiga-mcp install", result.stdout)
        self.run_suggested_update(result)
        self.assertEqual(self.git(self.mcp, "rev-parse", "HEAD"), remote)

    def test_suggested_commands_quote_an_mcp_path_with_spaces(self):
        copy = self.linked_copy()
        spaced = self.tmp / "my mcp"
        self.git(self.tmp, "clone", "-q", str(self.fork), str(spaced))
        self.add_venv(spaced)
        self.env["PYTAIGA_MCP_HOME"] = str(spaced)
        self.watched.append(spaced)
        remote = self.fork_commit("src/server_full.py", "upstream change\n")

        result = self.check(copy)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "behind", result.stdout + result.stderr)
        self.assertIn(f"next: git -C '{spaced}' pull --ff-only && dv taiga-mcp install", result.stdout)
        self.run_suggested_update(result)
        self.assertEqual(self.git(spaced, "rev-parse", "HEAD"), remote)

        (spaced / "local.txt").write_text("mine\n")
        self.commit(spaced, "local change")
        self.fork_commit("src/server_workflow.py", "another upstream change\n")
        result = self.check(copy)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "diverged", result.stdout + result.stderr)
        self.assertIn(f"git -C '{spaced}' log --oneline --left-right HEAD...origin/main", result.stdout)

    def test_dirty_mcp_checkout_adds_a_note_only(self):
        copy = self.linked_copy()
        (self.mcp / "src/server_full.py").write_text("edited\n")
        (self.mcp / "scratch.txt").write_text("scratch\n")

        result = self.check(copy)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "current")
        self.assertIn("uncommitted changes in the checkout", result.stdout)

    def hanging_remote(self):
        """An ext:: URL whose command records its pid and never answers, so git waits on it."""
        pidfile = self.tmp / "hang.pid"
        script = self.tmp / "hang"
        script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 60\n")
        script.chmod(0o755)
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="protocol.ext.allow",
                        GIT_CONFIG_VALUE_0="always")
        return f"ext::{script}", pidfile

    def assert_stopped(self, pidfile):
        """The hanging transport was killed along with git, not left running."""
        pid = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, 9)
        self.fail(f"the transport process {pid} outlived the timeout")

    def test_hanging_template_remote_is_unavailable_after_the_timeout(self):
        copy = self.copy_from_template()
        url, pidfile = self.hanging_remote()

        started = time.monotonic()
        result = self.check(copy, "--url", url, "--timeout", "1")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unavailable")
        self.assertIn("fetching ext::(hidden) timed out after 1 s", result.stdout)
        self.assertNotIn(url, result.stdout)
        self.assertLess(elapsed, 15)
        self.assert_stopped(pidfile)

    def test_hanging_mcp_remote_is_unavailable_after_the_timeout(self):
        copy = self.linked_copy()
        url, pidfile = self.hanging_remote()
        self.git(self.mcp, "remote", "set-url", "origin", url)

        for detach, message in ((False, "fetching ext::(hidden) timed out after 1 s"),
                                (True, "reading ext::(hidden) timed out after 1 s")):
            if detach:
                self.git(self.mcp, "checkout", "-q", "--detach")
            pidfile.unlink(missing_ok=True)
            started = time.monotonic()
            result = self.check(copy, "--timeout", "1")
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertEqual(self.line(result, "template")[1], "current")
            self.assertEqual(self.line(result, "taiga-mcp")[1], "unavailable")
            self.assertIn(message, result.stdout)
            self.assertLess(elapsed, 15)
            self.assert_stopped(pidfile)

    def test_bad_timeouts_are_usage_errors(self):
        copy = self.copy_from_template()
        for value in ("0", "-1", "abc", "nan", "inf", ""):
            result = self.check(copy, "--timeout", value)
            self.assertEqual(result.returncode, 2, f"--timeout {value!r}: {result.stdout}{result.stderr}")
            self.assertIn("--timeout", result.stderr)
        self.assertEqual(self.check(copy, "--timeout").returncode, 2)
        result = subprocess.run([str(copy / "scripts/update-from-template"), "--timeout", "5"],
                                cwd=copy, env=self.env, stdin=subprocess.DEVNULL, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--timeout", result.stderr)

        result = subprocess.run([str(ROOT / "scripts/update-from-template"), "--help"], env=self.env,
                                text=True, capture_output=True)
        self.assertIn("--timeout SECONDS", result.stdout)
        result = subprocess.run([str(ROOT / "scripts/update-check"), "--help"], env=self.env,
                                text=True, capture_output=True)
        self.assertIn("--timeout SECONDS", result.stdout)

    def test_the_timeout_reaches_every_git_call(self):
        """check_template() and check_taiga_mcp() give each git command the caller's timeout."""
        copy = self.linked_copy()
        self.template_commit("later.txt")
        self.fork_commit("uv.lock", "lock 2\n")
        (self.mcp / "dirty.txt").write_text("dirty\n")
        module = runpy.run_path(str(ROOT / "scripts/update-check"))
        real = subprocess.Popen
        calls = []

        class Recording(real):
            def communicate(self, *args, **kwargs):
                if self.args[:1] == ["git"]:
                    calls.append((self.args, kwargs.get("timeout")))
                return super().communicate(*args, **kwargs)

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(subprocess, "Popen", Recording):
            for timeout, expected in ((7, 7), (None, 60)):
                calls.clear()
                extra = {} if timeout is None else {"timeout": timeout}
                template = module["check_template"](copy, str(self.template), **extra)
                self.assertEqual(template["status"], "behind")
                mcp = module["check_taiga_mcp"](self.mcp, **extra)
                self.assertEqual(mcp["status"], "behind")
                self.assertIn("uncommitted changes in the checkout", mcp["notes"])
                fetches = [args for args, _ in calls if "fetch" in args]
                self.assertEqual(len(fetches), 2, "one fetch per component")
                self.assertEqual({seconds for _, seconds in calls}, {expected},
                                 [(args, seconds) for args, seconds in calls if seconds != expected])

    def test_changed_uv_lock_is_noted(self):
        copy = self.linked_copy()
        self.fork_commit("uv.lock", "lock 2\n")

        result = self.check(copy)
        self.assertEqual(self.line(result, "taiga-mcp")[1], "behind", result.stdout + result.stderr)
        self.assertIn("uv.lock differs", result.stdout)

    def test_versions_are_read_without_tomllib(self):
        """Python 3.10 has no tomllib; the check must still load and read pyproject versions."""
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            module = runpy.run_path(str(ROOT / "scripts/update-check"))
        self.assertIsNone(module["tomllib"])
        mcp_version = module["mcp_version"]
        self.assertEqual(mcp_version('[project]\nname = "pytaiga-mcp"\nversion = "2.1.6"\n'), "2.1.6")
        self.assertEqual(mcp_version("[project]\nversion='3.0'  # pinned\n"), "3.0")
        self.assertIsNone(mcp_version('[tool.uv]\nversion = "9.9"\n[project]\nname = "x"\n'))
        self.assertIsNone(mcp_version("not toml at all"))


if __name__ == "__main__":
    unittest.main()
