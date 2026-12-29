"""Per-user cooldown rate limiting and UTC weekly quota window helpers."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta


def current_week_window_start(now: datetime | None = None) -> str:
    """Returns ISO-8601 UTC timestamp for Monday 00:00 of the current week."""
    dt = (now or datetime.now(UTC)).astimezone(UTC)
    monday = dt - timedelta(days=dt.weekday())
    midnight = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.isoformat()


def next_week_window_start(now: datetime | None = None) -> datetime:
    """Returns UTC datetime for Monday 00:00 of the upcoming week."""
    current_start = datetime.fromisoformat(current_week_window_start(now))
    return current_start + timedelta(days=7)


def format_quota_reset_fa(now: datetime | None = None) -> str:
    """Returns a concise Persian countdown until the next weekly quota reset."""
    ref = (now or datetime.now(UTC)).astimezone(UTC)
    remaining = max(timedelta(0), next_week_window_start(ref) - ref)
    total_minutes = int(remaining.total_seconds() // 60)
    days, rem_min = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_min, 60)
    if days > 0 and hours > 0:
        return f"{days} روز و {hours} ساعت دیگر"
    if days > 0:
        return f"{days} روز دیگر"
    if hours > 0:
        return f"{hours} ساعت و {minutes} دقیقه دیگر"
    return f"{max(1, minutes)} دقیقه دیگر"


class UserCooldownLimiter:
    """In-memory per-user cooldown preventing rapid spam submissions."""

    def __init__(
        self,
        cooldown_sec: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_sec = cooldown_sec
        self._clock = clock
        self._last_submit: dict[int, float] = {}

    def check_and_mark(self, user_id: int) -> float:
        """Returns 0.0 if allowed (and marks timestamp), else seconds remaining."""
        now = self._clock()
        last = self._last_submit.get(user_id)
        if last is not None:
            elapsed = now - last
            if elapsed < self.cooldown_sec:
                return max(0.1, self.cooldown_sec - elapsed)
        self._last_submit[user_id] = now
        return 0.0
