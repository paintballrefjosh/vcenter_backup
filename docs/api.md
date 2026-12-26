# API Reference

Base URL: `http://<host>/api`

All endpoints except `POST /api/auth/login` and `POST /api/auth/refresh` require a JWT bearer token:
```
Authorization: Bearer <token>
```

Users who aren't administrators can view everything on the Dashboard, Backups and Job Log pages, run a backup and retry a failed one. Everything else returns 403.

After 5 failed sign-ins for a username (or 20 in total) from one address within 15 minutes, further attempts return 429 with a `Retry-After` header.

WebSocket connections must send `{"type": "auth", "token": "<access token>"}` as their first message. They are closed with code 4401 if the token is missing, invalid or expired.

---

## Authentication

### POST /api/auth/login
Authenticate and receive a JWT token.

**Request:**
```json
{
  "username": "admin",
  "password": "admin"
}
```

**Response 200:**
```json
{
  "access_token": "eyJ...",
  "token_type": "bearer"
}
```

**Response 401:**
```json
{ "detail": "Incorrect username or password" }
```

---

### GET /api/auth/me
Get the currently authenticated user.

**Response 200:**
```json
{
  "id": 1,
  "username": "admin",
  "email": "admin@localhost",
  "is_active": true,
  "is_admin": true,
  "created_at": "2024-01-01T00:00:00Z"
}
```

---

## Dashboard

### GET /api/dashboard/overview
Get backup job counts and recent jobs.

**Response 200:**
```json
{
  "total": 42,
  "pending": 2,
  "running": 3,
  "success": 35,
  "failed": 2,
  "recent_jobs": [
    {
      "id": 10,
      "vm_name": "web-01",
      "status": "success",
      "type": "incremental",
      "start_time": "2024-01-01T02:00:00Z",
      "end_time": "2024-01-01T02:14:32Z",
      "size_bytes": 2147483648
    }
  ]
}
```

---

### GET /api/dashboard/vcenter-connections
Get connection status for all configured vCenter servers.

**Response 200:**
```json
[
  {
    "id": 1,
    "name": "Production vCenter",
    "host": "vcenter.example.com",
    "status": "connected",
    "latency_ms": 8,
    "last_connected": "2024-01-01T03:00:00Z"
  }
]
```

---

### GET /api/dashboard/bandwidth
Get bandwidth utilization time-series for the last 24 hours.

**Response 200:**
```json
{
  "labels": ["00:00", "01:00", "02:00", "..."],
  "upload_mbps": [12.4, 45.2, 8.1, "..."],
  "download_mbps": [3.2, 5.6, 1.0, "..."]
}
```

---

### GET /api/dashboard/storage
Get utilization for all backup targets.

**Response 200:**
```json
[
  {
    "id": 1,
    "name": "NAS Primary",
    "type": "nfs",
    "used_bytes": 536870912000,
    "total_bytes": 2199023255552,
    "used_percent": 24.4,
    "is_active": true
  }
]
```

---

### WebSocket /ws/dashboard
Real-time dashboard updates. Broadcasts `dashboard_update` messages every `WS_HEARTBEAT_INTERVAL` seconds.

**Client → Server (keepalive):**
```json
{ "type": "ping" }
```

**Server → Client:**
```json
{
  "type": "dashboard_update",
  "data": { "overview": {...}, "vcenter_connections": [...], "storage": [...], "bandwidth": {...} },
  "timestamp": "2024-01-01T00:00:00Z"
}
```

---

## Backups

### GET /api/backups/vms
List all VMs from all connected vCenter servers.

**Query params:** `vcenter_id` (optional, filter by server)

**Response 200:**
```json
[
  {
    "vm_id": "vm-100",
    "vm_name": "web-server-01",
    "power_state": "poweredOn",
    "memory_mb": 4096,
    "cpu_count": 2,
    "vcenter_id": 1,
    "vcenter_name": "Production vCenter"
  }
]
```

---

### GET /api/backups/groups
List all backup groups.

**Response 200:**
```json
[
  {
    "id": 1,
    "name": "Daily Incrementals",
    "retention_days": 30,
    "max_backups": 30,
    "incremental_freq_hours": 24,
    "full_backup_enabled": true,
    "full_freq_days": 7,
    "created_at": "2024-01-01T00:00:00Z",
    "vm_count": 12
  }
]
```

