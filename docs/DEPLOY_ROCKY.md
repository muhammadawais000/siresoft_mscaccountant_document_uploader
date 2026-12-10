# Running on the server without Docker (Rocky Linux 10, systemd)

```
browser -> Nginx :8008 -> gunicorn 127.0.0.1:8010 -> PostgreSQL (local socket)
                                  |
                               Valkey -> Celery worker -> PaddleOCR / Ollama / MSC portal
```

| Service | What it runs |
|---|---|
| `msc-intake-web` | the pages and the API (gunicorn) |
| `msc-intake-worker` | background work: reading documents, the MSC portal (Celery) |
| `msc-intake-nginx` | the app's own Nginx, on the port people open |
| `msc-intake.target` | all three; they start at boot and restart after a crash |

`postgresql` and `valkey` (Redis) are the server's own services. `msc-intake.service`
(without `target`) is the old Docker app.

The app takes nothing that belongs to another program: its own database (`msc_intake`),
its own Nginx process and configuration (port 80 and the system's Nginx are not touched),
and no change to `pg_hba.conf`. Other Docker apps go on as they are.

| Path | Contents |
|---|---|
| `~/msc-intake-native` | the checkout: `git pull` here |
| `/opt/msc-intake/app`, `/opt/msc-intake/venv` | the installed code and its Python packages |
| `/etc/msc-intake/intake.env` | settings and secrets |
| `/var/lib/msc-intake/private_media` | uploaded documents: **back up with the database** |
| `/var/backups/msc-intake` | copies made by `from-docker.sh` |

## Moving from Docker

Docker's data is only read. Keep its folder and its volumes until you are sure.

**1. Get the code**, in a folder of its own. Do not switch the branch in the Docker folder:
it is the way back.

```bash
cd ~/siresoft_mscaccountant_document_uploader
git fetch origin
git worktree add ~/msc-intake-native feature/no-docker
cd ~/msc-intake-native
```

**2. Rehearse** (nobody notices; Docker keeps running on 8008):

```bash
sudo deploy/rocky/from-docker.sh rehearse
```

It moves the settings out of the running containers, copies in the server's own changes to
`config/`, copies the database and the documents, and starts the app on
**http://SERVER:8009**. Sign in and try it: open documents, upload one, look at the Excel.
It is a copy: nothing is sent to the portal, and what you do there is thrown away.

**3. Switch** (Docker stops, the app comes back on 8008 after a minute or so):

```bash
sudo deploy/rocky/from-docker.sh switch
```

It refuses while documents are being read, compares every table's row count and the list of
files with Docker's, and starts the Docker app again by itself if anything fails.

**Back to Docker**, at any time:

```bash
sudo deploy/rocky/from-docker.sh rollback
```

Documents added after the switch are not in Docker; they are saved in `/var/backups/msc-intake`.

## Every day

```bash
systemctl status msc-intake-web msc-intake-worker msc-intake-nginx
sudo systemctl restart msc-intake.target          # after editing intake.env
sudo journalctl -u msc-intake-worker -f           # what the worker is doing
sudo journalctl -u msc-intake-web -f              # the website

cd ~/msc-intake-native && git pull && sudo deploy/rocky/install.sh    # new version
```

`install.sh` runs the migrations and restarts the services. The worker gets up to 5 minutes
to finish a document; one cut off anyway is read again.

A `manage.py` command (here: the worker's connection to Ollama):

```bash
sudo runuser -u msc-intake -- bash -c 'set -a; source /etc/msc-intake/intake.env; cd /opt/msc-intake/app; /opt/msc-intake/venv/bin/python manage.py check_ollama'
```

## A new server (nothing to move)

```bash
git clone --branch feature/no-docker <repository> ~/msc-intake-native && cd ~/msc-intake-native
sudo deploy/rocky/install.sh          # makes /etc/msc-intake/intake.env and stops
sudo vi /etc/msc-intake/intake.env    # hosts, Ollama models
sudo deploy/rocky/install.sh          # installs and starts everything
```

PostgreSQL 16 and Valkey are installed when they are missing. Then make the first user with
`manage.py createsuperuser` (as above).

## HTTPS

Until then the app runs over plain http, with `DJANGO_SECURE_SSL_REDIRECT=false`,
`DJANGO_SECURE_COOKIES=false` and `DJANGO_SECURE_HSTS_SECONDS=0`. With a domain and a
certificate, add a `listen ... ssl` server to `deploy/rocky/nginx.conf`, set the first two to
`true`, and add the domain to `DJANGO_ALLOWED_HOSTS` and (with `https://`) to
`DJANGO_CSRF_TRUSTED_ORIGINS`.
