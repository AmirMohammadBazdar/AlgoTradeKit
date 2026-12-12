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

The strategy is a picture (Q7.2 a): its hooks for chart edits are not called
and its drawings cannot be changed on the charts.  The walk is not saved (the
strategy's code may change between two openings); an Extend walks on from where
it ended.

What the walk adds (v1.4.0, ``QUESTIONS-POSITIONS``):

* **Its account** (*config*): a ``SimulationStepper`` of its own steps after the
  strategy at every candle — the seed's included — as a live session's does.  Its
  positions are kept as they stood after each candle; the backtest's own account,
  journal, report and what-if never see them.  *stepper_hook* hands the stepper to
  a strategy that manages its own positions before the seed.
* **Its own charts** (*charts*, ``{name: function(strategy, chart)}``): each
  function is called once after the seed with a chart that is never shown, and
  every drawing put on it, changed or removed is kept with its candle's time.  The
  first one is the strategy's own chart, as a live session's: it holds the seed's
  drawings and what ``draw`` and ``erase`` make.
* **Shown as far as it has walked**: a chart need not wait for the end.
* **Told its backtest** (QUESTIONS-GOTO, QG.3 a): a strategy function, or an account
  function, that takes one argument is given the backtest's ``StrategyBacktest`` — its
  symbol, range and form — so one program can run each symbol with its own settings.
"""

from __future__ import annotations

import inspect
import logging
import threading
import time
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pandas as pd

from ..data import resample_ohlcv
from ..data._utils import TIMEFRAME_MS, normalize_timeframe
from ..simulate import SimulateConfig, SimulationStepper
from ..simulate._report import _build_trade_markers
from ..strategy import BaseStrategy, StrategyMode, advance_live_candle
from ..visual import Chart
from ..visual import server as _visual_server
from ..visual.indicator_renderer import (
    add_strategy_drawings,
    erase_strategy_drawing,
    put_strategy_drawing,
)

log = logging.getLogger("algotradekit.manual.strategy")

#: How often the walk tells its progress, at most (seconds).
PROGRESS_EVERY_S = 0.5

WAITING, WALKING, DONE, FAILED, STOPPED = "waiting", "walking", "done", "failed", "stopped"

#: What a chart may show of the strategy (v1.4.0): its drawings — one layer, this
#: one, when the program names no chart of its own — its signals as markers, and
#: its account's positions.
DRAWINGS, SIGNALS, POSITIONS = "Drawings", "Signals", "Positions"

_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


@dataclass(frozen=True)
class StrategyBacktest:
    """
    What a function given to ``ManualBacktest(strategy=, strategy_config=)`` is told of
    the backtest it makes a strategy or an account for (v1.4.0): its name, its symbol
    and the venue's facts about it (``symbol_info``: digits, contract size, lots), its
    range (UTC ms in the venue's stamps), and the account its form was given.
    """

    name: str
    symbol: str
    venue: str
    start_ms: int
    end_ms: int
    balance: float
    spread: float
    commission: float
    leverage: float
    symbol_info: dict = field(default_factory=dict)


def required_arguments(given: Any) -> int | None:
    """How many arguments a function must be given (``None``: no signature to read,
    or a required keyword-only argument)."""
    try:
        parameters = inspect.signature(given).parameters.values()
    except (TypeError, ValueError):
        return None
    required = 0
    for parameter in parameters:
        if parameter.default is not parameter.empty:
            continue
        if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD):
            required += 1
        elif parameter.kind is parameter.KEYWORD_ONLY:
            return None
    return required


def takes_backtest(given: Any) -> bool:
    """Whether *given* wants the backtest: a function of one argument (a class is
    made with none)."""
    return not isinstance(given, type) and required_arguments(given) == 1


def make_strategy(given: Any, backtest: StrategyBacktest | None = None) -> BaseStrategy:
    """A fresh strategy from what ``ManualBacktest(strategy=)`` was given: a
    ``BaseStrategy`` subclass, a function with no arguments that returns one, or a
    function of the backtest (v1.4.0)."""
    made = given(backtest) if takes_backtest(given) else given()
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


class _Recorder(Chart):
    """
    A chart of the strategy's own during the walk (``strategy_charts``): never
    shown, never served; every drawing put on it, changed or removed is kept with
    the time of the candle being walked.  The indicators a strategy puts on it
    are not kept: a chart of the walk shows only drawings.
    """

    def __init__(self, walk: StrategyWalk, layer: str) -> None:
        super().__init__(title=layer)
        _visual_server._reserved_ports.discard(self._server.port)  # never on a port
        self._walk = walk
        self._layer = layer

    def _add_drawing(self, drawing) -> None:
        super()._add_drawing(drawing)
        self._walk._record(self._layer, drawing.id, drawing.to_dict())

    def update_drawing(self, drawing_id: str, **fields) -> Chart:
        super().update_drawing(drawing_id, **fields)
        for drawing in self._drawings:
            if drawing.id == drawing_id:
                self._walk._record(self._layer, drawing_id, drawing.to_dict())
                break
        return self

    def remove_drawing(self, drawing_id: str) -> Chart:
        known = any(d.id == drawing_id for d in self._drawings)
        super().remove_drawing(drawing_id)
        if known:
            self._walk._record(self._layer, drawing_id, None)
        return self

    def clear_drawings(self) -> Chart:
        gone = [d.id for d in self._drawings]
        super().clear_drawings()
        for drawing_id in gone:
            self._walk._record(self._layer, drawing_id, None)
        return self

    def add_indicator(self, *args: Any, **kwargs: Any) -> Chart:
        return self

    def add_indicator_spec(self, *args: Any, **kwargs: Any) -> Chart:
        return self

    def stream_indicator(self, *args: Any, **kwargs: Any) -> Chart:
        return self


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
        config: SimulateConfig | Callable[[StrategyBacktest], SimulateConfig] | None = None,
        stepper_hook: Callable[[BaseStrategy, SimulationStepper], Any] | None = None,
        charts: dict[str, Callable[[BaseStrategy, Chart], Any]] | None = None,
        backtest: StrategyBacktest | None = None,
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
        self._shown = False  # seeded: shown as far as it has walked (v1.4.0)
        self._strategy: BaseStrategy | None = None
        self._data: dict[str, pd.DataFrame] | None = None
        self._now = self.start_ms - 1  # the close of the candle being walked
        # Its account (v1.4.0): its stepper, and each trade's state as it changed —
        # (when, trade id, ("open", position) or ("closed", markers)) — in order
        # A function of the backtest is called in the walk: what it raises stops the walk
        self._config_given = config
        self.config = config if isinstance(config, SimulateConfig) else None
        self.has_account = config is not None
        self._backtest = backtest
        self._stepper_hook = stepper_hook
        self.stepper: SimulationStepper | None = None
        self._pos_events: list[tuple[int, int, tuple]] = []
        self._pos_times: list[int] = []
        self._pos_known: dict[int, tuple] = {}
        self._slices: dict[int, list] = {}  # a trade's closed slices so far
        self._read_closed = 0  # the stepper's closed slices read so far
        # Its own charts (v1.4.0): their names in order — the first is the
        # strategy's own chart — and each one's changes: (when, id, drawing or None)
        self._chart_fns = dict(charts or {})
        self.layers: list[str] = list(self._chart_fns) or [DRAWINGS]
        self._layer_events: dict[str, list[tuple[int, str, dict | None]]] = {
            name: [] for name in self._chart_fns
        }
        self._layer_times: dict[str, list[int]] = {name: [] for name in self._chart_fns}
        self._recorders: dict[str, _Recorder] = {}
        self._seed_drawings: list[dict] = []  # what the seed drew, for the first of them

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
        """Whether a chart shows it: once seeded (v1.4.0), as far as it has walked
        (``walked_to``) — a chart need not wait for the end of the walk."""
        return self._shown

    def count_at(self, clock: int) -> tuple:
        """How many draws and erases, markers, changes of each chart of its own and
        of its account's positions stand at *clock*: while none changes, nothing on a
        chart does."""
        with self._lock:
            return (
                bisect_right(self._times, clock),
                bisect_right(self._closed, clock),
                tuple(bisect_right(times, clock) for times in self._layer_times.values()),
                bisect_right(self._pos_times, clock),
            )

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
                    self._strategy = make_strategy(self._given, self._backtest)
                    self.timeframe = normalize_timeframe(self._strategy.primary_timeframe)
                    if self.timeframe not in TIMEFRAME_MS:
                        raise ValueError(f"the timeframe {self.timeframe!r} cannot be walked")
                span = TIMEFRAME_MS[self.timeframe]
                frame = strategy_candles(candles, self.timeframe)
                if self._data is None:
                    frame = self._seed(frame, span)
                    self._attach_charts()
                    with self._lock:
                        self._shown = True  # shown as far as it has walked
                closes = frame["timestamp"] + span - 1
                frame = frame[(closes > self.walked_to) & (closes <= end)]
                self.total = self.done + len(frame)
                strategy = self._strategy
                if not self._recorders:
                    strategy._draw_hook = self._hook
                stepper = self.stepper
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
                    if stepper is not None:  # its account, after it: a live session's order
                        stepper.step(candle, signals, exits)
                        self._note_positions()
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
        seed = seed.reset_index(drop=True)
        if self.has_account and self.config is None:  # a function of the backtest
            made = self._config_given(self._backtest)
            if not isinstance(made, SimulateConfig):
                raise TypeError(
                    f"strategy_config(backtest) returned {made!r}, not a SimulateConfig"
                )
            self.config = made
        if self.config is not None:
            self.stepper = SimulationStepper(self.config, record_balance_history=False)
            if self._stepper_hook is not None:  # before the seed, as its runner does
                self._stepper_hook(strategy, self.stepper)
            result = self._run_stepping(strategy, seed)
        else:
            result = strategy.run({self.timeframe: seed}, mode=StrategyMode.BACKTEST)
        self._data = result.data
        self._now = max(int(seed["timestamp"].iloc[-1]) + span - 1, self.start_ms - 1)
        self._seed_drawings = list(result.drawings)
        if not self._chart_fns:
            with self._lock:
                for drawing in result.drawings:
                    self.events.append((self._now, "draw", dict(drawing)))
                    self._times.append(self._now)
        if self.stepper is not None:
            self._note_positions()
        self._mark(result.signals, result.exit_signals, span)
        self.walked_to = int(seed["timestamp"].iloc[-1]) + span - 1
        return frame.iloc[len(seed) :]

    def _run_stepping(self, strategy: BaseStrategy, seed: pd.DataFrame) -> Any:
        """``run()`` over the seed with the account stepped after each candle's
        signals: the strategy, then its account, candle by candle — the order of a
        live session, which a strategy that manages its own positions needs."""
        stepper = self.stepper
        times = seed["timestamp"].to_numpy()
        prices = {c: seed[c].to_numpy() for c in ("open", "high", "low", "close", "volume")}
        generate, detect = strategy.generate_signals, strategy.detect_exit_signals
        held: list = []

        def generate_signals(i: int, data: dict) -> list:
            out = generate(i, data)
            held[:] = list(out or ())
            return out

        def detect_exit_signals(i: int, data: dict) -> list:
            out = detect(i, data)
            candle = {"timestamp": int(times[i])}
            candle.update((c, float(prices[c][i])) for c in prices)
            stepper.step(candle, list(held), list(out or ()))
            held.clear()
            return out

        strategy.generate_signals = generate_signals  # type: ignore[method-assign]
        strategy.detect_exit_signals = detect_exit_signals  # type: ignore[method-assign]
        try:
            return strategy.run({self.timeframe: seed}, mode=StrategyMode.BACKTEST)
        finally:  # the class's own again
            strategy.__dict__.pop("generate_signals", None)
            strategy.__dict__.pop("detect_exit_signals", None)

    def _attach_charts(self) -> None:
        """The strategy's own charts, after the seed (``strategy_charts``): the first
        holds the seed's drawings and what ``draw`` and ``erase`` make, as a live
        session's chart; each function is called once with its chart."""
        if not self._chart_fns:
            return
        strategy = self._strategy
        for name in self._chart_fns:
            self._recorders[name] = _Recorder(self, name)
        own = self._recorders[self.layers[0]]
        if self._seed_drawings:
            add_strategy_drawings(own, SimpleNamespace(drawings=self._seed_drawings))

        def draw_hook(kind: str, payload: Any) -> None:
            if kind == "draw":
                put_strategy_drawing(own, payload)
            elif kind == "erase":
                erase_strategy_drawing(own, payload)

        strategy._draw_hook = draw_hook
        for name, function in self._chart_fns.items():
            function(strategy, self._recorders[name])

    def _record(self, layer: str, drawing_id: str, drawing: dict | None) -> None:
        """A chart of its own changed: the drawing as it is now, or ``None`` when it
        went, with the candle's close."""
        kept = None if drawing is None else _copy(drawing)
        with self._lock:
            self._layer_events[layer].append((self._now, str(drawing_id), kept))
            self._layer_times[layer].append(self._now)

    def _note_positions(self) -> None:
        """Its account after a candle: each trade whose state changed — opened, its
        stop or target moved, part of it closed, all of it closed — with the
        candle's close."""
        stepper = self.stepper
        fresh = stepper.closed_trades[self._read_closed :]
        self._read_closed += len(fresh)
        for trade in fresh:
            self._slices.setdefault(trade.trade_id, []).append(trade)
        changes: dict[int, tuple] = {}
        open_ids = set()
        for position in stepper.open_positions:
            open_ids.add(position.trade_id)
            state = ("open", _open_state(position))
            if self._pos_known.get(position.trade_id) != state:
                changes[position.trade_id] = state
        for trade in fresh:
            tid = trade.trade_id
            if tid not in open_ids and tid not in changes:
                changes[tid] = ("closed", _build_trade_markers(self._slices[tid]))
        if not changes:
            return
        with self._lock:
            for tid, state in changes.items():
                self._pos_known[tid] = state
                self._pos_events.append((self._now, tid, state))
                self._pos_times.append(self._now)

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

    def layer_at(self, layer: str, clock: int) -> dict[str, dict]:
        """A layer's drawings as they stood after the last candle closed at or before
        *clock*: ``{id: drawing}``.  Without charts of its own, the one layer is what
        ``draw`` and ``erase`` make (:meth:`drawings_at`); a chart of its own gives
        each drawing as ``s:<layer>:<its id>``."""
        if layer not in self._layer_events:
            return self.drawings_at(clock) if layer == self.layers[0] else {}
        with self._lock:
            events = self._layer_events[layer][: bisect_right(self._layer_times[layer], clock)]
        standing: dict[str, dict] = {}
        for _when, drawing_id, drawing in events:
            if drawing is None:
                standing.pop(drawing_id, None)
            else:
                standing[drawing_id] = drawing
        return {f"s:{layer}:{did}": d for did, d in standing.items()}

    def positions_at(self, clock: int) -> dict[int, tuple]:
        """Its account's trades as they stood after the last candle closed at or
        before *clock*: ``{trade id: ("open", position) | ("closed", markers)}`` —
        a position as ``_open_state`` gives it, a closed trade as a backtest's chart
        draws it (``SimulateReport.trade_markers``' shape, one per slice)."""
        with self._lock:
            events = self._pos_events[: bisect_right(self._pos_times, clock)]
        out: dict[int, tuple] = {}
        for _when, tid, state in events:
            out[tid] = state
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


def _open_state(position: Any) -> dict:
    """An open position of its account as a chart draws it: its entry, its stop and
    target now, and its lots (no profit: that moves with every price)."""
    history = position.sl_history
    target = history[-1].get("next_tp") if history else None
    if target is None:
        target = position.next_tp if position.next_tp is not None else position.take_profit
    return {
        "trade_id": int(position.trade_id),
        "open_time": int(position.open_time),
        "direction": position.direction,
        "entry": float(position.entry_price),
        "stop": float(position.stop_loss),
        "target": None if target is None else float(target),
        "planned": None if position.take_profit is None else float(position.take_profit),
        "size": float(position.size),
    }


def _copy(drawing: dict) -> dict:
    """A drawing as it is now: a chart changes its own dict in place later."""
    return {
        k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
        for k, v in drawing.items()
    }


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
