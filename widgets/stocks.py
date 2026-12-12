import re
import threading
import time
from queue import Queue
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFont

import config
import config_manager
from core import scroll
from core.widget import Widget


YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

# (range, interval) pairs for Yahoo's chart endpoint.
TIMEFRAMES = {
    "1D":  {"range": "1d",  "interval": "5m"},
    "1W":  {"range": "5d",  "interval": "30m"},
    "1M":  {"range": "1mo", "interval": "1d"},
}
TIMEFRAME_ORDER = ["1D", "1W", "1M"]

# Seconds between refetches of one (symbol, timeframe), by that symbol's own
# market state. Daily bars don't move intraday the way 5-minute bars do.
REFRESH_SECONDS = {
    "1D": {"REGULAR": 30, "PRE": 60, "POST": 60, "CLOSED": 900},
    "1W": {"REGULAR": 300, "PRE": 900, "POST": 900, "CLOSED": 900},
    "1M": {"REGULAR": 900, "PRE": 900, "POST": 900, "CLOSED": 900},
}
# Failed fetches back off 30s, 60s, 120s ... capped here.
BACKOFF_BASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 900
# Consecutive "not found" answers before a symbol is flagged on the panel, and
# how long a flagged symbol waits before it is tried again.
NOT_FOUND_THRESHOLD = 2
NOT_FOUND_RETRY_SECONDS = 3600
# Cached data counts as old (dimmed, "OLD" tag) once it is this late.
STALE_AFTER_MIN_SECONDS = 900
STALE_REFRESH_MULTIPLE = 3
# Failures with nothing cached before "NO DATA" replaces "LOADING".
NO_DATA_AFTER_FAILURES = 3

# Yahoo spells class shares with a dash (BRK.B -> BRK-B). Exchange suffixes
# such as VOD.L or SHOP.TO keep their dot, so only a single A/B/C letter after
# the dot is rewritten.
_CLASS_SHARE_RE = re.compile(r"^([A-Z]{1,5})\.([ABC])$")


def yahoo_symbol(symbol):
    """Map a watchlist symbol to the spelling Yahoo expects."""
    match = _CLASS_SHARE_RE.match(symbol)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return symbol


