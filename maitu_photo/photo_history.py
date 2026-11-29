"""同一聊天当天已送达的照片。"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone


def shooting_day_start(requested_at: datetime, daily_start: time) -> datetime:
    """根据 MaiBot 进程的当地时区计算拍摄日的起点。"""
    local_date = requested_at.astimezone().date()
    start = datetime.combine(local_date, daily_start).astimezone(timezone.utc)
    if start > requested_at:
        start = datetime.combine(local_date - timedelta(days=1), daily_start).astimezone(timezone.utc)
    return start
