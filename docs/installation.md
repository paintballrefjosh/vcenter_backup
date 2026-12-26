# Installation & Upgrade Guide

## Prerequisites

- Docker Engine 24.0+ with the Compose plugin (`docker compose` v2)
- Git
- A MariaDB-compatible host (handled automatically by Docker Compose)
- Network access to your vCenter server(s)

Verify you have the right version:
```bash
docker compose version
# Docker Compose version v2.x.x
```

---

## Fresh Installation

### 1. Clone the repository

```bash
git clone https://github.com/yourorg/vcenter-backup.git
cd vcenter-backup
```

### 2. Configure environment

```bash
cp .env.sample .env
```

Edit `.env` with your values. At minimum change:

| Variable | Description | Example |
|----------|-------------|---------|
| `DB_ROOT_PASSWORD` | MariaDB root password | `str0ng-root-pw` |
| `DB_PASSWORD` | Application DB user password | `str0ng-app-pw` |
| `SECRET_KEY` | JWT signing secret (32+ chars) | `openssl rand -hex 32` |

Generate a strong SECRET_KEY:
```bash
openssl rand -hex 32
```

### 3. Build and start

```bash
docker compose up -d --build
```

This will:
1. Pull the MariaDB 11 image
2. Build the Python FastAPI backend image
3. Build the React frontend (multi-stage) and package it into an Nginx image
4. Start all services, waiting for the database healthcheck to pass before the backend starts
5. On first boot, the backend creates all database tables and the default admin user

### 4. Verify the stack is running

```bash
docker compose ps
```

All three services (`db`, `backend`, `frontend`) should show `Up` or `healthy`.

```bash
docker compose logs backend --tail=20
```

You should see:
```
Default admin user created (username: admin, password: admin)
INFO:     Application startup complete.
```

### 5. Access the application

Open `https://<your-server>` in a browser. Plain `http://` leads there too.

