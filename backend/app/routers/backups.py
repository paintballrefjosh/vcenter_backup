import asyncio
import json
import uuid
from urllib.parse import quote
from fastapi.responses import StreamingResponse
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from typing import List, Optional
from app.database import get_db, AsyncSessionLocal
from app.services.auth import get_current_admin, get_current_user
from app.services.vcenter import vcenter_service
from app.services.backup import backup_service
from app.services.checks import backup_checker
from app.services.restore_test import restore_tester
from app.services.file_restore import FileRestoreError, file_restore
from app.websockets.manager import backup_manager
from app.models.backup import BackupGroup, BackupJob, VMBackupAssignment, JobStatus, JobType
from app.models.settings import BackupTarget
from app.models.vcenter import VCenterServer
from app.schemas.backup import (
    BackupGroupCreate, BackupGroupUpdate, BackupGroupRead,
    BackupJobRead, VMBackupAssignmentCreate, VMBackupAssignmentUpdate, VMBackupAssignmentRead,
    TriggerBackupRequest, RestoreRequest, BrowseFilesRequest, DownloadRequest,
)
from app.schemas.vcenter import VMInfo
from app.models.user import User
from app.config import settings

router = APIRouter(prefix="/api/backups", tags=["backups"])


@router.get("/vms", response_model=List[VMInfo])
async def list_vms(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VCenterServer).where(VCenterServer.is_active == True))
    servers = result.scalars().all()
    all_vms = []
    for server in servers:
        vms = await vcenter_service.get_vms(server)
        all_vms.extend(vms)
    return all_vms


@router.get("/groups", response_model=List[BackupGroupRead])
async def list_groups(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupGroup))
    return result.scalars().all()


async def _save_group(db: AsyncSession, group: BackupGroup) -> BackupGroup:
    if (group.window_start is None) != (group.window_end is None):
        raise HTTPException(status_code=422, detail="Set both the start and the end of the backup hours")
    db.add(group)
    await db.flush()
    if group.auto_add:  # new VMs go to one group
        await db.execute(update(BackupGroup).where(BackupGroup.id != group.id).values(auto_add=False))
    await db.commit()
    await db.refresh(group)
    return group


@router.post("/groups", response_model=BackupGroupRead, status_code=status.HTTP_201_CREATED)
async def create_group(
    data: BackupGroupCreate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _save_group(db, BackupGroup(**data.model_dump()))


@router.put("/groups/{group_id}", response_model=BackupGroupRead)
async def update_group(
    group_id: int,
    data: BackupGroupUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupGroup).where(BackupGroup.id == group_id))
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Backup group not found")
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(group, field, value)
    return await _save_group(db, group)