---

### POST /api/backups/groups
Create a backup group.

**Request:**
```json
{
  "name": "Daily Incrementals",
  "retention_days": 30,
  "max_backups": 30,
  "incremental_freq_hours": 24,
  "full_backup_enabled": true,
  "full_freq_days": 7
}
```

**Response 201:** Created backup group object.

---

### PUT /api/backups/groups/{id}
Update a backup group.

**Request:** Same fields as POST (all optional).

**Response 200:** Updated backup group object.

---

### DELETE /api/backups/groups/{id}
Delete a backup group.

**Response 204:** No content.

---

### GET /api/backups/assignments
List VM-to-group assignments.

**Response 200:**
```json
[
  {
    "id": 1,
    "vm_id": "vm-100",
    "vm_name": "web-server-01",
    "vcenter_id": 1,
    "group_id": 1,
    "group_name": "Daily Incrementals"
  }
]
```

---

### POST /api/backups/assignments
Assign a VM to a backup group.

**Request:**
```json
{
  "vm_id": "vm-100",
  "vm_name": "web-server-01",
  "vcenter_id": 1,
  "group_id": 1
}
```

**Response 201:** Created assignment object.

---

### DELETE /api/backups/assignments/{id}
Remove a VM from its backup group.

**Response 204:** No content.

---

### GET /api/backups/jobs
List backup jobs.

**Query params:** `status`, `vm_id`, `group_id`, `limit` (default 50), `offset` (default 0)

**Response 200:** Array of backup job objects.

---

### POST /api/backups/jobs/{id}/retry
Retry a failed backup job.

**Response 200:** New job object.

---

### WebSocket /ws/backups
Real-time backup job status updates.

**Server → Client (on job state change):**
```json
{
  "type": "backup_status",
  "data": {
    "job_id": 42,
    "vm_name": "web-server-01",
    "status": "running",
    "progress_percent": 45,
    "start_time": "2024-01-01T02:00:00Z"
  },
  "timestamp": "2024-01-01T02:07:23Z"
}
```

---

## Admin

### GET /api/admin/settings
Get all general settings as key/value pairs.

**Response 200:**
```json
[
  { "id": 1, "key": "app_name", "value": "vCenter Backup Manager", "description": "Application display name" }
]
```

---

### PUT /api/admin/settings
Update general settings (upsert by key).

**Request:**
```json
[
  { "key": "app_name", "value": "My Backup Manager" }
]
```

**Response 200:** Updated settings array.

---

### GET /api/admin/backup-targets
List backup targets.

**Response 200:**
```json
[
  {
    "id": 1,
    "name": "NAS Primary",
    "type": "nfs",
    "path": "/backups/vcenter",
    "host": "nas01.example.com",
    "username": null,
    "is_active": true,
    "total_bytes": 2199023255552,
    "used_bytes": 536870912000
  }
]
```

---

### POST /api/admin/backup-targets
Add a backup target.

**Request:**
```json
{
  "name": "NAS Primary",
  "type": "nfs",
  "path": "/backups/vcenter",
  "host": "nas01.example.com",
  "username": null,
  "password": null,
  "is_active": true
}
```

**Response 201:** Created target object (password not returned).

---

### PUT /api/admin/backup-targets/{id}
Update a backup target.

**Response 200:** Updated target object.

---

### DELETE /api/admin/backup-targets/{id}
Delete a backup target.

**Response 204:** No content.

---

### GET /api/admin/vcenter-servers
List configured vCenter servers.

**Response 200:** Array of vCenter server objects (passwords omitted).

---

### POST /api/admin/vcenter-servers
Add a vCenter server.

**Request:**
```json
{
  "name": "Production vCenter",
  "host": "vcenter.example.com",
  "port": 443,
  "username": "backup-svc@vsphere.local",
  "password": "secret",
  "ssl_verify": true,
  "ca_certificate": "-----BEGIN CERTIFICATE-----\n...",
  "is_active": true
}
```

