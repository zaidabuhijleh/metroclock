"""Arrival estimates from AeroDataBox records.

Run from cloud_api/:  python -m pytest tests
"""

from app.upstream import _normalise_aerodatabox


def _time(utc, local):
    return {"utc": utc, "local": local}


def _ua925(arrival_extra=None, departure_extra=None):
    """UA925 LHR-IAD on 2026-12-12: due out 16:20 GMT, left 17:17."""
    departure = {
        "airport": {"iata": "LHR", "timeZone": "Europe/London"},
        "scheduledTime": _time("2026-12-12 16:20Z", "2026-12-12 16:20+00:00"),
    }
    arrival = {
        "airport": {"iata": "IAD", "timeZone": "America/New_York"},
        "scheduledTime": _time("2026-12-13 01:15Z", "2026-12-12 20:15-05:00"),
        # Their history-based forecast: the usual 23 minutes early.
        "predictedTime": _time("2026-12-13 00:52Z", "2026-12-12 19:52-05:00"),
    }
    departure.update(departure_extra or {})
    arrival.update(arrival_extra or {})
    return {"number": "UA 925", "status": "EnRoute", "departure": departure, "arrival": arrival}


def test_late_departure_moves_the_arrival_estimate():
    record = _normalise_aerodatabox(_ua925(departure_extra={
        "runwayTime": _time("2026-12-12 17:17Z", "2026-12-12 17:17+00:00"),
    }))
    arrival = record["arrival"]
    # 20:15 scheduled + 57 minutes late, not the 19:52 forecast.
    assert arrival["estimated"] == "2026-12-12T21:12:00-05:00"
    assert arrival["estimated_utc"] == "2026-12-13T02:12:00+00:00"
    assert "_has_revised" not in arrival
    assert "_has_revised" not in record["departure"]


def test_revised_departure_counts_before_takeoff():
    record = _normalise_aerodatabox(_ua925(departure_extra={
        "revisedTime": _time("2026-12-12 17:05Z", "2026-12-12 17:05+00:00"),
    }))
    assert record["arrival"]["estimated"] == "2026-12-12T21:00:00-05:00"


def test_their_live_arrival_estimate_wins():
    record = _normalise_aerodatabox(_ua925(
        departure_extra={"runwayTime": _time("2026-12-12 17:17Z", "2026-12-12 17:17+00:00")},
        arrival_extra={"revisedTime": _time("2026-12-13 02:07Z", "2026-12-12 21:07-05:00")},
    ))
    assert record["arrival"]["estimated"] == "2026-12-12 21:07-05:00"


def test_on_time_departure_keeps_their_forecast():
    record = _normalise_aerodatabox(_ua925(departure_extra={
        "runwayTime": _time("2026-12-12 16:18Z", "2026-12-12 16:18+00:00"),
    }))
    assert record["arrival"]["estimated"] == "2026-12-12 19:52-05:00"


def test_not_yet_departed_keeps_their_forecast():
    record = _normalise_aerodatabox(_ua925())
    assert record["arrival"]["estimated"] == "2026-12-12 19:52-05:00"
