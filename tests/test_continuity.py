from datetime import datetime, time, timedelta, timezone

from maitu_photo.models import ImageTask, TaskStatus
from maitu_photo.photo_history import shooting_day_start
from maitu_photo.storage import SQLiteStorage


def test_day_starts_at_the_configured_local_time(monkeypatch):
    import os
    import time as host_time

    previous = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "Asia/Shanghai")
        host_time.tzset()
        midnight = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
        assert shooting_day_start(midnight + timedelta(hours=3), time(4)) == midnight - timedelta(hours=20)
        assert shooting_day_start(midnight + timedelta(hours=4), time(4)) == midnight + timedelta(hours=4)
    finally:
        if previous is None:
            monkeypatch.delenv("TZ")
        else:
            monkeypatch.setenv("TZ", previous)
        host_time.tzset()


def test_shooting_history_uses_actual_delivery_time_and_stream(tmp_path):
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    with SQLiteStorage(tmp_path / "photos.sqlite3") as storage:
        def add(stream, sender, sent_at, *, status=TaskStatus.SENT, kind="photo", **request):
            return storage.create_task(ImageTask(
                kind=kind, stream_id=stream, scope_key=f"stream:{stream}", user_id=sender,
                status=status, sent_at=sent_at, request=request,
            ))

        start = now - timedelta(hours=8)
        add("current", "alice", start - timedelta(microseconds=1), kind="scene_photo")
        first = add("current", "alice", start)
        add("current", "alice", now - timedelta(minutes=10), status=TaskStatus.FAILED)
        second = add("current", "bob", now - timedelta(minutes=5))
        add("other", "alice", now - timedelta(minutes=2))
        add("current", "alice", now - timedelta(minutes=1), origin="webui")
        add("current", "alice", now - timedelta(minutes=1), delivery="none")
        add("current", "alice", now + timedelta(microseconds=1))
        assert [photo.id for photo in storage.sent_photos("current", start, now)] == [second.id, first.id]
