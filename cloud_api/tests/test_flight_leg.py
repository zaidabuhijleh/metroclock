"""Which leg a flight number means, when it flies more than one a day.

Run from cloud_api/:  python -m pytest tests
"""

import pytest

from app import upstream

HOUR = 3600
NOW = 1797465600  # 2026-12-17 00:00 UTC, 7 pm in Washington


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(upstream.time, "time", lambda: NOW)


def _at(hours):
    stamp = upstream.datetime.fromtimestamp(NOW + hours * HOUR, upstream.UTC)
    return {"utc": stamp.strftime("%Y-%m-%d %H:%MZ"), "local": stamp.strftime("%Y-%m-%d %H:%M+00:00")}


def _leg(start, end, status, departs, arrives, landed=False):
    departure = {"airport": {"iata": start}, "scheduledTime": _at(departs)}
    arrival = {"airport": {"iata": end}, "scheduledTime": _at(arrives)}
    if status in ("EnRoute", "Arrived"):
        departure["runwayTime"] = _at(departs)
    if landed:
        arrival["runwayTime"] = _at(arrives)
    return {"number": "UA 684", "status": status, "departure": departure, "arrival": arrival}


def _picked(*rows):
    row = upstream._closest_leg(list(rows))
    return f"{row['departure']['airport']['iata']}-{row['arrival']['airport']['iata']}"


def test_the_leg_in_the_air_beats_the_next_one():
    # UA684 on 2026-12-16 at 19:03 EST: IAD-LAX left at 15:14, and LAX-SEA
    # leaves at 22:00. The clock showed LAX-SEA.
    flying = _leg("IAD", "LAX", "EnRoute", -3.8, 2)
    later = _leg("LAX", "SEA", "Expected", 2.95, 5.9)
    assert _picked(flying, later) == "IAD-LAX"
    assert _picked(later, flying) == "IAD-LAX"


def test_the_leg_in_the_air_beats_one_that_landed():
    landed = _leg("IAD", "LAX", "Arrived", -7, -1.5, landed=True)
    flying = _leg("LAX", "SEA", "EnRoute", -0.5, 2)
    assert _picked(landed, flying) == "LAX-SEA"


def test_with_none_in_the_air_the_nearest_departure_wins():
    yesterday = _leg("IAD", "LAX", "Arrived", -28, -22, landed=True)
    today = _leg("IAD", "LAX", "Expected", 2, 8)
    tomorrow = _leg("IAD", "LAX", "Expected", 26, 32)
    assert _picked(yesterday, today, tomorrow) == "IAD-LAX"
    assert upstream._closest_leg([yesterday, today, tomorrow]) is today


def test_a_leg_whose_landing_was_never_reported_is_not_in_the_air():
    stuck = _leg("IAD", "LAX", "EnRoute", -26, -20)
    today = _leg("IAD", "LAX", "Expected", 1, 7)
    assert upstream._closest_leg([stuck, today]) is today


def test_a_late_flight_is_still_in_the_air():
    late = _leg("IAD", "LAX", "EnRoute", -7, -1)
    later = _leg("LAX", "SEA", "Expected", 1, 4)
    assert _picked(late, later) == "IAD-LAX"


def test_a_flight_that_left_hours_late_is_still_in_the_air():
    late = _leg("IAD", "LAX", "EnRoute", -11, -5)
    late["departure"]["runwayTime"] = _at(-4)
    later = _leg("LAX", "SEA", "Expected", 1, 4)
    assert _picked(late, later) == "IAD-LAX"


def test_missing_times_do_not_matter():
    bare = {"number": "UA 684", "status": "Unknown", "departure": None}
    assert upstream._closest_leg([bare]) is bare
    flying = _leg("IAD", "LAX", "EnRoute", -4, 1.5)
    assert upstream._closest_leg([bare, flying]) is flying
