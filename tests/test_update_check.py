"""Exercise update-from-template --check against throwaway template, copy and fork repositories.

Every check must leave the checked repositories byte-identical, so each test snapshots
them before and after. Upstreams are local paths; nothing touches the network.

Run with: python3 -m unittest discover -s tests
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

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
        self.assertIn("next:", result.stdout)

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

        result = self.check(copy, "--url", "https://user:s3cret-token@example.invalid/none.git")
        self.assertNotIn("s3cret-token", result.stdout + result.stderr)
        self.assertEqual(self.line(result, "template")[1], "unavailable")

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


if __name__ == "__main__":
    unittest.main()