The application makes its own certificate, so the browser warns you the first time. See [HTTPS](#https) to get rid of the warning.

**Default credentials:**
- Username: `admin`
- Password: `admin`

> **Security warning:** Change the admin password immediately after first login via the Users page.

---

## Post-Installation Steps

1. **Change default admin password** — Users → admin → Change Password
2. **Add vCenter servers** — Admin → vCenter Servers → Add Server
3. **Configure backup targets** — Admin → Backup Targets → Add Target
4. **Set up alert notifications** — Admin → Alerts & Notifications
5. **Create backup groups** — Backups → Create Group
6. **Assign VMs to groups** — Backups → select VMs → assign to group

---

## HTTPS

HTTP (port 80) only leads to HTTPS (port 443). Change the ports with `FRONTEND_HTTP_PORT` and `FRONTEND_HTTPS_PORT` in `.env`.

**With the certificate the application makes.** Set `TLS_NAMES` in `.env` to the names and addresses you open it with, such as `backup.example.com,10.0.0.5`, and run `docker compose up -d`. Then have your computer trust the certificate, or accept the browser's warning:

```bash
docker compose cp frontend:/etc/nginx/tls/cert.pem vcenter-backup.crt
```

- Windows: double-click the file, choose Install Certificate > Local Machine > "Trusted Root Certification Authorities"
- macOS: open it in Keychain Access and set it to "Always Trust"
- Firefox: accept the warning once; it remembers the certificate

Compare the fingerprint first with the one in `docker compose logs frontend | grep -i fingerprint`. The certificate is valid for 800 days and is replaced in its last 30, or when `TLS_NAMES` changes. The new one must be trusted again. It can't be used to vouch for other sites.

**With your own certificate.** Uncomment the two lines under `volumes` in `docker-compose.yml`. A renewed file is picked up within a day, or right away with `docker compose restart frontend`. If your tool replaces the file instead of writing to it, only the restart works.

**Behind a proxy that already does HTTPS.** Have it send `X-Forwarded-Proto: https`, or set `HTTPS_REDIRECT=false`. With `false`, anyone can also open the application over plain HTTP, which sends passwords unencrypted.

---

## Upgrading

### Standard upgrade (recommended)

```bash
# Pull latest code
git pull origin master

# Rebuild and restart services (zero-downtime for DB)
docker compose up -d --build --remove-orphans
```

Docker Compose will:
- Rebuild changed images
- Recreate only the containers whose image changed
- Leave the `db` container untouched if the MariaDB image version hasn't changed

### Verify upgrade

```bash
docker compose ps
docker compose logs backend --tail=30
```

Check for any migration errors. The backend runs `init_db()` on startup which applies any new table definitions via SQLAlchemy's `create_all`.

### Upgrading MariaDB major version

If the `docker-compose.yml` bumps the MariaDB image version (e.g., `mariadb:11` → `mariadb:12`):

```bash
# 1. Stop services
docker compose down

# 2. Backup the database first
docker compose up -d db
docker compose exec -T db sh -c 'mariadb-dump --single-transaction -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"' > backup_before_upgrade.sql

# 3. Pull new image and restart
docker compose pull db
docker compose up -d --build
```

---

## Backup & Restore

### Backup the database

The application saves its database to every backup target once a day, see [features.md](features.md#copies-of-the-applications-database). To make a copy by hand:

```bash
docker compose exec -T db sh -c 'mariadb-dump --single-transaction -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"' \
  | gzip > vcenter_backup_db_$(date +%Y%m%d).sql.gz
```

### Restore the database

This replaces everything in the current database. Get the copy from the `_app-database` folder of a backup target. On a new machine, first set up the project and `.env` as described above.

```bash
docker compose up -d --wait db
docker compose stop backend
gunzip -c vcenter-backup_20270101T000000Z.sql.gz \
  | docker compose exec -T db sh -c 'mariadb -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"'
docker compose up -d
```

- Use the same `SECRET_KEY` as before. With another one everything works, except that you have to enter the passwords of the vCenter servers and backup targets again.
- Backups made after the copy are still on the target but not in the list. Job numbers continue 10,000 higher, so new backups don't replace them.

---

## Development Setup

For local development without Docker:

### Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Point to a local MariaDB instance
export DATABASE_URL="mysql+aiomysql://vcbackup:changeme@localhost:3306/vcenter_backup"
export SECRET_KEY="dev-secret-key-change-in-production"

uvicorn app.main:app --reload --port 8000
```

API docs available at `http://localhost:8000/docs` (Swagger UI).

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Development server at `http://localhost:5173` with HMR.

The Vite dev server proxies `/api/*` and `/ws/*` to `http://localhost:8000` — see `vite.config.ts`.

---

## Configuration Reference

All configuration is via environment variables in `.env`:

| Variable | Default | Description |
|----------|---------|-------------|
| `DB_HOST` | `db` | MariaDB hostname |
| `DB_PORT` | `3306` | MariaDB port |
| `DB_NAME` | `vcenter_backup` | Database name |
| `DB_USER` | `vcbackup` | Database username |
| `DB_PASSWORD` | `changeme` | Database password |
| `DB_ROOT_PASSWORD` | `changeme_root` | MariaDB root password |
| `SECRET_KEY` | *(required)* | JWT signing key |
| `ALGORITHM` | `HS256` | JWT algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | JWT token lifetime. 0 means the default, not "never" |
| `VCENTER_POLL_INTERVAL` | `30` | Seconds between vCenter polls |
| `WS_HEARTBEAT_INTERVAL` | `15` | Seconds between WebSocket broadcasts |
| `CORS_ORIGINS` | `http://localhost` | Comma-separated allowed origins |

---

## Troubleshooting

### Backend fails to connect to database

```bash
docker compose logs backend | grep -i "error\|connect"
```

- Ensure `db` service is `healthy` (`docker compose ps`)
- Check `DB_PASSWORD` in `.env` matches `MYSQL_PASSWORD`
- Wait an additional 10-15s for MariaDB to initialize on first run

### Frontend shows "Cannot connect to API"

- Check the backend is running: `curl http://localhost:8000/health`
- Verify the Nginx proxy config: `docker compose logs frontend`

### vCenter connection fails

- Confirm the vCenter host is reachable from the backend container:
  ```bash
  docker compose exec backend python -c "import socket; socket.connect_ex(('vcenter.example.com', 443))"
  ```
- "The certificate of ... was not accepted" means "Verify certificate" is on and the check failed:
  - *unable to get local issuer certificate* or *self-signed certificate*: vCenter uses its own CA. Open `https://<vcenter>/`, choose "Download trusted root CA certificates", and paste the `.0` file from the `lin` folder into "CA certificate"
  - *certificate has expired*: renew it in the vSphere Client under Administration > Certificates
  - *Hostname mismatch*: use the name the certificate was issued for

### Reset admin password

```bash
docker compose exec backend python -c "
import asyncio
from app.database import AsyncSessionLocal
from app.models.user import User
from app.services.auth import get_password_hash
from sqlalchemy import update

async def reset():
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.username=='admin').values(hashed_password=get_password_hash('admin')))
        await db.commit()
        print('Done')

asyncio.run(reset())
"
```

### View all logs

```bash
docker compose logs -f
```

### Full reset (WARNING: destroys all data)

```bash
docker compose down -v
docker compose up -d --build
```
