# Installer usage (ahd-dau / ahd-ay9 / ahd-meu)

One-line installers for the dashboard, following the common
"curl-pipe-bash" pattern. The installer builds the same layout the
manual runbooks describe (`docs/backend-deploy.md`,
`docs/nginx-setup.md`): app at `/opt/halo-dashboard`, static UI at
`/srv/halo-dashboard`, SQLite state at `/var/lib/halo-dashboard`,
system unit `halo-dashboard-backend`, nginx site on `:8082`.

**The installer must run as root** — it creates a system user, writes
to `/etc/systemd` and `/etc/nginx`, and reloads services.

## Install (latest default branch)

```bash
curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh | sudo bash
```

> **Private repo note:** `raw.githubusercontent.com` returns 404 for
> anonymous access to a private repo, and the installer's `git clone`
> runs as root (which has no GitHub credentials). With `gh` logged in
> as the invoking user, both are solved in one command:
>
> ```bash
> TOKEN=$(gh auth token)
> curl -fsSL -H "Authorization: token ${TOKEN}" \
>   https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh \
>   | sudo REPO_URL="https://x-access-token:${TOKEN}@github.com/tslator/amd-halo-dashboard.git" bash -s -- --version v0.1.0
> ```
> 
> **NOTE: Paste token into command line silently using `read -rs TOKEN`, pasting the token into the prompt.**
>
> (`REPO_URL` is a documented env override the installer uses for its
> clone; the token passes through `sudo` as a command-line assignment.
> Beware the token in shell history — prefix a space with
> `HISTCONTROL=ignorespace`.) Alternatively make the repo public and
> the plain one-liner above works unchanged.

## Install a pinned version

Versions are **git tags** (e.g. `v0.1.0`); branches work too. The
installer itself is always served from `HEAD`, so installer fixes
apply even when installing an older app version.

```bash
curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh \
  | sudo bash -s -- --version v0.1.0
# equivalent:
#   curl -fsSL .../install.sh | sudo VERSION=v0.1.0 bash
```

## Download–inspect–run (safer alternative)

Piping to bash executes unreviewed code. If that concerns you:

```bash
curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh -o install.sh
less install.sh          # review
sudo bash install.sh     # then run
```

## Flags and env

| Flag / env              | Meaning                                              |
| ----------------------- | ---------------------------------------------------- |
| `--version REF` / `VERSION` | Tag, branch, or `latest` (default).            |
| `--dry-run` / `DRY_RUN=1`   | Print every mutation; change nothing. Reads (ref resolution, `nginx -t`, config diffs) still run so the report is accurate. |
| `--help`                | Usage.                                               |
| `REPO_URL`, `REPO`, `INSTALL_DIR`, `STATIC_DIR`, `STATE_DIR`, `BACKEND_PORT` | Layout/source overrides (env only). `REPO_URL` can point at a mirror or local clone (used for testing). |

**Prerequisites** (installer fails with instructions if missing):
`git`, `curl`, `rsync`, `nginx`, systemd, and
[`uv`](https://astral.sh/uv). Install uv **system-wide** first — the
installer runs as root, and a per-user uv under `~/.local/bin` is not
on root's PATH:

```bash
curl -fsSL https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
```

(The `UV_INSTALL_DIR` override matters: plain `curl ... | sudo sh`
keeps `HOME=/home/<you>`, so the uv installer's default would land in
your home directory instead of `/usr/local/bin`.)

Python ≥ 3.12 is resolved by uv (downloaded if not present).

## What the installer guarantees

- **Ref verification** — the tag/branch must exist on GitHub; the
  resolved commit SHA is printed for auditability.
- **nginx safety** — an existing `halo-dashboard.conf` that differs is
  always backed up to `halo-dashboard.conf.bak.<UTC-timestamp>` before
  being overwritten; `nginx -t` gates the reload, and a failing test
  restores the previous config (or removes the freshly written one on
  first install) without reloading.
- **Idempotent upgrades** — re-running is the upgrade path: the tree is
  rsynced (venv and DB excluded), `uv sync --frozen` rebuilds the venv
  from the lockfile, and a running service is restarted.
- **Verification** — after install, polls `GET /api/v1/health` on the
  backend for up to 10 s and prints the dashboard URL.

## Upgrade

Re-run the same command. Pinning the same tag re-deploys it; pointing
at a newer tag upgrades:

```bash
curl -fsSL .../install.sh | sudo bash -s -- --version v0.2.0
```

## Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/uninstall.sh | sudo bash
```

Stops/disables the unit, removes the systemd and nginx files (with a
timestamped backup of the nginx config before removal), and reloads
nginx. By default it **keeps** `/var/lib/halo-dashboard` (telemetry
history), the app tree, and the `halo-dashboard` user so reinstalling
is instant. `--purge` removes those too (including the SQLite DB);
`--dry-run` works the same as in the installer.

## Release/tag discipline

- Tag releases from `main`: `git tag v0.1.0 && git push origin v0.1.0`.
- Keep `pyproject.toml`'s `version` in sync with the tag.
- `latest` always means the current default branch; only tags are
  considered immutable.
