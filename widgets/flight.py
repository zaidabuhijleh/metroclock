import threading
import time
from datetime import datetime

import requests
from PIL import ImageDraw, ImageFont

import config
import config_manager
import widgets.icons as icons
from core import cloud_data
from core.widget import Widget


class FlightWidget(Widget):
    """Tracks a single flight by IATA number.

    Polling is event driven rather than periodic. AviationStack's free tier
    allows very few requests per month, so the widget sleeps until the next
    moment the answer can actually have changed instead of waking on a fixed
    interval. Before departure it checks two hours out, an hour out and at
    departure, which is where delays show up, then every quarter hour until
    takeoff. Once airborne it checks halfway, an hour before the expected
    landing, and at the expected landing. The progress bar is interpolated
    locally from the departure and arrival times in between. A takeoff or
    landing that never gets reported is checked hourly, not quarter-hourly.
    """

    TERMINAL_STATES = {"landed", "cancelled", "diverted", "incident"}

    # Poll schedule, in seconds.
    POLL_FAR_FROM_DEPARTURE = 6 * 3600
    POLL_APPROACHING_LEAD = 2 * 3600      # wake this long before departure
    POLL_DEPARTURE_CHECK = 3600           # second check this long before departure
    POLL_AWAITING_TAKEOFF = 15 * 60       # departure time passed, still "scheduled"
    POLL_ARRIVAL_CHECK = 3600             # in-flight check this long before landing
    POLL_NEAR_ARRIVAL = 15 * 60           # past the expected landing, not yet landed
    # An in-flight checkpoint this close is skipped for the next one, so a
    # check that has just run is not repeated when a new ETA nudges it later.
    POLL_CHECKPOINT_MARGIN = 10 * 60
    HALFWAY_DONE_FRACTION = 0.4
    HOUR_OUT_DONE_WITHIN = 90 * 60
    POLL_AFTER_LANDING = 3 * 3600         # hold the result, then look for the next leg
    POLL_NOT_FOUND = 6 * 3600
    POLL_UNKNOWN = 3600
    # Takeoff or landing this overdue, and still not reported, is the provider
    # having lost the flight, not news every quarter hour: check hourly.
    POLL_STALLED = 3600
    STALLED_AFTER = 2 * 3600
    # How long after a passed departure time a still-"scheduled" answer stops
    # being believable.
    STALE_AFTER_DEPARTURE = 20 * 60
    # Airlines pad schedules, so a few minutes behind is normal and not worth
    # colouring. A quarter of an hour is what a traveller would call late.
    LATE_AFTER_MINUTES = 15

    FAILURE_BACKOFF_SECONDS = 300
    MAX_FAILURE_BACKOFF_SECONDS = 6 * 3600

    # Circuit breaker, not a quota manager: an in-process counter cannot track a
    # monthly allowance across restarts. It exists so that a logic bug can never
    # burn the month's requests in a loop, which is what the previous version
    # did - it refetched on every rendered frame whenever data was missing.
    MAX_REQUESTS_PER_HOUR = 6

    # Layout, four bands: identity + status, the time that matters, the progress
    # rail, and the endpoints sitting under the ends of the rail they describe.
    # One font throughout (spleen 5x8). The 4x6 face is unusable here: its N is
    # two pixels different from its M in a three-column glyph, so EN ROUTE read
    # as "EM ROUTE" and NOT FOUND as "MOT FOUMD" on the panel. Hierarchy comes
    # from colour instead of size.
    ROW_HEAD_Y = 0
    ROW_TIME_Y = 8
    RAIL_Y = 20
    PLANE_TOP_Y = 17
    ROW_ENDS_Y = 24
    RAIL_X0 = 2
    RAIL_X1 = 61
    PLANE_W = 14
    PLANE_H = 6

    COLOR_GOLD = (255, 176, 32)
    COLOR_TEXT = (235, 240, 255)
    COLOR_DIM = (116, 138, 170)
    COLOR_RAIL = (44, 52, 68)
    COLOR_LIVE = (64, 220, 120)
    COLOR_WARN = (255, 86, 86)
    # Running late is not the same as cancelled: amber, not the red reserved
    # for a flight that is not going.
    COLOR_LATE = (255, 176, 32)
    COLOR_COOL = (96, 176, 255)

    def __init__(self, width, height):
        super().__init__(width, height)
        self.data = None
        self.status_text = "LOADING"
        self._request_times = []
        self._config_signature = None
        self._last_config_reload = 0.0
        self._last_log_at = 0.0
        self._fetch_wake = threading.Event()
        self._session = requests.Session()

        try:
            self.font = ImageFont.truetype(config.FONT_PATH_TALL, config.FONT_SIZE_TALL)
        except Exception:
            self.font = ImageFont.load_default()
        self._worker = threading.Thread(target=self._fetch_worker, name="flight-fetch", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------ update

    def update(self):
        """Lightweight: no HTTP here. Wake the worker when the flight changes."""
        now = time.time()
        with config_manager.CONFIG_LOCK:
            if now - self._last_config_reload >= 1.0:
                config_manager.reload_config()
                self._last_config_reload = now
            signature = self._current_config_signature()

        if signature != self._config_signature:
            self._config_signature = signature
            self.data = None
            self.status_text = "LOADING"
            self._fetch_wake.set()

    @staticmethod
    def _current_config_signature():
        return (
            str(getattr(config, "FLIGHT_NUMBER", "") or "").strip().upper(),
            str(getattr(config, "AVIATIONSTACK_API_KEY", "") or "").strip(),
            # Without this, a clock that pairs during onboarding would sit on a
            # placeholder for up to six hours before its next scheduled poll.
            cloud_data.signature(),
        )

    # ---------------------------------------------------------------- fetching

    def _fetch_worker(self):
        failure_delay = self.FAILURE_BACKOFF_SECONDS
        while True:
            if self._fetch_once():
                failure_delay = self.FAILURE_BACKOFF_SECONDS
                delay = self._next_poll_delay()
            else:
                delay = failure_delay
                failure_delay = min(self.MAX_FAILURE_BACKOFF_SECONDS, failure_delay * 2)
            self._fetch_wake.wait(timeout=max(60.0, float(delay)))
            self._fetch_wake.clear()

    def _allow_request(self) -> bool:
        now = time.time()
        self._request_times = [t for t in self._request_times if now - t < 3600]
        if len(self._request_times) >= self.MAX_REQUESTS_PER_HOUR:
            return False
        self._request_times.append(now)
        return True

    def _is_stale(self, request_signature) -> bool:
        """True when the config moved on while this request was in flight.

        Publishing anyway would put the previous flight back on the panel, and if
        the follow-up fetch then failed it would stay there for the whole
        backoff. Returns without treating it as a failure: the wake event is
        already set, so the worker refetches immediately, and counting this as
        a failure would inflate the backoff for something that did not fail.
        """
        # None means the render thread has not declared what it wants yet, so
        # the first fetch of the session has nothing to conflict with.
        if self._config_signature is None or request_signature == self._config_signature:
            return False
        self._log("Discarding a fetch whose config changed mid-flight")
        return True

    def _fetch_once(self) -> bool:
        # Snapshot of the config this request is for; checked again before
        # anything is published.
        request_signature = self._current_config_signature()
        api_key = str(getattr(config, "AVIATIONSTACK_API_KEY", "") or "").strip()
        flight_number = str(getattr(config, "FLIGHT_NUMBER", "") or "").strip().upper()
        if not flight_number:
            self.status_text = "NO FLIGHT"
            return False
        if not self._allow_request():
            self._log("Flight fetch skipped: hourly request cap reached")
            return False

        # A locally configured key wins; otherwise use the cloud proxy, which
        # holds the key. A clock in the field has no credentials of its own.
        if not api_key:
            if not cloud_data.is_available():
                self.status_text = "NOT PAIRED"
                return False
            return self._fetch_via_cloud(flight_number, request_signature)

        try:
            response = self._session.get(
                "https://api.aviationstack.com/v1/flights",
                params={"access_key": api_key, "flight_iata": flight_number},
                timeout=10,
            )
        except Exception as exc:
            # Never the exception itself: requests puts the full URL, and so
            # the access_key, into its error strings.
            self._log(f"Flight API error: {type(exc).__name__}")
            if self._is_stale(request_signature):
                return True
            self.status_text = "NO NETWORK"
            return False

        if self._is_stale(request_signature):
            return True

        if response.status_code != 200:
            self._log(f"Flight API status {response.status_code}")
            self.status_text = f"ERR {response.status_code}"
            return False

        try:
            payload = response.json()
        except Exception:
            self.status_text = "BAD DATA"
            return False

        # apilayer answers 200 with an error body for plan and quota problems,
        # so a 200 is not on its own a success.
        error = payload.get("error") if isinstance(payload, dict) else None
        if error:
            code = str(error.get("code") or "error")
            self._log(f"Flight API error: {error}")
            self.status_text = code.replace("_", " ").upper()[:12]
            return False

        rows = payload.get("data") or []
        if not rows:
            # A valid answer: no such flight today. Use the normal schedule
            # rather than the failure backoff.
            self.data = None
            self.status_text = "NOT FOUND"
            return True

        self.data = rows[0] if isinstance(rows[0], dict) else None
        self.status_text = None if self.data else "BAD DATA"
        return True

    def _fetch_via_cloud(self, flight_number: str, request_signature=None) -> bool:
        """Fetch through the cloud proxy, which returns an already-normalised record.

        The payload is the subset of fields this widget reads, so swapping flight
        provider is a change in the cloud service and not a firmware update here.
        """
        try:
            payload = cloud_data.get("flight", {"number": flight_number})
        except cloud_data.CloudDataError as exc:
            self._log(f"Flight via cloud failed: {exc.reason}")
            if self._is_stale(request_signature):
                return True
            self.status_text = exc.reason.upper()[:12]
            return False

        if self._is_stale(request_signature):
            return True

        if not isinstance(payload, dict):
            self.status_text = "BAD DATA"
            return False
        if not payload.get("found"):
            # A real answer, not a failure: use the normal schedule.
            self.data = None
            self.status_text = "NOT FOUND"
            return True

        record = payload.get("data")
        self.data = record if isinstance(record, dict) else None
        self.status_text = None if self.data else "BAD DATA"
        return True

    def _next_poll_delay(self) -> float:
        if not self.data:
            return self.POLL_NOT_FOUND

        status = self._raw_status()
        now = time.time()

        if status in self.TERMINAL_STATES:
            return self.POLL_AFTER_LANDING

        if status == "active":
            return self._in_flight_poll_delay(now)

        departure = self._leg_timestamp("departure")
        if departure is None:
            return self.POLL_UNKNOWN
        until_departure = departure - now
        if until_departure <= -self.STALLED_AFTER:
            return self.POLL_STALLED
        if until_departure <= 0:
            return self.POLL_AWAITING_TAKEOFF
        if until_departure > 12 * 3600:
            return self.POLL_FAR_FROM_DEPARTURE
        return self._before_departure_poll_delay(now, departure)

    def _before_departure_poll_delay(self, now: float, departure: float) -> float:
        """Two hours out, an hour out, then at departure.

        Delays are announced in the last couple of hours, so those are the
        checks that catch them. ``departure`` is the latest estimate, so once a
        delay is known the remaining checks follow the new time. Within the
        margin of departure it simply waits for departure itself, after which
        the takeoff watch takes over.
        """
        checkpoints = (
            departure - self.POLL_APPROACHING_LEAD,
            departure - self.POLL_DEPARTURE_CHECK,
        )
        for checkpoint in checkpoints:
            if checkpoint - now >= self.POLL_CHECKPOINT_MARGIN:
                return checkpoint - now
        return departure - now

    def _in_flight_poll_delay(self, now: float) -> float:
        """Halfway, an hour out, then at the expected landing.

        The arrival used is the current estimate, which falls back to the
        schedule, so a flight running late is checked against when it will
        really land. Checkpoints already passed, or too close to be worth a
        separate request, give way to the next one; a short flight may only
        get the landing check.
        """
        arrival = self._leg_timestamp("arrival")
        if arrival is None:
            return self.POLL_NEAR_ARRIVAL
        departure = self._leg_timestamp("departure", prefer_actual=True)

        checkpoints = []
        if departure is not None and departure < arrival:
            duration = arrival - departure
            # A later ETA moves "halfway" later too; past this share of the
            # flight the halfway check has already happened and is not redone.
            if now - departure < duration * self.HALFWAY_DONE_FRACTION:
                checkpoints.append(departure + duration / 2)
        # Likewise the hour-out check: inside this window it has been done,
        # and a later ETA does not call for another.
        if arrival - now > self.HOUR_OUT_DONE_WITHIN:
            checkpoints.append(arrival - self.POLL_ARRIVAL_CHECK)
        checkpoints.append(arrival)

        for checkpoint in sorted(checkpoints):
            if checkpoint - now >= self.POLL_CHECKPOINT_MARGIN:
                return checkpoint - now
        # At or past the expected landing and still not reported down.
        if now - arrival >= self.STALLED_AFTER:
            return self.POLL_STALLED
        return self.POLL_NEAR_ARRIVAL

    def _log(self, message):
        now = time.time()
        if now - self._last_log_at < 60:
            return
        self._last_log_at = now
        print(message, flush=True)

    # ------------------------------------------------------------- data access

    @staticmethod
    def _parse_api_time(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except Exception:
            return None

    def _leg(self, leg):
        section = self.data.get(leg) if isinstance(self.data, dict) else None
        return section if isinstance(section, dict) else {}

    def _leg_timestamp(self, leg, prefer_actual=False):
        """An instant, for arithmetic. Never the display string.

        ``*_utc`` first: the display fields are the airport's local time, and
        one provider labels those "+00:00", so treating them as instants put
        every schedule decision out by the airport's offset — four hours for a
        clock watching a flight out of Washington.
        """
        section = self._leg(leg)
        keys = ("actual", "estimated", "scheduled") if prefer_actual else ("estimated", "scheduled")
        for key in keys:
            for field in (f"{key}_utc", key):
                timestamp = self._parse_api_time(section.get(field))
                if timestamp is not None:
                    return timestamp
        return None

    def _leg_actual(self, leg):
        """When it really happened, or None while it has not."""
        section = self._leg(leg)
        return self._parse_api_time(section.get("actual_utc") or section.get("actual"))

    def _delay_minutes(self):
        """How late this flight is running, by its own numbers, or None.

        Arrival first: that is what the person watching actually cares about,
        and it accounts for time made up in the air.
        """
        for leg in ("arrival", "departure"):
            section = self._leg(leg)
            scheduled = self._parse_api_time(section.get("scheduled_utc") or section.get("scheduled"))
            if scheduled is None:
                continue
            expected = self._parse_api_time(
                section.get("actual_utc")
                or section.get("actual")
                or section.get("estimated_utc")
                or section.get("estimated")
            )
            if expected is None:
                continue
            return (expected - scheduled) / 60
        return None

    def _is_late(self):
        delay = self._delay_minutes()
        return delay is not None and delay >= self.LATE_AFTER_MINUTES

    def _looks_stale(self):
        """Departure is well past and the provider still calls it scheduled.

        Not an error, and not something to hide behind "SCHEDULED": the panel
        would read as current while the aircraft was an hour into its flight.
        """
        if self._raw_status() not in ("scheduled", "delayed", ""):
            return False
        if self._leg_actual("departure"):
            return False
        departure = self._leg_timestamp("departure")
        return bool(departure and time.time() - departure > self.STALE_AFTER_DEPARTURE)

    def _leg_local_time(self, leg):
        """Formatted in the airport's own timezone, which is what a traveller wants."""
        section = self._leg(leg)
        # What happened beats what was expected: a departure board that still
        # shows the scheduled time after the aircraft has left is just wrong.
        raw = section.get("actual") or section.get("estimated") or section.get("scheduled")
        if not raw:
            return "--:--"
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).strftime("%H:%M")
        except Exception:
            return "--:--"

    def _raw_status(self):
        if not isinstance(self.data, dict):
            return ""
        return str(self.data.get("flight_status") or "").strip().lower()

    def _flight_label(self):
        flight = self.data.get("flight") if isinstance(self.data, dict) else None
        if isinstance(flight, dict):
            label = str(flight.get("iata") or flight.get("icao") or "").strip().upper()
            if label:
                return label
        return str(getattr(config, "FLIGHT_NUMBER", "") or "").strip().upper() or "----"

    def _airport_code(self, leg):
        section = self._leg(leg)
        code = str(section.get("iata") or section.get("icao") or "").strip().upper()
        return code[:4] if code else "---"

    # Full label, plus a short form for when the flight number is long enough
    # that the full one would collide with it.
    STATUS_LABELS = {
        "active": ("EN ROUTE", "ENRT", "COLOR_LIVE"),
        "landed": ("LANDED", "LAND", "COLOR_LIVE"),
        "scheduled": ("SCHEDULED", "SCHED", "COLOR_COOL"),
        "delayed": ("DELAYED", "DELAY", "COLOR_WARN"),
        "cancelled": ("CANCELLED", "CNCL", "COLOR_WARN"),
        "diverted": ("DIVERTED", "DVRT", "COLOR_WARN"),
        "incident": ("INCIDENT", "INCD", "COLOR_WARN"),
    }

    def _status_display(self):
        if self._looks_stale():
            return "NO UPDATE", "STALE", self.COLOR_DIM
        status = self._raw_status()
        entry = self.STATUS_LABELS.get(status)
        if entry is None:
            short = (status.upper() or "UNKNOWN")[:8]
            return short, short[:5], self.COLOR_DIM
        full, short, color_name = entry
        # A late flight reads amber, status text and trail together. Still
        # "EN ROUTE" once airborne — where it is matters more than that it left
        # late — but a delayed flight on the ground says so outright.
        if status in ("scheduled", "active") and self._is_late():
            if status == "scheduled":
                full, short = self.STATUS_LABELS["delayed"][0], self.STATUS_LABELS["delayed"][1]
            return full, short, self.COLOR_LATE
        return full, short, getattr(self, color_name)

    def _progress(self):
        status = self._raw_status()
        if status in ("landed", "diverted"):
            return 1.0
        if status != "active":
            return 0.0
        # Actual wheels-up when it is known: progress measured from a scheduled
        # departure the aircraft missed by half an hour is wrong the whole way.
        departure = self._leg_timestamp("departure", prefer_actual=True)
        arrival = self._leg_timestamp("arrival")
        if not departure or not arrival:
            return 0.5
        duration = arrival - departure
        if duration <= 0:
            return 0.5
        return max(0.02, min(0.98, (time.time() - departure) / duration))

    # --------------------------------------------------------------- rendering

    @staticmethod
    def _text_width(draw, text, font):
        box = draw.textbbox((0, 0), text, font=font)
        return box[2] - box[0]

    def draw(self):
        draw = ImageDraw.Draw(self.canvas)
        draw.rectangle((0, 0, self.width, self.height), fill=(0, 0, 0))

        if not isinstance(self.data, dict):
            self._draw_placeholder(draw)
            return self.canvas

        status = self._raw_status()
        status_full, status_short, status_color = self._status_display()
        grounded = status in ("cancelled", "incident")

        # Band 1: flight number left, status right. Pick the status form that
        # actually fits the space the flight number leaves, so a six-character
        # number and a long status cannot run together.
        flight_label = self._flight_label()
        draw.text((1, self.ROW_HEAD_Y), flight_label, font=self.font, fill=self.COLOR_GOLD)
        # 1px margin each side, 2px minimum gap. Tuned so that a 4-character
        # flight number still leaves room for the full "EN ROUTE" (40px) rather
        # than dropping to the abbreviation with a pixel to spare.
        available = self.width - 4 - self._text_width(draw, flight_label, self.font)
        status_label = status_full
        if self._text_width(draw, status_label, self.font) > available:
            status_label = status_short
        while status_label and self._text_width(draw, status_label, self.font) > available:
            status_label = status_label[:-1]
        if status_label:
            status_width = self._text_width(draw, status_label, self.font)
            draw.text(
                (self.width - 1 - status_width, self.ROW_HEAD_Y + 1),
                status_label,
                font=self.font,
                fill=status_color,
            )

        # Band 2: the single time that matters for the current state. A flight
        # that is not going anywhere has no arrival estimate to show.
        if grounded or status in ("scheduled", "delayed"):
            label, value = "DEP", self._leg_local_time("departure")
        else:
            label, value = "ETA", self._leg_local_time("arrival")
        draw.text((1, self.ROW_TIME_Y), label, font=self.font, fill=self.COLOR_DIM)
        label_width = self._text_width(draw, label, self.font)
        draw.text((1 + label_width + 3, self.ROW_TIME_Y), value, font=self.font, fill=self.COLOR_TEXT)

        # Band 3: progress rail. The plane travels within the rail so it is
        # always fully on screen rather than sliding off either end. A cancelled
        # flight gets a bare rail and no aircraft - there is no journey to show.
        draw.line((self.RAIL_X0, self.RAIL_Y, self.RAIL_X1, self.RAIL_Y), fill=self.COLOR_RAIL)
        if not grounded:
            progress = self._progress()
            travel = self.RAIL_X1 - self.PLANE_W - self.RAIL_X0
            plane_x = int(self.RAIL_X0 + progress * travel)
            if plane_x > self.RAIL_X0:
                draw.line((self.RAIL_X0, self.RAIL_Y, plane_x, self.RAIL_Y), fill=status_color)
            pixels, palette = icons.get_frame("SidePlane", 0)
            for index, color_index in enumerate(pixels):
                if not color_index:
                    continue
                px = plane_x + (index % self.PLANE_W)
                py = self.PLANE_TOP_Y + (index // self.PLANE_W)
                if 0 <= px < self.width and 0 <= py < self.height:
                    draw.point((px, py), fill=palette.get(color_index))

        # Band 4: endpoints, under the ends of the rail they describe.
        origin = self._airport_code("departure")
        destination = self._airport_code("arrival")
        draw.text((1, self.ROW_ENDS_Y), origin, font=self.font, fill=self.COLOR_DIM)
        destination_width = self._text_width(draw, destination, self.font)
        draw.text(
            (max(1, self.width - 1 - destination_width), self.ROW_ENDS_Y),
            destination,
            font=self.font,
            fill=self.COLOR_DIM,
        )
        return self.canvas

    def _draw_placeholder(self, draw):
        title = "FLIGHT"
        title_width = self._text_width(draw, title, self.font)
        draw.text(((self.width - title_width) // 2, 6), title, font=self.font, fill=self.COLOR_GOLD)
        reason = str(self.status_text or "NO DATA")
        while reason and self._text_width(draw, reason, self.font) > self.width - 2:
            reason = reason[:-1]
        reason_width = self._text_width(draw, reason, self.font)
        draw.text(
            ((self.width - reason_width) // 2, 19),
            reason,
            font=self.font,
            fill=self.COLOR_DIM,
        )
