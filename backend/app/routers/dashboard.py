import asyncio
import json
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.database import get_db, AsyncSessionLocal
from app.services.auth import get_current_user
from app.services.backup import backup_service
from app.services.schedule import closed_hours, get_timezone, may_start
from app.services.vcenter import vcenter_service
from app.services.storage import storage_service
from app.websockets.manager import dashboard_manager
from app.models.user import User
from app.models.backup import BackupJob, BackupGroup, VMBackupAssignment, JobStatus, JobType
from app.models.settings import GeneralSetting
from app.config import settings

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/overview")
async def get_overview(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    overview = await backup_service.get_jobs_overview(db)
    return overview


@router.get("/vcenter-connections")
async def get_vcenter_connections(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    connections = await vcenter_service.get_all_connections(db)
    return connections


@router.get("/storage")
async def get_storage(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    targets = await storage_service.get_all_targets(db)
    return targets


@router.get("/timezone")
async def read_timezone(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The display timezone. The other settings are only readable by administrators."""
    result = await db.execute(
        select(GeneralSetting.value).where(GeneralSetting.key == "timezone"))
    return {"timezone": result.scalar_one_or_none()}


@router.get("/vm-health")
async def vm_health(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VMBackupAssignment))
    assignments = result.scalars().all()

    group_ids = {a.group_id for a in assignments}
    groups = {}
    if group_ids:
        g_result = await db.execute(select(BackupGroup).where(BackupGroup.id.in_(group_ids)))
        for g in g_result.scalars().all():
            groups[g.id] = g

    now = datetime.now(timezone.utc)
    tz = await get_timezone(db)
    health = []
    for assignment in assignments:
        group = groups.get(assignment.group_id)
        freq_hours = group.incremental_freq_hours if group else 24
        group_name = group.name if group else "Unknown"

        j_result = await db.execute(
            select(BackupJob)
            .where(
                BackupJob.vm_id == assignment.vm_id,
                BackupJob.status == JobStatus.success,
                BackupJob.type != JobType.restore,
                # Backups from before verification existed may hold no data
                BackupJob.verified == True,  # noqa: E712
                BackupJob.damage.is_(None),
            )
            .order_by(BackupJob.end_time.desc())
            .limit(1)
        )
        last_job = j_result.scalar_one_or_none()
        latest = (await db.execute(
            select(BackupJob)
            .where(
                BackupJob.vm_id == assignment.vm_id,
                BackupJob.group_id == assignment.group_id,
                BackupJob.type != JobType.restore,
            )
            .order_by(BackupJob.id.desc())
            .limit(1)
        )).scalar_one_or_none()

        last_backup_time = None
        hours_since = None
        is_overdue = False
        if last_job and last_job.end_time:
            end_time = last_job.end_time
            if end_time.tzinfo is None:
                end_time = end_time.replace(tzinfo=timezone.utc)
            last_backup_time = end_time.isoformat()
            hours_since = (now - end_time).total_seconds() / 3600
            is_overdue = hours_since > freq_hours * 1.5 + (closed_hours(group) if group else 0)
        else:
            is_overdue = True

        health.append({
            "assignment_id": assignment.id,
            "vm_id": assignment.vm_id,
            "vm_name": assignment.vm_name,
            "group_name": group_name,
            "last_backup_time": last_backup_time,
            "hours_since": round(hours_since, 1) if hours_since is not None else None,
            "expected_freq_hours": freq_hours,
            "is_overdue": is_overdue,
            "last_backup_bytes": last_job.size_bytes if last_job else None,
            "latest_job": {
                "id": latest.id,
                "status": latest.status,
                "type": latest.type,
                "size_bytes": latest.size_bytes or 0,
                "total_size_bytes": latest.total_size_bytes or 0,
                "error_message": latest.error_message,
                "stop_requested": latest.stop_requested,
                "waiting_for_hours": (latest.status == JobStatus.pending and latest.scheduled
                                      and not may_start(group, now, tz)),
            } if latest else None,
        })

    return health


@router.websocket("/ws/dashboard")
async def websocket_dashboard(websocket: WebSocket):
    client_id = str(uuid.uuid4())
    token = await dashboard_manager.connect(websocket, client_id)
    if not token:
        return
    try:
        while await dashboard_manager.still_allowed(websocket, client_id, token):
            # Send heartbeat and dashboard data
            async with AsyncSessionLocal() as db:
                try:
                    overview = await backup_service.get_jobs_overview(db)
                    connections = await vcenter_service.get_all_connections(db)
                    targets = await storage_service.get_all_targets(db)

                    await dashboard_manager.send_to_client(
                        client_id,
                        "dashboard_update",
                        {
                            "overview": overview.model_dump(mode="json"),
                            "vcenter_connections": [c.model_dump(mode="json") for c in connections],
                            "storage": [t.model_dump(mode="json") for t in targets],
                        }
                    )
                except Exception as e:
                    print(f"Dashboard WS error: {e}")

            # Wait for next update or incoming message
            try:
                data = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=settings.WS_HEARTBEAT_INTERVAL
                )
                msg = json.loads(data)
                if msg.get("type") == "pong":
                    pass
            except asyncio.TimeoutError:
                await dashboard_manager.send_ping(client_id)
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        dashboard_manager.disconnect(client_id)
