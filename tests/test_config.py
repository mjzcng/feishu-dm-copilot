from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from feishu_dm_copilot.config import ScheduleConfig


def test_work_and_off_work_intervals():
    sched = ScheduleConfig(
        timezone="Asia/Shanghai",
        work_days=[0, 1, 2, 3, 4],
        work_start="09:00",
        work_end="20:00",
        work_interval_seconds=600,
        off_work_interval_seconds=1800,
    )
    tz = ZoneInfo("Asia/Shanghai")

    # Monday 10:30 -> work time -> 600s
    mon_work = datetime(2026, 12, 7, 10, 30, tzinfo=tz)
    assert sched.is_work_time(mon_work) is True
    assert sched.next_scan_interval(mon_work) == 600

    # Monday 20:00 -> off work -> 1800s
    mon_evening = datetime(2026, 12, 7, 20, 0, tzinfo=tz)
    assert sched.is_work_time(mon_evening) is False
    assert sched.next_scan_interval(mon_evening) == 1800

    # Saturday 14:00 -> off work -> 1800s
    sat_afternoon = datetime(2026, 12, 12, 14, 0, tzinfo=tz)
    assert sched.is_work_time(sat_afternoon) is False
    assert sched.next_scan_interval(sat_afternoon) == 1800

    # Monday 08:50 -> wakes promptly at 09:00 (600s, not 1800s)
    mon_prework = datetime(2026, 12, 7, 8, 50, tzinfo=tz)
    assert sched.is_work_time(mon_prework) is False
    assert sched.next_scan_interval(mon_prework) == 600
