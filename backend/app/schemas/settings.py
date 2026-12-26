from datetime import datetime
from pydantic import BaseModel, Field, model_validator
from typing import Optional, List
from app.models.settings import SECRET_SETTINGS, TargetType, AlertType


class GeneralSettingRead(BaseModel):
    id: int
    key: str
    value: Optional[str] = None
    description: Optional[str] = None

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def hide_secret(self):
        if self.key in SECRET_SETTINGS and self.value:
            self.value = "********"
        return self


class GeneralSettingUpdate(BaseModel):
    value: str


class TestEmailRequest(BaseModel):
    # One or more addresses, separated by commas
    to: str = Field(max_length=1024, pattern=r"^\s*[^\s@,;<>]+@[^\s@,;<>]+(\s*,\s*[^\s@,;<>]+@[^\s@,;<>]+)*\s*$")


class BackupTargetBase(BaseModel):
    name: str
    type: TargetType = TargetType.local
    path: Optional[str] = None
    host: Optional[str] = None
    username: Optional[str] = None
    is_active: bool = True


class BackupTargetCreate(BackupTargetBase):
    password: Optional[str] = None


class BackupTargetUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[TargetType] = None
    path: Optional[str] = None
    host: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None


class HostKeyRead(BaseModel):
    type: str
    fingerprint: str


class HostKeyApproval(BaseModel):
    fingerprint: str


class BackupTargetRead(BackupTargetBase):
    id: int
    total_bytes: int
    used_bytes: int
    utilization_percent: float = 0.0
    validation_error: Optional[str] = None
    host_key_type: Optional[str] = None
    host_key_fingerprint: Optional[str] = None
    identity_changed: bool = False
    app_backup_at: Optional[datetime] = None
    app_backup_error: Optional[str] = None

    model_config = {"from_attributes": True}


class AlertConfigBase(BaseModel):
    type: AlertType
    enabled: bool = True
    email_recipients: Optional[str] = None
    webhook_url: Optional[str] = None
    threshold_percent: float = 80.0


class AlertConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    email_recipients: Optional[str] = None
    webhook_url: Optional[str] = None
    threshold_percent: Optional[float] = None


class AlertConfigRead(AlertConfigBase):
    id: int

    model_config = {"from_attributes": True}


class BrowseRequest(BaseModel):
    type: str  # "local", "nfs", "smb"
    host: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    path: str = ""  # current browsing path


class BrowseEntry(BaseModel):
    name: str
    path: str  # full path identifier to pass back for next navigation


class BrowseResult(BaseModel):
    current_path: str
    parent_path: Optional[str] = None
    entries: List[BrowseEntry]
