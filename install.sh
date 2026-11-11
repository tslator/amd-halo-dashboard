#!/usr/bin/env bash
# AMD Halo Dashboard — one-line installer (ahd-dau)
#
# Installs the dashboard from a git ref (tag, branch, or the default
# branch) into the layout the systemd unit and nginx site expect:
#
#   app:        /opt/halo-dashboard   (backend venv at backend/.venv)
#   static UI:  /srv/halo-dashboard
#   state:      /var/lib/halo-dashboard (SQLite DB)
#   systemd:    /etc/systemd/system/halo-dashboard-backend.service
#   nginx:      /etc/nginx/sites-available/halo-dashboard.conf -> sites-enabled/
#
# Usage (must run as root — system user, systemd, nginx):
#   curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh | sudo bash
#   curl -fsSL .../install.sh | sudo bash -s -- --version v0.1.0
#   curl -fsSL .../install.sh | sudo bash -s -- --dry-run
#
# Or download, inspect, then run:
#   curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh -o install.sh
#   less install.sh && sudo bash install.sh [--version REF] [--dry-run]
#
# Env overrides: VERSION, REPO, REPO_URL, INSTALL_DIR, STATIC_DIR,
# STATE_DIR, BACKEND_PORT, DRY_RUN. Re-running is the upgrade path: same
# ref re-deploys, services restart.
#
# Prerequisites on the target: git, curl, uv (https://astral.sh/uv),
# nginx, systemd, rsync. Python >= 3.12 is resolved by uv.

set -euo pipefail

REPO="${REPO:-tslator/amd-halo-dashboard}"
# Clone source; override to test from a local mirror or to use a fork/mirror host.
REPO_URL="${REPO_URL:-https://github.com/${REPO}.git}"
VERSION="${VERSION:-latest}"
INSTALL_DIR="${INSTALL_DIR:-/opt/halo-dashboard}"
STATIC_DIR="${STATIC_DIR:-/srv/halo-dashboard}"
STATE_DIR="${STATE_DIR:-/var/lib/halo-dashboard}"
SERVICE_USER="halo-dashboard"
SERVICE_NAME="halo-dashboard-backend"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
NGINX_AVAILABLE="/etc/nginx/sites-available/halo-dashboard.conf"
NGINX_ENABLED="/etc/nginx/sites-enabled/halo-dashboard.conf"
BACKEND_PORT="${BACKEND_PORT:-8777}"
DRY_RUN="${DRY_RUN:-0}"

log()  { printf '\033[1;34m[install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

# Every mutating command goes through run(): in dry-run mode it prints
# the command instead of executing it. Read-only checks always execute.
run() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '\033[1;33m[dry-run]\033[0m %s\n' "$*"
  else
    "$@"
  fi
}

