"""Exercise scripts/doctor against a throwaway HOME, template, copy and pytaiga-mcp fork.

Doctor must change nothing, so each run snapshots the HOME, the copy and the checkout
before and after. Every secret has a distinctive value that must never reach stdout or
stderr. Upstreams are local paths; nothing touches the network.

Run with: python3 -m unittest discover -s tests
"""
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TLS = Path(__file__).resolve().parent / "fixtures/tls"
SCRIPTS = ("doctor", "update-check", "update-from-template", "envtool", "setup", "taiga-mcp",
           "taiga-session")
SECRETS = ("pw-SECRET-1", "tok-SECRET-2", "cookie-SECRET-3", "auth-SECRET-4", "sess-SECRET-5",
           "env-SECRET-6")
# What doctor and the scripts it starts run; the rest of the PATH is hidden from them.
HOST_TOOLS = ("python3", "git", "sh", "sops", "age-keygen")
STUB_TOOLS = ("uv", "direnv", "sops", "age-keygen")
STRIPPED = ("SOPS_", "XDG_", "TAIGA_", "PANGOLIN_", "PYTAIGA_MCP_HOME", "DEV_ENV_", "GIT_", "CODEX_HOME",
            "CLAUDE_CONFIG_DIR", "PYTHONPATH", "DV_PIN_HOSTS", "SSL_CERT_FILE")


# The fake pytaiga-mcp. Knobs are files in $FAKE_KNOBS, so the watched checkout never changes.
FAKE_COOKIES = '''"""Fake src.pangolin_cookies: on a Pangolin redirect, visit the dashboard and store psess."""
import argparse, http.cookiejar, os, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

EXPIRED = ("Pangolin session expired or has no access to this resource; "
           "sign in again with dv taiga-login (or pangolin-login)")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get(url, headers=None):
    request = urllib.request.Request(url, headers={"X-Fake-Mcp": "handshake", **(headers or {})})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
            return response.status, response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.headers


def handshake(host):
    """The psess cookie value, or None when Taiga is not behind Pangolin; ValueError on failure."""
    host = host.rstrip("/")
    status, headers = get(host + "/", {"Accept": "text/html"})
    if status not in (301, 302, 303, 307, 308):
        return None
    if (Path(os.environ["FAKE_KNOBS"]) / "expired").exists():
        raise ValueError(EXPIRED)
    token = os.environ.get("PANGOLIN_SESSION_TOKEN") or os.environ.get("PANGOLIN_RESOURCE_TOKEN")
    get(headers["Location"], {"Cookie": f"p_session_token={token}"})
    get(host + "/__handshake")
    return "cookie-SECRET-3"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cookie-jar", required=True)
    parser.add_argument("--host")
    args = parser.parse_args()
    host = args.host or os.environ["TAIGA_API_URL"]
    try:
        value = handshake(host)
    except ValueError as error:
        print(f"pangolin_cookies: {error}", file=sys.stderr)
        return 1
    jar = http.cookiejar.MozillaCookieJar()
    if value:
        name = urllib.parse.urlsplit(host).hostname
        domain = name if "." in name else name + ".local"
        jar.set_cookie(http.cookiejar.Cookie(0, "psess", value, None, False, domain, False, False, "/", True,
                                             False, None, True, None, None, {}))
    jar.save(args.cookie_jar, ignore_discard=True, ignore_expires=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

FAKE_SERVER = '''"""Fake pytaiga-mcp stdio server: the mode's tools, signing in to TAIGA_API_URL with urllib."""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.pangolin_cookies import NoRedirect, handshake

MODE = "full" if Path(__file__).name == "server_full.py" else "workflow"
KNOBS = Path(os.environ["FAKE_KNOBS"])
TOOLS = {"full": ["login", "get_default_session", "get_project", "get_project_by_slug"],
         "workflow": ["login", "get_default_session", "get_project_overview"]}[MODE]
TOOLS = [name for name in TOOLS if not (KNOBS / f"no-{name}").exists()]
STATE = {}


def log(**entry):
    with open(os.environ["FAKE_MCP_LOG"], "a") as out:
        out.write(json.dumps({"mode": MODE, "pinned": bool(os.environ.get("DV_PIN_HOSTS")),
                              "pythonpath": os.environ.get("PYTHONPATH"), **entry}) + "\\n")


