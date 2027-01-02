# Taiga MCP

> How to install the local Taiga MCP server, how `scripts/taiga-mcp` launches it, and how to
> register it with Claude Code and Codex. Overview and Quickstart: [README.md](../README.md).

## Install

`dv taiga-mcp install` (the script is `./scripts/setup-taiga-mcp`) clones
[pytaiga-mcp](https://github.com/Alterna-Dev-Studio/pytaiga-mcp) into
`~/work/utils/pytaiga-mcp` and runs `uv sync --frozen` there. It requires `git` and `uv`.

- Set `PYTAIGA_MCP_HOME` to use another location. The launcher reads the same variable, so
  the MCP client must see it too. It must be an absolute path; a leading `~` is expanded.
- If the directory already exists it must be a pytaiga-mcp checkout (`pyproject.toml`,
  `uv.lock`, `src/server_workflow.py`, and `src/server_full.py`). Otherwise the script
  refuses and changes nothing.
- `scripts/setup` runs this install for you when it can find `uv`. If `uv` is missing it
  prints a note and skips the install. Pass `--skip-taiga-mcp` to skip the install and the
  Codex registration on purpose.
- When `codex` is on `PATH`, it also registers the launcher with Codex (see
  [Client registration](#client-registration)). Otherwise it prints the command to run later.

## Check for updates

`dv update --check` reports whether the pytaiga-mcp checkout is behind its upstream, along
with the template check described in the [README](../README.md#updating-from-the-template).
It changes nothing: no fetch into the checkout, no branch or dependency changes, and no client
configuration edits. It finds the checkout the way the launcher does, from `PYTAIGA_MCP_HOME`
or `~/work/utils/pytaiga-mcp`.

It compares the checkout's commit with its branch's upstream (usually `origin/main`). It always
prints both commits and both `pyproject.toml` versions, because two different commits can carry
the same version number. The `taiga-mcp` line shows one of these statuses:

- `current`: the checkout is at the upstream commit.
- `behind`: the upstream has commits you don't. Run the suggested
  `git -C <checkout> pull --ff-only && dv taiga-mcp install`, then restart Claude Code and
  Codex. A note says when `uv.lock` changed too.
- `ahead`: you have local commits the upstream doesn't. Nothing to do.
- `diverged`: both sides have commits. Reconcile them by hand; the check suggests a
  `git log` to compare them.
- `missing`: there is no checkout at that path. Run `dv taiga-mcp install`.
- `unusable`: the launcher would refuse to start, so this needs fixing. The check uses the
  launcher's own rule: `PYTAIGA_MCP_HOME` must be absolute (a leading `~` is expanded), and the
  path must hold `.venv/bin/python`, `src/server_workflow.py` and `src/server_full.py`. The note
  and `next:` line say which case it is:
  - `PYTAIGA_MCP_HOME` is relative: set it to an absolute path, or unset it to use
    `~/work/utils/pytaiga-mcp`.
  - a pytaiga-mcp checkout with no `.venv`: run `dv taiga-mcp install`.
  - an install from another project's pinned installer (an `.installed` marker and a `src/`
    directory, with `venv/` instead of `.venv/`): unset `PYTAIGA_MCP_HOME` or point it at a
    checkout from `dv taiga-mcp install`.
  - anything else, such as an empty directory or a file: move it aside and run
    `dv taiga-mcp install`, or point `PYTAIGA_MCP_HOME` at a pytaiga-mcp checkout.
- `unavailable`: the launcher can start, but the checkout couldn't be compared: it isn't a Git
  checkout, or the upstream couldn't be reached in time. The note says which.

A detached HEAD is compared with origin's default branch and noted as `pinned at <commit>`.
A branch with no upstream is compared with origin's default branch too; because `git pull` has
no tracking branch to use there, the suggested update is
`git -C <checkout> fetch origin <branch> && git -C <checkout> merge --ff-only origin/<branch>`.
Uncommitted changes
add a note and don't change the status.

`dv taiga-mcp install` alone doesn't move the checkout to a newer commit; it only syncs the
virtual environment for the commit you have. Pull first, then install.

Each Git command the check runs, including the fetch and the `ls-remote` that finds origin's
default branch, is stopped after 60 seconds together with any `ssh` it started. A remote that
doesn't answer in time is reported as `unavailable` with a `timed out after N s` note. Pass
`--timeout SECONDS` (any positive number) to change the limit.

Exit codes: 0 everything current (or ahead), 1 something needs action, 2 usage error
(including a `--timeout` that isn't a positive number), 3 nothing needs action but something
couldn't be compared.

## Launch

`scripts/taiga-mcp workflow|full [profile|project/NAME]` starts the server over stdio.
`dv taiga-mcp workflow|full [scope]` runs the same launcher from any directory; the client
registrations below keep the script path because MCP clients start it without a shell profile.

- With no scope named and `TAIGA_API_URL`, `TAIGA_USERNAME`, and `TAIGA_PASSWORD` all set in
  the environment, it uses them.
- Otherwise it decrypts the named vault scope (default `profile`) through `scripts/envtool`.
  Scopes are described in [secrets.md](secrets.md).
- Taiga and Pangolin settings come only from that source; the checkout's own `.env` cannot
  supply them.
- Neither client configuration below holds credentials.

Errors name the fix:

- `Install pytaiga-mcp and its virtual environment at ... (run scripts/setup-taiga-mcp)`
  means the checkout or its `.venv` is missing.
- `Missing Taiga settings: set ... in the environment or in vault scope ...` means a
  required variable is empty in the source the launcher chose.

## Taiga behind Pangolin

Pangolin is the login proxy in front of our Taiga server. If the Taiga site asks you to sign in
through Pangolin in your browser, the MCP server needs a Pangolin credential too. Pick one path:

| You are | Use |
|---|---|
| A person with a Pangolin account | [Your own login](#your-own-login) |
| Setting up a shared or automation account | [Share Link from an admin](#share-link-from-an-admin) |

Either way, a scope holds one Pangolin credential: saving one kind removes the other.
`dv pangolin-configure <scope> --clear` removes them all. Restart the MCP server after any
change.

### Your own login

```bash
dv taiga-login
```

1. It picks the vault scope: `$TAIGA_VAULT_SCOPE` if set, else the only scope that already
   holds Pangolin settings or a Taiga login. If several do, it lists them and asks; or name one,
   `dv taiga-login project/<name>`.
2. It finds the Pangolin dashboard: the scope's `PANGOLIN_DASHBOARD_URL` from an earlier login,
   else where Taiga redirects (off the LAN). Only on a first login from a network that reaches
   Taiga directly does it ask for the address of the page where you sign in to Pangolin.
3. A browser tab opens on Pangolin's confirm page showing a short device code. The same code and
   URL are printed in the terminal. Sign in with your usual account (password, 2FA, or your
   company identity provider) and confirm the code. It expires in a few minutes.
4. Success prints `Saved your Pangolin session in <scope>.` Restart Claude Code or Codex (the
   Taiga MCP server); REST scripts pick it up on their next run.

The session lasts 30 days and renews each time it is used. It ends if you log out of Pangolin or
an admin revokes it; then run `dv taiga-login` again. The token is never printed.

- `--no-browser` stops the tab opening; copy the printed URL yourself (useful over SSH).
- `--dashboard-url URL` sets the dashboard explicitly; it is remembered in the scope.
- On a network that reaches Taiga directly, the server logs `Taiga is not behind Pangolin from
  this network; skipping` and logs in to Taiga as usual. Nothing to do.
- For scripting, the two steps are still available separately:
  `dv pangolin-login --dashboard-url URL | dv pangolin-configure <scope> --session --dashboard-url URL --stdin`.

When it breaks:

- `Pangolin session expired or has no access to this resource; sign in again with dv taiga-login (or pangolin-login)`
  (in the MCP server's log or from a REST script): run `dv taiga-login` again. If it fails again right after a fresh login, your Pangolin account cannot open
  Taiga; ask an admin.
- `device code expired before it was confirmed`: run `dv taiga-login` again and confirm sooner.
- `interactive input is unavailable; use --stdin`: you piped into `pangolin-configure`
  without `--stdin`.

### Share Link from an admin

For shared or automation accounts only. A Share Link is a URL a Pangolin admin creates that
opens one protected site without a user login.

1. Ask a Pangolin admin for a Share Link to the Taiga API hostname. (Admin: View as Admin,
   Settings > Share Links, search for the hostname, create the link.)
2. Run this, then paste the link at the hidden prompt:

   ```bash
   dv pangolin-token | dv pangolin-configure profile --stdin
   ```

   Accepted: `https://pangolin.example/s/<token>`, a Taiga URL containing
   `p_token=<id>.<secret>`, or the bare `<id>.<secret>`. A `pangolin-key-<...>` AI Gateway key
   is refused. Organization API keys are not Share Links and will not open Taiga.
3. Success prints `Saved PANGOLIN_RESOURCE_TOKEN in profile.` Restart the server.

`dv pangolin-token --stdin` reads the link from a pipe instead of the prompt.

The scripts are `./scripts/pangolin-login`, `./scripts/pangolin-token`, and
`./scripts/pangolin-configure` when the profile is not loaded.

## REST scripts behind Pangolin

`scripts/taiga-story.sh`, `scripts/taiga-comment.sh` and project scripts that call the Taiga
REST API directly need the same Pangolin credential. `dv taiga-session --cookie-jar PATH`
(`./scripts/taiga-session`) writes a cookie jar (mode 0600) for `curl -b PATH`, or for
Python's `http.cookiejar.MozillaCookieJar` loaded with `ignore_discard=True`. Nothing is
printed on stdout.

- With no Pangolin credential in the environment, or on a network that reaches Taiga
  directly, the jar is empty and the scripts behave as before.
- Otherwise it runs pytaiga-mcp's own handshake (`python -m src.pangolin_cookies` in the
  `PYTAIGA_MCP_HOME` checkout), so it needs that checkout to be current.
- The handshake runs on every call (about half a second); nothing is cached on disk.
- `Pangolin session expired or has no access to this resource; sign in again with dv taiga-login (or pangolin-login)`:
  run `dv taiga-login`. `PANGOLIN_ACCESS_TOKEN*` header credentials are refused (exit 2);
  store a session or Share Link instead.

A project script outside this repository calls `"$DEV_ENV_HOME/scripts/taiga-session"`.

## Modes

- `full` is the complete tool set (`get_user_story`, `get_user_story_statuses`,
  `list_epics`, and so on). The skills installed under `.claude/skills/` and
  `.agents/skills/` are written against it.
- `workflow` is the smaller tool set, suitable for a user-wide entry.

## Client registration

- **Claude Code in this repository:** the committed `.mcp.json` runs `scripts/taiga-mcp full`
  as server `taiga-py`, overriding any user-level server of the same name. Nothing to do.
- **Codex:** `codex mcp add taiga-py -- "$PWD/scripts/taiga-mcp" full`, run from the
  repository root. `setup-taiga-mcp` does this when `codex` is installed.
- **User-wide Claude entry:**
  `claude mcp add -s user taiga-py -- "$PWD/scripts/taiga-mcp" workflow`.

In a session, call `get_default_session` first and prefer `login()` without explicit
credentials.
