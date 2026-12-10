"""Make /etc/msc-intake/intake.env from the settings of the running Docker containers.

Reads `docker inspect <worker> <web>` (JSON) on stdin and writes the file to stdout. Only
the names of the settings are printed for people (stderr), never their values.
"""

import argparse
import ipaddress
import json
import re
import sys
from typing import Any
from urllib.parse import urlsplit

KEEP = re.compile(r"^(DJANGO_|INTAKE_|OLLAMA_|CELERY_|PADDLE_|LOG_|DB_|INSTALL_PADDLE$)")
SAFE = re.compile(r"^[A-Za-z0-9_./:,@%+=-]*$")


def quoted(value: str) -> str:
    """``value`` as systemd's EnvironmentFile and bash's ``source`` both read it."""
    if "\n" in value:
        raise SystemExit("A setting with a line break cannot be moved; change it first.")
    if SAFE.match(value):
        return value
    if "'" not in value:
        return f"'{value}'"
    return '"' + re.sub(r'([\\"`$])', r"\\\1", value) + '"'


def ollama(url: str) -> str:
    """The Ollama address as seen from the server itself, not from a container."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        bridge = ipaddress.ip_address(host) in ipaddress.ip_network("172.16.0.0/12")
    except ValueError:
        bridge = host == "host.docker.internal"
    return url.replace(host, "127.0.0.1", 1) if bridge else url


def concurrency(command: list[str]) -> str:
    found = re.search(r"--concurrency[= ](\d+)", " ".join(command))
    return found.group(1) if found else "1"


def settings(containers: list[dict[str, Any]], *, port: str, rehearsal: bool) -> dict[str, str]:
    values: dict[str, str] = {}
    command: list[str] = []
    for container in containers:
        config = container["Config"]
        line = (config.get("Entrypoint") or []) + (config.get("Cmd") or [])
        if "worker" in line or "celery" in " ".join(line):
            command = line
        for item in config["Env"]:
            name, _, value = item.partition("=")
            if KEEP.match(name):
                values[name] = value
    values.update(
        DJANGO_SETTINGS_MODULE="config.settings.prod",
        DJANGO_DEBUG="false",
        # Plain http, as with Docker. Set to true / true / 31536000 once HTTPS is in place.
        DJANGO_SECURE_SSL_REDIRECT="false",
        DJANGO_SECURE_COOKIES="false",
        DJANGO_SECURE_HSTS_SECONDS="0",
        DATABASE_URL="postgres:////run/postgresql/msc_intake",
        CELERY_BROKER_URL="redis://127.0.0.1:6379/0",
        CELERY_RESULT_BACKEND="redis://127.0.0.1:6379/1",
        CELERY_TASK_ALWAYS_EAGER="false",
        CELERY_CONCURRENCY=concurrency(command),
        INTAKE_PRIVATE_STORAGE_ROOT="/var/lib/msc-intake/private_media",
        PADDLE_PDX_CACHE_HOME="/var/lib/msc-intake/paddlex",
        GUNICORN_BIND="127.0.0.1:8010",
        GUNICORN_WORKERS="3",
        INTAKE_HTTP_PORT=port,
    )
    values.setdefault("LOG_LEVEL", "INFO")
    values.setdefault("LOG_FORMAT", "console")
    if values.get("OLLAMA_BASE_URL"):
        values["OLLAMA_BASE_URL"] = ollama(values["OLLAMA_BASE_URL"])
    if rehearsal:  # a copy of the data must never send anything to the portal
        for name in list(values):
            if name.startswith("INTAKE_PORTAL_"):
                values[name] = ""
    return values


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True)
    parser.add_argument("--rehearsal", action="store_true")
    args = parser.parse_args()
    values = settings(json.load(sys.stdin), port=args.port, rehearsal=args.rehearsal)
    if not values.get("DJANGO_SECRET_KEY"):
        raise SystemExit("DJANGO_SECRET_KEY was not found in the Docker containers.")
    print("# Made by deploy/rocky/from-docker.sh from the Docker containers' settings.")
    print("# After editing: sudo systemctl restart msc-intake.target")
    for name in sorted(values):
        print(f"{name}={quoted(values[name])}")
    print("Settings moved: " + ", ".join(sorted(values)), file=sys.stderr)


if __name__ == "__main__":
    main()
