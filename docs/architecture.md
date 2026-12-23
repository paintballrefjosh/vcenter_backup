# Architecture

## System Overview

vCenter Backup Manager is a three-tier web application:

```
┌─────────────────────────────────────────────────────────────────┐
│                         User Browser                            │
│                    React SPA (Port 80)                          │
└──────────────────────────┬──────────────────────────────────────┘
                           │ HTTP/WebSocket
┌──────────────────────────▼──────────────────────────────────────┐
│                      Nginx Reverse Proxy                        │
│          /api/* → backend:8000    /ws/* → backend:8000          │
└──────────────────────────┬──────────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────────┐
│                   FastAPI Backend (Port 8000)                   │
│                                                                 │
│  ┌─────────────┐  ┌──────────────┐  ┌───────────────────────┐  │
│  │   Routers   │  │   Services   │  │   WebSocket Manager   │  │
│  │  auth       │  │  auth        │  │  ConnectionManager    │  │
│  │  dashboard  │  │  vcenter     │  │  broadcast()          │  │
│  │  backups    │  │  backup      │  │  send_to_client()     │  │
│  │  admin      │  │  storage     │  └───────────────────────┘  │
│  │  users      │  └──────────────┘                             │
│  └─────────────┘                                               │
│                                                                 │
│  ┌─────────────────────────────────────────────────────────┐   │
│  │               SQLAlchemy Async ORM                      │   │
│  │  Models: User | VCenterServer | BackupGroup |           │   │
│  │          BackupJob | VMBackupAssignment |               │   │
│  │          GeneralSetting | BackupTarget | AlertConfig    │   │
│  └─────────────────────────────────────────────────────────┘   │
└──────────────────────────┬──────────────────────────────────────┘
                           │ aiomysql
┌──────────────────────────▼──────────────────────────────────────┐
│                    MariaDB 11 (Port 3306)                       │
│                    Volume: db_data                              │
└─────────────────────────────────────────────────────────────────┘

                           ┌─────────────────┐
                           │  VMware vCenter  │
                           │  Servers         │
                           │  (pyVmomi API)   │
                           └─────────────────┘
```

## Component Details

### Frontend (React + TypeScript)

| Component | Purpose |
|-----------|---------|
| `AuthContext` | JWT token storage and refresh logic |
| `useWebSocket` | Auto-reconnecting WebSocket hook with exponential backoff |
| `useAuth` | Login/logout and user state |
| `Layout` | Sidebar + Header shell wrapping all pages |
| `Dashboard` | Real-time stats via `/ws/dashboard` |
| `Backups` | VM selection and backup group management |
| `Admin` | Tabbed settings panel |
| `Users` | User CRUD |

### Backend (FastAPI + SQLAlchemy)

| Module | Purpose |
|--------|---------|
| `config.py` | Pydantic Settings from environment |
| `database.py` | Async engine, session factory, Base |
| `models/` | SQLAlchemy ORM table definitions |
| `schemas/` | Pydantic request/response models |
| `routers/` | FastAPI route handlers |
| `services/` | Business logic (auth, vCenter, backup, storage) |
| `websockets/` | WebSocket connection manager |

### Database Schema

```
users
  id, username, email, hashed_password, is_active, is_admin, created_at

vcenter_servers
  id, name, host, port, username, password(encrypted), ssl_verify, is_active,
  last_connected, created_at

backup_groups
  id, name, retention_days, max_backups, max_size_gb, incremental_freq_hours,
  full_backup_enabled, full_freq_days, created_at

backup_jobs
  id, group_id(FK), vm_name, vm_id, vcenter_id(FK), status, start_time,
  end_time, size_bytes, type, error_message

vm_backup_assignments
  id, vm_id, vm_name, vcenter_id, group_id

general_settings
  id, key, value, description

backup_targets
  id, name, type, path, host, username, password, is_active,
  total_bytes, used_bytes

alert_configs
  id, type, enabled, email_recipients, webhook_url, threshold_percent
```

## WebSocket Protocol

All WebSocket messages are JSON with the following envelope:

```json
{
  "type": "dashboard_update | backup_status | alert | pong",
  "data": { ... },
  "timestamp": "2024-01-01T00:00:00Z"
}
```

### WebSocket Endpoints

| Endpoint | Message Types | Interval |
|----------|--------------|---------|
| `/ws/dashboard` | `dashboard_update` | Every 15s (configurable) |
| `/ws/backups` | `backup_status` | On job state change |
| `/ws/admin` | `alert` | On alert trigger |

### Dashboard Update Payload

```json
{
  "type": "dashboard_update",
  "data": {
    "overview": {
      "total": 10,
      "pending": 1,
      "running": 2,
      "success": 6,
      "failed": 1,
      "recent_jobs": [...]
    },
    "vcenter_connections": [
      { "id": 1, "name": "VC01", "status": "connected", "latency_ms": 12 }
    ],
    "storage": [
      { "id": 1, "name": "NAS01", "used_bytes": 500000000, "total_bytes": 2000000000 }
    ],
    "bandwidth": {
      "labels": ["00:00", "01:00", ...],
      "upload": [12.3, 45.6, ...],
      "download": [5.1, 8.2, ...]
    }
  },
  "timestamp": "2024-01-01T00:00:00Z"
}
```

## Authentication Flow

```
Client                    Backend
  │                          │
  │── POST /api/auth/login ──▶│
  │                          │── verify credentials
  │◀── { access_token } ─────│
  │                          │
  │── GET /api/... ──────────▶│
  │   Authorization: Bearer   │── validate JWT
  │◀── response ─────────────│
```

- Tokens are JWT signed with HS256
- Stored in browser `localStorage`
- Axios interceptor adds `Authorization: Bearer <token>` to every request
- Token expiry defaults to 30 minutes (configurable)

## Password Encryption

vCenter server passwords and backup target credentials are encrypted at rest using `cryptography.fernet` (symmetric AES-128-CBC with HMAC-SHA256). The encryption key is derived from `SECRET_KEY` in the environment.

## Background Polling

On startup, a background asyncio task polls vCenter connections at `VCENTER_POLL_INTERVAL` seconds (default: 30s) and broadcasts updated dashboard data to all connected WebSocket clients.
