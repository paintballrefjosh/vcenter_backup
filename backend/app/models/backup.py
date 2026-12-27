from sqlalchemy import Column, Integer, String, Boolean, DateTime, Float, BigInteger, ForeignKey, Enum, Text, Index
from sqlalchemy.sql import func
from app.database import Base
import enum


class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    success = "success"
    failed = "failed"


class JobType(str, enum.Enum):
    full = "full"
    incremental = "incremental"
    restore = "restore"


class BackupGroup(Base):
    __tablename__ = "backup_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False, unique=True)
    target_id = Column(Integer, ForeignKey("backup_targets.id", ondelete="SET NULL"), nullable=True)
    retention_days = Column(Integer, default=30, nullable=False)
    max_backups = Column(Integer, default=10, nullable=False)
    max_size_gb = Column(Float, default=500.0, nullable=False)  # never had an effect; no longer used
    incremental_freq_hours = Column(Integer, default=24, nullable=False)
    full_backup_enabled = Column(Boolean, default=True, nullable=False)
    full_freq_days = Column(Integer, default=7, nullable=False)
    auto_retry = Column(Boolean, default=False, nullable=False)
    use_cbt = Column(Boolean, default=False, nullable=False)
    # Hours of the day (0-23, display timezone) in which scheduled backups may
    # start. Both or neither are set.
    window_start = Column(Integer, nullable=True)
    window_end = Column(Integer, nullable=True)
    # New VMs are added to this group. At most one group has this on.
    auto_add = Column(Boolean, default=False, server_default="0", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class BackupJob(Base):
    __tablename__ = "backup_jobs"

    # Composite indexes for the scheduler / dashboard hot paths, which filter on
    # vm_id + status (+ group_id/type) and sort by end_time/created_at. Without
    # these every poll full-scans backup_jobs.
    __table_args__ = (
        Index("idx_vm_status", "vm_id", "status"),
        Index("idx_vm_grp_status_type_end", "vm_id", "group_id", "status", "type", "end_time"),
        Index("idx_status_created", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("backup_groups.id", ondelete="SET NULL"), nullable=True)
    vm_name = Column(String(255), nullable=False)
    vm_id = Column(String(255), nullable=False)
    vcenter_id = Column(Integer, ForeignKey("vcenter_servers.id", ondelete="SET NULL"), nullable=True)
    status = Column(Enum(JobStatus), default=JobStatus.pending, nullable=False)
    start_time = Column(DateTime(timezone=True), nullable=True)
    end_time = Column(DateTime(timezone=True), nullable=True)
    size_bytes = Column(BigInteger, default=0, nullable=False)
    total_size_bytes = Column(BigInteger, default=0, nullable=False)
    type = Column(Enum(JobType), default=JobType.full, nullable=False)
    error_message = Column(String(1024), nullable=True)
    progress_message = Column(String(512), nullable=True)
    speed_samples = Column(Text, nullable=True)
    source_job_id = Column(Integer, ForeignKey("backup_jobs.id", ondelete="SET NULL"), nullable=True)
    retry_count = Column(Integer, default=0, nullable=False)
    cbt_change_ids = Column(Text, nullable=True)  # JSON: {disk_key: changeId}
    parent_job_id = Column(Integer, ForeignKey("backup_jobs.id", ondelete="SET NULL"), nullable=True)
    # Every file was size-checked and no disk was assumed unchanged. False for
    # backups made before those checks existed: their disks may hold old data.
    verified = Column(Boolean, default=False, server_default="0", nullable=False)
    # The backup has a list of checksums, so it can be checked for damage
    has_checksums = Column(Boolean, default=False, server_default="0", nullable=False)
    checked_at = Column(DateTime(timezone=True), nullable=True)
    damage = Column(String(1024), nullable=True)  # what the last check found wrong
    restore_vm_name = Column(String(255), nullable=True)
    restore_datastore = Column(String(255), nullable=True)
    # Created by the schedule, so it only starts in its group's backup hours
    scheduled = Column(Boolean, default=False, server_default="0", nullable=False)
    stop_requested = Column(Boolean, default=False, server_default="0", nullable=False)
    restore_power_on = Column(Boolean, default=False, server_default="0", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class VMBackupAssignment(Base):
    __tablename__ = "vm_backup_assignments"

    id = Column(Integer, primary_key=True, index=True)
    vm_id = Column(String(255), nullable=False)
    vm_name = Column(String(255), nullable=False)
    vcenter_id = Column(Integer, ForeignKey("vcenter_servers.id", ondelete="CASCADE"), nullable=False)
    group_id = Column(Integer, ForeignKey("backup_groups.id", ondelete="CASCADE"), nullable=False)
    # When the last good full backup ran, for after that backup has been deleted
    last_full_start = Column(DateTime(timezone=True), nullable=True)
    last_full_end = Column(DateTime(timezone=True), nullable=True)
    # The last restore test. ok is None if the VM could not be tested.
    restore_tested_at = Column(DateTime(timezone=True), nullable=True)
    restore_test_ok = Column(Boolean, nullable=True)
    restore_test_text = Column(String(1024), nullable=True)
    restore_test_job_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class KnownVM(Base):
    """A VM seen in vCenter before, to tell which ones are new."""
    __tablename__ = "known_vms"

    vcenter_id = Column(Integer, ForeignKey("vcenter_servers.id", ondelete="CASCADE"), primary_key=True)
    vm_id = Column(String(255), primary_key=True)