class StocksWidget(Widget):
    """Stock ticker with two views.

    "ticker": single horizontally-scrolling row of SYM PRICE ARROW %.
    "focus":  one stock at a time with a sparkline anchored to previous close.

    Fetching happens on one background worker. Each (symbol, timeframe) key
    refreshes on its own schedule (see REFRESH_SECONDS), backs off on failure,
    and is flagged "not found" after repeated 404s instead of being retried
    forever. Other widgets (Clock / Custom Widget panes) read quotes through
    ``snapshot()`` and request them through ``ensure_daily_quotes()``.
    """

    COLOR_TEXT = (236, 240, 252)
    COLOR_DIM = (140, 156, 192)
    COLOR_UP = (88, 220, 128)
    COLOR_DOWN = (240, 92, 92)
    COLOR_FLAT = (200, 200, 200)
    COLOR_BASELINE = (60, 70, 92)
    COLOR_AFTER_HOURS = (255, 196, 72)
    COLOR_TICKER_SYMBOL = (150, 170, 210)
    COLOR_BG = (0, 0, 0)

    # Shaded area between the sparkline and the previous-close line, as a
    # fraction of the line colour. Set to 0 to turn the fill off. Low values
    # can round to black at low MATRIX_PWM_BITS, so check this on the panel.
    SPARK_FILL_LEVEL = 0.22
    # Brightness of everything on a quote whose data is out of date.
    STALE_DIM = 0.45
    # The chart never zooms tighter than this fraction of the previous close
    # (0.01 = +/-0.5%), so quiet days draw as quiet lines.
    MIN_CHART_SPAN = 0.01

    TICKER_GAP = 12

    def __init__(self, width, height):
        super().__init__(width, height)

        self.cache = {}              # (symbol, timeframe) -> parsed dict
        self._status = {}            # (symbol, timeframe) -> fetch bookkeeping

        self._http = requests.Session()
        self._http.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; metroclock-stocks/1.0)",
            "Accept": "application/json",
        })

        # Background fetch plumbing — keeps HTTP off the render thread.
        self._cache_lock = threading.Lock()
        self._fetch_queue: "Queue[tuple[str, str]]" = Queue()
        self._inflight: set[tuple[str, str]] = set()
        self._worker = threading.Thread(target=self._fetch_worker, daemon=True)
        self._worker.start()

        # Throttle config reload so we don't hit disk every frame.
        self._last_config_reload = 0.0
        self._last_symbols = ()

        self.focus_index = 0
        self.last_focus_rotate = time.time()
        self.cycle_tf_index = 0

        self._ticker_offset = 0.0
        self._strip_sig = None
        self._strip_img = None
        self._strip_layout = []      # [(symbol, start_x, span_incl_gap)]

        self._spark_sig = None
        self._spark_img = None

        self.placeholder = None

        try:
            self.font_tall = ImageFont.truetype(config.FONT_PATH_TALL, config.FONT_SIZE_TALL)
        except Exception:
            self.font_tall = ImageFont.load_default()
        try:
            self.font_small = ImageFont.truetype(config.FONT_PATH_SMALL, config.FONT_SIZE_SMALL)
        except Exception:
            self.font_small = ImageFont.load_default()
        try:
            self.font_ticker = ImageFont.truetype("assets/fonts/spleen/6x12.bdf", 12)
        except Exception:
            self.font_ticker = self.font_tall

    # ------------------------------------------------------------- config

    def _symbols(self):
        raw = str(getattr(config, "STOCKS_SYMBOLS", "") or "")
        seen, ordered = set(), []
        for s in (s.strip().upper() for s in raw.split(",")):
            if s and s not in seen:
                seen.add(s)
                ordered.append(s)
        return ordered

    def _view_mode(self):
        v = str(getattr(config, "STOCKS_VIEW_MODE", "ticker") or "ticker").lower()
        return v if v in {"ticker", "focus"} else "ticker"

    def _timeframe_setting(self):
        tf = str(getattr(config, "STOCKS_FOCUS_TIMEFRAME", "1D") or "1D").upper()
        if tf == "CYCLE":
            return "cycle"
        return tf if tf in TIMEFRAMES else "1D"

    def _focus_rotate_interval(self):
        try:
            return max(2.0, float(getattr(config, "STOCKS_FOCUS_ROTATE_SECONDS", 8)))
        except Exception:
            return 8.0

    def _current_timeframe(self):
        setting = self._timeframe_setting()
        if setting == "cycle":
            return TIMEFRAME_ORDER[self.cycle_tf_index % len(TIMEFRAME_ORDER)]
        return setting

    def _focus_key(self, symbols, ahead=0):
        """The (symbol, timeframe) Focus shows now, or ``ahead`` steps later."""
        idx = self.focus_index
        tf_idx = self.cycle_tf_index
        cycle = self._timeframe_setting() == "cycle"
        for _ in range(ahead):
            if cycle:
                tf_idx = (tf_idx + 1) % len(TIMEFRAME_ORDER)
                if tf_idx == 0:
                    idx += 1
            else:
                idx += 1
        symbol = symbols[idx % len(symbols)]
        timeframe = TIMEFRAME_ORDER[tf_idx % len(TIMEFRAME_ORDER)] if cycle else self._timeframe_setting()
        return symbol, timeframe

    # ------------------------------------------------------------- update

    def update(self):
        now = time.time()
        if now - self._last_config_reload >= 1.0:
            config_manager.reload_config()
            self._last_config_reload = now

        symbols = self._symbols()
        if tuple(symbols) != self._last_symbols:
            self._prune(symbols)
            self._last_symbols = tuple(symbols)
        if not symbols:
            self.placeholder = "ADD STOCKS"
            return
        self.placeholder = None

        view_mode = self._view_mode()
        cycle_focus = self._timeframe_setting() == "cycle" and view_mode == "focus"

        if now - self.last_focus_rotate >= self._focus_rotate_interval():
            if cycle_focus:
                # Cycle all timeframes for the current symbol before moving
                # on to the next symbol.
                self.cycle_tf_index = (self.cycle_tf_index + 1) % len(TIMEFRAME_ORDER)
                if self.cycle_tf_index == 0:
                    self.focus_index = (self.focus_index + 1) % len(symbols)
            else:
                self.focus_index = (self.focus_index + 1) % len(symbols)
                self.cycle_tf_index = 0
            self.last_focus_rotate = now
        elif not cycle_focus:
            self.cycle_tf_index = 0

        # Only fetch what's shown, plus the next Focus step so it never
        # appears as "..." when the rotation reaches it.
        if view_mode == "ticker":
            wanted = [(sym, "1D") for sym in symbols]
        else:
            wanted = [self._focus_key(symbols, 0), self._focus_key(symbols, 1)]
        for key in wanted:
            self._request(key, now)

    def ensure_daily_quotes(self):
        """Keep 1D quotes fresh for the whole watchlist.

        For the Clock / Custom Widget panes. Goes through the same queue,
        refresh schedule and backoff as the widget itself, and never blocks.
        """
        now = time.time()
        for symbol in self._symbols():
            self._request((symbol, "1D"), now)

    def _prune(self, symbols):
        keep = set(symbols)
        with self._cache_lock:
            for store in (self.cache, self._status):
                for key in [k for k in store if k[0] not in keep]:
                    del store[key]
        if symbols:
            self.focus_index %= len(symbols)

    def _request(self, key, now):
        with self._cache_lock:
            if key in self._inflight:
                return
            status = self._status.get(key)
            if status and now < status["retry_at"]:
                return
            data = self.cache.get(key)
            if data is not None and now - data["fetched_at"] < self._refresh_interval(key[1], data, now):
                return
            self._inflight.add(key)
        self._fetch_queue.put(key)

    def _refresh_interval(self, timeframe, data, now):
        schedule = REFRESH_SECONDS.get(timeframe, REFRESH_SECONDS["1D"])
        return schedule.get(self._market_state(data, now), 900)

    # -------------------------------------------------------------- fetch

    def _fetch_worker(self):
        while True:
            key = self._fetch_queue.get()
            try:
                outcome = self._fetch_chart(*key)
            except Exception as exc:
                print(f"Stocks worker error ({key[0]}/{key[1]}): {exc}")
                outcome = "error"
            self._record_outcome(key, outcome)

    def _fetch_chart(self, symbol, timeframe):
        """Fetch one chart. Returns "ok", "not_found" or "error"."""
        cfg = TIMEFRAMES.get(timeframe) or TIMEFRAMES["1D"]
        url = YAHOO_CHART_URL.format(symbol=quote(yahoo_symbol(symbol), safe=""))
        params = {
            "range": cfg["range"],
            "interval": cfg["interval"],
            "includePrePost": "true",
        }
        try:
            resp = self._http.get(url, params=params, timeout=8)
        except requests.RequestException as exc:
            print(f"Stocks fetch failed ({symbol}/{timeframe}): {exc}")
            return "error"

        try:
            payload = resp.json()
        except ValueError:
            payload = None

        if resp.status_code == 404 or self._payload_not_found(payload):
            return "not_found"
        if resp.status_code != 200 or not isinstance(payload, dict):
            print(f"Stocks fetch failed ({symbol}/{timeframe}): HTTP {resp.status_code}")
            return "error"

        parsed = self._parse_chart(payload)
        if not parsed or parsed.get("last_price") is None:
            print(f"Stocks fetch failed ({symbol}/{timeframe}): no price in response")
            return "error"

        parsed["fetched_at"] = time.time()
        with self._cache_lock:
            self.cache[(symbol, timeframe)] = parsed
        return "ok"

    @staticmethod
    def _payload_not_found(payload):
        if not isinstance(payload, dict):
            return False
        error = (payload.get("chart") or {}).get("error") or {}
        if not isinstance(error, dict):
            return False
        return str(error.get("code", "")).replace(" ", "").lower() == "notfound"

    def _record_outcome(self, key, outcome):
        now = time.time()
        with self._cache_lock:
            self._inflight.discard(key)
            status = self._status.setdefault(
                key, {"fails": 0, "retry_at": 0.0, "not_found_hits": 0, "not_found": False}
            )
            if outcome == "ok":
                status.update(fails=0, retry_at=0.0, not_found_hits=0, not_found=False)
                return
            status["fails"] += 1
            if outcome == "not_found":
                status["not_found_hits"] += 1
                if status["not_found_hits"] >= NOT_FOUND_THRESHOLD:
                    status["not_found"] = True
                    status["retry_at"] = now + NOT_FOUND_RETRY_SECONDS
                    return
            backoff = BACKOFF_BASE_SECONDS * (2 ** (status["fails"] - 1))
            status["retry_at"] = now + min(MAX_BACKOFF_SECONDS, backoff)

    # -------------------------------------------------------------- parse

    def _parse_chart(self, payload):
        try:
            result = ((payload.get("chart") or {}).get("result") or [])[0]
        except (IndexError, AttributeError):
            return None
        if not result:
            return None

        meta = result.get("meta") or {}
        timestamps = result.get("timestamp") or []
        quote_list = (result.get("indicators", {}) or {}).get("quote") or [{}]
        closes = quote_list[0].get("close") or []

        series = [
            (int(ts), float(c))
            for ts, c in zip(timestamps, closes)
            if ts is not None and c is not None
        ]

        last_price = meta.get("regularMarketPrice")
        if last_price is None and series:
            last_price = series[-1][1]

        prev_close = meta.get("chartPreviousClose")
        if prev_close is None:
            prev_close = meta.get("previousClose")

        current_period, regular_windows = self._parse_periods(meta)

        return {
            "symbol": meta.get("symbol", ""),
            "currency": meta.get("currency", "USD"),
            "instrument_type": str(meta.get("instrumentType") or "").upper(),
            # The chart endpoint may not send this; the trading periods below
            # are what market state is actually worked out from.
            "yahoo_market_state": str(meta.get("marketState") or "").upper(),
            "regular_market_time": meta.get("regularMarketTime"),
            "last_price": last_price,
            "prev_close": prev_close,
            "series": series,
            "current_period": current_period,
            "regular_windows": regular_windows,
        }

    @staticmethod
    def _span(period):
        try:
            start, end = int(period["start"]), int(period["end"])
        except (KeyError, TypeError, ValueError):
            return None
        return (start, end) if end > start else None

    def _parse_periods(self, meta):
        ctp = meta.get("currentTradingPeriod") or {}
        if not isinstance(ctp, dict):
            ctp = {}
        current = {name: self._span(ctp.get(name)) for name in ("pre", "regular", "post")}

        # tradingPeriods is a dict of pre/regular/post day lists when
        # includePrePost is on, and a bare list of day lists when it is off.
        windows = set()
        trading = meta.get("tradingPeriods")
        regular_days = trading.get("regular") if isinstance(trading, dict) else trading
        for day in regular_days or []:
            for period in (day if isinstance(day, list) else [day]):
                span = self._span(period)
                if span:
                    windows.add(span)
        if current["regular"]:
            windows.add(current["regular"])
        return current, sorted(windows)

    # ------------------------------------------------------ market state

    def _market_state(self, data, now):
        """REGULAR / PRE / POST / CLOSED for one symbol, right now."""
        if data.get("instrument_type") == "CRYPTOCURRENCY":
            return "REGULAR"
        current = data.get("current_period") or {}
        for name, state in (("regular", "REGULAR"), ("pre", "PRE"), ("post", "POST")):
            span = current.get(name)
            if span and span[0] <= now < span[1]:
                return state
        if any(current.values()):
            return "CLOSED"
        reported = data.get("yahoo_market_state") or ""
        if reported in {"REGULAR", "PRE", "POST"}:
            return reported
        return "CLOSED" if reported else "REGULAR"

    def _display_price(self, data, state):
        # Outside regular hours, regularMarketPrice is frozen at the last
        # close; the newest extended-hours bar is the live price.
        if state in {"PRE", "POST"}:
            series = data.get("series") or []
            regular_time = data.get("regular_market_time") or 0
            if series and series[-1][0] > regular_time:
                return series[-1][1]
        return data.get("last_price")

    def snapshot(self, symbol, timeframe="1D", now=None):
        """Display-ready view of one quote.

        ``status`` is "ok", "not_found", "loading" or "no_data". For "ok" the
        dict also has price (extended-hours aware), prev_close, direction
        (-1/0/1 from the rounded %), market_state, stale, series and
        regular_windows.
        """
        now = now or time.time()
        with self._cache_lock:
            data = self.cache.get((symbol, timeframe))
            not_found = any(
                st.get("not_found") for (sym, _tf), st in self._status.items() if sym == symbol
            )
            fails = (self._status.get((symbol, timeframe)) or {}).get("fails", 0)

        if not_found:
            return {"status": "not_found", "symbol": symbol}
        if data is None:
            status = "no_data" if fails >= NO_DATA_AFTER_FAILURES else "loading"
            return {"status": status, "symbol": symbol}

        state = self._market_state(data, now)
        price = self._display_price(data, state)
        prev = data.get("prev_close")
        stale_after = max(
            STALE_AFTER_MIN_SECONDS,
            STALE_REFRESH_MULTIPLE * self._refresh_interval(timeframe, data, now),
        )
        return {
            "status": "ok",
            "symbol": symbol,
            "price": price,
            "prev_close": prev,
            "direction": self.direction(price, prev),
            "market_state": state,
            "stale": now - data["fetched_at"] > stale_after,
            "fetched_at": data["fetched_at"],
            "series": data.get("series") or [],
            "regular_windows": data.get("regular_windows") or [],
        }

    # ---------------------------------------------------------------- draw

    def draw(self):
        self.canvas = Image.new("RGB", (self.width, self.height), self.COLOR_BG)
        draw = ImageDraw.Draw(self.canvas)

        if self.placeholder:
            self._draw_placeholder(draw, self.placeholder)
            return self.canvas

        if self._view_mode() == "ticker":
            self._draw_ticker()
        else:
            self._draw_focus(draw)

        return self.canvas

    def _draw_placeholder(self, draw, msg):
        title = "STOCKS"
        tw = int(self.font_tall.getlength(title))
        draw.text(((self.width - tw) // 2, 5), title, font=self.font_tall, fill=self.COLOR_TEXT)
        sw = int(self.font_small.getlength(msg))
        draw.text(((self.width - sw) // 2, 19), msg, font=self.font_small, fill=self.COLOR_DIM)

    def _draw_centered_small(self, draw, text, y, color):
        tw = int(self.font_small.getlength(text))
        draw.text(((self.width - tw) // 2, y), text, font=self.font_small, fill=color)

    # ---- ticker -------------------------------------------------------

    def _draw_ticker(self):
        items, any_failing = self._ticker_items()
        if not items:
            msg = "NO DATA" if any_failing else "LOADING"
            self._draw_placeholder(ImageDraw.Draw(self.canvas), msg)
            return

        old_img, old_layout = self._strip_img, self._strip_layout
        strip = self._build_ticker_strip(items)
        if strip is None or strip.width <= 0:
            self._draw_placeholder(ImageDraw.Draw(self.canvas), "LOADING")
            return
        if old_img is not None and strip is not old_img:
            # Keep the same stock under the viewer when the strip changes
            # width (a symbol finished loading, a digit was added, ...).
            self._ticker_offset = self._reanchor_offset(self._ticker_offset, old_layout, strip.width)

        # Advance 1 px every `stride` frames so motion is uniform regardless
        # of frame-to-frame timing jitter (and globally tunable via SCROLL_SPEED).
        self._ticker_offset = (self._ticker_offset + 1.0 / scroll.frame_stride("stocks")) % strip.width
        src_x = int(self._ticker_offset)
        first_w = min(self.width, strip.width - src_x)
        if first_w > 0:
            self.canvas.paste(
                strip.crop((src_x, 0, src_x + first_w, strip.height)),
                (0, 0),
            )
        if first_w < self.width:
            remaining = self.width - first_w
            self.canvas.paste(
                strip.crop((0, 0, remaining, strip.height)),
                (first_w, 0),
            )

    def _reanchor_offset(self, offset, old_layout, new_width):
        for symbol, start, span in old_layout:
            if start <= offset < start + span:
                for new_symbol, new_start, new_span in self._strip_layout:
                    if new_symbol == symbol:
                        return new_start + min(offset - start, new_span - 1)
                break
        return min(offset, new_width - 1)

    def _ticker_items(self):
        items, any_failing = [], False
        for symbol in self._symbols():
            snap = self.snapshot(symbol, "1D")
            if snap["status"] in {"ok", "not_found"}:
                items.append(snap)
            elif snap["status"] == "no_data":
                any_failing = True
        return items, any_failing

    def _ticker_entries(self, items):
        entries = []
        for it in items:
            if it["status"] != "ok":
                entries.append({
                    "symbol": it["symbol"], "price": "N/A", "pct": "", "dir": 0,
                    "stale": False, "tag": "", "missing": True,
                })
                continue
            state = it["market_state"]
            entries.append({
                "symbol": it["symbol"],
                "price": self._fmt_price(it["price"]),
                "pct": self._fmt_pct(it["price"], it["prev_close"], signed=False),
                "dir": it["direction"],
                "stale": it["stale"],
                "tag": "PRE" if state == "PRE" else "AH" if state == "POST" else "",
                "missing": False,
            })
        return entries

    def _ticker_entry_width(self, entry):
        f = self.font_ticker
        width = int(f.getlength(entry["symbol"])) + 4 + int(f.getlength(entry["price"]))
        if entry["pct"]:
            width += 4 + (6 if entry["dir"] else 0) + int(f.getlength(entry["pct"]))
        if entry["tag"]:
            width += 3 + int(self.font_small.getlength(entry["tag"]))
        return width

    def _build_ticker_strip(self, items):
        entries = self._ticker_entries(items)
        sig = tuple(tuple(sorted(e.items())) for e in entries)
        if sig == self._strip_sig and self._strip_img is not None:
            return self._strip_img

        f = self.font_ticker
        gap = self.TICKER_GAP
        widths = [self._ticker_entry_width(e) for e in entries]
        total_w = max(self.width, sum(widths) + gap * len(entries))

        img = Image.new("RGB", (total_w, self.height), self.COLOR_BG)
        d = ImageDraw.Draw(img)

        ticker_h = self._font_height(f)
        small_h = self._font_height(self.font_small)
        y = max(0, (self.height - ticker_h) // 2)

        x = 0
        layout = []
        for entry, width in zip(entries, widths):
            layout.append((entry["symbol"], x, width + gap))
            level = self.STALE_DIM if entry["stale"] else 1.0

            d.text((x, y), entry["symbol"], font=f, fill=self._scale(self.COLOR_TICKER_SYMBOL, level))
            xx = x + int(f.getlength(entry["symbol"])) + 4

            price_color = self.COLOR_DIM if entry["missing"] else self._scale(self.COLOR_TEXT, level)
            d.text((xx, y), entry["price"], font=f, fill=price_color)
            xx += int(f.getlength(entry["price"]))

            if entry["pct"]:
                xx += 4
                color = self._scale(self.direction_color(entry["dir"]), level)
                if entry["dir"]:
                    self._draw_arrow(d, xx, y + 4, entry["dir"] > 0, color)
                    xx += 6
                d.text((xx, y), entry["pct"], font=f, fill=color)
                xx += int(f.getlength(entry["pct"]))

            if entry["tag"]:
                xx += 3
                tag_y = y + max(0, (ticker_h - small_h) // 2)
                d.text((xx, tag_y), entry["tag"], font=self.font_small,
                       fill=self._scale(self.COLOR_AFTER_HOURS, level))

            x += width + gap

        self._strip_sig = sig
        self._strip_img = img
        self._strip_layout = layout
        return img

    # ---- focus --------------------------------------------------------

    def _draw_focus(self, draw):
        symbols = self._symbols()
        if not symbols:
            self._draw_placeholder(draw, "ADD STOCKS")
            return

        symbol, timeframe = self._focus_key(symbols, 0)
        snap = self.snapshot(symbol, timeframe)

        if snap["status"] == "not_found":
            self._draw_focus_header(draw, symbol, "N/A", price_color=self.COLOR_DIM)
            self._draw_centered_small(draw, "NOT FOUND", 20, self.COLOR_DOWN)
            return
        if snap["status"] != "ok":
            self._draw_focus_header(draw, symbol, "...", price_color=self.COLOR_DIM)
            if snap["status"] == "no_data":
                self._draw_centered_small(draw, "NO DATA", 20, self.COLOR_DIM)
            return

        price = snap["price"]
        prev = snap["prev_close"]
        direction = snap["direction"]
        stale = snap["stale"]
        color = self.direction_color(direction)
        if stale:
            color = self._scale(color, self.STALE_DIM)

        self._draw_focus_header(
            draw, symbol, self._fmt_price(price),
            price_color=self.COLOR_DIM if stale else None,
        )

        # Right-hand slot: the timeframe, except that on 1D the market
        # status (PRE / AH / CLD) takes it over, and "OLD" beats everything.
        state = snap["market_state"]
        right, right_color = timeframe, self.COLOR_DIM
        if timeframe == "1D" and state in {"PRE", "POST"}:
            right = "PRE" if state == "PRE" else "AH"
            right_color = self.COLOR_AFTER_HOURS
        elif timeframe == "1D" and state == "CLOSED":
            right = "CLD"
        if stale:
            right, right_color = "OLD", self.COLOR_DIM
        right_x = self.width - int(self.font_small.getlength(right)) - 1
        draw.text((right_x, 11), right, font=self.font_small, fill=right_color)

        # Change row: arrow, then the widest variant that fits. A number is
        # never cut short; the dollar change is dropped first.
        x = 1
        if direction:
            self._draw_arrow(draw, x, 13, direction > 0, color)
            x += 6
        limit = right_x - 2
        change = self._fmt_change(price, prev, signed=False, with_dollar=True)
        pct = self._fmt_pct(price, prev, signed=False)
        for candidate in (f"{change} {pct}", f"{change.lstrip('$')} {pct}", pct):
            if x + int(self.font_small.getlength(candidate)) <= limit:
                draw.text((x, 11), candidate, font=self.font_small, fill=color)
                break

        # Sparkline area: y 18..31 (14 px tall)
        self._draw_sparkline(snap, timeframe, color, y_top=18, y_bot=31)

    def _chart_points(self, series, windows, timeframe):
        """Points to plot and their x positions (0..width-1)."""
        span_x = self.width - 1
        if timeframe == "1D":
            # Fixed time axis over the regular session, so the line grows
            # left to right through the day.
            window = self._session_window(series, windows)
            if window:
                start, end = window
                points = [(ts, c) for ts, c in series if start <= ts <= end]
                if len(points) >= 2:
                    return points, [(ts - start) / (end - start) * span_x for ts, _ in points]
        if len(series) < 2:
            return series, []
        last = len(series) - 1
        return series, [i / last * span_x for i in range(len(series))]

    @staticmethod
    def _session_window(series, windows):
        if not series or not windows:
            return None
        last_ts = series[-1][0]
        for start, end in reversed(windows):
            if start - 6 * 3600 <= last_ts <= end + 5 * 3600:
                return start, end
        return None

    def _draw_sparkline(self, snap, timeframe, line_color, y_top, y_bot):
        sig = (snap["symbol"], timeframe, snap["fetched_at"], line_color, self.width, y_top, y_bot)
        if sig != self._spark_sig:
            self._spark_img = self._render_sparkline(snap, timeframe, line_color, y_bot - y_top + 1)
            self._spark_sig = sig
        self.canvas.paste(self._spark_img, (0, y_top))

    def _render_sparkline(self, snap, timeframe, line_color, band_h):
        img = Image.new("RGB", (self.width, band_h), self.COLOR_BG)
        draw = ImageDraw.Draw(img)
        prev_close = snap.get("prev_close")
        points, xs = self._chart_points(snap.get("series") or [], snap.get("regular_windows"), timeframe)
        if len(points) < 2:
            msg = "NO DATA"
            mw = int(self.font_small.getlength(msg))
            draw.text(((self.width - mw) // 2, 3), msg, font=self.font_small, fill=self.COLOR_DIM)
            return img

        values = [c for _, c in points]
        lo, hi = min(values), max(values)
        if prev_close is not None:
            lo, hi = min(lo, prev_close), max(hi, prev_close)
            min_span = abs(prev_close) * self.MIN_CHART_SPAN
            if hi - lo < min_span:
                mid = (hi + lo) / 2
                lo, hi = mid - min_span / 2, mid + min_span / 2
        value_range = (hi - lo) or max(abs(hi) * 0.001, 0.01)
        height = band_h - 1

        def y_for(value):
            return height - int(round((value - lo) / value_range * height))

        # One interpolated value per column, so sparse series (1M) draw as
        # slopes rather than stair-steps.
        columns = []
        j = 0
        for x in range(int(xs[0]), int(xs[-1]) + 1):
            while j < len(xs) - 2 and xs[j + 1] < x:
                j += 1
            x0, x1 = xs[j], xs[j + 1]
            t = 0.0 if x1 == x0 else max(0.0, min(1.0, (x - x0) / (x1 - x0)))
            columns.append((x, y_for(values[j] + (values[j + 1] - values[j]) * t)))

        y_base = y_for(prev_close) if prev_close is not None else height
        if self.SPARK_FILL_LEVEL > 0:
            fill = self._scale(line_color, self.SPARK_FILL_LEVEL)
            for x, y in columns:
                if y != y_base:
                    draw.line((x, min(y, y_base), x, max(y, y_base)), fill=fill)
        if prev_close is not None:
            for x in range(0, self.width, 2):  # dotted previous-close line
                draw.point((x, y_base), fill=self.COLOR_BASELINE)
        for (xa, ya), (xb, yb) in zip(columns, columns[1:]):
            draw.line((xa, ya, xb, yb), fill=line_color)
        return img

    # ------------------------------------------------------------ helpers

    def _change(self, last, prev):
        try:
            if prev is None or prev == 0:
                return 0.0
            return float(last) - float(prev)
        except (TypeError, ValueError):
            return 0.0

    def _pct(self, last, prev):
        """Percent change rounded to what the panel shows, or None."""
        try:
            if prev is None or float(prev) == 0:
                return None
            pct = round((float(last) - float(prev)) / float(prev) * 100.0, 2)
        except (TypeError, ValueError):
            return None
        return 0.0 if pct == 0 else pct

    def direction(self, last, prev):
        """-1 / 0 / 1 from the rounded percent, so "0.00%" is never coloured."""
        pct = self._pct(last, prev)
        if not pct:
            return 0
        return 1 if pct > 0 else -1

    def direction_color(self, direction):
        if direction > 0:
            return self.COLOR_UP
        if direction < 0:
            return self.COLOR_DOWN
        return self.COLOR_FLAT

    @staticmethod
    def _scale(color, level):
        return tuple(int(c * level) for c in color)

    def _draw_focus_header(self, draw, symbol, price_str, price_color=None):
        pw = self._measure_price_tall(price_str)
        price_x = max(0, self.width - pw - 1)
        symbol_max = max(0, price_x - 2)
        label = self._fit_symbol(symbol, symbol_max)
        if label:
            draw.text((1, 0), label, font=self.font_tall, fill=self.COLOR_TEXT)
        self._draw_price_tall(draw, price_x, 0, price_str, price_color or self.COLOR_TEXT)

    def _fit_symbol(self, symbol, max_width):
        if max_width <= 0:
            return ""
        symbol = str(symbol or "").upper()
        candidates = [symbol]
        if "-" in symbol:
            candidates.append(symbol.split("-", 1)[0])
        compact = "".join(ch for ch in symbol if ch.isalnum())
        if compact and compact not in candidates:
            candidates.append(compact)
        for candidate in candidates:
            if int(self.font_tall.getlength(candidate)) <= max_width:
                return candidate
        return self._fit_text(symbol, max_width, self.font_tall, ellipsis="")

    def _fmt_price(self, value):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return "--"
        absv = abs(v)
        if absv >= 10000:
            return f"{v:.0f}"
        if absv >= 1000:
            return f"{v:.1f}"
        if absv >= 1:
            return f"{v:.2f}"
        return f"{v:.3f}"

    def _fmt_change(self, last, prev, signed=True, with_dollar=False):
        change = round(self._change(last, prev), 2)
        if change == -0.0:
            change = 0.0
        magnitude = f"{abs(change):.2f}"
        if with_dollar:
            magnitude = f"${magnitude}"
        if signed and change:
            sign = "+" if change > 0 else "-"
            return f"{sign}{magnitude}"
        return magnitude

    def _fmt_pct(self, last, prev, signed=True):
        pct = self._pct(last, prev)
        if pct is None:
            return "--%"
        magnitude = f"{abs(pct):.2f}%"
        if signed and pct:
            sign = "+" if pct > 0 else "-"
            return f"{sign}{magnitude}"
        return magnitude

    def _draw_arrow(self, draw, x, y, up, color):
        # 5x3 triangle: reads as an arrow at both the 4x6 and 6x12 font sizes.
        rows = [(2, 2), (1, 3), (0, 4)]
        if not up:
            rows.reverse()
        for i, (a, b) in enumerate(rows):
            draw.line((x + a, y + i, x + b, y + i), fill=color)

    def _fit_text(self, text, max_width, font, ellipsis="..."):
        if not text:
            return ""
        text = str(text)
        if int(font.getlength(text)) <= max_width:
            return text
        while text and int(font.getlength(text + ellipsis)) > max_width:
            text = text[:-1]
        return (text + ellipsis) if text else ""

    def _font_height(self, font):
        try:
            top, bottom = font.getbbox("0")[1], font.getbbox("0")[3]
            return max(1, int(bottom - top))
        except Exception:
            return 8

    def _measure_price_tall(self, price_str, font=None):
        font = font or self.font_tall
        return int(font.getlength(price_str))

    def _draw_price_tall(self, draw, x, y, price_str, color, font=None):
        font = font or self.font_tall
        draw.text((x, y), price_str, font=font, fill=color)
