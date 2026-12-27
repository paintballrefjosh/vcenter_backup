import asyncio
import os
import subprocess
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional
from app.database import get_db
from app.services.auth import get_current_admin
from app.services.app_backup import app_backup
from app.services.storage import (
    encrypt_value, fetch_host_key, host_key_fingerprint, storage_service,
)
from app.models.settings import SECRET_SETTINGS, GeneralSetting, BackupTarget, AlertConfig, TargetType
from app.models.vcenter import VCenterServer
from app.schemas.settings import (
    HostKeyApproval, HostKeyRead,
    GeneralSettingRead, GeneralSettingUpdate, TestEmailRequest,
    BackupTargetCreate, BackupTargetUpdate, BackupTargetRead,
    AlertConfigRead, AlertConfigUpdate,
    BrowseRequest, BrowseEntry, BrowseResult,
)
from app.schemas.vcenter import VCenterCreate, VCenterUpdate, VCenterRead
from app.services.summary import TIME_KEY, parse_time
from app.services.vcenter import check_certificate, vcenter_service
from app.models.user import User


# ── Directory browsing helpers ────────────────────────────────────────────────

def _browse_local(path: str) -> BrowseResult:
    if not path:
        path = "/"
    path = os.path.normpath(path)
    if not os.path.isdir(path):
        raise HTTPException(status_code=400, detail=f"Not a directory: {path}")
    try:
        entries = []
        with os.scandir(path) as it:
            for entry in sorted(it, key=lambda e: e.name.lower()):
                if entry.is_dir(follow_symlinks=True):
                    entries.append(BrowseEntry(name=entry.name, path=os.path.join(path, entry.name)))
        parent = str(os.path.dirname(path)) if path != "/" else None
        return BrowseResult(current_path=path, parent_path=parent, entries=entries)
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"Permission denied: {path}")
    except OSError as e:
        raise HTTPException(status_code=500, detail=str(e))


def _browse_nfs(host: str, path: str) -> BrowseResult:
    """List NFS exports from the remote host using showmount."""
    if not host:
        raise HTTPException(status_code=400, detail="Host is required for NFS browsing")
    try:
        result = subprocess.run(
            ["showmount", "-e", "--no-headers", host],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            # Some showmount versions don't support --no-headers
            result = subprocess.run(
                ["showmount", "-e", host],
                capture_output=True, text=True, timeout=10
            )
        if result.returncode != 0:
            raise HTTPException(status_code=400, detail=f"showmount failed: {result.stderr.strip() or 'Unable to contact host'}")
        exports = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("/"):
                export_path = line.split()[0]
                exports.append(BrowseEntry(name=export_path, path=export_path))
        return BrowseResult(current_path="", parent_path=None, entries=exports)
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="showmount not found — nfs-common may not be installed")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=408, detail=f"Timed out contacting {host}")