def api(path, method="GET", payload=None):
    headers = {"Accept": "application/json", "X-Fake-Mcp": MODE}
    if STATE.get("cookie"):
        headers["Cookie"] = f"psess={STATE['cookie']}"
    if os.environ.get("PANGOLIN_ACCESS_TOKEN"):
        headers.update({"P-Access-Token-Id": os.environ["PANGOLIN_ACCESS_TOKEN_ID"],
                        "P-Access-Token": os.environ["PANGOLIN_ACCESS_TOKEN"]})
    if STATE.get("token"):
        headers["Authorization"] = f"Bearer {STATE['token']}"
    data = json.dumps(payload).encode() if payload is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(os.environ["TAIGA_API_URL"].rstrip("/") + path, data=data,
                                     method=method, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, None


def sign_in():
    try:
        if os.environ.get("PANGOLIN_SESSION_TOKEN") or os.environ.get("PANGOLIN_RESOURCE_TOKEN"):
            STATE["cookie"] = handshake(os.environ["TAIGA_API_URL"])
        status, body = api("/api/v1/auth", "POST", {"type": "normal", "username": os.environ["TAIGA_USERNAME"],
                                                   "password": os.environ["TAIGA_PASSWORD"]})
    except (OSError, ValueError):
        return False
    if status == 200:
        STATE["token"] = body["auth_token"]
    return status == 200


def tool(name, arguments):
    log(tool=name, arguments=arguments)
    if name == "get_default_session":
        if (KNOBS / "no-session").exists() or not sign_in():
            return {"status": "unavailable", "message": "No default session."}
        return {"session_id": "sess-SECRET-5", "status": "active", "auto_authenticated": True}
    project = str(arguments.get("project_id") or arguments.get("slug") or arguments.get("project"))
    path = f"/api/v1/projects/{project}" if project.isdigit() else \\
        "/api/v1/projects/by_slug?" + urllib.parse.urlencode({"slug": project})
    status, body = api(path)
    if status != 200:
        raise RuntimeError(f"API Error {status}: ")
    return {"project": body, "team": []} if name == "get_project_overview" else body


def main():
    if (KNOBS / "hang").exists():
        (KNOBS / "hang.pid").write_text(str(os.getpid()))
        time.sleep(60)
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method, params = message["method"], message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake-taiga", "version": "0"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in TOOLS]}
        else:
            try:
                text, error = json.dumps(tool(params["name"], params.get("arguments") or {})), False
            except Exception as failure:
                text, error = f"Error executing tool {params['name']}: {failure}", True
            result = {"content": [{"type": "text", "text": text}], "isError": error}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


main()
'''

PROJECT = {"id": 39, "slug": "alterna-dev-studio", "name": "Alterna Dev Studio"}


ENV_PANGOLIN_FIX = ("set or renew the PANGOLIN_* settings in the environment,"
                    " or unset TAIGA_API_URL, TAIGA_USERNAME and TAIGA_PASSWORD to use the vault")


class Fake:
    """A loopback HTTP(S) server that records (server, method, path, headers, body)."""

    def __init__(self, test, name, tls=None):
        self.name, self.requests = name, test.requests
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=None, headers=()):
                data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                fake.requests.append((fake.name, self.command, self.path, dict(self.headers), body))
                fake.handle(self, urllib.parse.urlsplit(self.path))

            do_GET = do_POST = handle_any

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(TLS / f"{tls}.pem", TLS / f"{tls}.key")
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_port
        self.origin = f"{'https' if tls else 'http'}://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def handle(self, handler, url):
        handler.reply(200, b"<html>dashboard</html>")


class FakeTaiga(Fake):
    """`direct` answers everyone; `proxy` is Taiga behind Pangolin, redirecting to `dashboard`."""

    def __init__(self, test, name, mode="direct", dashboard=None, tls=None):
        self.mode, self.dashboard = mode, dashboard
        self.auth_status, self.auth_body = 200, {"auth_token": "auth-SECRET-4"}
        super().__init__(test, name, tls)

    def handle(self, handler, url):
        headers = handler.headers
        passed = self.mode == "direct" or "psess=cookie-SECRET-3" in (headers.get("Cookie") or "") or (
            headers.get("P-Access-Token-Id") == "id" and headers.get("P-Access-Token") == "tok-SECRET-2")
        if url.path == "/":
            if passed:
                handler.reply(200, b"<html>taiga</html>")
            else:
                handler.reply(302, headers=[("Location", f"{self.dashboard}/auth/resource/x")])
        elif url.path == "/__handshake":
            handler.reply(302, headers=[("Location", "/")])
        elif not passed:
            handler.reply(401)
        elif url.path == "/api/v1/auth":
            body = self.auth_body.encode() if isinstance(self.auth_body, str) else self.auth_body
            handler.reply(self.auth_status, body)
        elif headers.get("Authorization") != "Bearer auth-SECRET-4":
            handler.reply(401, {"detail": "Authentication credentials were not provided."})
        elif url.path == "/api/v1/users/me":
            handler.reply(200, {"username": "jon", "id": 5, "email": "jon-SECRET@example.com"})
        elif url.path == "/api/v1/projects/39" or (
                url.path == "/api/v1/projects/by_slug" and url.query == "slug=alterna-dev-studio"):
            handler.reply(200, PROJECT)
        else:
            handler.reply(404, {"_error_message": "No Project matches the given query."})


class FakeResolver(Fake):
    """DNS-over-HTTPS JSON: answers every A query with `addresses`."""

    def __init__(self, test, addresses):
        self.addresses = addresses
        super().__init__(test, "doh")

    def handle(self, handler, url):
        query = dict(urllib.parse.parse_qsl(url.query))
        answers = [{"name": query["name"], "type": 1, "TTL": 60, "data": address}
                   for address in self.addresses if query.get("type") == "A"]
        handler.reply(200, {"Status": 0, "Answer": answers})


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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
        # The LAN: Taiga answers directly, and public DNS gives the same address (no Pangolin).
        self.requests = []
        self.knobs = self.tmp / "knobs"
        self.knobs.mkdir()
        self.mcp_log = self.tmp / "mcp.log"
        self.lan = FakeTaiga(self, "lan")
        self.doh = FakeResolver(self, ["127.0.0.1"])
        self.env.update(TAIGA_API_URL=f"http://localhost:{self.lan.port}", TAIGA_USERNAME="jon",
                        TAIGA_PASSWORD="pw-SECRET-1", FAKE_KNOBS=str(self.knobs), FAKE_MCP_LOG=str(self.mcp_log))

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
        (self.seed / "src/server_workflow.py").write_text(FAKE_SERVER)
        (self.seed / "src/server_full.py").write_text(FAKE_SERVER)
        (self.seed / "src/__init__.py").write_text("")
        (self.seed / "src/config.py").write_text("PANGOLIN_SESSION_TOKEN\nPANGOLIN_RESOURCE_TOKEN\n")
        (self.seed / "src/pangolin_cookies.py").write_text(FAKE_COOKIES)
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
        if not {"--resolver", "--proxy-address", "--help"} & set(args):
            args = (*args, "--resolver", f"{self.doh.origin}/dns-query")
        before = [snapshot(path) for path in self.watched]
        result = subprocess.run(command or [str(self.copy / "scripts/doctor"), *args], cwd=self.tmp,
                                env={**self.env, "PATH": self.path}, stdin=subprocess.DEVNULL,
                                text=True, capture_output=True, timeout=120)
        for path, digest in zip(self.watched, before):
            self.assertEqual(snapshot(path), digest, f"doctor changed {path}")
        self.assertNotIn("Traceback", result.stderr)
        for secret in SECRETS + ("jon-SECRET@example.com",):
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
            "capabilities": "ok", "template": "current", "clients": "ok", "credentials": "ok",
            "connection": "ok", "proxy": "ok", "login": "ok", "mcp": "ok"})
        self.assertEqual(self.row(result, "connection")[1],
                         f"http://localhost:{self.lan.port} direct (this network reaches Taiga without Pangolin)")
        self.assertEqual(self.row(result, "proxy")[1], "not behind Pangolin (the public address answers directly)")
        self.assertEqual(self.row(result, "login")[1], "signed in as jon (user 5)")
        self.assertEqual(self.row(result, "mcp")[1], "this clone's launcher (full): signed in")
        self.assertIn(f"note: no client registration found; ran {self.copy}/scripts/taiga-mcp full", result.stdout)
        self.assertEqual([r[2] for r in self.requests if r[0] == "doh"], ["/dns-query?name=localhost&type=A",
                                                                          "/dns-query?name=localhost&type=AAAA"])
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
                     ["--scope", "nope"], ["--proxy-address", "host:port"], ["--resolver", "ftp://x"]):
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
        self.assertIn("note: fetching ext::(hidden) timed out after 1 s", result.stdout)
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
        label, summary = self.row(result, "clients")
        self.assertEqual(label, "ok", result.stdout)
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
        self.assertIn("note: claude user mode: the arguments must be workflow or full, then optionally"
                      " profile or project/<name>", result.stdout)
        self.assertIn(f"claude user mode: {self.copy / 'scripts/taiga-mcp'} <1 argument not shown>\n",
                      result.stdout)
        self.assertIn("note: claude user creds: its env sets PANGOLIN_SESSION_TOKEN, TAIGA_PASSWORD",
                      result.stdout)
        self.assertIn("next: remove PANGOLIN_SESSION_TOKEN, TAIGA_PASSWORD from the claude user creds env",
                      result.stdout)

    def test_arbitrary_launcher_arguments_are_not_printed_and_fixes_are_quoted(self):
        self.register(claude={"odd name": self.launcher("full", "--password=arg-SECRET-8"),
                              "extra": self.launcher("workflow", "profile", "token-SECRET-9")})
        result = self.doctor()
        self.assertEqual(self.row(result, "clients")[0], "fail", result.stdout)
        self.assertNotIn("arg-SECRET-8", result.stdout + result.stderr)
        self.assertNotIn("token-SECRET-9", result.stdout + result.stderr)
        launcher = self.copy / "scripts/taiga-mcp"
        self.assertIn(f"claude user odd name: {launcher} full <1 argument not shown>\n", result.stdout)
        self.assertIn(f"claude user extra: {launcher} workflow profile <1 argument not shown>\n", result.stdout)
        self.assertIn(f"next: claude mcp remove -s user 'odd name' && claude mcp add -s user 'odd name' --"
                      f" {launcher} full\n", result.stdout)
        self.assertIn(f"next: claude mcp remove -s user extra && claude mcp add -s user extra --"
                      f" {launcher} workflow profile\n", result.stdout)

    def test_codex_without_a_taiga_py_entry_fails_and_a_malformed_config_is_unknown(self):
        self.stub("codex")
        self.register(codex='[mcp_servers.other]\ncommand = "npx"\n')
        result = self.doctor()
        self.assertEqual(self.row(result, "clients")[0], "fail", result.stdout)
        self.assertIn("next: dv taiga-mcp install", result.stdout)

        self.register(codex='[mcp_servers.taiga-py]\ncommand = "npx"\nargs = ["taiga"]\n')
        result = self.doctor()
        self.assertEqual(self.row(result, "clients")[0], "fail", result.stdout)
        self.assertIn("note: codex taiga-py does not run a scripts/taiga-mcp launcher", result.stdout)
        self.assertIn("next: dv taiga-mcp install", result.stdout)

        (Path(self.path) / "codex").unlink()
        self.register(codex='[mcp_servers.taiga-py\ncommand = "env-SECRET-6"\n')
        result = self.doctor()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "clients")[0], "unknown")
        self.assertRegex(result.stdout, r"note: .*/\.codex/config\.toml could not be parsed"
                                        r" \(line 1, column \d+\)")

    def test_without_tomllib_the_codex_config_is_unknown(self):
        self.stub("codex")
        self.register(codex=f'[mcp_servers.taiga-py]\ncommand = "{self.copy / "scripts/taiga-mcp"}"\n')
        script = str(self.copy / "scripts/doctor")
        code = (f"import runpy, sys; sys.modules['tomllib'] = None; sys.argv = [{script!r}] + sys.argv[1:];"
                f" runpy.run_path({script!r}, run_name='__main__')")
        result = self.doctor(command=[sys.executable, "-c", code, "--resolver",
                                      f"{self.doh.origin}/dns-query"])
        self.assertEqual(self.row(result, "clients")[0], "unknown", result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"note: .*/\.codex/config\.toml needs Python 3\.11 or newer")
        self.assertNotIn("has no taiga-py entry", result.stdout)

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
        self.assertIn(f"note: Taiga at http://localhost:{self.lan.port}\n", result.stdout)

        port = closed_port()
        self.env["TAIGA_API_URL"] = f"http://user:pw-SECRET-1@localhost:{port}/some-path?x=env-SECRET-6"
        result = self.doctor()
        self.assertIn(f"note: Taiga at http://localhost:{port}\n", result.stdout)
        self.assertNotIn("some-path", result.stdout)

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
                    self.assertIn(f"next: {ENV_PANGOLIN_FIX}", result.stdout)
                if name == "header tokens":
                    self.assertIn("REST scripts that use taiga-session refuse header tokens", result.stdout)

    def test_incomplete_pangolin_header_tokens_fail_with_the_missing_setting(self):
        for present, absent in (("PANGOLIN_ACCESS_TOKEN_ID", "PANGOLIN_ACCESS_TOKEN"),
                                ("PANGOLIN_ACCESS_TOKEN", "PANGOLIN_ACCESS_TOKEN_ID")):
            with self.subTest(present):
                env = {key: value for key, value in self.env.items() if not key.startswith("PANGOLIN_")}
                self.env = {**env, present: "tok-SECRET-2"}
                result = self.doctor()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.row(result, "credentials")[0], "fail", result.stdout)
                self.assertIn("note: Pangolin header tokens need both PANGOLIN_ACCESS_TOKEN_ID and"
                              " PANGOLIN_ACCESS_TOKEN", result.stdout)
                self.assertIn(f"next: dv set profile {absent}\n", result.stdout)

    def test_a_malformed_taiga_url_fails_the_credentials_row_and_skips_the_connection(self):
        self.env["TAIGA_API_URL"] = "http://localhost:bad"
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "credentials")[0], "fail", result.stdout)
        self.assertIn("note: TAIGA_API_URL is not an http(s) URL with a host and a valid port", result.stdout)
        self.assertIn("next: correct TAIGA_API_URL in the environment, or unset it to use the vault",
                      result.stdout)
        self.assertEqual(self.row(result, "connection"),
                         ("unknown", "not run: the credentials row has no complete Taiga login"))

        self.without_taiga_env()
        self.vault("profile", {"TAIGA_API_URL": "localhost/api/v1", "TAIGA_USERNAME": "jon",
                               "TAIGA_PASSWORD": "pw-SECRET-1"})
        result = self.doctor()
        self.assertEqual(self.row(result, "credentials")[0], "fail", result.stdout)
        self.assertIn("next: dv set profile TAIGA_API_URL\n", result.stdout)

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

    # -- The Taiga connection, the public proxy path, login and project --

    def public_proxy(self, kind="session", tls=None):
        """A Pangolin-protected Taiga at a separate "public" address; returns the --proxy-address args."""
        self.dashboard = Fake(self, "dashboard")
        self.proxy = FakeTaiga(self, "proxy", "proxy", dashboard=self.dashboard.origin, tls=tls)
        if kind == "session":
            self.env.update(PANGOLIN_SESSION_TOKEN="tok-SECRET-2", PANGOLIN_DASHBOARD_URL=self.dashboard.origin)
        elif kind == "header tokens":
            self.env.update(PANGOLIN_ACCESS_TOKEN_ID="id", PANGOLIN_ACCESS_TOKEN="tok-SECRET-2")
        return ["--proxy-address", f"127.0.0.1:{self.proxy.port}"]

    def seen(self, server, path=None, client=None):
        """Requests `server` recorded, optionally only for `path` and from the fake MCP `client`."""
        return [r for r in self.requests if r[0] == server and (path is None or r[2].split("?")[0] == path)
                and (client is None or r[3].get("X-Fake-Mcp") == client)]

    def mcp_calls(self):
        return [json.loads(line) for line in self.mcp_log.read_text().splitlines()] if self.mcp_log.exists() else []

    def test_on_the_lan_the_public_proxy_path_is_verified_through_the_pin(self):
        args = self.public_proxy()
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "connection")[1],
                         f"http://localhost:{self.lan.port} direct (this network reaches Taiga without Pangolin)")
        self.assertEqual(self.row(result, "proxy"), (
            "ok", f"verified proxy access via 127.0.0.1:{self.proxy.port} (--proxy-address)"
                  f" through {self.dashboard.origin}"))
        self.assertEqual(self.row(result, "login")[1], "signed in as jon (user 5)")
        self.assertEqual(self.row(result, "mcp via proxy"), ("ok", "this clone's launcher (full): signed in"))
        # Doctor's own pinned handshake and login reached the public proxy under the real host name.
        doctor_auth = [r for r in self.seen("proxy", "/api/v1/auth") if "X-Fake-Mcp" not in r[3]]
        self.assertEqual(len(doctor_auth), 1)
        self.assertEqual(doctor_auth[0][3]["Host"], f"localhost:{self.lan.port}")
        self.assertIn("psess=cookie-SECRET-3", doctor_auth[0][3]["Cookie"])
        self.assertTrue(self.seen("proxy", "/__handshake"))
        self.assertTrue([r for r in self.seen("proxy", "/api/v1/users/me") if "X-Fake-Mcp" not in r[3]])
        self.assertEqual(self.seen("dashboard")[0][3]["Cookie"], "p_session_token=tok-SECRET-2")
        # The MCP server behind the launcher's execv signed in through the pin too.
        self.assertTrue(self.seen("proxy", "/api/v1/auth", client="full"))
        self.assertFalse(self.seen("lan", "/__handshake"))

    def test_the_pinned_path_bypasses_an_ambient_proxy_and_keeps_the_launchers_pythonpath(self):
        args = self.public_proxy()
        # The ambient proxy forwards to the LAN; a pinned request that used it would never reach the proxy.
        self.env.update(http_proxy=self.lan.origin, HTTP_PROXY=self.lan.origin)
        self.env.pop("no_proxy", None)
        self.env.pop("NO_PROXY", None)
        extra = str(self.tmp / "extra")
        self.register(claude={"taiga-py": self.launcher("full", env={"PYTHONPATH": extra})})
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.row(result, "proxy")[1].startswith("verified proxy access via"), result.stdout)
        self.assertEqual(self.row(result, "mcp via proxy"), ("ok", "claude user taiga-py (full): signed in"))
        self.assertTrue([r for r in self.seen("proxy", "/api/v1/auth") if "X-Fake-Mcp" not in r[3]])
        self.assertTrue(self.seen("proxy", "/api/v1/auth", client="full"))
        paths = {call["pinned"]: call["pythonpath"] for call in self.mcp_calls()}
        self.assertEqual(paths[False], extra)
        self.assertEqual(paths[True], os.pathsep.join([str(self.copy / "scripts/pin-resolve"), extra]))

    def test_off_the_lan_the_connection_is_the_proxy_path(self):
        args = self.public_proxy()
        self.env["TAIGA_API_URL"] = f"http://localhost:{self.proxy.port}"
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "connection"),
                         ("ok", "verified proxy access (this network uses Pangolin)"))
        self.assertEqual(self.row(result, "proxy"), ("ok", "same as connection"))
        self.assertEqual(self.row(result, "login")[1], "signed in as jon (user 5)")
        self.assertNotIn("mcp via proxy", result.stdout)

    def test_an_expired_pangolin_session_fails_the_path_that_needs_it(self):
        args = self.public_proxy()
        (self.knobs / "expired").write_text("")
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "connection")[0], "ok")
        self.assertEqual(self.row(result, "login")[0], "ok")
        label, summary = self.row(result, "proxy")
        self.assertEqual(label, "fail")
        self.assertTrue(summary.endswith(": pangolin_cookies: Pangolin session expired or has no access to this"
                                         " resource; sign in again with dv taiga-login (or pangolin-login)"), summary)
        self.assertIn(f"next: {ENV_PANGOLIN_FIX}\n", result.stdout)
        self.assertEqual(self.row(result, "mcp via proxy")[0], "fail")

        self.env["TAIGA_API_URL"] = f"http://localhost:{self.proxy.port}"
        result = self.doctor(*args)
        self.assertEqual(self.row(result, "connection")[0], "fail")
        self.assertIn("Pangolin session expired", self.row(result, "connection")[1])
        self.assertEqual(self.row(result, "login"), ("unknown", "not run: the connection failed"))

    def test_the_public_path_needs_the_right_pangolin_credential(self):
        args = self.public_proxy(kind="none")
        result = self.doctor(*args)
        self.assertEqual(self.row(result, "proxy")[0], "fail", result.stdout)
        self.assertIn("there is no Pangolin credential in the environment", self.row(result, "proxy")[1])
        self.assertIn(f"next: {ENV_PANGOLIN_FIX}\n", result.stdout)
        self.assertNotIn("dv taiga-login", result.stdout.split("\nproxy ")[1])

        self.env.update(PANGOLIN_SESSION_TOKEN="tok-SECRET-2", PANGOLIN_DASHBOARD_URL="https://elsewhere.example")
        result = self.doctor(*args)
        self.assertIn(f"wrong dashboard: Pangolin redirects to {self.dashboard.origin},"
                      " PANGOLIN_DASHBOARD_URL is https://elsewhere.example", self.row(result, "proxy")[1])
        self.assertIn(f"next: set PANGOLIN_DASHBOARD_URL to {self.dashboard.origin} in the environment,"
                      " or unset TAIGA_API_URL, TAIGA_USERNAME and TAIGA_PASSWORD to use the vault", result.stdout)

        self.env["PANGOLIN_DASHBOARD_URL"] = "https://pangolin.example:notaport"
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "credentials")[0], "fail")
        self.assertIn("note: PANGOLIN_DASHBOARD_URL is not an http(s) URL with a host and a valid port",
                      result.stdout)
        self.assertEqual(self.row(result, "proxy")[0], "fail")
        self.assertIn("PANGOLIN_DASHBOARD_URL is not an http(s) URL", self.row(result, "proxy")[1])

        for name in ("PANGOLIN_SESSION_TOKEN", "PANGOLIN_DASHBOARD_URL"):
            del self.env[name]
        self.env.update(PANGOLIN_ACCESS_TOKEN_ID="id", PANGOLIN_ACCESS_TOKEN="tok-SECRET-2")
        self.requests.clear()
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.row(result, "proxy")[1].startswith("verified proxy access via"), result.stdout)
        auth = [r for r in self.seen("proxy", "/api/v1/auth") if "X-Fake-Mcp" not in r[3]]
        self.assertEqual(auth[0][3]["P-Access-Token"], "tok-SECRET-2")
        self.assertEqual(self.seen("dashboard"), [])
        self.assertFalse([r for r in self.seen("lan") if "P-Access-Token" in r[3] and r[2] == "/"])

    def test_a_vault_sourced_pangolin_failure_names_the_vault_scope(self):
        args = self.public_proxy(kind="none")
        self.taiga_scope("project/v")
        result = self.doctor("--scope", "project/v", *args)
        self.assertEqual(self.row(result, "proxy")[0], "fail", result.stdout)
        self.assertIn("there is no Pangolin credential in the vault scope project/v", self.row(result, "proxy")[1])
        self.assertIn("next: dv taiga-login project/v\n", result.stdout)

    def test_a_redirect_with_userinfo_prints_only_the_dashboard_origin(self):
        args = self.public_proxy(kind="none")
        self.proxy.dashboard = f"http://someone:pw-SECRET-7@127.0.0.1:{self.dashboard.port}"
        result = self.doctor(*args)
        self.assertEqual(self.row(result, "proxy")[0], "fail", result.stdout)
        self.assertIn(f"through {self.dashboard.origin}:", self.row(result, "proxy")[1])
        self.assertNotIn("pw-SECRET-7", result.stdout + result.stderr)
        self.assertNotIn("someone", result.stdout + result.stderr)

    def test_login_failures_say_who_refused(self):
        cases = ((401, None, "Pangolin refused the request (session expired or no access)", ENV_PANGOLIN_FIX),
                 (401, {"detail": "No active account"}, "Taiga rejected the username or password from environment",
                  "correct TAIGA_USERNAME or TAIGA_PASSWORD in the environment"),
                 (404, "<html>not here</html>", "TAIGA_API_URL does not look like a Taiga API (wrong instance or URL)",
                  "correct TAIGA_API_URL in the environment, or unset it to use the vault"),
                 (502, "<html>bad gateway</html>", "Taiga answered HTTP 502 (a service error)", None))
        for status, body, message, fix in cases:
            with self.subTest(status=status, body=body):
                self.lan.auth_status, self.lan.auth_body = status, body
                result = self.doctor()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.row(result, "login"), ("fail", message))
                if fix:
                    self.assertIn(f"next: {fix}", result.stdout)

    def test_a_project_on_another_instance_names_the_scope_for_it(self):
        self.vault("project/other", {"TAIGA_API_URL": "https://other.example", "TAIGA_PASSWORD": "pw-SECRET-1"})
        self.watched.append(self.copy / "secrets")
        result = self.doctor("--project", "https://other.example/project/x/us/3")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "project"), (
            "fail", f"wrong instance: the project is on https://other.example, environment uses"
                    f" http://localhost:{self.lan.port}"))
        self.assertIn("next: dv doctor --scope project/other --project x\n", result.stdout)

    def test_project_lookup_by_id_slug_and_a_missing_slug(self):
        for value in ("39", "alterna-dev-studio", f"http://localhost:{self.lan.port}/project/alterna-dev-studio/"):
            with self.subTest(value):
                result = self.doctor("--project", value)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.row(result, "project"), ("ok", '39 alterna-dev-studio "Alterna Dev Studio"'))
                self.assertEqual(self.row(result, "mcp")[1],
                                 "this clone's launcher (full): signed in; project 39 alterna-dev-studio found")

        (self.copy / "secrets/project").mkdir(parents=True)
        (self.copy / "secrets/project/cholo-bots.enc.json").write_text("{}\n")
        result = self.doctor("--project", "cholo-bots")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "project"), ("fail", "cholo-bots: not found, or account jon cannot see it"))
        self.assertIn("next: dv doctor --scope project/cholo-bots --project cholo-bots\n", result.stdout)
        self.assertIn("next: check the slug or ID\n", result.stdout)
        self.assertEqual(self.row(result, "mcp")[1],
                         "this clone's launcher (full): signed in; project cholo-bots: not found")

    def test_an_unreachable_taiga_fails_the_connection_and_skips_the_login(self):
        self.env["TAIGA_API_URL"] = f"http://localhost:{closed_port()}"
        result = self.doctor()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(self.row(result, "connection")[1].endswith("unreachable (ConnectionRefusedError)"),
                        result.stdout)
        self.assertEqual(self.row(result, "login")[0], "unknown")

        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(("127.0.0.1", 0))
        silent.listen(8)
        self.env["TAIGA_API_URL"] = f"http://localhost:{silent.getsockname()[1]}"
        started = time.monotonic()
        result = self.doctor("--timeout", "0.5")
        self.assertLess(time.monotonic() - started, 8)
        self.assertTrue(self.row(result, "connection")[1].endswith("unreachable (TimeoutError)"), result.stdout)

    def test_the_public_address_comes_from_the_resolver_and_is_never_assumed_good(self):
        self.public_proxy()
        self.doh.addresses = ["192.0.2.1"]
        result = self.doctor("--resolver", f"{self.doh.origin}/dns-query", "--timeout", "0.5")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "proxy"), (
            "unknown", "could not reach the public address 192.0.2.1 from this network"))
        self.assertIn("/dns-query?name=localhost&type=A", [r[2] for r in self.seen("doh")])
        self.assertEqual(self.row(result, "mcp via proxy"), (
            "unknown", "not run: could not reach the public address 192.0.2.1 from this network"))

        self.doh.addresses = ["127.0.0.1"]
        result = self.doctor()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "proxy")[0], "unknown")
        self.assertIn("(a bypass rule?)", self.row(result, "proxy")[1])

        for args in (["--resolver", f"http://127.0.0.1:{closed_port()}/dns-query"], ["--resolver", "none"]):
            with self.subTest(args):
                result = self.doctor(*args)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                label, summary = self.row(result, "proxy")
                self.assertEqual(label, "unknown")
                self.assertTrue(summary.startswith("could not find Taiga's public address"), summary)
                self.assertIn("next: dv doctor --proxy-address ADDR[:PORT], or --resolver URL", result.stdout)

        port = closed_port()
        result = self.doctor("--proxy-address", f"127.0.0.1:{port}")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "proxy"), (
            "unknown", f"could not reach the public address 127.0.0.1:{port} from this network"))

    def test_the_pinned_request_verifies_the_certificate_for_the_taiga_host(self):
        self.env["SSL_CERT_FILE"] = str(TLS / "ca.pem")
        self.lan = FakeTaiga(self, "lan", tls="localhost")
        self.env["TAIGA_API_URL"] = f"https://localhost:{self.lan.port}"
        args = self.public_proxy(tls="localhost")
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.row(result, "proxy")[1].startswith("verified proxy access via"), result.stdout)

        args = self.public_proxy(tls="other")
        result = self.doctor(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "proxy"), (
            "fail", f"the public address 127.0.0.1:{self.proxy.port} presents a certificate that is not valid"
                    " for localhost"))

    # -- The MCP step --

    def taiga_scope(self, scope):
        self.vault(scope, {"TAIGA_API_URL": self.env["TAIGA_API_URL"], "TAIGA_USERNAME": "jon",
                           "TAIGA_PASSWORD": "pw-SECRET-1"})

    def test_each_registered_launcher_signs_in_and_looks_up_the_project(self):
        self.taiga_scope("project/x")
        self.register(mcp_json={"taiga-py": {"command": "scripts/taiga-mcp", "args": ["full"]}},
                      claude={"taiga-x": self.launcher("workflow", "project/x")})
        result = self.doctor("--project", "39")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = [line for line in result.stdout.splitlines() if line.startswith("mcp  ")]
        self.assertEqual([line[26:] for line in rows], [
            "claude project taiga-py (full): signed in; project 39 alterna-dev-studio found",
            "claude user taiga-x (workflow): signed in; project 39 alterna-dev-studio found"])
        tools = [(call["mode"], call["tool"]) for call in self.mcp_calls() if call["tool"] != "get_default_session"]
        self.assertEqual(tools, [("full", "get_project"), ("workflow", "get_project_overview")])

    def test_mcp_server_problems_fail_the_mcp_row(self):
        (self.knobs / "no-get_project_by_slug").write_text("")
        result = self.doctor()
        self.assertEqual(self.row(result, "mcp"), (
            "fail", "this clone's launcher (full): the MCP server has no get_project_by_slug"))
        (self.knobs / "no-get_project_by_slug").unlink()

        (self.knobs / "no-session").write_text("")
        result = self.doctor()
        self.assertEqual(self.row(result, "mcp"), (
            "fail", "this clone's launcher (full): the MCP server could not sign in with environment"))
        (self.knobs / "no-session").unlink()

        (self.knobs / "hang").write_text("")
        started = time.monotonic()
        result = self.doctor("--timeout", "0.5")
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(self.row(result, "mcp"), (
            "fail", "this clone's launcher (full): the MCP server did not answer within 0.5 s"))
        pid = int((self.knobs / "hang.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        (self.knobs / "hang").unlink()

        novenv = self.tmp / "novenv"
        self.git(self.tmp, "clone", "-q", str(self.fork), str(novenv))
        self.register(claude={"taiga-py": self.launcher("full", env={"PYTAIGA_MCP_HOME": str(novenv)})})
        result = self.doctor()
        label, summary = self.row(result, "mcp")
        self.assertEqual(label, "fail")
        self.assertIn("claude user taiga-py (full): the launcher exited: taiga-mcp: Install pytaiga-mcp", summary)

        # The same command and mode with a different env is a different launcher to run.
        self.register(claude={"taiga-py": self.launcher("full"),
                              "taiga-novenv": self.launcher("full", env={"PYTAIGA_MCP_HOME": str(novenv)})})
        result = self.doctor()
        rows = [line[26:] for line in result.stdout.splitlines() if line.startswith("mcp  ")]
        self.assertEqual(len(rows), 2, result.stdout)
        self.assertEqual(rows[0], "claude user taiga-py (full): signed in")
        self.assertIn("claude user taiga-novenv (full): the launcher exited", rows[1])

    def test_a_scope_no_client_uses_runs_this_clones_launcher(self):
        self.taiga_scope("project/solo")
        self.register(claude={"taiga-py": self.launcher("workflow")})
        result = self.doctor("--scope", "project/solo")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.row(result, "mcp"), ("ok", "this clone's launcher (full): signed in"))
        self.assertIn(f"note: no client uses this scope; ran {self.copy}/scripts/taiga-mcp full project/solo",
                      result.stdout)

    def test_the_pin_module_changes_exactly_the_pinned_lookups(self):
        code = ("import json, socket\n"
                "def first(host, port):\n"
                "    return list(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][:2])\n"
                "print(json.dumps([first('localhost', 80), first('LOCALHOST', '80'), first('localhost', 81),"
                " first('127.0.0.1', 80), first('::1', 80)]))\n")
        env = {**self.env, "PYTHONPATH": str(self.copy / "scripts/pin-resolve"),
               "DV_PIN_HOSTS": "localhost:80=203.0.113.7:8080; [::1]:80=[2001:db8::7]:443"}
        result = subprocess.run([sys.executable, "-c", code], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [["203.0.113.7", 8080], ["203.0.113.7", 8080],
                                                     ["127.0.0.1", 81], ["127.0.0.1", 80], ["2001:db8::7", 443]])

        pin = runpy.run_path(str(self.copy / "scripts/pin-resolve/sitecustomize.py"))
        original = socket.getaddrinfo
        with pin["pinned"]({("localhost", 80): ("203.0.113.7", 8080)}):
            self.assertEqual(socket.getaddrinfo("localhost", 80)[0][4][:2], ("203.0.113.7", 8080))
        self.assertIs(socket.getaddrinfo, original)
        with self.assertRaises(RuntimeError), pin["pinned"]({("localhost", 80): ("203.0.113.7", 8080)}):
            raise RuntimeError("boom")
        self.assertIs(socket.getaddrinfo, original)
        self.assertEqual(pin["parse"](pin["format_pins"]({("::1", 80): ("2001:db8::7", 443)})),
                         {("::1", 80): ("2001:db8::7", 443)})


if __name__ == "__main__":
    unittest.main()