`ca_certificate` is optional: the CA to trust, as PEM text, when the vCenter's certificate isn't signed by a well-known one.

**Response 201:** Created server object. **400** if `ssl_verify` is on and the vCenter's certificate fails the check.

---

### PUT /api/admin/vcenter-servers/{id}
Update a vCenter server.

**Response 200:** Updated server object.

---

### DELETE /api/admin/vcenter-servers/{id}
Delete a vCenter server.

**Response 204:** No content.

---

### GET /api/admin/alerts
List alert configurations.

**Response 200:**
```json
[
  {
    "id": 1,
    "type": "backup_failed",
    "enabled": true,
    "email_recipients": "ops@example.com,alerts@example.com",
    "webhook_url": "https://hooks.slack.com/...",
    "threshold_percent": null
  }
]
```

---

### POST /api/admin/alerts
Create an alert configuration.

**Request:**
```json
{
  "type": "storage_warning",
  "enabled": true,
  "email_recipients": "ops@example.com",
  "webhook_url": null,
  "threshold_percent": 85
}
```

Alert types: `backup_complete`, `backup_failed`, `storage_warning`, `vcenter_disconnected`

**Response 201:** Created alert config object.

---

### PUT /api/admin/alerts/{id}
Update an alert configuration.

**Response 200:** Updated alert config object.

---

### POST /api/admin/settings/test-email
Send a test message with the saved email settings.

**Request:** `{"to": "ops@example.com"}`, or several addresses separated by commas.

**Response 204.** **400** with the reason if the mail server can't be reached or refuses the message.

---

### POST /api/admin/alerts/{id}/test
Send a test message to the alert's email addresses and webhook.

**Response 204:** Sent. **Response 400:** Nothing to send to, or the delivery error.

---

### DELETE /api/admin/alerts/{id}
Delete an alert configuration.

**Response 204:** No content.

---

## Notifications

### GET /api/notifications
The 30 latest notifications and how many the current user hasn't read.

```json
{
  "unread": 1,
  "items": [
    {
      "id": 12,
      "level": "error",
      "title": "Backup failed: web-server-01",
      "body": "...",
      "count": 3,
      "created_at": "2024-01-01T02:30:00"
    }
  ]
}
```

`level` is `error`, `warning` or `info`. A repeating problem is one entry with a higher `count`.

### POST /api/notifications/read
Mark notifications as read for the current user: `{"up_to_id": 12}`. **Response 204.**

---

## Users

### GET /api/users
List all users. Requires `is_admin=true`.

**Response 200:**
```json
[
  {
    "id": 1,
    "username": "admin",
    "email": "admin@localhost",
    "is_active": true,
    "is_admin": true,
    "created_at": "2024-01-01T00:00:00Z"
  }
]
```

---

### POST /api/users
Create a user. Requires `is_admin=true`.

**Request:**
```json
{
  "username": "jdoe",
  "email": "jdoe@example.com",
  "password": "securepassword",
  "is_admin": false,
  "is_active": true
}
```

**Response 201:** Created user object (no password).

---

### PUT /api/users/{id}
Update a user. Requires `is_admin=true` or own user.

**Request:** Any subset of `email`, `is_active`, `is_admin`.

**Response 200:** Updated user object.

---

### DELETE /api/users/{id}
Delete a user. Requires `is_admin=true`. Cannot delete last admin.

**Response 204:** No content.

---

### PUT /api/users/{id}/password
Change a user's password.

**Request:**
```json
{
  "current_password": "oldpass",
  "new_password": "newpass"
}
```

**Response 200:**
```json
{ "message": "Password updated successfully" }
```

---

## Health Check

### GET /health
Service health check (no auth required).

**Response 200:**
```json
{ "status": "ok" }
```

---

## Error Responses

All errors return standard HTTP status codes with a detail field:

```json
{ "detail": "Error message here" }
```

| Code | Meaning |
|------|---------|
| 400 | Bad request / validation error |
| 401 | Unauthorized (missing/invalid token) |
| 403 | Forbidden (insufficient permissions) |
| 404 | Resource not found |
| 409 | Conflict (e.g. duplicate username) |
| 422 | Unprocessable entity (schema validation) |
| 500 | Internal server error |