def _browse_smb(host: str, username: Optional[str], password: Optional[str], path: str) -> BrowseResult:
    """Browse an SMB server's shares or a directory within a share."""
    if not host:
        raise HTTPException(status_code=400, detail="Host is required for SMB browsing")
    try:
        from smb.SMBConnection import SMBConnection
    except ImportError:
        raise HTTPException(status_code=500, detail="pysmb not installed")

    username = username or ""
    password = password or ""
    # Derive a simple client name
    client_machine = "vcbackup"

    # Path format: "" → list shares; "Share" or "Share/sub/dir" → browse inside
    share_name = ""
    subpath = "/"
    if path:
        parts = path.lstrip("/").split("/", 1)
        share_name = parts[0]
        subpath = "/" + parts[1] if len(parts) > 1 else "/"

    try:
        # Try port 445 (direct TCP) first, then 139 (NetBIOS) with separate connection objects
        conn = None
        for port, direct_tcp in ((445, True), (139, False)):
            try:
                c = SMBConnection(username, password, client_machine, host,
                                  use_ntlm_v2=True, is_direct_tcp=direct_tcp)
                if c.connect(host, port, timeout=10):
                    conn = c
                    break
                c.close()
            except Exception:
                continue
        if conn is None:
            raise HTTPException(status_code=400, detail=f"Could not connect to SMB host: {host}")

        if not share_name:
            # List shares
            shares = conn.listShares()
            entries = [
                BrowseEntry(name=s.name, path=s.name)
                for s in shares
                if not s.name.endswith("$")  # hide admin shares
            ]
            conn.close()
            return BrowseResult(current_path="", parent_path=None, entries=entries)
        else:
            # List directories within the share
            files = conn.listPath(share_name, subpath)
            entries = []
            for f in sorted(files, key=lambda x: x.filename.lower()):
                if f.filename in (".", ".."):
                    continue
                if f.isDirectory:
                    child_path = f"{share_name}{subpath.rstrip('/')}/{f.filename}"
                    entries.append(BrowseEntry(name=f.filename, path=child_path))

            # Build parent path
            if subpath == "/":
                parent = None  # back to share list
            else:
                parent_sub = "/" + "/".join(subpath.strip("/").split("/")[:-1])
                if parent_sub == "/":
                    parent = share_name
                else:
                    parent = f"{share_name}{parent_sub}"

            conn.close()
            return BrowseResult(
                current_path=f"{share_name}{subpath}",
                parent_path=parent,
                entries=entries,
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

def _browse_ssh(host: str, username: Optional[str], password: Optional[str], path: str,
                host_key: Optional[str]) -> BrowseResult:
    """Browse directories on a remote server via SFTP/SSH."""
    if not host:
        raise HTTPException(status_code=400, detail="Host is required for SSH browsing")
    try:
        import paramiko  # noqa: F401
    except ImportError:
        raise HTTPException(status_code=500, detail="paramiko is not installed")

    from app.services.storage import _ssh_connect
    import stat as _stat

    username = username or ""
    password = password or ""

    try:
        client = _ssh_connect(host, username, password, host_key or fetch_host_key(host))
        sftp = client.open_sftp()

        browse_path = path if path else "/"

        try:
            entries_list = sftp.listdir_attr(browse_path)
        except FileNotFoundError:
            sftp.close()
            client.close()
            raise HTTPException(status_code=400, detail=f"Path not found: {browse_path}")

        entries = []
        for attr in sorted(entries_list, key=lambda a: a.filename.lower()):
            if attr.filename.startswith('.'):
                continue
            if _stat.S_ISDIR(attr.st_mode):
                child_path = f"{browse_path.rstrip('/')}/{attr.filename}"
                entries.append(BrowseEntry(name=attr.filename, path=child_path))

        parent = None
        if browse_path and browse_path != "/":
            parent_str = os.path.dirname(browse_path.rstrip('/'))
            parent = parent_str if parent_str else "/"

        sftp.close()
        client.close()
        return BrowseResult(current_path=browse_path, parent_path=parent, entries=entries)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---- General Settings ----

@router.get("/settings", response_model=List[GeneralSettingRead])
async def get_settings(
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    # A leading underscore marks what the application only remembers for itself
    result = await db.execute(select(GeneralSetting).where(
        ~GeneralSetting.key.startswith("_", autoescape=True)))
    return result.scalars().all()


@router.put("/settings/{key}", response_model=GeneralSettingRead)
async def update_setting(
    key: str,
    data: GeneralSettingUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    value = data.value
    if key == TIME_KEY and not parse_time(value):
        raise HTTPException(status_code=400, detail="Enter a time such as 08:00")
    if key in SECRET_SETTINGS and value:
        value = encrypt_value(value)
        if len(value) > 1024:
            raise HTTPException(status_code=400, detail="This password is too long")
    result = await db.execute(select(GeneralSetting).where(GeneralSetting.key == key))
    setting = result.scalar_one_or_none()
    if not setting:
        setting = GeneralSetting(key=key, value=value)
        db.add(setting)
    else:
        setting.value = value
    await db.commit()
    await db.refresh(setting)
    return setting


@router.post("/settings/test-email", status_code=status.HTTP_204_NO_CONTENT)
async def test_email(
    data: TestEmailRequest,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Send a test message with the saved email settings and report any error."""
    from app.services.alerts import send_email

    error = await send_email(db, data.to, "Test email", "The email settings of vCenter Backup Manager work.")
    if error:
        raise HTTPException(status_code=400, detail=error[:500])


# ---- Backup Targets ----

@router.get("/backup-targets", response_model=List[BackupTargetRead])
async def list_backup_targets(
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    return await storage_service.get_all_targets(db)


@router.post("/backup-targets", response_model=BackupTargetRead, status_code=status.HTTP_201_CREATED)
async def create_backup_target(
    data: BackupTargetCreate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    target_data = data.model_dump()
    if target_data.get("password"):
        target_data["password"] = encrypt_value(target_data["password"])
    # Always start disabled; validation must pass before the target becomes active
    target_data["is_active"] = False
    target_data["validation_error"] = None
    target = BackupTarget(**target_data)
    db.add(target)
    await db.commit()
    await db.refresh(target)

    ok, error = await storage_service.validate_target(target)
    target.is_active = ok
    target.validation_error = error
    await db.commit()
    await db.refresh(target)
    return storage_service._target_to_read(target)


@router.put("/backup-targets/{target_id}", response_model=BackupTargetRead)
async def update_backup_target(
    target_id: int,
    data: BackupTargetUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupTarget).where(BackupTarget.id == target_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Backup target not found")
    update_data = data.model_dump(exclude_unset=True)
    if "password" in update_data:
        if update_data["password"]:
            update_data["password"] = encrypt_value(update_data["password"])
        else:
            del update_data["password"]  # blank → keep existing

    location_changed = any(k in update_data for k in ("path", "host", "type"))
    if any(k in update_data and update_data[k] != getattr(target, k) for k in ("host", "type")):
        target.host_key = None  # another server: learn its identity
    for field, value in update_data.items():
        setattr(target, field, value)

    # Re-validate whenever the destination itself changes
    if location_changed:
        target.is_active = False
        target.validation_error = None
        await db.commit()
        await db.refresh(target)
        ok, error = await storage_service.validate_target(target)
        target.is_active = ok
        target.validation_error = error

    await db.commit()
    await db.refresh(target)
    return storage_service._target_to_read(target)


@router.post("/backup-targets/{target_id}/validate", response_model=BackupTargetRead)
async def validate_backup_target(
    target_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupTarget).where(BackupTarget.id == target_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Backup target not found")
    ok, error = await storage_service.validate_target(target)
    target.is_active = ok
    target.validation_error = error
    await db.commit()
    await db.refresh(target)
    return storage_service._target_to_read(target)


@router.post("/backup-targets/{target_id}/app-backup", response_model=BackupTargetRead)
async def save_app_database(
    target_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Store a copy of the application's own database on this target now."""
    target = await db.get(BackupTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Backup target not found")
    if not target.is_active:
        raise HTTPException(status_code=400, detail="The target is not active")
    await db.commit()  # or MariaDB keeps showing this session the values from before
    error = await app_backup.save(target_id)
    if error:
        raise HTTPException(status_code=502, detail=error)
    await db.refresh(target)
    return storage_service._target_to_read(target)


async def _ssh_target(db: AsyncSession, target_id: int) -> BackupTarget:
    target = await db.get(BackupTarget, target_id)
    if not target or target.type != TargetType.ssh:
        raise HTTPException(status_code=404, detail="SSH target not found")
    return target


async def _presented_key(target: BackupTarget) -> str:
    kind = target.host_key.split(" ")[0] if target.host_key else None
    try:
        return await asyncio.get_running_loop().run_in_executor(None, fetch_host_key, target.host or "", kind)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not connect to {target.host}: {e}")


@router.get("/backup-targets/{target_id}/host-key", response_model=HostKeyRead)
async def read_host_key(
    target_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """The identity the server has right now, which may not be the approved one."""
    key = await _presented_key(await _ssh_target(db, target_id))
    return HostKeyRead(type=key.split(" ")[0], fingerprint=host_key_fingerprint(key))


@router.post("/backup-targets/{target_id}/host-key", response_model=BackupTargetRead)
async def approve_host_key(
    target_id: int,
    data: HostKeyApproval,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Trust the server's new identity, if it still is the one that was reviewed."""
    target = await _ssh_target(db, target_id)
    key = await _presented_key(target)
    if host_key_fingerprint(key) != data.fingerprint:
        raise HTTPException(status_code=409, detail="The server's identity changed again. Review it once more.")
    target.host_key = key
    target.is_active, target.validation_error = await storage_service.validate_target(target)
    await db.commit()
    await db.refresh(target)
    return storage_service._target_to_read(target)


@router.post("/backup-targets/browse", response_model=BrowseResult)
async def browse_backup_target(
    data: BrowseRequest,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Browse directories for a backup target — local filesystem, NFS exports, or SMB shares."""
    loop = asyncio.get_event_loop()
    if data.type == "local":
        return await loop.run_in_executor(None, lambda: _browse_local(data.path))
    elif data.type == "nfs":
        return await loop.run_in_executor(None, lambda: _browse_nfs(data.host or "", data.path))
    elif data.type == "smb":
        return await loop.run_in_executor(
            None, lambda: _browse_smb(data.host or "", data.username, data.password, data.path)
        )
    elif data.type == "ssh":
        # A server that a target already uses has to be that same server
        known = (await db.execute(select(BackupTarget.host_key).where(
            BackupTarget.type == TargetType.ssh, BackupTarget.host == data.host,
            BackupTarget.host_key.is_not(None)).limit(1))).scalar_one_or_none()
        return await loop.run_in_executor(
            None, lambda: _browse_ssh(data.host or "", data.username, data.password, data.path, known)
        )
    else:
        raise HTTPException(status_code=400, detail=f"Browsing not supported for type: {data.type}")


@router.delete("/backup-targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_backup_target(
    target_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupTarget).where(BackupTarget.id == target_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Backup target not found")
    await db.delete(target)
    await db.commit()


# ---- vCenter Servers ----

@router.get("/vcenter-servers", response_model=List[VCenterRead])
async def list_vcenter_servers(
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VCenterServer))
    return result.scalars().all()


async def _check_certificate(host: str, port: int, ca_certificate: Optional[str]) -> None:
    """Refuse settings with which every connection, and so every backup, would fail."""
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, check_certificate, host, port, ca_certificate)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/vcenter-servers", response_model=VCenterRead, status_code=status.HTTP_201_CREATED)
async def create_vcenter_server(
    data: VCenterCreate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    if data.ssl_verify:
        await _check_certificate(data.host, data.port, data.ca_certificate)
    server_data = data.model_dump()
    server_data["password"] = encrypt_value(server_data["password"])
    server = VCenterServer(**server_data)
    db.add(server)
    await db.commit()
    await db.refresh(server)
    return server


@router.put("/vcenter-servers/{server_id}", response_model=VCenterRead)
async def update_vcenter_server(
    server_id: int,
    data: VCenterUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VCenterServer).where(VCenterServer.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="vCenter server not found")
    update_data = data.model_dump(exclude_unset=True)
    if update_data.get("password"):
        update_data["password"] = encrypt_value(update_data["password"])
    else:
        update_data.pop("password", None)  # blank → keep existing
    new = {f: update_data.get(f, getattr(server, f))
           for f in ("host", "port", "ca_certificate", "ssl_verify")}
    if new.pop("ssl_verify") and update_data.get("is_active", server.is_active):
        await _check_certificate(**new)
    for field, value in update_data.items():
        setattr(server, field, value)
    await db.commit()
    await db.refresh(server)
    vcenter_service.forget(server.id)
    return server


@router.delete("/vcenter-servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_vcenter_server(
    server_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VCenterServer).where(VCenterServer.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="vCenter server not found")
    await db.delete(server)
    await db.commit()


# ---- Alerts ----

@router.get("/alerts", response_model=List[AlertConfigRead])
async def list_alerts(
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(AlertConfig))
    return result.scalars().all()


@router.post("/alerts", response_model=AlertConfigRead, status_code=status.HTTP_201_CREATED)
async def create_alert(
    data: AlertConfigRead,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    alert = AlertConfig(**data.model_dump(exclude={"id"}))
    db.add(alert)
    await db.commit()
    await db.refresh(alert)
    return alert


@router.put("/alerts/{alert_id}", response_model=AlertConfigRead)
async def update_alert(
    alert_id: int,
    data: AlertConfigUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(AlertConfig).where(AlertConfig.id == alert_id))
    alert = result.scalar_one_or_none()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert config not found")
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(alert, field, value)
    await db.commit()
    await db.refresh(alert)
    return alert


@router.post("/alerts/{alert_id}/test", status_code=status.HTTP_204_NO_CONTENT)
async def test_alert(
    alert_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Send a test message to the alert's destinations and report any error."""
    from app.services.alerts import deliver

    alert = await db.get(AlertConfig, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert config not found")
    if not alert.webhook_url and not alert.email_recipients:
        raise HTTPException(status_code=400, detail="Add an email address or webhook first")
    errors = await deliver(db, alert, "Test alert", "vCenter Backup Manager can reach you here.")
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors)[:500])


@router.delete("/alerts/{alert_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_alert(
    alert_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(AlertConfig).where(AlertConfig.id == alert_id))
    alert = result.scalar_one_or_none()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert config not found")
    await db.delete(alert)
    await db.commit()