usage() {
  cat <<'EOF'
install.sh — AMD Halo Dashboard installer (must run as root)

Flags:
  --version REF   Git ref to install: tag (v0.1.0), branch (main),
                  or "latest" (default branch). Default: latest.
  --dry-run       Print every mutation without making any change.
  --help          Show this help.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) [[ $# -ge 2 ]] || die "--version requires a REF argument"; VERSION="$2"; shift 2 ;;
    --version=*) VERSION="${1#*=}"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "unknown flag: $1 (see --help)" ;;
  esac
done

# --- 1. Preflight -----------------------------------------------------------
[[ "${EUID}" -eq 0 ]] || die "must run as root: sudo bash install.sh (or pipe to 'sudo bash')"

command -v git   >/dev/null 2>&1 || die "git is required but was not found. Install it with your distro package manager, then re-run."
command -v curl  >/dev/null 2>&1 || die "curl is required but was not found. Install it with your distro package manager, then re-run."
command -v rsync >/dev/null 2>&1 || die "rsync is required but was not found. Install it with your distro package manager, then re-run."
command -v nginx >/dev/null 2>&1 || die "nginx is required but was not found. Install it (e.g. apt-get install -y nginx), then re-run."
systemctl --version >/dev/null 2>&1 || die "systemd is required (systemctl not found); this installer does not support other init systems."

if ! command -v uv >/dev/null 2>&1; then
  die "uv is required but was not found.
       Install it system-wide (this installer runs as root, so a per-user
       uv under ~/.local/bin will not be on PATH):
         curl -fsSL https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
       Then re-run this installer."
fi

# Report (non-fatally) what interpreter uv will use; uv sync fetches one if
# needed, so this is informational in dry-run and a real failure at sync.
if uv python find '>=3.12' >/dev/null 2>&1; then
  log "python: $(uv python find '>=3.12')"
else
  log "python: no local >=3.12 found; uv will download one during sync"
fi

[[ -d /etc/nginx/sites-available ]] || die "/etc/nginx/sites-available not found; this installer assumes Debian/Ubuntu-style nginx layout."

# --- 2. Fetch the requested ref ----------------------------------------------
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

if [[ "${VERSION}" == "latest" ]]; then
  log "cloning default branch of ${REPO_URL} (latest)"
  git clone --quiet --depth 1 "${REPO_URL}" "${TMP}/repo"
else
  git ls-remote --exit-code "${REPO_URL}" "refs/tags/${VERSION}" >/dev/null 2>&1 \
    || git ls-remote --exit-code "${REPO_URL}" "refs/heads/${VERSION}" >/dev/null 2>&1 \
    || die "ref '${VERSION}' not found on ${REPO_URL} (expected a tag or branch name)"
  log "cloning ${REPO_URL}@${VERSION}"
  git clone --quiet --depth 1 --branch "${VERSION}" "${REPO_URL}" "${TMP}/repo"
fi
SRC="${TMP}/repo"
SHA="$(git -C "${SRC}" rev-parse HEAD)"
log "resolved ${VERSION} -> ${SHA}"

[[ -f "${SRC}/backend/pyproject.toml" && -f "${SRC}/deploy/systemd/halo-dashboard-backend.service" ]] \
  || die "cloned tree does not look like amd-halo-dashboard (missing backend/pyproject.toml or deploy/unit file)"

# --- 3. System user and directories -------------------------------------------
if ! getent group "${SERVICE_USER}" >/dev/null 2>&1; then
  run groupadd --system "${SERVICE_USER}"
fi
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  run useradd --system --gid "${SERVICE_USER}" --home-dir "${INSTALL_DIR}" \
      --shell /usr/sbin/nologin --comment "AMD Halo Dashboard" "${SERVICE_USER}"
fi

run install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0755 "${STATE_DIR}"
run install -d -m 0755 "${INSTALL_DIR}" "${STATIC_DIR}"

# --- 4. App install -------------------------------------------------------------
log "syncing app tree to ${INSTALL_DIR}"
run rsync -a --delete \
    --exclude '.git' --exclude '.venv' --exclude '*.db' --exclude '*.db-shm' --exclude '*.db-wal' \
    "${SRC}/" "${INSTALL_DIR}/"

log "building backend venv (uv sync --frozen)"
run env -C "${INSTALL_DIR}/backend" uv sync --frozen

log "installing static UI to ${STATIC_DIR}"
run rsync -a --delete "${SRC}/frontend/" "${STATIC_DIR}/"

run chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"
run chown -R "${SERVICE_USER}:${SERVICE_USER}" "${STATE_DIR}"

# --- 5. systemd ------------------------------------------------------------------
log "installing systemd unit ${UNIT_PATH}"
run install -m 0644 "${SRC}/deploy/systemd/halo-dashboard-backend.service" "${UNIT_PATH}"
run systemctl daemon-reload
if systemctl is-active --quiet "${SERVICE_NAME}"; then
  log "restarting ${SERVICE_NAME} (upgrade)"
  run systemctl restart "${SERVICE_NAME}"
else
  run systemctl enable --now "${SERVICE_NAME}"
fi

# --- 6. nginx (always back up, then overwrite) -------------------------------------
NGINX_SRC="${SRC}/deploy/nginx/halo-dashboard.conf"
NGINX_CHANGED=0
BACKUP=""
if [[ -f "${NGINX_AVAILABLE}" ]] && ! cmp -s "${NGINX_SRC}" "${NGINX_AVAILABLE}"; then
  NGINX_CHANGED=1
  BACKUP="${NGINX_AVAILABLE}.bak.$(date -u +%Y%m%dT%H%M%SZ)"
  log "existing nginx config differs — backing up to ${BACKUP}"
  run cp -a "${NGINX_AVAILABLE}" "${BACKUP}"
fi
run install -m 0644 "${NGINX_SRC}" "${NGINX_AVAILABLE}"
if [[ ! -e "${NGINX_ENABLED}" || "${NGINX_CHANGED}" -eq 1 ]]; then
  run ln -sfn "${NGINX_AVAILABLE}" "${NGINX_ENABLED}"
fi

if nginx -t >/dev/null 2>&1; then
  log "nginx config OK — reloading"
  run systemctl reload nginx
else
  if [[ "${DRY_RUN}" == "1" ]]; then
    # In dry-run the new config was never written, so this failure is in the
    # pre-existing setup; report it but touch nothing.
    die "nginx -t already fails on the CURRENT configuration — fix that before installing (nginx -t shows the error)."
  fi
  if [[ -n "${BACKUP}" ]]; then
    warn "nginx -t FAILED — restoring previous config from ${BACKUP}"
    cp -a "${BACKUP}" "${NGINX_AVAILABLE}"
    nginx -t >/dev/null 2>&1 || warn "restored config also fails nginx -t; inspect ${NGINX_AVAILABLE} manually"
  else
    warn "nginx -t FAILED — removing the config this installer just wrote"
    rm -f "${NGINX_AVAILABLE}" "${NGINX_ENABLED}"
  fi
  die "nginx configuration test failed; nginx was NOT reloaded. Run 'nginx -t' to see the error."
fi

# --- 7. Verify ----------------------------------------------------------------------
if [[ "${DRY_RUN}" == "1" ]]; then
  log "dry-run complete — nothing was changed. Re-run without --dry-run to install."
  exit 0
fi

log "waiting for backend health check"
ok=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if curl -sf "http://127.0.0.1:${BACKEND_PORT}/api/v1/health" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
if [[ "${ok}" -eq 1 ]]; then
  log "installed ${VERSION} (${SHA}) — dashboard at http://$(hostname -I 2>/dev/null | awk '{print $1}'):8082/"
else
  warn "backend did not answer /api/v1/health within 10s"
  warn "check: systemctl status ${SERVICE_NAME} && journalctl -u ${SERVICE_NAME} -n 50"
  exit 1
fi
