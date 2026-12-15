#!/usr/bin/env bash
# Install, update or configure the filmlog Discord bot on a Linux server (made for an Oracle Cloud
# Always Free VM; works on any Ubuntu/Debian or Oracle Linux/RHEL machine with systemd).
#
#   sudo setup.sh            install, or update to the latest main and restart the bot
#   sudo setup.sh set-env    read the bot's settings (.env lines) from stdin, then restart:
#                            filmlog bot-env | ssh <user>@<server> sudo /opt/filmlog/deploy/oracle/setup.sh set-env
#
# Safe to run again at any time.
set -euo pipefail

REPO="${FILMLOG_REPO:-https://github.com/AkhilKas/filmlog.git}"
BRANCH="${FILMLOG_BRANCH:-main}"
APP_DIR=/opt/filmlog
CONF_DIR=/etc/filmlog          # settings live in $CONF_DIR/.env, readable only by root and the bot
SERVICE=filmlog-bot
BOT_USER=filmlog

log() { printf '==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run this with sudo"

restart_and_show() {
  systemctl restart "$SERVICE"
  log "Restarted. Recent log lines:"
  sleep 8
  journalctl -u "$SERVICE" -n 6 --no-pager --output=cat || true
  systemctl is-active --quiet "$SERVICE" || die "the bot isn't running; see: journalctl -u $SERVICE"
}

if [ "${1:-}" = "set-env" ]; then
  id "$BOT_USER" >/dev/null 2>&1 || die "install first: sudo $0"
  install -d -m 750 -o root -g "$BOT_USER" "$CONF_DIR"
  tmp="$(mktemp "$CONF_DIR/.env.XXXXXX")"
  cat > "$tmp"
  [ -s "$tmp" ] || { rm -f "$tmp"; die "no settings received on stdin"; }
  chown root:"$BOT_USER" "$tmp"
  chmod 640 "$tmp"
  mv "$tmp" "$CONF_DIR/.env"
  log "Saved $(grep -c '=' "$CONF_DIR/.env") settings to $CONF_DIR/.env"
  restart_and_show
  exit 0
fi
[ -z "${1:-}" ] || die "unknown option '$1' (use no option, or set-env)"

# ---------- system packages: git, and Python 3.11 or newer ----------
log "Installing system packages"
if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq git python3 python3-venv >/dev/null
elif command -v dnf >/dev/null; then
  dnf install -y -q git python3.12 >/dev/null   # Oracle Linux 9's default python3 is too old
else
  die "unsupported system: needs apt-get or dnf"
fi

PY=""
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    PY="$(command -v "$candidate")"
    break
  fi
done
[ -n "$PY" ] || die "Python 3.11 or newer is required"

# ---------- the bot's own system user: no login, no shell ----------
if ! id "$BOT_USER" >/dev/null 2>&1; then
  log "Creating system user $BOT_USER"
  useradd --system --home-dir /var/lib/filmlog --create-home --shell /usr/sbin/nologin "$BOT_USER"
fi

# ---------- code: latest $BRANCH ----------
if [ -d "$APP_DIR/.git" ]; then
  log "Updating code to the latest $BRANCH"
  git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
  git -C "$APP_DIR" reset --quiet --hard "origin/$BRANCH"
else
  log "Downloading code"
  git clone --quiet --branch "$BRANCH" "$REPO" "$APP_DIR"
fi
log "Code at $(git -C "$APP_DIR" log -1 --format='%h %s')"

# This script may itself have changed in the update: run the new version once.
if [ -z "${FILMLOG_SETUP_REEXEC:-}" ] && ! cmp -s "$0" "$APP_DIR/deploy/oracle/setup.sh" 2>/dev/null; then
  FILMLOG_SETUP_REEXEC=1 exec bash "$APP_DIR/deploy/oracle/setup.sh" "$@"
fi

# ---------- Python environment ----------
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  log "Creating Python environment ($("$PY" --version))"
  "$PY" -m venv "$APP_DIR/.venv"
fi
log "Installing filmlog and its libraries"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -e "${APP_DIR}[postgres,discord]"

# ---------- service ----------
install -d -m 750 -o root -g "$BOT_USER" "$CONF_DIR"
install -m 644 "$APP_DIR/deploy/oracle/filmlog-bot.service" "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable --quiet "$SERVICE"

if [ -s "$CONF_DIR/.env" ]; then
  restart_and_show
else
  log "Installed. Next, send the bot its settings from your computer:"
  log "  filmlog bot-env | ssh <user>@<this server> sudo $APP_DIR/deploy/oracle/setup.sh set-env"
fi
