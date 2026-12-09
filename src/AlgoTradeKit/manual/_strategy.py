"""
AlgoTradeKit.manual._strategy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
A manual backtest's strategy, walked over the backtest as a live session walks
it (v1.4.0 Part 8, Q7.1 a): ``run()`` over the history before the start seeds it,
then ``advance_live_candle`` takes each closed candle of its
``primary_timeframe``, made from the backtest's 1m candles by
``data.resample_ohlcv``, to the end.  Every ``draw`` and ``erase`` is recorded
with the time the candle that made it closed, every signal with its candle: a
chart then shows the drawings as they stood after the last candle that closed
at or before the replay's time, and a signal once its candle has closed — never
what the strategy did later.

The strategy is a picture (Q7.2 a): it never trades, its hooks for chart edits
are not called and its drawings cannot be changed on the charts.  The walk is
not saved (the strategy's code may change between two openings); an Extend
walks on from where it ended.
"""

from __future__ import annotations

import logging
import threading
import time
from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from ..data import resample_ohlcv
from ..data._utils import TIMEFRAME_MS, normalize_timeframe
from ..strategy import BaseStrategy, StrategyMode, advance_live_candle

log = logging.getLogger("algotradekit.manual.strategy")

#: How often the walk tells its progress, at most (seconds).
PROGRESS_EVERY_S = 0.5

WAITING, WALKING, DONE, FAILED, STOPPED = "waiting", "walking", "done", "failed", "stopped"

_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


def make_strategy(given: Any) -> BaseStrategy:
    """A fresh strategy from what ``ManualBacktest(strategy=)`` was given: a
    ``BaseStrategy`` subclass, or a function with no arguments that returns one."""
    made = given()
    if not isinstance(made, BaseStrategy):
        raise TypeError(f"the strategy function returned {made!r}, not a BaseStrategy")
    return made


