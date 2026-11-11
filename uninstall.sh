#!/usr/bin/env bash
# AMD Halo Dashboard — uninstaller (ahd-1uq)
#
# Removes everything install.sh installed: the systemd unit, the nginx
# site (with a timestamped backup before removal), and optionally the
# app tree, static UI, state dir, and system user (--purge).
#
# Usage (must run as root):
#   curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/uninstall.sh | sudo bash
#   sudo bash uninstall.sh [--purge] [--dry-run]
#
# Default keeps /var/lib/halo-dashboard (telemetry history), the app
# tree, and the system user so a re-install is instant. --purge removes
# them all. Env: DRY_RUN.

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/halo-dashboard}"
STATIC_DIR="${STATIC_DIR:-/srv/halo-dashboard}"
STATE_DIR="${STATE_DIR:-/var/lib/halo-dashboard}"
SERVICE_USER="halo-dashboard"
SERVICE_NAME="halo-dashboard-backend"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
NGINX_AVAILABLE="/etc/nginx/sites-available/halo-dashboard.conf"
NGINX_ENABLED="/etc/nginx/sites-enabled/halo-dashboard.conf"
DRY_RUN="${DRY_RUN:-0}"
PURGE=0

log()  { printf '\033[1;34m[uninstall]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

run() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '\033[1;33m[dry-run]\033[0m %s\n' "$*"
  else
    "$@"
  fi
}

usage() {
  cat <<'EOF'
uninstall.sh — remove AMD Halo Dashboard (must run as root)

Flags:
  --purge     Also remove app tree, static UI, state dir (DB!), and
              the halo-dashboard system user.
  --dry-run   Print every mutation without making any change.
  --help      Show this help.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge) PURGE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "unknown flag: $1 (see --help)" ;;
  esac
done

[[ "${EUID}" -eq 0 ]] || die "must run as root: sudo bash uninstall.sh (or pipe to 'sudo bash')"

# --- 1. systemd -------------------------------------------------------------------
if systemctl list-unit-files "${SERVICE_NAME}.service" >/dev/null 2>&1 \
   && [[ -f "${UNIT_PATH}" || "$(systemctl is-enabled "${SERVICE_NAME}" 2>/dev/null || true)" != "not-found" ]]; then
  log "stopping and disabling ${SERVICE_NAME}"
  run systemctl disable --now "${SERVICE_NAME}"
  run rm -f "${UNIT_PATH}"
  run systemctl daemon-reload
else
  log "systemd unit not present — skipping"
fi

# --- 2. nginx (back up before removal, then reload) ---------------------------------
if [[ -f "${NGINX_AVAILABLE}" || -L "${NGINX_ENABLED}" ]]; then
  BACKUP=""
  if [[ -f "${NGINX_AVAILABLE}" ]]; then
    BACKUP="${NGINX_AVAILABLE}.bak.$(date -u +%Y%m%dT%H%M%SZ)"
    log "backing up nginx config to ${BACKUP}"
    run cp -a "${NGINX_AVAILABLE}" "${BACKUP}"
  fi
  run rm -f "${NGINX_ENABLED}" "${NGINX_AVAILABLE}"
  if nginx -t >/dev/null 2>&1; then
    log "nginx config OK — reloading"
    run systemctl reload nginx
  else
    if [[ -n "${BACKUP}" && "${DRY_RUN}" != "1" ]]; then
      warn "nginx -t FAILED after removal — restoring ${BACKUP}"
      cp -a "${BACKUP}" "${NGINX_AVAILABLE}"
      ln -sfn "${NGINX_AVAILABLE}" "${NGINX_ENABLED}" 2>/dev/null || true
    fi
    die "nginx configuration test failed after removing the site; nginx was NOT reloaded."
  fi
else
  log "nginx site not present — skipping"
fi

# --- 3. Optional purge ----------------------------------------------------------------
if [[ "${PURGE}" -eq 1 ]]; then
  log "purging app tree, static UI, state dir, and system user"
  run rm -rf "${INSTALL_DIR}" "${STATIC_DIR}" "${STATE_DIR}"
  run rm -f "/etc/default/${SERVICE_NAME}"
  if id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    run userdel "${SERVICE_USER}"
  fi
  if getent group "${SERVICE_USER}" >/dev/null 2>&1; then
    run groupdel "${SERVICE_USER}"
  fi
else
  log "kept ${STATE_DIR}, ${INSTALL_DIR}, ${STATIC_DIR}, and the ${SERVICE_USER} user (use --purge to remove)"
fi

if [[ "${DRY_RUN}" == "1" ]]; then
  log "dry-run complete — nothing was changed."
else
  log "done."
fi
