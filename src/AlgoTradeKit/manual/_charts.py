"""
AlgoTradeKit.manual._charts
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
A manual backtest's charts (v1.4.0): each one a ``visual.Chart`` of the
backtest's 1m candles at a timeframe of its own, up to where the replay stands.

A chart is made whole with ``data.resample_ohlcv`` — when it is opened, added,
switched to another timeframe or taken back in time — and between those its
candles are folded on: the 1m candles that close, and the ticks played so far
of the minute that has not.  The fold puts a candle in the group
``resample_ohlcv`` puts it in (:func:`bucket_start`; the tests compare the two,
timeframe by timeframe), with one difference: a week is stamped at its Monday,
where ``resample_ohlcv`` stamps the Sunday that ends it, so that no candle is
ever stamped past the replay's time.

Times: the venue's stamps in ms here, Unix seconds in the chart's bars.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np
import pandas as pd

from ..data import resample_ohlcv
from ..data._utils import TIMEFRAME_MS
from ..data.converter import _resample_frame
from ..visual import Chart
from ..visual import server as _visual_server
from ..visual.models import RawIndicator

#: What «＋ Chart» and a chart's own timeframe menu offer.
TIMEFRAMES = (
    "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w"
)  # fmt: skip
#: The most candles a chart keeps in the browser (about two weeks of 1m).
CANDLE_LIMIT = 20_000
#: Candles kept beyond that for the indicators' warm-up.
WARMUP = 2_000
#: The indicators follow the candles at most this often (seconds).
INDICATORS_EVERY_S = 0.5

MIN = 60_000
DAY = 86_400_000
WEEK = 7 * DAY
#: 1970-01-05, the first Monday after the epoch: weeks are counted from it.
_MONDAY = 4 * DAY
#: ``resample_ohlcv`` stamps a week with its Sunday: six days after its Monday.
_SUNDAY_LATER = 6 * DAY
_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


def bucket_start(t: Any, timeframe: str, origin: int) -> Any:
    """
    The opening (ms) of the *timeframe* candle a 1m candle opening at *t* belongs
    to — an int, or a numpy array of them.  The groups are ``resample_ohlcv``'s:
    a timeframe that divides a day counts from any midnight, a 3-day candle from
    *origin* (the midnight of the frame's first candle), a week from a Monday
    (Monday 00:00 to the next Monday; stamped here at its Monday).
    """
    if timeframe == "1w":
        return (t - _MONDAY) // WEEK * WEEK + _MONDAY
    step = TIMEFRAME_MS[timeframe]
    return origin + (t - origin) // step * step


def bucket_length(timeframe: str) -> int:
    return WEEK if timeframe == "1w" else TIMEFRAME_MS[timeframe]


def resample(frame: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """*frame*'s 1m candles at *timeframe*, through ``resample_ohlcv`` (the
    forming candle kept), a week stamped at its Monday.  A frame whose first
    candles are too far apart for ``resample_ohlcv`` to see they are 1m ones (a
    market with gaps) goes through its aggregation alone."""
    if timeframe == "1m" or frame.empty:
        return frame.reset_index(drop=True)
    try:
        out = resample_ohlcv(frame, timeframe, source_timeframe="1m", drop_incomplete=False)
    except ValueError:
        out = _resample_frame(frame, "1m", timeframe, drop_incomplete=False)
    out = out[[c for c in _COLUMNS if c in out.columns]].copy()
    if timeframe == "1w":
        out["timestamp"] = out["timestamp"].astype("int64") - _SUNDAY_LATER
    return out.reset_index(drop=True)


class Candles:
    """The backtest's 1m candles, sorted, as a frame and as numpy columns."""

    def __init__(self, frame: pd.DataFrame) -> None:
        if frame is None or frame.empty:
            frame = pd.DataFrame(columns=_COLUMNS)
        frame = frame.copy()
        if "volume" not in frame.columns:
            frame["volume"] = 0.0
        frame = frame[_COLUMNS].sort_values("timestamp")
        frame = frame.drop_duplicates("timestamp", keep="last").reset_index(drop=True)
        frame["timestamp"] = frame["timestamp"].astype("int64")
        self.frame = frame
        self.t = frame["timestamp"].to_numpy(np.int64)
        self.o = frame["open"].to_numpy(np.float64)
        self.h = frame["high"].to_numpy(np.float64)
        self.lo = frame["low"].to_numpy(np.float64)
        self.c = frame["close"].to_numpy(np.float64)
        self.v = frame["volume"].to_numpy(np.float64)
        #: The midnight of the first candle: where 3-day candles are counted from.
        self.origin = int(self.t[0]) // DAY * DAY if len(self.t) else 0

    def __len__(self) -> int:
        return len(self.t)

    def closed(self, clock: int) -> int:
        """How many candles have closed when every tick up to *clock* is played."""
        return int(np.searchsorted(self.t, clock - MIN + 1, side="right"))

    def at_or_after(self, ms: int) -> int:
        """The index of the first candle opening at or after *ms*."""
        return int(np.searchsorted(self.t, ms, side="left"))

    def has(self, minute: int) -> bool:
        i = self.at_or_after(minute)
        return i < len(self.t) and int(self.t[i]) == minute

    def days(self, lo: int, hi: int) -> list[int]:
        """The days (midnights) that have a candle opening in [*lo*, *hi*]."""
        a, b = self.at_or_after(lo), int(np.searchsorted(self.t, hi, side="right"))
        if a >= b:
            return []
        return [int(d) for d in np.unique(self.t[a:b] // DAY * DAY)]


class _Drawn:
    """A drawing made on the page (a dict), as a chart keeps it."""

    def __init__(self, payload: dict) -> None:
        self.id = payload["id"]
        self._payload = payload

    def to_dict(self) -> dict:
        return self._payload


def is_viewers(drawing: Any) -> bool:
    payload = drawing.to_dict() if hasattr(drawing, "to_dict") else dict(drawing)
    return payload.get("source") == "user"


def _bar(t_s: int, o: float, h: float, lo: float, c: float, v: float) -> dict:
    return {"time": t_s, "open": o, "high": h, "low": lo, "close": c, "volume": v}


def _merged(bar: dict, o: float, h: float, lo: float, c: float, v: float) -> dict:
    """*bar* with a later piece folded on: the first open, the highest high, the
    lowest low, the last close, the volumes added."""
    return _bar(
        bar["time"], bar["open"], max(bar["high"], h), min(bar["low"], lo), c, bar["volume"] + v
    )


class ChartFeed:
    """
    One chart of a manual backtest: its ``Chart`` and how its candles move with
    the replay.  Every method runs on the backtest's replay thread.
    """

    def __init__(
        self,
        view_id: str,
        timeframe: str,
        *,
        symbol: str,
        digits: int,
        key: str | None,
        ticks_are_volume: bool,
    ) -> None:
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"{timeframe!r} is not one of {', '.join(TIMEFRAMES)}.")
        self.view_id = view_id
        self.symbol = symbol
        self.timeframe = timeframe
        self.ticks_are_volume = ticks_are_volume
        self.chart = Chart(
            title=self.title,
            price_precision=int(digits),
            candle_count_limit=CANDLE_LIMIT,
            edit_key=key,
        )
        # Never served on a port of its own: the manual backtest's server serves it
        _visual_server._reserved_ports.discard(self.chart._server.port)
        self.view: Any = None  # its ChartView, set by the replay
        # The strategy (Part 8): this chart's «Strategy» switch, what it shows of the
        # walk (its drawings by id, its markers) and how much of the walk that was
        self.strategy_on = False
        self.strategy_shown: dict[str, dict] = {}
        self.markers_shown: list[dict] = []
        self.strategy_count: tuple | None = None
        # Which parts of the strategy the switch shows (v1.4.0): ``None`` all of them,
        # else their names (its charts' layers, «Signals», «Positions»)
        self.strategy_ticks: list[str] | None = None
        # Your closed trades on this chart (v1.4.0, «POSITIONS»): "none", "ticked" or
        # "all", what is drawn of them by id, and what that was worked out from
        self.positions = "none"
        self.positions_shown: dict[str, dict] = {}
        self.positions_mark: Any = None
        # The what-if (Part 9): the scenario's trades this chart shows, by ticket —
        # the drawings of each, and what they were drawn from
        self.whatif_ids: dict[int, list[str]] = {}
        self.whatif_drawn: dict[int, Any] = {}
        self._origin = 0
        self._closed_n = 0  # the 1m candles folded so far
        self._tail: dict | None = None  # the last bar as the closed 1m candles make it
        self._formed: str | None = None  # the forming minute: "merged" into it, or "extra"
        self._hist: list[dict] = []  # completed bars, for the indicators
        self._complete_s = -1  # the newest completed bar's time (s)
        self._hist_changed = False
        self._indicators_at = 0.0
        self._sent: dict[str, int] = {}  # indicator series → the last point's time sent
        self._waiting: list[dict] = []  # recipes added before the chart had a candle

    @property
    def title(self) -> str:
        return f"{self.symbol} {self.timeframe}"

    # ------------------------------------------------------------------
    # Made whole
    # ------------------------------------------------------------------

    def rebuild(self, candles: Candles, clock: int, forming: tuple | None) -> None:
        """Make the chart again from the 1m candles closed at *clock* (through
        ``resample_ohlcv``), then fold the forming minute on.  Nothing is sent."""
        chart = self.chart
        n = candles.closed(clock)
        rows = (CANDLE_LIMIT + WARMUP) * bucket_length(self.timeframe) // MIN
        first = 0
        if n > rows:  # only what the chart can show, from a midnight
            first = candles.at_or_after(int(candles.t[n - rows]) // DAY * DAY)
        display = resample(candles.frame.iloc[first:n], self.timeframe)
        self._origin = candles.origin

        shown, limit = chart._shown, chart._candle_count_limit
        # The window is cut below (``_trim``): the chart's own cut would also drop
        # the viewer's drawings that end before it
        chart._shown, chart._candle_count_limit = False, None
        try:
            chart.title = self.title
            chart._display_tf = chart._pending_display = chart._tf_hint = None
            if display.empty:
                chart._bars = []
                chart.df = pd.DataFrame(columns=_COLUMNS)
            else:
                chart.set_data(display)
            chart._source_tf, chart._timeframes = "1m", list(TIMEFRAMES)
            chart._display_tf = None if self.timeframe == "1m" else self.timeframe
        finally:
            chart._shown, chart._candle_count_limit = shown, limit
        bars = chart._bars
        self._closed_n = n
        self._tail = bars[-1] if bars else None
        self._formed = None

        # The completed candles, for the indicators
        span = bucket_length(self.timeframe)
        done = display[display["timestamp"] + span <= clock + 1] if not display.empty else display
        cap = CANDLE_LIMIT + WARMUP
        self._hist = [
            _bar(int(t) // 1000, float(o), float(h), float(lo), float(c), float(v))
            for t, o, h, lo, c, v in zip(
                done["timestamp"].tolist()[-cap:],
                done["open"].tolist()[-cap:],
                done["high"].tolist()[-cap:],
                done["low"].tolist()[-cap:],
                done["close"].tolist()[-cap:],
                done["volume"].tolist()[-cap:],
            )
        ]
        self._complete_s = self._hist[-1]["time"] if self._hist else -1
        self._apply_forming(forming)
        self._trim()
        self._recompute(force=True)
        self._sent = self._last_times()

    # ------------------------------------------------------------------
    # Folded on
    # ------------------------------------------------------------------

    def fold(self, candles: Candles, clock: int, forming: tuple | None) -> list[dict]:
        """Fold on the 1m candles closed since the last fold and the forming
        minute; returns the bars that changed, oldest first (the page updates
        them in place or appends them)."""
        bars = self.chart._bars
        changed = len(bars)
        # The forming minute's part comes off first
        if self._formed == "extra" and bars:
            bars.pop()
            changed = len(bars)
        elif self._formed == "merged" and bars and self._tail is not None:
            bars[-1] = self._tail
            changed = len(bars) - 1
        self._formed = None

        n = candles.closed(clock)
        if n > self._closed_n:
            starts = bucket_start(candles.t[self._closed_n : n], self.timeframe, self._origin)
            for k, start in zip(range(self._closed_n, n), starts.tolist()):
                piece = (candles.o[k], candles.h[k], candles.lo[k], candles.c[k], candles.v[k])
                t_s = int(start) // 1000
                if bars and bars[-1]["time"] == t_s:
                    bars[-1] = _merged(bars[-1], *map(float, piece))
                    changed = min(changed, len(bars) - 1)
                elif not bars or bars[-1]["time"] < t_s:
                    bars.append(_bar(t_s, *map(float, piece)))
                    changed = min(changed, len(bars) - 1)
            self._closed_n = n
            self._tail = bars[-1] if bars else None
        if self._apply_forming(forming):
            changed = min(changed, len(bars) - 1)

        changed = max(0, changed - self._trim())
        self._complete(clock)
        return list(bars[changed:])

    def _trim(self) -> int:
        """Keep the newest ``CANDLE_LIMIT`` bars (the page keeps as many); how many
        went.  The viewer's drawings stay, however far behind the window they end:
        ``charts.json`` keeps them, and a go-back brings them in sight again."""
        bars = self.chart._bars
        extra = len(bars) - (self.chart._candle_count_limit or CANDLE_LIMIT)
        if extra <= 0:
            return 0
        del bars[:extra]  # in place: the init the server keeps holds this list
        return extra

    def _apply_forming(self, forming: tuple | None) -> bool:
        """Fold the forming minute ``(minute, open, high, low, close, ticks)`` on
        top of the closed candles; whether a bar changed."""
        if forming is None:
            return False
        minute, o, h, lo, c, count = forming
        volume = float(count) if self.ticks_are_volume else 0.0
        bars = self.chart._bars
        t_s = int(bucket_start(int(minute), self.timeframe, self._origin)) // 1000
        if bars and bars[-1]["time"] == t_s:
            bars[-1] = _merged(bars[-1], o, h, lo, c, volume)
            self._formed = "merged"
        elif not bars or bars[-1]["time"] < t_s:
            bars.append(_bar(t_s, o, h, lo, c, volume))
            self._formed = "extra"
        else:
            return False
        return True

    def _complete(self, clock: int) -> None:
        """The bars whose time has run out at *clock* join the indicators' list."""
        span_s = bucket_length(self.timeframe) // 1000
        limit = (clock + 1) // 1000
        fresh = []
        for bar in reversed(self.chart._bars):
            if bar["time"] <= self._complete_s:
                break
            if bar["time"] + span_s <= limit:
                fresh.append(bar)
        if not fresh:
            return
        for bar in reversed(fresh):
            if self._formed is not None and bar is self.chart._bars[-1]:
                continue  # never a bar with the forming minute in it
            self._hist.append(bar)
            self._complete_s = bar["time"]
        cap = CANDLE_LIMIT + WARMUP
        if len(self._hist) > cap:
            del self._hist[: len(self._hist) - cap]
        self._hist_changed = True

    # ------------------------------------------------------------------
    # Indicators
    # ------------------------------------------------------------------

    def _frame(self) -> pd.DataFrame:
        hist = self._hist
        return pd.DataFrame(
            {
                "timestamp": [b["time"] * 1000 for b in hist],
                "open": [b["open"] for b in hist],
                "high": [b["high"] for b in hist],
                "low": [b["low"] for b in hist],
                "close": [b["close"] for b in hist],
                "volume": [b["volume"] for b in hist],
            }
        )

    def _recompute(self, force: bool = False) -> bool:
        """The indicators again, over the completed candles (at most every
        ``INDICATORS_EVERY_S``, unless *force*); whether they were."""
        now = time.monotonic()
        if not force and (not self._hist_changed or now - self._indicators_at < INDICATORS_EVERY_S):
            return False
        self._hist_changed = False
        self._indicators_at = now
        if not self.chart._indicators and not self._waiting:
            return True  # nothing to compute: the frame is made when one is added
        self.chart.df = self._frame()
        if self.chart._indicators:
            self.chart._recompute_indicators()
        if self._waiting and not self.chart.df.empty:
            waiting, self._waiting = self._waiting, []
            for spec in waiting:
                self.chart.add_indicator_spec(dict(spec))
        return True

    def _last_times(self) -> dict[str, int]:
        out = {}
        for ind in self.chart._indicators:
            data = (ind.to_dict() or {}).get("data") or []
            out[ind.name] = int(data[-1]["time"]) if data else -1
        return out

    def indicator_points(self, force: bool = False) -> tuple[dict[str, list], list[dict]]:
        """The indicators' points since the last call — ``{name: [points]}`` — and
        the series the page has not had yet (whole), after a recompute."""
        if not self._recompute(force):
            return {}, []
        points, new = {}, []
        for ind in self.chart._indicators:
            payload = ind.to_dict() or {}
            data = payload.get("data") or []
            if ind.name not in self._sent:
                new.append(payload)
                ind._sent_to_browser = True  # type: ignore[attr-defined]
            else:
                last = self._sent[ind.name]
                fresh = [p for p in data if p.get("time", -1) > last]
                if fresh:
                    points[ind.name] = fresh
        self._sent = self._last_times()
        return points, new

    def specs(self) -> list[dict]:
        """The indicators' recipes, in order, each once (one waiting for the
        chart's first candle too)."""
        out, seen = [], set()
        for ind in self.chart._indicators:
            spec = ind.payload.get("spec") if isinstance(ind, RawIndicator) else None
            if spec is not None and id(spec) not in seen:
                seen.add(id(spec))
                out.append(dict(spec))
        return out + [dict(spec) for spec in self._waiting]

    def add_spec(self, spec: dict) -> None:
        """An indicator from its recipe, over the completed candles; one added
        before the chart has a candle waits for its first."""
        self.chart.df = self._frame()
        if self.chart.df.empty:
            self._waiting.append(dict(spec))
            return
        self.chart.add_indicator_spec(dict(spec))
        self._sent = self._last_times()

    # ------------------------------------------------------------------
    # The viewer's drawings
    # ------------------------------------------------------------------

    def drawings(self) -> list[dict]:
        return [dict(d.to_dict()) for d in self.chart._drawings if is_viewers(d)]

    def add_drawing(self, payload: dict) -> None:
        payload = dict(payload, source="user")
        self.chart._add_drawing(_Drawn(payload))

    def counts(self) -> dict:
        return {
            "title": self.title,
            "timeframe": self.timeframe,
            "drawings": sum(1 for d in self.chart._drawings if is_viewers(d)),
            "indicators": len(self.specs()),
        }

    def snapshot(self) -> dict:
        """What ``charts.json`` keeps of this chart."""
        out = {
            "timeframe": self.timeframe,
            "indicators": self.specs(),
            "drawings": self.drawings(),
            "strategy": self.strategy_on,
            "positions": self.positions,
        }
        if self.strategy_ticks is not None:
            out["strategy_ticks"] = list(self.strategy_ticks)
        return out
