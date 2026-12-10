#!/usr/bin/env bash
# Move the app from Docker to systemd services, step by step (docs/DEPLOY_ROCKY.md).
#
#   sudo deploy/rocky/from-docker.sh rehearse   # a copy on port 8009; Docker keeps running
#   sudo deploy/rocky/from-docker.sh switch     # the real move to port 8008
#   sudo deploy/rocky/from-docker.sh rollback   # back to Docker
#
# Docker's data volumes are only read, never changed or removed. If `switch` fails at any
# point, the Docker app is started again.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$HERE/../.." && pwd)"
# shellcheck source=deploy/rocky/lib.sh
source "$HERE/lib.sh"
DOCKER_UNIT=msc-intake.service
WEB=msc-intake-web-1 WORKER=msc-intake-worker-1 DB_BOX=msc-intake-db-1
REAL_PORT=8008 TEST_PORT=8009
STAMP="$(date +%Y%m%d-%H%M%S)"
STATE="$ENV_DIR/docker.state" # where Docker kept things, for switch and rollback
[[ $EUID -eq 0 ]] || die "Run with sudo."

# Rows per table, to compare the two databases.
COUNTS="select table_name || ' ' || (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by table_name collate \"C\""
in_docker_db() { docker exec "$DB_BOX" sh -c "$1 -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" ${2:-}"; }
docker_sql() { docker exec "$DB_BOX" sh -c 'psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$0"' "$1"; }
native_sql() { as_postgres psql -XAt -d "$DB" -c "$1"; }

not_live() {
    [[ ! -e $LIVE ]] || die "The app already runs without Docker. Going on would overwrite its data."
}

look_at_docker() {
    local name
    for name in "$WEB" "$WORKER" "$DB_BOX"; do
        [[ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" == true ]] \
            || die "The Docker container $name is not running."
    done
    systemctl is-active -q "$DOCKER_UNIT" || die "$DOCKER_UNIT is not running."
    DOCKER_DIR="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$WEB")"
    MEDIA="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/private_media"}}{{.Source}}{{end}}{{end}}' "$WEB")"
    [[ -d $DOCKER_DIR ]] || die "The Docker project folder was not found."
    [[ -d $MEDIA ]] || die "The Docker folder with the documents was not found."
    install -d -m 750 "$ENV_DIR"
    printf 'DOCKER_DIR=%q\nMEDIA=%q\n' "$DOCKER_DIR" "$MEDIA" > "$STATE"
}

# Changes made by hand on the server (config/settings/base.py) are in the Docker image, so
# they must be in this copy of the code too.
local_changes() {
    local owner here patch
    owner="$(stat -c %U "$DOCKER_DIR")"
    here="$(stat -c %U "$SRC")"
    [[ "$(readlink -f "$DOCKER_DIR")" != "$SRC" ]] \
        || die "Run this from its own folder (git worktree), not from the Docker folder."
    patch="$(runuser -u "$owner" -- git -C "$DOCKER_DIR" diff HEAD -- config document_intake)"
    [[ -n $patch ]] || return 0
    on_code() { printf '%s\n' "$patch" | runuser -u "$here" -- git -C "$SRC" apply "$@" - 2>/dev/null; }
    if on_code --check; then
        on_code
        echo "Copied the server's own changes:"
        runuser -u "$owner" -- git -C "$DOCKER_DIR" diff --stat HEAD -- config document_intake
    elif on_code --reverse --check; then
        echo "The server's own changes are already here."
    else
        die "The server's own changes in $DOCKER_DIR do not fit this version of the code. See: git diff HEAD -- config document_intake"
    fi
}

write_env() { # port, then --rehearsal or nothing
    umask 077
    docker inspect "$WORKER" "$WEB" | python3 "$HERE/docker_env.py" --port "$@" > "$ENV_FILE.new"
    umask 022
    [[ ! -f $ENV_FILE ]] || cp -p "$ENV_FILE" "$ENV_FILE.before-$STAMP"
    mv "$ENV_FILE.new" "$ENV_FILE"
    chown root:"$APP_USER" "$ENV_FILE"
    chmod 640 "$ENV_FILE"
}

prepare() { # port, then --rehearsal or nothing
    getent passwd "$APP_USER" >/dev/null \
        || useradd --system --home-dir "$BASE" --shell /sbin/nologin "$APP_USER"
    write_env "$@"
    "$HERE/install.sh" --prepare
}

stop_native() {
    # shellcheck disable=SC2086
    systemctl stop msc-intake.target $UNITS 2>/dev/null || true
}

