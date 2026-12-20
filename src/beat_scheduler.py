"""Persistent Celery scheduler with a heartbeat after each completed tick."""
from celery.beat import PersistentScheduler

from beat_health import MAX_TICK_INTERVAL, heartbeat_path, write_heartbeat


class HealthScheduler(PersistentScheduler):
    def __init__(self, *args, **kwargs):
        # Celery also constructs a lazy scheduler to inspect its metadata.
        if not kwargs.get("lazy", False):
            heartbeat_path().unlink(missing_ok=True)
        super().__init__(*args, **kwargs)
        self.max_interval = min(self.max_interval, MAX_TICK_INTERVAL)

    def tick(self, *args, **kwargs):
        interval = super().tick(*args, **kwargs)
        write_heartbeat()
        return min(interval, self.max_interval)

    def close(self):
        try:
            super().close()
        finally:
            heartbeat_path().unlink(missing_ok=True)
