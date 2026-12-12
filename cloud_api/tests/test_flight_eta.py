"""Arrival estimates from AeroDataBox records.

Run from cloud_api/:  python -m pytest tests
"""

from app.upstream import _normalise_aerodatabox


def _time(utc, local):
    return {"utc": utc, "local": local}


def _ua925(status="EnRoute", arrival_extra=None, departure_extra=None, forecast=True):
    """UA925 LHR-IAD on 2026-12-12: due out 16:20 GMT, off the gate 17:17,
    wheels up 17:37. AeroDataBox knew only the takeoff, and forecast the
    route's usual 23 minutes early (19:52) for the arrival."""
    departure = {
        "airport": {"iata": "LHR", "timeZone": "Europe/London"},
        "scheduledTime": _time("2026-12-12 16:20Z", "2026-12-12 16:20+00:00"),
    }
    arrival = {
        "airport": {"iata": "IAD", "timeZone": "America/New_York"},
        "scheduledTime": _time("2026-12-13 01:15Z", "2026-12-12 20:15-05:00"),
    }
    if forecast:
        arrival["predictedTime"] = _time("2026-12-13 00:52Z", "2026-12-12 19:52-05:00")
    departure.update(departure_extra or {})
    arrival.update(arrival_extra or {})
    return {"number": "UA 925", "status": status, "departure": departure, "arrival": arrival}


TAKEOFF = {
    "revisedTime": _time("2026-12-12 17:36Z", "2026-12-12 17:36+00:00"),
    "runwayTime": _time("2026-12-12 17:37Z", "2026-12-12 17:37+00:00"),
}


def test_late_takeoff_moves_the_forecast():
    # The record their API actually returned once UA925 was airborne.
    record = _normalise_aerodatabox(_ua925(departure_extra=TAKEOFF))
    arrival = record["arrival"]
    # 77 minutes after the gate time, less 20 of normal taxi: 57 late. The
    # forecast 19:52 moved by that is 20:49 (Flightradar24 said 20:46).
    assert arrival["estimated"] == "2026-12-12T20:49-05:00"
    assert arrival["estimated_utc"] == "2026-12-13T01:49:00+00:00"
    assert arrival["estimate_basis"] == "forecast_plus_delay"
    assert record["flight_status"] == "active"


def test_private_fields_never_reach_a_clock():
    record = _normalise_aerodatabox(_ua925(departure_extra=TAKEOFF))
    for section in (record["departure"], record["arrival"]):
        assert not [key for key in section if key.startswith("_")]


def test_without_a_forecast_the_schedule_is_moved():
    record = _normalise_aerodatabox(_ua925(departure_extra=TAKEOFF, forecast=False))
    assert record["arrival"]["estimated"] == "2026-12-12T21:12-05:00"
    assert record["arrival"]["estimate_basis"] == "schedule_plus_delay"


def test_airborne_with_only_a_revised_time_still_allows_for_taxi():
    # In the air, but their runway time has not come through: the revised
    # time is the takeoff, so the taxi is still taken off.
    record = _normalise_aerodatabox(_ua925(departure_extra={
        "revisedTime": _time("2026-12-12 17:36Z", "2026-12-12 17:36+00:00"),
    }))
    assert record["arrival"]["estimated"] == "2026-12-12T20:48-05:00"


def test_on_the_ground_a_revised_departure_is_a_gate_time():
    record = _normalise_aerodatabox(_ua925(status="Delayed", departure_extra={
        "revisedTime": _time("2026-12-12 17:05Z", "2026-12-12 17:05+00:00"),
    }))
    # 45 minutes late at the gate, no taxi taken off: 19:52 + 45.
    assert record["arrival"]["estimated"] == "2026-12-12T20:37-05:00"
    assert record["flight_status"] == "scheduled"


def test_their_live_arrival_estimate_wins():
    record = _normalise_aerodatabox(_ua925(
        departure_extra=TAKEOFF,
        arrival_extra={"revisedTime": _time("2026-12-13 02:07Z", "2026-12-12 21:07-05:00")},
    ))
    assert record["arrival"]["estimated"] == "2026-12-12 21:07-05:00"
    assert record["arrival"]["estimate_basis"] == "provider"


def test_no_jump_at_the_on_time_line():
    def eta(takeoff_minute):
        record = _normalise_aerodatabox(_ua925(departure_extra={
            "runwayTime": _time(f"2026-12-12 16:{takeoff_minute}Z", f"2026-12-12 16:{takeoff_minute}+00:00"),
        }))
        return record["arrival"]["estimated_utc"]

    # Normal taxi (wheels up 16:40) and a minute more are a minute apart.
    assert eta(40) == "2026-12-13T00:52:00+00:00"
    assert eta(41) == "2026-12-13T00:53:00+00:00"


def test_quick_taxi_or_early_departure_keeps_the_forecast():
    record = _normalise_aerodatabox(_ua925(departure_extra={
        "runwayTime": _time("2026-12-12 16:30Z", "2026-12-12 16:30+00:00"),
    }))
    assert record["arrival"]["estimated"] == "2026-12-12 19:52-05:00"
    assert record["arrival"]["estimate_basis"] == "forecast"


def test_not_yet_departed_keeps_the_forecast():
    record = _normalise_aerodatabox(_ua925(status="Expected"))
    assert record["arrival"]["estimated"] == "2026-12-12 19:52-05:00"


def test_a_bare_schedule_is_not_an_estimate():
    record = _normalise_aerodatabox(_ua925(status="Expected", forecast=False))
    assert record["arrival"]["estimated"] is None
    assert record["arrival"]["estimate_basis"] is None


def test_landed():
    record = _normalise_aerodatabox(_ua925(
        status="Arrived",
        departure_extra=TAKEOFF,
        arrival_extra={"runwayTime": _time("2026-12-13 01:58Z", "2026-12-12 20:58-05:00")},
    ))
    assert record["arrival"]["actual"] == "2026-12-12 20:58-05:00"
    assert record["arrival"]["estimate_basis"] == "landed"
    assert record["flight_status"] == "landed"
