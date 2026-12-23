from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime


class VCenterBase(BaseModel):
    name: str
    host: str
    port: int = 443
    username: str
    ssl_verify: bool = True
    ca_certificate: Optional[str] = Field(default=None, max_length=60_000)
    is_active: bool = True


class VCenterCreate(VCenterBase):
    password: str


class VCenterUpdate(BaseModel):
    name: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ssl_verify: Optional[bool] = None
    ca_certificate: Optional[str] = Field(default=None, max_length=60_000)
    is_active: Optional[bool] = None


class VCenterRead(VCenterBase):
    id: int
    last_connected: Optional[datetime] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class VCenterStatus(BaseModel):
    id: int
    name: str
    host: str
    status: str  # connected / disconnected
    latency_ms: Optional[float] = None
    last_connected: Optional[datetime] = None


class VMInfo(BaseModel):
    vm_id: str
    name: str
    power_state: str
    memory_mb: int
    cpu_count: int
    vcenter_id: int
    vcenter_name: str
    is_template: bool = False
