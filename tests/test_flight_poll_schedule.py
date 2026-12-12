"""When the flight widget asks for data, over one real flight's day.

Run from the repo root:  python -m pytest tests
"""

import sys
import types
from datetime import datetime, timezone

# The widget imports the cloud client, which pulls in the web server; the
# schedule needs neither.
_stub = types.ModuleType("core.cloud_data")
sys.modules.setdefault("core.cloud_data", _stub)

from widgets import flight as flight_module  # noqa: E402

FlightWidget = flight_module.FlightWidget


def _ts(text):
    return datetime.fromisoformat(text).timestamp()


def _hhmm(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M")


def _ua925_as_seen_at(now):
    """What the cloud API would have said about UA925 on 2026-12-12 at ``now``.

    Gate delay announced at 15:00Z (17:05), wheels up 17:37Z, the provider's
    own arrival estimate appearing at 22:00Z (02:07Z), down at 02:05Z.
    """
    departure = {"scheduled_utc": "2026-12-12T16:20:00+00:00"}
    arrival = {"scheduled_utc": "2026-12-13T01:15:00+00:00",
               "estimated_utc": "2026-12-13T00:52:00+00:00"}  # their forecast
    status = "scheduled"
    if now >= _ts("2026-12-12T15:00:00+00:00"):
        departure["estimated_utc"] = "2026-12-12T17:05:00+00:00"
        arrival["estimated_utc"] = "2026-12-13T01:37:00+00:00"   # forecast + 45
    if now >= _ts("2026-12-12T17:37:00+00:00"):
        status = "active"
        departure["actual_utc"] = "2026-12-12T17:37:00+00:00"
        arrival["estimated_utc"] = "2026-12-13T01:49:00+00:00"   # forecast + 57
    if now >= _ts("2026-12-12T22:00:00+00:00"):
        arrival["estimated_utc"] = "2026-12-13T02:07:00+00:00"   # theirs
    if now >= _ts("2026-12-13T02:05:00+00:00"):
        status = "landed"
        arrival["actual_utc"] = "2026-12-13T02:05:00+00:00"
    return {"flight_status": status, "departure": departure, "arrival": arrival}


def _fetch_times(start, end, record_at):
    widget = FlightWidget.__new__(FlightWidget)
    now = _ts(start)
    fetches = []
    real_time = flight_module.time.time
    try:
        while now < _ts(end):
            fetches.append(now)
            widget.data = record_at(now)
            flight_module.time.time = lambda: now
            # The worker never sleeps less than a minute.
            now += max(60.0, widget._next_poll_delay())
    finally:
        flight_module.time.time = real_time
    return [_hhmm(t) for t in fetches]


def test_ua925_day():
    fetches = _fetch_times("2026-12-12T06:00:00+00:00", "2026-12-13T04:00:00+00:00", _ua925_as_seen_at)
    assert fetches == [
        "06:00",                    # far out: sleep until two hours before departure
        "14:20",                    # two hours out
        "15:20",                    # an hour out: sees the delay to 17:05
        "16:05",                    # an hour before the new departure time
        "17:05",                    # departure time
        "17:20", "17:35", "17:50",  # watching for takeoff: up at 17:37
        "21:43",                    # halfway
        "00:49",                    # an hour out: their own ETA is now 02:07,
                                    # 78 minutes away, so no second hour-out check
        "02:07",                    # expected landing: down
    ]
    assert len(fetches) == 11


def test_lost_flight_backs_off_to_hourly():
    def never_takes_off(now):
        return {"flight_status": "scheduled",
                "departure": {"scheduled_utc": "2026-12-12T16:20:00+00:00"},
                "arrival": {"scheduled_utc": "2026-12-13T01:15:00+00:00"}}

    fetches = _fetch_times("2026-12-12T16:20:00+00:00", "2026-12-12T22:30:00+00:00", never_takes_off)
    # Quarter-hourly for two hours, then hourly.
    assert fetches[:9] == ["16:20", "16:35", "16:50", "17:05", "17:20", "17:35", "17:50", "18:05", "18:20"]
    assert fetches[9:] == ["19:20", "20:20", "21:20", "22:20"]


def test_landing_never_reported_backs_off_to_hourly():
    def never_lands(now):
        return {"flight_status": "active",
                "departure": {"scheduled_utc": "2026-12-12T16:20:00+00:00",
                              "actual_utc": "2026-12-12T16:40:00+00:00"},
                "arrival": {"scheduled_utc": "2026-12-13T01:15:00+00:00"}}

    fetches = _fetch_times("2026-12-13T01:15:00+00:00", "2026-12-13T06:00:00+00:00", never_lands)
    assert fetches[:9] == ["01:15", "01:30", "01:45", "02:00", "02:15", "02:30", "02:45", "03:00", "03:15"]
    assert fetches[9:] == ["04:15", "05:15"]