@router.post("/groups/{group_id}/run")
async def run_group_backup(
    group_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Back up every VM in the group now, except those with a backup waiting or running."""
    if not await db.get(BackupGroup, group_id):
        raise HTTPException(status_code=404, detail="Backup group not found")
    assignments = (await db.execute(
        select(VMBackupAssignment).where(VMBackupAssignment.group_id == group_id)
        .order_by(VMBackupAssignment.vm_name))).scalars().all()
    queued = await backup_service.run_now(db, assignments)
    return {"queued": queued, "skipped": len(assignments) - queued}


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group(
    group_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(BackupGroup).where(BackupGroup.id == group_id))
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Backup group not found")
    await db.delete(group)
    await db.commit()


@router.get("/assignments", response_model=List[VMBackupAssignmentRead])
async def list_assignments(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VMBackupAssignment))
    return result.scalars().all()


async def _reject_duplicate(db: AsyncSession, vm_id: str, vcenter_id: int, group_id: int) -> None:
    existing = await db.execute(
        select(VMBackupAssignment.id).where(
            VMBackupAssignment.vm_id == vm_id,
            VMBackupAssignment.vcenter_id == vcenter_id,
            VMBackupAssignment.group_id == group_id,
        ).limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="This VM is already in that backup group")


@router.post("/assignments", response_model=VMBackupAssignmentRead, status_code=status.HTTP_201_CREATED)
async def create_assignment(
    data: VMBackupAssignmentCreate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await _reject_duplicate(db, data.vm_id, data.vcenter_id, data.group_id)
    assignment = VMBackupAssignment(**data.model_dump())
    db.add(assignment)
    await db.commit()
    await db.refresh(assignment)

    # Trigger an immediate full backup for the newly assigned VM
    request = TriggerBackupRequest(vm_id=data.vm_id, group_id=data.group_id)
    await backup_service.trigger_backup(
        db, request, vm_name=data.vm_name, vcenter_id=data.vcenter_id
    )

    return assignment


@router.post("/assignments/{assignment_id}/run", response_model=BackupJobRead, status_code=status.HTTP_201_CREATED)
async def run_assignment_backup(
    assignment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VMBackupAssignment).where(VMBackupAssignment.id == assignment_id))
    assignment = result.scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    waiting = (await db.execute(select(BackupJob).where(
        BackupJob.vm_id == assignment.vm_id, BackupJob.vcenter_id == assignment.vcenter_id,
        BackupJob.group_id == assignment.group_id, BackupJob.status == JobStatus.pending,
        BackupJob.scheduled.is_(True)).limit(1))).scalar_one_or_none()
    if waiting:  # start it now instead of adding another
        waiting.scheduled = False
        await db.commit()
        await db.refresh(waiting)
        return waiting
    request = TriggerBackupRequest(vm_id=assignment.vm_id, group_id=assignment.group_id)
    job = await backup_service.trigger_backup(
        db, request, vm_name=assignment.vm_name, vcenter_id=assignment.vcenter_id
    )
    return job


@router.post("/assignments/{assignment_id}/check", status_code=status.HTTP_202_ACCEPTED)
async def check_backups(
    assignment_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Check a VM's backups for damage as soon as no backup is running."""
    assignment = await db.get(VMBackupAssignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not await backup_checker.request(db, assignment.vcenter_id, assignment.vm_id):
        raise HTTPException(
            status_code=400,
            detail="These backups have no checksums yet. The next backup will.")


@router.get("/checks")
async def current_checks(current_user: User = Depends(get_current_user)):
    """The check that is running and those that were asked for."""
    return backup_checker.status()


@router.post("/assignments/{assignment_id}/restore-test", status_code=status.HTTP_202_ACCEPTED)
async def test_restore(
    assignment_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Restore the VM's newest backup into a temporary VM, as soon as no backup is running."""
    assignment = await db.get(VMBackupAssignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not await restore_tester.request(db, assignment):
        raise HTTPException(status_code=400, detail="This VM has no good backup to test yet")


@router.delete("/assignments/{assignment_id}/restore-test", status_code=status.HTTP_204_NO_CONTENT)
async def stop_restore_test(assignment_id: int, current_user: User = Depends(get_current_admin)):
    restore_tester.stop(assignment_id)


@router.get("/restore-tests")
async def restore_tests(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The running test, those that were asked for, and the last result of each VM."""
    tested = (await db.execute(select(VMBackupAssignment).where(
        VMBackupAssignment.restore_tested_at.is_not(None)))).scalars()
    return {**restore_tester.status(), "results": {
        a.id: {"at": a.restore_tested_at, "ok": a.restore_test_ok, "text": a.restore_test_text}
        for a in tested}}


@router.put("/assignments/{assignment_id}", response_model=VMBackupAssignmentRead)
async def update_assignment(
    assignment_id: int,
    data: VMBackupAssignmentUpdate,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VMBackupAssignment).where(VMBackupAssignment.id == assignment_id))
    assignment = result.scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if data.group_id != assignment.group_id:
        await _reject_duplicate(db, assignment.vm_id, assignment.vcenter_id, data.group_id)
    assignment.group_id = data.group_id
    await db.commit()
    await db.refresh(assignment)
    return assignment


@router.delete("/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_assignment(
    assignment_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(VMBackupAssignment).where(VMBackupAssignment.id == assignment_id))
    assignment = result.scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    await db.delete(assignment)
    await db.commit()


@router.get("/jobs", response_model=List[BackupJobRead])
async def list_jobs(
    vm_name: Optional[str] = None,
    offset: int = 0,
    limit: int = 100,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await backup_service.get_all_jobs(db, limit=limit, offset=offset, vm_name=vm_name)


@router.post("/jobs/{job_id}/stop", response_model=BackupJobRead)
async def stop_job(
    job_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Stop a pending or running job. A running job stays running with
    stop_requested set until its copy has ended and it has cleaned up.
    """
    job = await db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        await backup_service.stop_job(db, job_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await db.refresh(job)
    return job


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(
    job_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Delete a backup job record and remove its files from the target storage."""
    result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status == JobStatus.running:
        raise HTTPException(status_code=400, detail="The job is still running. Stop it first.")
    if job_id in await backup_service.backups_in_use(db):
        raise HTTPException(status_code=400, detail="A restore, a test or a check is using this backup")
    try:
        await backup_service.delete_job_files(db, job_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await db.delete(job)
    await db.commit()


@router.post("/jobs/{job_id}/compact")
async def compact_job(
    job_id: int,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Punch holes over zero-filled blocks in the backup files (local/NFS only)."""
    try:
        return await backup_service.compact_job_files(db, job_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/jobs/{job_id}/restore", response_model=BackupJobRead, status_code=status.HTTP_201_CREATED)
async def restore_from_job(
    job_id: int,
    body: RestoreRequest = RestoreRequest(),
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Create a restore job from a successful backup job. Optionally restore into another VM."""
    result = await db.execute(select(BackupJob).where(BackupJob.id == job_id))
    source_job = result.scalar_one_or_none()
    if not source_job:
        raise HTTPException(status_code=404, detail="Job not found")
    if source_job.status != JobStatus.success:
        raise HTTPException(status_code=400, detail="Can only restore from a successful backup job")
    if source_job.type == JobType.restore:
        raise HTTPException(status_code=400, detail="Cannot restore from a restore job")
    if body.restore_datastore:
        raise HTTPException(status_code=400, detail="Restoring to another datastore is not supported")
    if not source_job.verified and not body.allow_unverified:
        raise HTTPException(
            status_code=409,
            detail="This backup was made before backups were verified and may contain old data. "
                   "Confirm that you want to restore it anyway.",
        )
    if source_job.damage and not body.allow_unverified:
        raise HTTPException(
            status_code=409,
            detail=f"This backup is damaged ({source_job.damage}). Confirm that you want to restore it anyway.")
    restore_job = BackupJob(
        group_id=source_job.group_id,
        vm_name=source_job.vm_name,
        vm_id=source_job.vm_id,
        vcenter_id=source_job.vcenter_id,
        status=JobStatus.pending,
        type=JobType.restore,
        size_bytes=0,
        source_job_id=job_id,
        restore_vm_name=body.restore_vm_name or None,
        restore_power_on=body.power_on,
    )
    db.add(restore_job)
    await db.commit()
    await db.refresh(restore_job)
    return restore_job


async def _files_of(db: AsyncSession, job_id: int) -> dict:
    """Where the files of a finished backup are."""
    job = await db.get(BackupJob, job_id)
    if not job or job.type == JobType.restore or job.status != JobStatus.success:
        raise HTTPException(status_code=404, detail="There is no such backup")
    group = await db.get(BackupGroup, job.group_id) if job.group_id else None
    target = await db.get(BackupTarget, group.target_id) if group and group.target_id else None
    if not target:
        raise HTTPException(status_code=400, detail="The backup's target no longer exists")
    try:
        return backup_service.storage_spec(target, backup_service.job_folder(job))[1]
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# Administrators only: a backup holds every file of the VM, whoever may read it there
@router.post("/jobs/{job_id}/browse")
async def browse_backup(
    job_id: int,
    body: BrowseFilesRequest,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """The volumes in a backup or, with a volume, the contents of one of its folders."""
    spec = await _files_of(db, job_id)
    request = {"do": "list", "volume": body.volume, "inode": body.inode} if body.volume else {"do": "volumes"}
    try:
        return await file_restore.browse(job_id, spec, request)
    except FileRestoreError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/jobs/{job_id}/download")
async def prepare_download(
    job_id: int,
    body: DownloadRequest,
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """An address from which a file, or a folder as ZIP, can be downloaded once."""
    spec = await _files_of(db, job_id)
    print(f"{current_user.username} downloads {body.path!r} from backup {job_id}")
    name = body.path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or "files"
    key = file_restore.ticket(
        job_id, spec, {"do": "folder" if body.folder else "file", "volume": body.volume, "inode": body.inode},
        f"{name}.zip" if body.folder else name)
    return {"url": f"/api/backups/download/{key}"}


@router.get("/download/{key}")
async def download(key: str):
    """No login: the key is the permission."""
    try:
        found = await file_restore.download(key)
    except FileRestoreError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail="This download has expired. Start it again.")
    name, size, content = found
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    }
    if size is not None:
        headers["Content-Length"] = str(size)
    return StreamingResponse(content, media_type="application/octet-stream", headers=headers)


@router.get("/jobs/{job_id}/files")
async def list_job_files(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List files stored in a job's backup directory."""
    return await backup_service.get_job_files(db, job_id)


@router.post("/jobs/{job_id}/retry", response_model=BackupJobRead)
async def retry_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = await db.get(BackupJob, job_id)
    if existing and existing.type == JobType.restore and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only administrators can run a restore")
    try:
        job = await backup_service.retry_job(db, job_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.websocket("/ws/backups")
async def websocket_backups(websocket: WebSocket):
    client_id = str(uuid.uuid4())
    token = await backup_manager.connect(websocket, client_id)
    if not token:
        return
    try:
        while await backup_manager.still_allowed(websocket, client_id, token):
            async with AsyncSessionLocal() as db:
                try:
                    jobs = await backup_service.get_all_jobs(db, limit=50)
                    await backup_manager.send_to_client(
                        client_id,
                        "backup_status",
                        {"jobs": [BackupJobRead.model_validate(j).model_dump(mode="json") for j in jobs]},
                    )
                except Exception as e:
                    print(f"Backup WS error: {e}")

            try:
                data = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=settings.WS_HEARTBEAT_INTERVAL,
                )
                msg = json.loads(data)
                if msg.get("type") == "pong":
                    pass
            except asyncio.TimeoutError:
                await backup_manager.send_ping(client_id)
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        backup_manager.disconnect(client_id)
