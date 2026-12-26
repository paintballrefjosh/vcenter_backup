# vCenter Backup Manager

A comprehensive web application for managing VMware vCenter backups. Built with FastAPI, React, and MariaDB — deployable with a single Docker Compose command.

## Features

- **Dashboard**: Real-time overview via WebSocket — backup job counts, vCenter connection status with latency, bandwidth charts, storage utilization
- **Backup Management**: Multi-vCenter VM discovery, backup group configuration, VM-to-group assignment, job history with retry support
- **Administration**: General settings, backup targets (local/NFS/SMB/S3), vCenter server management, alert & notification configuration
- **User Management**: Full CRUD for users, role-based access (admin/user), password management
- **Security**: JWT authentication, Fernet-encrypted passwords in database, bcrypt password hashing
- **Real-time Updates**: WebSocket streams for dashboard, backup jobs, and admin alerts

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                   Browser (React)                    │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌────────┐ │
│  │Dashboard │ │ Backups  │ │  Admin   │ │ Users  │ │
│  └────┬─────┘ └────┬─────┘ └────┬─────┘ └───┬────┘ │
│       │  WebSocket  │  REST API  │            │      │
└───────┼─────────────┼────────────┼────────────┼──────┘
        │             │            │            │
┌───────▼─────────────▼────────────▼────────────▼──────┐
│              Nginx (Ports 80 and 443)                 │
│         Serves static files + proxies /api /ws       │
└───────────────────────────┬───────────────────────────┘
                            │
┌───────────────────────────▼───────────────────────────┐
│              FastAPI Backend (Port 8000)              │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌─────────┐ │
│  │   Auth   │ │Dashboard │ │ Backups  │ │  Admin  │ │
│  │  Router  │ │  Router  │ │  Router  │ │ Router  │ │
│  └──────────┘ └──────────┘ └──────────┘ └─────────┘ │
│  ┌─────────────────────────────────────────────────┐ │
│  │           SQLAlchemy Async ORM                  │ │
│  └─────────────────────┬───────────────────────────┘ │
│  ┌──────────┐           │  ┌───────────────────────┐ │
│  │ pyVmomi  │           │  │  WebSocket Manager    │ │
│  │(vCenter) │           │  │(dashboard/backup/admin│ │
│  └──────────┘           │  └───────────────────────┘ │
└───────────────────────┬─┘
                        │
┌───────────────────────▼───────────────────────────────┐
│                MariaDB 11 (Port 3306)                 │
│  users | vcenter_servers | backup_groups | backup_jobs │
│  vm_backup_assignments | backup_targets | alert_configs│
└───────────────────────────────────────────────────────┘
```

## Prerequisites

- Docker Engine 24+
- Docker Compose v2 (included with Docker Desktop / modern Docker installs)
- 2GB RAM minimum, 4GB recommended

## Quick Start

```bash
# 1. Clone or navigate to the project
cd /path/to/vcenter_backup

# 2. Copy and edit environment file
cp .env.sample .env
# Edit .env with your preferred passwords and secret key

# 3. Build and start all services
docker compose up -d --build

# 4. Access the application
# Frontend: https://localhost (makes its own certificate, see docs/installation.md)
# API docs: http://localhost:8000/docs
# Backend direct: http://localhost:8000
```

Default login: **admin / admin**

> **WARNING**: Change the default admin password immediately after first login.

## Upgrade

```bash
# Pull latest changes
git pull

# Rebuild and restart services (preserves database data)
docker compose up -d --build
```

## Default Credentials

| Field    | Value   |
|----------|---------|
| Username | admin   |
| Password | admin   |

**Change these immediately** in the Users page after first login.

## Configuration Reference

All configuration is via environment variables (`.env` file):

| Variable                      | Default                                | Description                          |
|-------------------------------|----------------------------------------|--------------------------------------|
| `DB_HOST`                     | `db`                                   | MariaDB hostname                     |
| `DB_PORT`                     | `3306`                                 | MariaDB port                         |
| `DB_NAME`                     | `vcenter_backup`                       | Database name                        |
| `DB_USER`                     | `vcbackup`                             | Database user                        |
| `DB_PASSWORD`                 | `changeme`                             | Database password                    |
| `DB_ROOT_PASSWORD`            | `changeme_root`                        | MariaDB root password                |
| `SECRET_KEY`                  | *(change this)*                        | JWT signing key (min 32 chars)       |
| `ALGORITHM`                   | `HS256`                                | JWT algorithm                        |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30`                                   | JWT token lifetime in minutes. 0 means the default, not "never" |
| `VCENTER_POLL_INTERVAL`       | `30`                                   | Seconds between vCenter polls        |
| `WS_HEARTBEAT_INTERVAL`       | `15`                                   | WebSocket heartbeat interval seconds |
| `CORS_ORIGINS`                | `http://localhost,http://localhost:80` | Allowed CORS origins (comma-sep)     |

## Development Setup

### Backend (Python)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export DATABASE_URL="mysql+aiomysql://vcbackup:changeme@localhost:3306/vcenter_backup"
export SECRET_KEY="dev-secret-key-change-in-production"

uvicorn app.main:app --reload --port 8000
```

### Frontend (Node)

```bash
cd frontend
npm install
npm run dev
# Runs on http://localhost:5173 with API proxy to :8000
```

### Database (local dev)

```bash
docker run -d \
  --name vcbackup-db \
  -e MYSQL_ROOT_PASSWORD=root \
  -e MYSQL_DATABASE=vcenter_backup \
  -e MYSQL_USER=vcbackup \
  -e MYSQL_PASSWORD=changeme \
  -p 3306:3306 \
  mariadb:11
```

## Documentation

- [Features](docs/features.md) — Detailed feature documentation
- [Architecture](docs/architecture.md) — System architecture and data flow
- [API Reference](docs/api.md) — All REST endpoints and WebSocket protocol
- [Installation Guide](docs/installation.md) — Detailed setup and upgrade guide
