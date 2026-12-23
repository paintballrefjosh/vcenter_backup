from datetime import datetime
from typing import List

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.settings import Notification
from app.models.user import User
from app.services.auth import get_current_user

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


class NotificationRead(BaseModel):
    id: int
    level: str
    title: str
    body: str
    count: int
    created_at: datetime

    model_config = {"from_attributes": True}


class NotificationList(BaseModel):
    unread: int
    items: List[NotificationRead]


class MarkRead(BaseModel):
    up_to_id: int


@router.get("", response_model=NotificationList)
async def list_notifications(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    unread = await db.execute(
        select(func.count(Notification.id)).where(Notification.id > current_user.notifications_read_id))
    items = await db.execute(select(Notification).order_by(Notification.id.desc()).limit(30))
    return {"unread": unread.scalar() or 0, "items": items.scalars().all()}


@router.post("/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_read(
    body: MarkRead,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    newest = (await db.execute(select(func.max(Notification.id)))).scalar() or 0
    current_user.notifications_read_id = max(
        current_user.notifications_read_id, min(body.up_to_id, newest))
    await db.commit()