copy_data() { # into a fresh database and folder of our own
    local dump="$BACKUPS/docker-$STAMP.dump" owner
    install -d -m 700 "$BACKUPS"
    say "Copying the database"
    (umask 077; in_docker_db pg_dump "-Fc --no-owner --no-acl" > "$dump")
    owner="$(as_postgres psql -XAtc "select pg_get_userbyid(datdba) from pg_database where datname='$DB'")"
    [[ -z $owner || $owner == "$APP_USER" ]] || die "The database $DB belongs to someone else."
    as_postgres dropdb --if-exists "$DB"
    as_postgres createdb -O "$APP_USER" -E UTF8 -T template0 "$DB"
    (cd / && runuser -u "$APP_USER" -- pg_restore --no-owner --no-acl --exit-on-error \
        -h /run/postgresql -d "$DB") < "$dump"
    say "Copying the documents"
    rsync -a --delete --chown="$APP_USER:$APP_USER" "$MEDIA/" "$DATA_DIR/private_media/"
}

same_data() {
    [[ "$(docker_sql "$COUNTS")" == "$(native_sql "$COUNTS")" ]] || return 1
    [[ "$(cd "$MEDIA" && find . -type f | sort | sha256sum)" \
        == "$(cd "$DATA_DIR/private_media" && find . -type f | sort | sha256sum)" ]]
}

start_docker() {
    systemctl enable -q "$DOCKER_UNIT" 2>/dev/null || true
    systemctl start "$DOCKER_UNIT"
}

rehearse() {
    not_live
    look_at_docker
    local_changes
    stop_native
    prepare "$TEST_PORT" --rehearsal
    copy_data
    same_data && echo "Same data as Docker." \
        || echo "Note: Docker is in use, so a few rows or files may already differ."
    "$HERE/install.sh"
    say "Rehearsal ready on port $TEST_PORT. Docker still runs on port $REAL_PORT, untouched."
    echo "It works on a COPY: what you do there is thrown away by 'switch'. Nothing is sent to the portal."
}

failed_switch() {
    trap - EXIT
    say "The move did not work. Starting the Docker app again."
    stop_native
    # shellcheck disable=SC2086
    systemctl disable -q $UNITS msc-intake.target 2>/dev/null || true
    start_docker || true
    echo "Docker: $(systemctl is-active "$DOCKER_UNIT" || true). Nothing was lost; no Docker data was changed."
}

switch() {
    not_live
    look_at_docker
    local_changes
    local busy
    busy="$(docker_sql "select count(*) from document_intake_document where status in ('uploaded','processing') and deleted_at is null")"
    if [[ $busy != 0 && "${1:-}" != --force ]]; then
        die "$busy document(s) are still being read. Wait until they are done. (--force: go on; they are read again after the move.)"
    fi
    stop_native
    prepare "$REAL_PORT" # the long part, while Docker still serves everyone
    trap failed_switch EXIT

    say "Stopping the Docker app"
    systemctl stop "$DOCKER_UNIT"
    (cd "$DOCKER_DIR" && docker compose up -d db >/dev/null 2>&1) # only its database, to read it
    for _ in $(seq 30); do in_docker_db pg_isready "-q" && break; sleep 1; done
    copy_data
    same_data || die "The copy differs from Docker's data."
    echo "Same data as Docker: every table and every file."
    docker stop "$DB_BOX" >/dev/null
    "$HERE/install.sh"
    as_app "python manage.py requeue_pending"
    touch "$LIVE"
    systemctl disable -q "$DOCKER_UNIT"
    local name
    for name in "$WEB" "$WORKER" "$DB_BOX" msc-intake-redis-1; do
        docker update --restart=no "$name" >/dev/null 2>&1 || true # stays off after a reboot
    done
    trap - EXIT
    say "Done. The app runs without Docker on port $REAL_PORT."
    echo "Settings: $ENV_FILE   Backup: $BACKUPS   Back to Docker: sudo $0 rollback"
}

rollback() {
    [[ -f $STATE ]] || die "Nothing to go back to."
    stop_native
    if [[ -e $LIVE ]]; then
        install -d -m 700 "$BACKUPS"
        say "Backing up the data made without Docker"
        (umask 077; as_postgres pg_dump -Fc "$DB" > "$BACKUPS/native-$STAMP.dump")
        rsync -a "$DATA_DIR/private_media/" "$BACKUPS/native-$STAMP-files/"
        rm -f "$LIVE"
    fi
    # shellcheck disable=SC2086
    systemctl disable -q $UNITS msc-intake.target 2>/dev/null || true
    start_docker
    say "Docker is running again."
    echo "Documents added without Docker are not in it; they are saved in $BACKUPS."
}

case "${1:-}" in
    rehearse) rehearse ;;
    switch) switch "${2:-}" ;;
    rollback) rollback ;;
    *) sed -n '2,11p' "${BASH_SOURCE[0]}"; exit 1 ;;
esac
