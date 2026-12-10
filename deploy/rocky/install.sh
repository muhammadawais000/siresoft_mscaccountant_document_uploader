#!/usr/bin/env bash
# Install or update the app without Docker, as systemd services (Rocky / RHEL / Alma 10).
#
#   sudo deploy/rocky/install.sh            # first install, and after every `git pull`
#   sudo deploy/rocky/install.sh --prepare  # everything except the migrations and the start
#
# Safe to run again. It never overwrites /etc/msc-intake/intake.env, and changes nothing that
# belongs to another app: its own PostgreSQL database, its own Nginx process, its own port.
# Coming from Docker? Use from-docker.sh instead; it calls this script.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$HERE/../.." && pwd)"
# shellcheck source=deploy/rocky/lib.sh
source "$HERE/lib.sh"
PREPARE=false
[[ "${1:-}" == --prepare ]] && PREPARE=true
[[ $EUID -eq 0 ]] || die "Run with sudo."

say "System packages"
need() { # package names: install only what is missing, upgrade nothing on purpose
    local missing=()
    for package in "$@"; do rpm -q "$package" >/dev/null 2>&1 || missing+=("$package"); done
    ((${#missing[@]} == 0)) || dnf install -y -q "${missing[@]}"
}
need file-libs tar gzip rsync nginx iproute util-linux
command -v curl >/dev/null || need curl
command -v valkey-server >/dev/null || command -v redis-server >/dev/null || need valkey
# Reads scans when PaddleOCR is not used. The app works without it.
for package in tesseract tesseract-langpack-eng tesseract-langpack-fra; do
    need "$package" >/dev/null 2>&1 || echo "Note: $package is not available here."
done

say "Service user and folders"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$BASE" --shell /sbin/nologin "$APP_USER"
install -d -m 755 "$BASE" "$APP_DIR"
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$DATA_DIR" "$DATA_DIR/private_media" \
    "$VENV" "$BASE/python" "$BASE/.cache"
install -d -o root -g "$APP_USER" -m 750 "$ENV_DIR"

say "Environment file"
if [[ ! -f "$ENV_FILE" ]]; then
    secret="$(head -c 48 /dev/urandom | base64 | tr -d '/+=\n')"
    sed "s|^DJANGO_SECRET_KEY=.*|DJANGO_SECRET_KEY=$secret|" "$HERE/intake.env.example" > "$ENV_FILE"
    chown root:"$APP_USER" "$ENV_FILE"
    chmod 640 "$ENV_FILE"
    echo "Created $ENV_FILE. Edit hosts and Ollama, then run this script again."
    exit 0
fi
PORT="$(env_value INTAKE_HTTP_PORT 8008)"
BIND="$(env_value GUNICORN_BIND 127.0.0.1:8010)"

say "PostgreSQL"
if [[ ! -S /run/postgresql/.s.PGSQL.5432 ]]; then
    [[ -z "$(ss -ltnH 'sport = :5432')" ]] || die "Something other than PostgreSQL uses port 5432."
    need postgresql-server
    [[ -s /var/lib/pgsql/data/PG_VERSION ]] || postgresql-setup --initdb
    systemctl enable --now postgresql
fi
command -v psql >/dev/null || die "PostgreSQL runs, but psql is not installed."
version="$(as_postgres psql -XAtc 'show server_version_num')" || die "Cannot reach PostgreSQL as its postgres user."
((version >= 160000)) || die "PostgreSQL 16 or newer is needed (found $version)."
# The app logs in over the local socket as its own system user ("peer"): no password, and
# no change to pg_hba.conf.
[[ "$(as_postgres psql -XAtc "select 1 from pg_roles where rolname='$APP_USER'")" == 1 ]] \
    || as_postgres createuser "$APP_USER"
if [[ "$(as_postgres psql -XAtc "select 1 from pg_database where datname='$DB'")" != 1 ]]; then
    as_postgres createdb -O "$APP_USER" -E UTF8 -T template0 "$DB"
fi
(cd / && runuser -u "$APP_USER" -- psql -XAtc 'select 1' -h /run/postgresql "$DB" >/dev/null) \
    || die "PostgreSQL does not let '$APP_USER' in over the local socket. pg_hba.conf needs:  local  $DB  $APP_USER  peer"

say "Valkey / Redis"
if ! systemctl is-active -q valkey && ! systemctl is-active -q redis; then
    [[ -z "$(ss -ltnH 'sport = :6379')" ]] || die "Something else already uses port 6379."
    systemctl enable --now valkey 2>/dev/null || systemctl enable --now redis
fi

say "uv (Python package manager)"
UV=/usr/local/bin/uv
[[ -x $UV ]] || curl -LsSf https://astral.sh/uv/0.12.5/install.sh \
    | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh

say "Application code -> $APP_DIR"
rsync -a --delete --chown=root:root --chmod=D755,F644 \
    --exclude=/.git --exclude=/.env --exclude='/.env.*' --exclude=/.venv --exclude=/private_media \
    --exclude=/staticfiles --exclude=__pycache__ --exclude='.*_cache' --exclude='*.docx' \
    "$SRC/" "$APP_DIR/"
install -d -o "$APP_USER" -g "$APP_USER" -m 755 "$APP_DIR/staticfiles"

# PaddleOCR (optional): INSTALL_PADDLE=true in the environment file.
say "Python dependencies"
extra=""
if [[ "$(env_value INSTALL_PADDLE false)" == true ]]; then
    extra="--extra paddle"
    need libglvnd-glx glib2 libgomp
    install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$DATA_DIR/paddlex"
fi
as_app "'$UV' sync --frozen --no-dev --python 3.12 $extra"
if [[ -n $extra ]]; then
    say "PaddleOCR model files (downloaded once)"
    as_app "PADDLE_PDX_CACHE_HOME=$DATA_DIR/paddlex python -c \"from paddleocr import PaddleOCR; PaddleOCR(lang='en', use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False, device='cpu', enable_mkldnn=False)\""
fi

if [[ $PREPARE == true ]]; then
    say "Prepared"
    exit 0
fi

# Nothing of ours may take a port another program holds.
for pair in "msc-intake-nginx:$PORT" "msc-intake-web:${BIND##*:}"; do
    systemctl is-active -q "${pair%%:*}" || [[ -z "$(ss -ltnH "sport = :${pair##*:}")" ]] \
        || die "Port ${pair##*:} is already in use by another program."
done

say "Checks, database migrations, static files"
as_app "python manage.py check --deploy --fail-level ERROR"
as_app "python manage.py migrate --noinput"
as_app "python manage.py collectstatic --noinput -v 0"

say "Nginx and systemd services"
sed -e "s|@PORT@|$PORT|g" -e "s|@BIND@|$BIND|g" "$HERE/nginx.conf" > "$ENV_DIR/nginx.conf"
chmod 644 "$ENV_DIR/nginx.conf"
if command -v getenforce >/dev/null && [[ "$(getenforce)" != Disabled ]]; then
    restorecon -R "$BASE" "$DATA_DIR" "$ENV_DIR"
    setsebool -P httpd_can_network_connect on # Nginx may talk to gunicorn
fi
for unit in msc-intake.target $UNITS; do install -m 644 "$HERE/$unit" "$UNIT_DIR/"; done
systemctl daemon-reload
# Open the port now and after a reboot. No reload: that would disturb Docker's own rules.
if systemctl is-active -q firewalld; then
    firewall-cmd -q --add-port="$PORT/tcp"
    firewall-cmd -q --permanent --add-port="$PORT/tcp"
fi
# shellcheck disable=SC2086
systemctl enable -q msc-intake.target $UNITS
# shellcheck disable=SC2086
systemctl restart $UNITS
systemctl start msc-intake.target # so that restarting the target restarts all three

say "Does it work?"
healthy "$PORT" || die "The website does not answer on port $PORT. See: journalctl -u msc-intake-web -u msc-intake-nginx -n 50"
worker_alive || die "The worker does not answer. See: journalctl -u msc-intake-worker -n 50"
echo "Website OK on port $PORT, worker OK."
