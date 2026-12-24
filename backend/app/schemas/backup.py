from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from app.models.backup import JobStatus, JobType


class BackupGroupBase(BaseModel):
    name: str
    target_id: Optional[int] = None
    retention_days: int = 30
    max_backups: int = 10
    max_size_gb: float = 500.0
    incremental_freq_hours: int = 24
    full_backup_enabled: bool = True
    full_freq_days: int = 7
    auto_retry: bool = False
    use_cbt: bool = False
    window_start: Optional[int] = Field(default=None, ge=0, le=23)
    window_end: Optional[int] = Field(default=None, ge=0, le=23)
    auto_add: bool = False


class BackupGroupCreate(BackupGroupBase):
    pass


class BackupGroupUpdate(BaseModel):
    name: Optional[str] = None
    target_id: Optional[int] = None
    retention_days: Optional[int] = None
    max_backups: Optional[int] = None
    max_size_gb: Optional[float] = None
    incremental_freq_hours: Optional[int] = None
    full_backup_enabled: Optional[bool] = None
    full_freq_days: Optional[int] = None
    auto_retry: Optional[bool] = None
    use_cbt: Optional[bool] = None
    window_start: Optional[int] = Field(default=None, ge=0, le=23)
    window_end: Optional[int] = Field(default=None, ge=0, le=23)
    auto_add: Optional[bool] = None


class BackupGroupRead(BackupGroupBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class BackupJobRead(BaseModel):
    id: int
    group_id: Optional[int] = None
    vm_name: str
    vm_id: str
    vcenter_id: Optional[int] = None
    status: JobStatus
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    size_bytes: int
    total_size_bytes: int = 0
    type: JobType
    error_message: Optional[str] = None
    progress_message: Optional[str] = None
    speed_samples: Optional[str] = None
    source_job_id: Optional[int] = None
    retry_count: int = 0
    cbt_change_ids: Optional[str] = None
    parent_job_id: Optional[int] = None
    verified: bool = False
    restore_vm_name: Optional[str] = None
    restore_datastore: Optional[str] = None
    has_checksums: bool = False
    checked_at: Optional[datetime] = None
    damage: Optional[str] = None
    scheduled: bool = False
    stop_requested: bool = False
    restore_power_on: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}


class VMBackupAssignmentCreate(BaseModel):
    vm_id: str
    vm_name: str
    vcenter_id: int
    group_id: int


class VMBackupAssignmentUpdate(BaseModel):
    group_id: int


class VMBackupAssignmentRead(VMBackupAssignmentCreate):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class TriggerBackupRequest(BaseModel):
    vm_id: str
    group_id: int
    type: JobType = JobType.full


class RestoreRequest(BaseModel):
    restore_vm_name: Optional[str] = None
    restore_datastore: Optional[str] = None
    # Required to restore a backup that is damaged or whose disks may hold old data
    allow_unverified: bool = False
    # Start the VM once its disks are fully restored
    power_on: bool = False


class BackupOverview(BaseModel):
    total_vms: int
    active_jobs: int
    failed_jobs: int
    success_jobs: int
    pending_jobs: int
    recent_jobs: List[BackupJobRead]
    pending_jobs_list: List[BackupJobRead] = []


class BrowseFilesRequest(BaseModel):
    volume: Optional[str] = None
    inode: Optional[int] = None  # of a folder; None is the top one


class DownloadRequest(BaseModel):
    volume: str
    inode: Optional[int] = None
    path: str  # only for the name of the download and the log
    folder: bool = False
