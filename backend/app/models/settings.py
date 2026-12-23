from sqlalchemy import Column, Integer, String, Boolean, BigInteger, Float, Enum
from app.database import Base
import enum


class TargetType(str, enum.Enum):
    local = "local"
    nfs = "nfs"
    smb = "smb"
    s3 = "s3"
    ssh = "ssh"


class AlertType(str, enum.Enum):
    backup_complete = "backup_complete"
    backup_failed = "backup_failed"
    storage_warning = "storage_warning"
    vcenter_disconnected = "vcenter_disconnected"


class GeneralSetting(Base):
    __tablename__ = "general_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(128), unique=True, nullable=False, index=True)
    value = Column(String(1024), nullable=True)
    description = Column(String(512), nullable=True)


class BackupTarget(Base):
    __tablename__ = "backup_targets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False, unique=True)
    type = Column(Enum(TargetType), default=TargetType.local, nullable=False)
    path = Column(String(512), nullable=True)
    host = Column(String(255), nullable=True)
    username = Column(String(128), nullable=True)
    password = Column(String(512), nullable=True)  # encrypted
    is_active = Column(Boolean, default=False, nullable=False)
    total_bytes = Column(BigInteger, default=0, nullable=False)
    used_bytes = Column(BigInteger, default=0, nullable=False)
    validation_error = Column(String(1024), nullable=True)


class AlertConfig(Base):
    __tablename__ = "alert_configs"

    id = Column(Integer, primary_key=True, index=True)
    type = Column(Enum(AlertType), unique=True, nullable=False)
    enabled = Column(Boolean, default=True, nullable=False)
    email_recipients = Column(String(1024), nullable=True)
    webhook_url = Column(String(512), nullable=True)
    threshold_percent = Column(Float, default=80.0, nullable=False)