def strategy_candles(candles: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """The strategy's candles from the backtest's 1m candles: every candle the 1m
    candles touch, as the venue prints it (a minute without a trade leaves no gap
    in its hour); a first candle the 1m candles cover only in part is left out."""
    source = candles[_COLUMNS]
    if timeframe == "1m" or source.empty:
        return source.reset_index(drop=True)
    frame = resample_ohlcv(source, timeframe, source_timeframe="1m", drop_incomplete=False)
    if not frame.empty and int(frame["timestamp"].iloc[0]) < int(source["timestamp"].iloc[0]):
        frame = frame.iloc[1:]
    return frame[_COLUMNS].reset_index(drop=True)


class StrategyWalk:
    """
    The walk of one backtest's strategy.  :meth:`start` runs it on a thread of its
    own; :meth:`drawings_at` and :meth:`markers_at` give what a chart shows at a
    clock (the replay's thread reads while the walk writes: both under a lock).
    """

    def __init__(
        self,
        given: Any,
        candles: pd.DataFrame,
        start_ms: int,
        end_ms: int,
        *,
        progress: Callable[[StrategyWalk], None] | None = None,
    ) -> None:
        self._given = given
        self._candles = candles  # the backtest's 1m candles, the history's included
        self.start_ms = int(start_ms)
        self.end_ms = int(end_ms)
        self._progress = progress or (lambda walk: None)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # (when: the last ms of the candle that made it, "draw" | "erase", drawing | key),
        # in the order made; _times holds each one's when, for bisecting
        self.events: list[tuple[int, str, Any]] = []
        self._times: list[int] = []
        # {"time", "closed", "kind": "signal" | "exit", ...}, by their candle's close
        self.markers: list[dict] = []
        self._closed: list[int] = []
        self.state = WAITING
        self.text = ""  # where it stopped, when the strategy raised
        self.timeframe: str | None = None
        self.walked_to = self.start_ms - 1  # the last candle walked closed here
        self.done = 0  # candles walked
        self.total = 0
        self.job: Any = None  # its row in the panel's ACTIVITY
        self._shown = False  # walked once: shown while it walks on after an Extend
        self._strategy: BaseStrategy | None = None
        self._data: dict[str, pd.DataFrame] | None = None
        self._now = self.start_ms - 1  # the close of the candle being walked

    # ------------------------------------------------------------------
    # Start, extend, stop
    # ------------------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self.state in (WALKING, FAILED, STOPPED):
                return
            self.state = WALKING
            self._thread = threading.Thread(target=self._walk, name="manual-strategy", daemon=True)
            self._thread.start()

    def stop(self, wait: float = 10.0) -> None:
        """No more walking: it stops before its next candle."""
        self._stop.set()
        thread = self._thread
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=wait)

    def extend(self, candles: pd.DataFrame, end_ms: int) -> None:
        """The backtest's end moved later: the walk goes on from where it ended (a
        walk still walking takes the new end with it; a failed one stays failed)."""
        with self._lock:
            self._candles, self.end_ms = candles, int(end_ms)
        self.start()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the walk; whether it is over."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return self.state != WALKING

    @property
    def ready(self) -> bool:
        """Whether a chart shows it: once walked to the end (or to where the strategy
        raised); after an Extend, what was walked stays shown while it walks on."""
        return self._shown

    def count_at(self, clock: int) -> tuple[int, int]:
        """How many draws and erases, and how many markers, stand at *clock*: while
        neither changes, nothing on a chart does."""
        with self._lock:
            return bisect_right(self._times, clock), bisect_right(self._closed, clock)

    # ------------------------------------------------------------------
    # The walk (its own thread)
    # ------------------------------------------------------------------

    def _walk(self) -> None:
        told = time.monotonic()
        self._progress(self)
        try:
            while True:
                with self._lock:
                    candles, end = self._candles, self.end_ms
                if self._strategy is None:
                    self._strategy = make_strategy(self._given)
                    self.timeframe = normalize_timeframe(self._strategy.primary_timeframe)
                    if self.timeframe not in TIMEFRAME_MS:
                        raise ValueError(f"the timeframe {self.timeframe!r} cannot be walked")
                span = TIMEFRAME_MS[self.timeframe]
                frame = strategy_candles(candles, self.timeframe)
                if self._data is None:
                    frame = self._seed(frame, span)
                closes = frame["timestamp"] + span - 1
                frame = frame[(closes > self.walked_to) & (closes <= end)]
                self.total = self.done + len(frame)
                strategy = self._strategy
                strategy._draw_hook = self._hook
                for row in frame.itertuples(index=False):
                    if self._stop.is_set():
                        with self._lock:
                            self.state = STOPPED
                        return
                    opened = int(row.timestamp)
                    self._now = opened + span - 1
                    candle = {
                        "timestamp": opened,
                        "open": float(row.open),
                        "high": float(row.high),
                        "low": float(row.low),
                        "close": float(row.close),
                        "volume": float(row.volume),
                    }
                    signals, exits = advance_live_candle(strategy, self._data, candle)
                    self._mark(signals, exits, span)
                    self.walked_to = self._now
                    self.done += 1
                    if time.monotonic() - told >= PROGRESS_EVERY_S:
                        told = time.monotonic()
                        self._progress(self)
                with self._lock:
                    if self._candles is candles and self.end_ms == end:
                        self.state = DONE
                        self._shown = True
                        return
                # Extended while it walked: on, to the new end
        except Exception as exc:  # the strategy's own error: shown; the walk stops there
            log.warning("manual backtest: the strategy stopped: %s", exc)
            words = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            with self._lock:
                self.state = FAILED
                self.text = f"stopped at {_stamp(self._now + 1)}: {words}"
                self._shown = True
        finally:
            self._progress(self)

    def _seed(self, frame: pd.DataFrame, span: int) -> pd.DataFrame:
        """``run()`` over the candles closed before the start, as a live session's
        seed: its drawings stand from the start, its signals are the history's.  With
        less history than the strategy's ``warmup_period``, its first candles seed it
        (an indicator may refuse fewer), and what it drew stands from their close.
        Returns the candles after the seed."""
        strategy = self._strategy
        seed = frame[frame["timestamp"] + span - 1 < self.start_ms]
        least = max(int(getattr(strategy, "warmup_period", 0) or 0), 1)
        if len(seed) < least:
            seed = frame.iloc[:least]
        if seed.empty:
            raise ValueError("there are no candles to walk")
        strategy._draw_hook = None  # run() collects what it draws: result.drawings
        result = strategy.run(
            {self.timeframe: seed.reset_index(drop=True)}, mode=StrategyMode.BACKTEST
        )
        self._data = result.data
        self._now = max(int(seed["timestamp"].iloc[-1]) + span - 1, self.start_ms - 1)
        with self._lock:
            for drawing in result.drawings:
                self.events.append((self._now, "draw", dict(drawing)))
                self._times.append(self._now)
        self._mark(result.signals, result.exit_signals, span)
        self.walked_to = int(seed["timestamp"].iloc[-1]) + span - 1
        return frame.iloc[len(seed) :]

    def _hook(self, what: str, payload: Any) -> None:
        """The strategy's draw hook: each draw and erase, with its candle's close."""
        if what == "draw":
            payload = dict(payload)
        with self._lock:
            self.events.append((self._now, what, payload))
            self._times.append(self._now)

    def _mark(self, signals, exits, span: int) -> None:
        added = []
        for s in signals:
            added.append(
                {
                    "time": int(s.timestamp),
                    "closed": int(s.timestamp) + span - 1,
                    "kind": "signal",
                    "side": "sell" if str(s.direction).lower() in ("short", "sell") else "buy",
                    "entry": _num(s.entry_price),
                    "stop": _num(s.stop_loss),
                    "target": _num(s.take_profit),
                }
            )
        for e in exits:
            added.append(
                {
                    "time": int(e.timestamp),
                    "closed": int(e.timestamp) + span - 1,
                    "kind": "exit",
                    "reason": str(e.reason),
                    "price": _num(e.exit_price),
                }
            )
        if not added:
            return
        added.sort(key=lambda m: m["closed"])
        with self._lock:
            for marker in added:
                at = bisect_right(self._closed, marker["closed"])
                self._closed.insert(at, marker["closed"])
                self.markers.insert(at, marker)

    # ------------------------------------------------------------------
    # What a chart shows
    # ------------------------------------------------------------------

    def drawings_at(self, clock: int) -> dict[str, dict]:
        """The strategy's drawings as they stood after the last candle closed at or
        before *clock*: ``{id: drawing}``, a keyed one as ``s:<key>``, the others
        ``s#<n>`` in the order they were drawn."""
        with self._lock:
            events = self.events[: bisect_right(self._times, clock)]
        keyed: dict[str, dict] = {}
        loose: list[dict] = []
        for _when, what, payload in events:
            if what == "draw":
                key = payload.get("key")
                if key is None:
                    loose.append(payload)
                else:
                    keyed.pop(str(key), None)  # drawn again: the newest, on top
                    keyed[str(key)] = payload
            elif what == "erase":
                keyed.pop(str(payload), None)
        out = {f"s:{key}": d for key, d in keyed.items()}
        out.update({f"s#{n}": d for n, d in enumerate(loose, 1)})
        return out

    def markers_at(self, clock: int) -> list[dict]:
        """The signals whose candle had closed at *clock*."""
        with self._lock:
            return list(self.markers[: bisect_right(self._closed, clock)])

    def progress_text(self) -> str:
        """The day being walked and how far: «2026-11-03 (40 %)»."""
        pct = int(self.done * 100 / self.total) if self.total else 0
        return f"{_stamp(self.walked_to + 1)[:10]} ({pct} %)"

    def status(self) -> dict:
        """What the page's bar says of it."""
        if self.state == WALKING:
            return {"state": WALKING, "text": f"walking {self.progress_text()}"}
        if self.state == FAILED:
            return {"state": FAILED, "text": self.text}
        return {"state": self.state, "text": ""}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
