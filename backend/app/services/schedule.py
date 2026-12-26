"""When scheduled backups are due, and the hours in which they may start."""
from datetime import datetime, time, timedelta, timezone
from typing import NamedTuple, Optional, Tuple, Union
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.backup import BackupGroup, BackupJob
from app.models.settings import GeneralSetting


async def get_timezone(db: AsyncSession) -> ZoneInfo:
    """The display timezone, which backup hours are in."""
    name = (await db.execute(
        select(GeneralSetting.value).where(GeneralSetting.key == "timezone"))).scalar_one_or_none()
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return ZoneInfo("UTC")


def _utc(value: datetime) -> datetime:
    # MariaDB returns naive datetimes, which are UTC
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def has_hours(group: BackupGroup) -> bool:
    return (group.window_start is not None and group.window_end is not None
            and group.window_start != group.window_end)


def closed_hours(group: BackupGroup) -> int:
    """Hours of the day in which scheduled backups don't start."""
    return (group.window_start - group.window_end) % 24 if has_hours(group) else 0


def current_window(group: BackupGroup, now: datetime, tz: ZoneInfo) -> Optional[Tuple[datetime, datetime]]:
    """Start and end of the backup hours that `now` is in, or None if it's outside them."""
    local = now.astimezone(tz)
    for days in (0, -1):  # hours that pass midnight may have begun yesterday
        day = local.date() + timedelta(days=days)
        start = datetime.combine(day, time(group.window_start), tz)
        end_day = day if group.window_end > group.window_start else day + timedelta(days=1)
        end = datetime.combine(end_day, time(group.window_end), tz)
        start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if start <= now < end:
            return start, end
    return None


def may_start(group: Optional[BackupGroup], now: datetime, tz: ZoneInfo) -> bool:
    """Whether a scheduled backup of this group may start now."""
    return group is None or not has_hours(group) or current_window(group, now, tz) is not None


class LastRun(NamedTuple):
    start_time: Optional[datetime]
    end_time: Optional[datetime]


def is_due(group: BackupGroup, last: Union[BackupJob, LastRun, None], every: timedelta, now: datetime, tz: ZoneInfo) -> bool:
    """Whether it's time for another backup, given the last good one and how often they should run."""
    window = None
    if has_hours(group):
        window = current_window(group, now, tz)
        if not window:
            return False
    if last is None or last.end_time is None:
        return True
    ended = _utc(last.end_time)
    if now - ended >= every:
        return True
    # Would become due later in these hours: run it at their start. Otherwise a
    # daily backup starts later every day, until it misses its hours.
    started = _utc(last.start_time or last.end_time)
    return window is not None and started < window[0] and window[1] - started >= every
