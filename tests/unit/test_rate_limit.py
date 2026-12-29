from datetime import UTC, datetime

from lectra.security.rate_limit import UserCooldownLimiter, current_week_window_start


def test_cooldown_blocks_rapid_resubmission_and_allows_after_window():
    now = [100.0]
    limiter = UserCooldownLimiter(cooldown_sec=10.0, clock=lambda: now[0])
    assert limiter.check_and_mark(111) == 0.0
    retry_after = limiter.check_and_mark(111)
    assert 9.0 <= retry_after <= 10.0
    assert limiter.check_and_mark(222) == 0.0  # different user unaffected
    now[0] = 110.5
    assert limiter.check_and_mark(111) == 0.0


def test_week_window_start_aligns_to_utc_monday_midnight():
    dt = datetime(2026, 12, 30, 15, 22, 10, tzinfo=UTC)  # Wednesday
    ws = current_week_window_start(dt)
    assert ws == "2026-12-28T00:00:00+00:00"
