# Shared by install.sh and from-docker.sh (sourced, not run).
# shellcheck shell=bash disable=SC2034
APP_USER=msc-intake
BASE=/opt/msc-intake
APP_DIR="$BASE/app"
VENV="$BASE/venv"
DATA_DIR=/var/lib/msc-intake
ENV_DIR=/etc/msc-intake
ENV_FILE="$ENV_DIR/intake.env"
UNIT_DIR=/etc/systemd/system
BACKUPS=/var/backups/msc-intake
LIVE="$DATA_DIR/LIVE" # exists once this install holds the real data
DB=msc_intake
UNITS="msc-intake-web.service msc-intake-worker.service msc-intake-nginx.service"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

# A command as the service user, with the production environment loaded.
as_app() {
    runuser -u "$APP_USER" -- env -i HOME="$DATA_DIR" PATH="$VENV/bin:/usr/local/bin:/usr/bin:/bin" \
        UV_PROJECT_ENVIRONMENT="$VENV" UV_PYTHON_INSTALL_DIR="$BASE/python" \
        UV_CACHE_DIR="$BASE/.cache/uv" \
        bash -c "set -a; source '$ENV_FILE'; set +a; cd '$APP_DIR'; $*"
}

as_postgres() { (cd / && runuser -u postgres -- "$@"); }

env_value() { (set +u; set -a; source "$ENV_FILE"; printf '%s' "${!1:-$2}"); }

# Is the website answering on this port? (tried for up to a minute)
healthy() {
    local host
    host="$(env_value DJANGO_ALLOWED_HOSTS localhost)"
    host="${host%%,*}"
    [[ $host == *"*"* || $host == .* ]] && host=localhost
    for _ in $(seq 30); do
        curl -fsS -o /dev/null -H "Host: $host" "http://127.0.0.1:$1/accounts/login/" 2>/dev/null && return 0
        sleep 2
    done
    return 1
}

worker_alive() {
    for _ in $(seq 10); do
        as_app "celery -A config inspect ping --timeout 5" >/dev/null 2>&1 && return 0
        sleep 2
    done
    return 1
}
