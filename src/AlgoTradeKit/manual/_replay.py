"""
AlgoTradeKit.manual._replay
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
A manual backtest's replay (v1.4.0): one clock, in Python, for every chart and
every browser of a backtest.

The clock moves the session (``ManualSession``): its ticks go through the
library's engine, orders fill and positions close, and every page is sent what
changed — the charts their candles, the page its clock.  Nothing past the
replay's time ever reaches a page.

* ▶ moves it *speed* × real time, in ten steps a second; a step that takes
  longer than that to play makes the replay slower, never its steps bigger.
  Any time without 1m candles (a weekend, a break) takes no time at all.
* ▶| plays one tick, or to the end of the candle the replay is in, of any
  timeframe on the page.
* Go to a later time plays every tick up to it; an earlier one goes back
  (``ManualSession.go_back``), once the page has said OK.
* With the pause switch on, the replay stops at the tick that fills an order or
  closes a position, all or part, whatever moved it, and always at the end.
* The venue's ticks come a day at a time ahead of the replay, through the
  panel's one-job-at-a-time queue; the replay waits at a day whose ticks are
  not there yet, and goes on by itself.

Each open backtest has one of these, on a thread of its own: every page's
message about the replay or a chart is handled there, one at a time, so the
session and the charts are only ever touched by it.

The charts, their arrangement on a wide screen, their indicators and the
viewer's drawings are kept in ``charts.json`` beside ``session.json``.

Trading (Part 7) goes through the same thread: the page's ticket and toolbox
place, change, close and cancel (``ManualSession``), the ticket is told what an
order would be before it is placed (``ManualSession.preview``), and every chart
shows each position's and order's lines, which a page with the key drags.  A
market order or a close by hand given while the replay is paused fills at once:
the replay plays to the next tick (Q7.5 b).

The strategy (Part 8), when the backtest shows it («Strategy on the charts»):
it walks on a thread of its own (``StrategyWalk``), and each chart with its
«STRATEGY» switch on shows its drawings as they stood at the replay's time and
its signals whose candle has closed — never what it did later.  It is a
picture: it never trades, and its drawings go back where they were.

The what-if (Part 9): the bar's selector «What if: off · As traded · …» shows
one scenario's trades on every chart instead of the trades' lines — each trade
closed by the replay's time as a position box from its entry to its last exit,
each still open running to the newest candle — as the backtest's what-if worker
(``WhatIfWorker``) works them out, when the replay pauses.  A picture too.

Your closed trades (v1.4.0): each chart's «POSITIONS» menu — None, Ticked or All —
draws the trades closed by the replay's time as «As traded» does; the History
tab's ticks say which are «Ticked».  The strategy's parts (v1.4.0): its switch's
menu ticks which of its drawings' layers, its signals and its own account's
positions a chart shows, as far as the walk has gone.
"""

from __future__ import annotations

import logging
import math
import queue
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from typing import Any

from ..data._utils import TIMEFRAME_MS, normalize_timeframe
from ..simulate import ORDER_MARKET, SimulateConfig
from ..simulate._report import _build_trade_markers
from ..visual import Chart
from ..visual.indicator_renderer import draw_trade_group
from ._charts import (
    DAY,
    MIN,
    TIMEFRAMES,
    Candles,
    ChartFeed,
    _Drawn,
    bucket_length,
    bucket_start,
)
from ._journal import JOURNAL_FILE, Saver, read_json, read_lines, write_json
from ._server import ChartView, page_channel
from ._session import TICKS_VENUE
from ._strategy import POSITIONS, SIGNALS, WALKING, StrategyBacktest, StrategyWalk
from ._trading import (
    changes_from,
    chart_atr,
    history_rows,
    is_trade_line,
    journal_rows,
    line_change,
    lots_or_none,
    order_from,
    order_row,
    position_row,
    reason_text,
    ticket_of,
    trade_lines,
)

log = logging.getLogger("algotradekit.manual.replay")

#: The clock moves this often while it plays (seconds).
TICK_S = 0.1
#: The speeds offered, × real time.
SPEEDS = (1, 2, 5, 10, 30, 60, 300, 900, 3600)
SPEED = 10
#: The step sizes besides the charts' timeframes.
STEP_TICK = "tick"
CHARTS_FILE = "charts.json"
#: The layout of ``charts.json``; a later one raises its number.
CHARTS_FORMAT = 1
#: What a page without the key is told when it asks for a change.
LOOK_ONLY = "This page only looks: open it with its key."
#: A chart's «POSITIONS» menu (v1.4.0): which of your closed trades it draws.
POSITIONS_MODES = ("none", "ticked", "all")
#: The page's requests that change the backtest (a page without the key may not).
_EDITS = frozenset(
    {
        "play",
        "pause",
        "speed",
        "size",
        "pause_switch",
        "step",
        "goto",
        "add_chart",
        "remove_chart",
        "arrange",
        "sizes",
        "place",
        "preview",
        "atr",
        "modify",
        "close",
        "cancel",
        "whatif_show",
        "tick",
    }
)
_DRAWING_MESSAGES = ("drawing_updated", "drawing_deleted", "drawing_lock_changed")
_VIEW = re.compile(r"^v([1-9][0-9]{0,5})$")


class _Refused(Exception):
    """A request refused, in the words the page shows."""


class Replay:
    """
    A manual backtest's clock and charts.  *owner* is the ``ManualBacktest``:
    its server, its key, its job queue (the ticks ahead) and its panel (told when
    the replay pauses).
    """

    def __init__(self, owner: Any, bid: str, session: Any, candles: Candles) -> None:
        self.owner = owner
        self.bid = bid
        self.session = session
        self.candles = candles
        settings = session.settings
        info = settings["symbol_info"]
        self.symbol = str(settings["symbol"])
        self.digits = int(info["digits"])
        self._lot_digits = _decimals(float(info.get("volume_step") or 0.01))
        self._venue_ticks = settings.get("ticks") == TICKS_VENUE
        own = settings.get("replay") if isinstance(settings.get("replay"), dict) else {}
        self.speed = own.get("speed") if own.get("speed") in SPEEDS else SPEED
        self.step = str(own.get("step") or "")
        self.pause_on = bool(own.get("pause", True))
        self.playing = False
        self.status = ""
        self.waiting: int | None = None  # the day whose ticks the replay waits for
        self._pending: tuple | None = None  # a step or a Go to that waits for ticks
        self._asked: set[int] = set()  # days asked of the job queue
        self._day: int | None = None  # the day the ticks ahead were last asked for
        self._next_due = 0.0
        self.feeds: dict[str, ChartFeed] = {}
        self.rows: list[list[str]] = []
        self.sizes: dict | None = None
        self.next_view = 1
        self._layout: dict = {}
        self._views: frozenset[str] = frozenset()
        self._doc: dict | None = None  # charts.json as last made: what the saver writes
        self._saver = Saver(self._write_charts)
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stopped = False
        # Trading (Part 7): every chart's trade lines as last put, and what the
        # toolbox's History and Journal were last sent of
        self._lines: dict[str, dict] = {}
        self._trades_sent: tuple | None = None
        self._journal_sent = -1
        # The strategy (Part 8): its walk, when the backtest shows it (Q8.3 a)
        self.walk: StrategyWalk | None = None
        # The what-if (Part 9): the backtest's worker (set by its _Open), and the
        # scenario the charts show — its trades as the worker last sent them
        self.whatif: Any = None
        self._whatif_payload: dict | None = None
        # Your closed trades the History tab ticks (v1.4.0): what «Ticked» draws
        self.ticked: set[int] = set()
        # The strategy's positions as last drawn, by trade: (its state, its drawings)
        self._account_drawn: dict[int, tuple] = {}

    # ------------------------------------------------------------------
    # Made, started, stopped (any thread but the replay's own)
    # ------------------------------------------------------------------

    def build(self) -> None:
        """The charts, as ``charts.json`` keeps them (one 1m chart without it),
        each made at where the replay stands and sent to its pages."""
        doc = self._read_charts()
        charts = doc.get("charts") or {}
        clock = self.session.clock
        forming = self._forming(clock)
        for vid in sorted(charts, key=_view_number):
            spec = charts[vid]
            feed = self._new_feed(vid, spec["timeframe"])
            feed.rebuild(self.candles, clock, forming)
            for recipe in spec.get("indicators") or ():
                try:
                    feed.add_spec(recipe)
                except Exception as exc:  # a recipe this release cannot make
                    log.warning("manual backtest: an indicator of %s: %s", vid, exc)
            for drawing in spec.get("drawings") or ():
                if _drawing_ok(drawing):
                    feed.add_drawing(drawing)
            feed.strategy_on = spec.get("strategy") is True
            ticks = spec.get("strategy_ticks")
            if isinstance(ticks, list) and all(isinstance(t, str) for t in ticks):
                feed.strategy_ticks = list(ticks)
            if spec.get("positions") in POSITIONS_MODES:
                feed.positions = spec["positions"]
            self.feeds[vid] = feed
        if not self.feeds:
            feed = self._new_feed("v1", "1m")
            feed.rebuild(self.candles, clock, forming)
            self.feeds["v1"] = feed
        self.ticked = {int(t) for t in doc.get("ticked") or () if _ticket_ok(t)}
        numbers = [_view_number(v) for v in self.feeds]
        self.next_view = max([int(doc.get("next") or 1), *[n + 1 for n in numbers]])
        known = set(self.feeds)
        rows = [[v for v in row if v in known] for row in doc.get("rows") or () if row]
        placed = {v for row in rows for v in row}
        rows = [row for row in rows if row]
        rows += [[v] for v in sorted(known - placed, key=_view_number)]
        self.rows = rows
        self.sizes = _sizes_ok(doc.get("sizes"), self.rows)
        for feed in self.feeds.values():
            self._attach(feed)
        self._refresh_layout()
        self._make_doc()
        if not (self.session.path / CHARTS_FILE).exists():
            self._saver.soon()
        self._ahead()
        self._send_trading()
        self._trades_changed()
        self._state()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="manual-replay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """No more replay: its thread ends, ``charts.json`` is written now."""
        self._stopped = True
        if self.walk is not None:
            self.walk.stop(wait=0)
        self._queue.put(None)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)
        self._saver.cancel()
        self._write_charts()

    def post(self, kind: str, *args: Any) -> None:
        """A message for the replay's thread."""
        if not self._stopped:
            self._queue.put((kind, args))

    # ------------------------------------------------------------------
    # What the server asks (its loop thread)
    # ------------------------------------------------------------------

    def layout(self) -> dict:
        """The chart page's layout (``ChartPage``'s shape, with the replay's)."""
        return dict(self._layout, title=self.session.name)

    def chart_target(self, view: str) -> Callable[[dict], None] | None:
        if view not in self._views:
            return None
        return lambda message: self.post("chart", view, message)

    def page_message(self, message: dict, reply: Callable[[dict], None]) -> None:
        self.post("page", message, reply)

    # ------------------------------------------------------------------
    # The thread
    # ------------------------------------------------------------------

    def _run(self) -> None:
        while not self._stopped:
            timeout = None
            if self.playing and self.waiting is None:
                timeout = max(0.0, self._next_due - time.monotonic())
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                item = None
            if item is None and self._stopped:
                return
            if item is not None:
                kind, args = item
                reply = args[-1] if kind == "page" else None
                asked = args[0] if kind == "page" else None
                try:
                    self._handle(kind, *args)
                except _Refused as refused:
                    if reply is not None:
                        reply(_answer({"type": "refused", "text": str(refused)}, asked))
                except Exception as exc:  # a venue's error, in its own words
                    log.warning("manual backtest %s: %s failed: %s", self.bid, kind, exc)
                    if reply is not None:
                        reply(_answer({"type": "refused", "text": _words(exc)}, asked))
                    else:
                        self._pause(_words(exc))
                        self._state()
            if self.playing and self.waiting is None and time.monotonic() >= self._next_due:
                try:
                    self._tick()
                except Exception as exc:
                    log.warning("manual backtest %s: the replay stopped: %s", self.bid, exc)
                    self._pause(_words(exc))
                    self._state()

    def _handle(self, kind: str, *args: Any) -> None:
        if kind == "page":
            self._page(*args)
        elif kind == "chart":
            self._chart(*args)
        elif kind == "ticks_done":
            self._ticks_done(*args)
        elif kind == "renamed":
            self._refresh_layout()
            self._make_doc()
            self._saver.soon()
        elif kind == "extended":
            self.candles = args[0]
            self._day = None
            if self.status.startswith("The end"):
                self.status = ""
            self._ahead()
            if self.walk is not None:  # the strategy walks on from where it ended
                self.walk.extend(self.candles.frame, self.session.end_ms)
                self._strategy_all()
            self._state()
        elif kind == "strategy":  # the walk moved on, ended or failed
            self._strategy_all()
            self._state()
        elif kind == "strategy_setting":  # the panel's «Strategy on the charts» (Q8.3 a)
            self._strategy_setting(bool(args[0]))
        elif kind == "whatif":  # the scenario the charts show, worked out (or none)
            self._whatif_payload = args[0]
            for feed in self.feeds.values():
                self._put_whatif(feed)
            self._trades_changed()
            self._state()
        elif kind == "whatif_options":  # a scenario kept, changed or deleted
            self._state()

    # ------------------------------------------------------------------
    # The page's requests
    # ------------------------------------------------------------------

    def _page(self, message: dict, reply: Callable[[dict], None]) -> None:
        kind = message.get("type")
        if kind in _EDITS and message.get("_editor", True) is False:
            raise _Refused(LOOK_ONLY)
        if kind == "play":
            self._play()
        elif kind == "pause":
            self._stop_playing()
        elif kind == "speed":
            speed = message.get("speed")
            if isinstance(speed, bool) or speed not in SPEEDS:
                raise _Refused(f"Speed: one of {', '.join(f'×{s}' for s in SPEEDS)}.")
            self.speed = int(speed)
            self._keep_settings()
        elif kind == "size":
            size = str(message.get("size") or "")
            if size not in self._steps():
                raise _Refused(f"Step: one of {', '.join(self._steps())}.")
            self.step = size
            self._keep_settings()
        elif kind == "pause_switch":
            self.pause_on = bool(message.get("on"))
            self._keep_settings()
        elif kind == "step":
            self._step()
        elif kind == "goto":
            self._goto(message.get("to"), bool(message.get("confirm")), reply)
        elif kind == "add_chart":
            self._add_chart(message.get("timeframe"))
        elif kind == "remove_chart":
            self._remove_chart(str(message.get("view") or ""))
        elif kind == "arrange":
            self._arrange(message)
        elif kind == "sizes":
            self._set_sizes(message.get("sizes"))
        elif kind == "preview":
            self._preview(message, reply)
            return
        elif kind == "atr":
            atrs = {vid: chart_atr(feed._hist) for vid, feed in self.feeds.items()}
            reply(_answer({"type": "atr", "atr": atrs, "clock": self.session.clock}, message))
            return
        elif kind in ("place", "modify", "close", "cancel"):
            self._trade(kind, message, reply)
        elif kind == "whatif_show":
            self._whatif_show(message.get("scenario"))
        elif kind == "tick":
            self._tick_trades(message)
        else:
            return
        self._state()

    # ------------------------------------------------------------------
    # Trading (Part 7)
    # ------------------------------------------------------------------

    def _preview(self, message: dict, reply: Callable[[dict], None]) -> None:
        """What the ticket's order would be: the engine's numbers, or its refusal
        (shown under the ticket, not as a passing word)."""
        out: dict[str, Any] = {"type": "preview"}
        try:
            numbers = self.session.preview(order_from(message.get("order")))
        except ValueError as exc:  # OrderRefused is one
            out["refused"] = str(exc)
        else:
            out.update(numbers)
            out["balance"] = self.session.balance
        reply(_answer(out, message))

    def _trade(self, kind: str, message: dict, reply: Callable[[dict], None]) -> None:
        """An order placed, changed, closed or cancelled from the page."""
        session = self.session
        market = False
        try:
            if kind == "place":
                order = order_from(message.get("order"))
                ticket = session.place(order)
                market = order.kind == ORDER_MARKET
            else:
                ticket = ticket_of(message.get("ticket"))
                if kind == "modify":
                    session.modify(ticket, **changes_from(message.get("changes")))
                elif kind == "close":
                    session.close(ticket, lots_or_none(message.get("lots")))
                    market = True
                else:
                    session.cancel(ticket)
        except ValueError as exc:  # OrderRefused is one
            raise _Refused(str(exc)) from None
        reply(_answer({"type": "done", "action": kind, "ticket": ticket}, message))
        if market and not self.playing:
            self._step(STEP_TICK)  # it fills at the next tick: play to it now (Q7.5 b)
        self._trades_changed()

    def _trades_changed(self) -> None:
        """Each chart's trade lines, and the toolbox's History and Journal, as the
        session stands now (each sent only when it changed).  While the charts show
        a what-if scenario (Part 9) its trades take the lines' place."""
        session = self.session
        if self._whatif_payload is not None:
            lines: dict[str, dict] = {}
        else:
            lines = trade_lines(session.positions, session.orders, self.digits)
        if lines != self._lines:
            for feed in self.feeds.values():
                self._put_lines(feed, self._lines, lines)
            self._lines = lines
        trades = session.trades
        mark = (len(trades), trades[-1].close_time if trades else None, sorted(self.ticked))
        if mark != self._trades_sent:
            self._trades_sent = mark
            self.owner._server.send(
                page_channel(self.bid),
                {"type": "history", "trades": history_rows(trades), "ticked": sorted(self.ticked)},
            )
        for feed in self.feeds.values():
            self._put_positions(feed)
        count = session._journal_count
        if count != self._journal_sent:
            self._journal_sent = count
            try:
                records, _cut = read_lines(session.path / JOURNAL_FILE)
            except (OSError, ValueError) as exc:
                log.warning("manual backtest %s: the journal: %s", self.bid, exc)
                records = []
            rows = journal_rows(records, self.digits, session.settings.get("currency"))
            self.owner._server.send(page_channel(self.bid), {"type": "journal", "lines": rows})

    def _put_lines(self, feed: ChartFeed, old: dict[str, dict], new: dict[str, dict]) -> None:
        chart = feed.chart
        for lid in old.keys() - new.keys():
            chart.remove_drawing(lid)
        for lid, line in new.items():
            was = old.get(lid)
            if was is None:
                chart._add_drawing(_Drawn(dict(line)))
            elif was != line:
                chart.update_drawing(lid, **line)

    def _line_moved(self, feed: ChartFeed, kind: str, did: str, message: dict) -> None:
        """A trade's line dragged on a chart: the order or the position changes
        (the journal records it), or the line goes back and the chart says why."""
        payload = message.get("drawing") if kind == "drawing_updated" else None
        price = payload.get("price") if isinstance(payload, dict) else None
        session = self.session
        try:
            if kind != "drawing_updated":
                raise ValueError("A trade's line can only be dragged.")
            if isinstance(price, bool) or not isinstance(price, (int, float)):
                raise ValueError("The line has no price.")
            price = round(float(price), self.digits)
            ticket, changes = line_change(did, price, session.positions, session.orders)
            session.modify(ticket, **changes)
        except ValueError as exc:  # OrderRefused is one
            line = self._lines.get(did)
            if line is not None:
                feed.chart.update_drawing(did, **line)  # back where it was, on every page
            feed.view.send({"type": "edit_refused", "id": did, "message": str(exc)})
            return
        self._trades_changed()
        self._state()

    # ------------------------------------------------------------------
    # The strategy (Part 8)
    # ------------------------------------------------------------------

    def _start_walk(self) -> None:
        session, owner = self.session, self.owner
        self._account_drawn = {}
        given = getattr(owner, "strategy_config", None)
        self.walk = StrategyWalk(
            owner.strategy,
            self.candles.frame,
            session.start_ms,
            session.end_ms,
            progress=self._walk_progress,
            config=given if given is not None else self._strategy_account(),
            stepper_hook=getattr(owner, "strategy_stepper", None),
            charts=getattr(owner, "strategy_charts", None),
            backtest=self._strategy_backtest(),
        )
        self.walk.start()

    def _strategy_backtest(self) -> StrategyBacktest:
        """What a strategy or an account function is told of this backtest (QG.3 a)."""
        session = self.session
        settings = session.settings
        return StrategyBacktest(
            name=session.name,
            symbol=self.symbol,
            venue=str(settings.get("venue") or ""),
            start_ms=int(session.start_ms),
            end_ms=int(session.end_ms),
            balance=float(settings["balance"]),
            spread=float(settings["spread"]),
            commission=float(settings["commission"]),
            leverage=float(settings["leverage"]),
            symbol_info=dict(settings["symbol_info"]),
        )

    def _strategy_account(self) -> SimulateConfig:
        """The strategy's own account when the program gives none (v1.4.0): this
        backtest's balance, costs, leverage and symbol at 1 % risk a trade."""
        settings = self.session.settings
        info = settings["symbol_info"]
        return SimulateConfig(
            initial_balance=settings["balance"],
            symbol=settings["symbol"],
            exchange_type="metatrader" if settings["venue"] == "metatrader" else "exchange",
            leverage=settings["leverage"],
            spread=settings["spread"],
            commission_type=settings["commission_type"],
            commission=settings["commission"],
            contract_size=info["contract_size"],
            volume_min=info["volume_min"],
            volume_step=info["volume_step"],
            position_sizing="risk_percent",
            risk_per_trade=1.0,
            config_id=f"{self.session.name}: the strategy",
        )

    def _parts(self) -> list[str]:
        """What a chart may show of the strategy: its drawings' layers, its signals
        and its account's positions (none without a walk)."""
        walk = self.walk
        if walk is None:
            return []
        return [*walk.layers, SIGNALS, *([POSITIONS] if walk.has_account else [])]

    def _parts_shown(self, feed: ChartFeed) -> set[str]:
        """The parts *feed* shows: none with its switch off, else the ticked ones."""
        if not feed.strategy_on:
            return set()
        parts = self._parts()
        ticks = feed.strategy_ticks
        return set(parts) if ticks is None else {p for p in parts if p in ticks}

    def _walk_progress(self, walk: StrategyWalk) -> None:
        """The walk's thread: its progress in the panel, its news to this thread."""
        self.owner._walk_progressed(self, walk)
        self.post("strategy")

    def _strategy_setting(self, on: bool) -> None:
        """The panel's «Strategy on the charts» on this backtest (Q8.3 a): on, its
        strategy walks and each chart has its switch; off, neither."""
        if on and self.walk is None and self.owner.strategy is not None:
            self._start_walk()
        elif not on and self.walk is not None:
            walk, self.walk = self.walk, None
            walk.stop(wait=0)
            self.owner._walk_ended(walk)
            self._account_drawn = {}
        clock = self.session.clock
        for feed in self.feeds.values():
            self._show_strategy(feed, clock, whole=True)
            self._send_switch(feed)
        self._state()

    def _strategy_all(self) -> None:
        clock = self.session.clock
        for feed in self.feeds.values():
            self._show_strategy(feed, clock)

    def _show_strategy(
        self, feed: ChartFeed, clock: int, *, whole: bool = False, send: bool = True
    ) -> None:
        """A chart's strategy at *clock* (Q7.1 a): the parts its switch ticks — its
        drawings' layers as they stood after the last candle of its timeframe that
        closed at or before *clock*, its signals whose candle had closed, as markers,
        and its account's positions — as far as the walk has gone (v1.4.0); nothing
        with the chart's switch off.  *send* false: a whole init follows, which
        carries the drawings (the markers are sent after it)."""
        walk = self.walk
        parts = self._parts_shown(feed)
        on = bool(parts) and walk is not None and walk.ready
        at = min(clock, walk.walked_to) if on else clock  # never past the walk
        bars = feed.chart._bars
        first = bars[0]["time"] if bars else None
        count = (walk.count_at(at), first, tuple(sorted(parts))) if on else None
        if not whole and count == feed.strategy_count:
            return
        feed.strategy_count = count
        drawings: dict[str, dict] = {}
        if on:
            for layer in walk.layers:
                if layer in parts:
                    for sid, drawing in walk.layer_at(layer, at).items():
                        drawings[sid] = _strategy_drawing(sid, drawing)
            if POSITIONS in parts:
                drawings.update(self._account_drawings(walk, at))
        self._swap(feed, feed.strategy_shown, drawings, send)
        feed.strategy_shown = drawings
        # A marker before the chart's first candle would sit on it: not sent
        markers = (
            [m for m in map(partial(_marker, feed), walk.markers_at(at)) if m["time"] >= first]
            if on and SIGNALS in parts and first is not None
            else []
        )
        if markers != feed.markers_shown or whole:
            feed.markers_shown = markers
            if send:
                self._send_markers(feed)

    def _swap(
        self, feed: ChartFeed, old: dict[str, dict], new: dict[str, dict], send: bool
    ) -> None:
        """Put *new* on *feed*'s chart in the place of *old* (program drawings by id):
        only what changed goes, the chart's kept init refreshed once."""
        chart = feed.chart
        out: list[dict] = []
        shown, chart._shown = chart._shown, False  # sent below, the cache refreshed once
        try:
            for did in old.keys() - new.keys():
                chart.remove_drawing(did)
                out.append({"type": "remove_drawing", "id": did})
            for did, drawing in new.items():
                was = old.get(did)
                if was == drawing:
                    continue
                if was is not None:
                    chart.remove_drawing(did)
                    out.append({"type": "remove_drawing", "id": did})
                made = _Drawn(dict(drawing))
                chart._add_drawing(made)
                out.append({"type": "add_drawing", "drawing": made.to_dict()})
        finally:
            chart._shown = shown
        if send and shown and out:
            for message in out:
                feed.view.send(message)
            chart._refresh_init_cache()

    def _account_drawings(self, walk: StrategyWalk, at: int) -> dict[str, dict]:
        """The strategy's own positions at *at*: a closed trade as a backtest's chart
        draws it, an open one as a box from its entry to the newest candle, each
        labelled «Strategy #n» (worked out again only when its state changed)."""
        out: dict[str, dict] = {}
        drawn = self._account_drawn
        for tid, state in walk.positions_at(at).items():
            known = drawn.get(tid)
            if known is None or known[0] is not state:
                kind, body = state
                if kind == "closed":
                    size = sum(m["size"] for m in body)
                    net = sum(m["net_pnl"] for m in body)
                    side, words = body[0]["direction"], f"{net:+,.2f}"
                    group = {"closed": body}
                else:
                    size, side, words = body["size"], body["direction"], "open"
                    group = {"account": body}
                title = f"Strategy #{tid}: {side} {size:g} lots, {words}"
                known = (state, _trade_drawings("acct", tid, group, f"Strategy #{tid}", title))
                drawn[tid] = known
            out.update(known[1])
        return out

    def _send_markers(self, feed: ChartFeed) -> None:
        feed.view.send({"type": "markers", "markers": feed.markers_shown})

    def _send_switch(self, feed: ChartFeed) -> None:
        """The chart's «STRATEGY» button: there when the backtest shows its strategy;
        and its menu's parts, ticked as the switch shows them when on (v1.4.0)."""
        feed.view.send(
            {"type": "strategy_switch", "available": self.walk is not None, "on": feed.strategy_on}
        )
        parts = self._parts()
        ticks = feed.strategy_ticks
        ticked = parts if ticks is None else [p for p in parts if p in ticks]
        feed.view.send({"type": "strategy_parts", "parts": parts, "ticked": ticked})

    # ------------------------------------------------------------------
    # Your closed trades on the charts (v1.4.0)
    # ------------------------------------------------------------------

    def _put_positions(self, feed: ChartFeed, *, send: bool = True) -> None:
        """*feed*'s «POSITIONS»: none, the ticked or all of the trades closed by the
        replay's time, each as «As traded» draws it — none while the charts show a
        what-if scenario, whose boxes stand in for them.  A trade still open, part of
        it closed or not, keeps its lines.  Only what changed is drawn again."""
        session = self.session
        mode = feed.positions
        hidden = mode == "none" or self._whatif_payload is not None
        trades = session.trades
        mark = None
        if not hidden:
            mark = (
                mode,
                len(trades),
                trades[-1].close_time if trades else None,
                tuple(p.ticket for p in session.positions),
                tuple(sorted(self.ticked)) if mode == "ticked" else None,
            )
        if mark == feed.positions_mark:
            return
        feed.positions_mark = mark
        wanted: dict[str, dict] = {}
        if not hidden:
            still_open = {p.ticket for p in session.positions}
            slices: dict[int, list] = {}
            for trade in trades:
                slices.setdefault(trade.trade_id, []).append(trade)
            for ticket, group in slices.items():
                if ticket in still_open or (mode == "ticked" and ticket not in self.ticked):
                    continue
                markers = _build_trade_markers(group)
                wanted.update(_trade_drawings("hist", ticket, {"closed": markers}))
        self._swap(feed, feed.positions_shown, wanted, send)
        feed.positions_shown = wanted

    def _send_positions_switch(self, feed: ChartFeed) -> None:
        feed.view.send({"type": "positions_switch", "mode": feed.positions})

    def _tick_trades(self, message: dict) -> None:
        """The History tab's ticks: which closed trades «Ticked» draws."""
        tickets = message.get("tickets")
        if not isinstance(tickets, list) or not all(_ticket_ok(t) for t in tickets):
            raise _Refused("Tick which trades? Give their tickets.")
        chosen = {int(t) for t in tickets}
        if message.get("on"):
            self.ticked |= chosen
        else:
            self.ticked -= chosen
        self._make_doc()
        self._saver.soon()
        self._trades_changed()

    def _strategy_drawing_edited(self, feed: ChartFeed, kind: str, did: str) -> None:
        """A page moved, locked or deleted a strategy's drawing, or the box of one of your
        closed trades: it goes back (Q7.2 a, the strategy is a picture; its hooks for
        chart edits are not called)."""
        known = next((d for d in feed.chart._drawings if d.id == did), None)
        if known is None:
            return
        if kind == "drawing_deleted":
            feed.view.send({"type": "add_drawing", "drawing": known.to_dict()})
        else:
            feed.view.send({"type": "update_drawing", "drawing": known.to_dict()})

    # ------------------------------------------------------------------
    # The what-if on the charts (Part 9)
    # ------------------------------------------------------------------

    def _whatif_show(self, scenario: Any) -> None:
        """The bar's selector: a scenario's trades on every chart, or none."""
        worker = self.whatif
        if worker is None:
            raise _Refused("The what-if is not ready yet.")
        sid = str(scenario) if scenario else None
        if sid is not None and sid not in worker.store.ids():
            raise _Refused("No such scenario.")
        worker.post("show", sid)

    def _put_whatif(self, feed: ChartFeed, *, send: bool = True) -> None:
        """A chart's boxes of the scenario shown (Q9.2 a): each of its trades closed
        by the replay's time from its entry to its last exit (the stop's moves as
        segments), each still open running to the newest candle.  A picture: they
        cannot be dragged or deleted.  Only the trades that changed are drawn again.
        *send* false: a whole init follows, which carries them."""
        wanted = _whatif_groups(self._whatif_payload)
        chart = feed.chart
        out: list[dict] = []
        shown, chart._shown = chart._shown, False  # sent below, the cache refreshed once
        try:
            for ticket in list(feed.whatif_ids):
                if wanted.get(ticket) != feed.whatif_drawn.get(ticket):
                    for did in feed.whatif_ids.pop(ticket):
                        chart.remove_drawing(did)
                        out.append({"type": "remove_drawing", "id": did})
                    feed.whatif_drawn.pop(ticket, None)
            for ticket, group in wanted.items():
                if ticket in feed.whatif_ids:
                    continue
                before = len(chart._drawings)
                _draw_whatif(chart, group)
                made = chart._drawings[before:]
                for drawing in made:
                    drawing.editable, drawing.deletable, drawing.locked = False, False, True
                    out.append({"type": "add_drawing", "drawing": drawing.to_dict()})
                feed.whatif_ids[ticket] = [d.id for d in made]
                feed.whatif_drawn[ticket] = group
        finally:
            chart._shown = shown
        if send and shown and out:
            for message in out:
                feed.view.send(message)
            chart._refresh_init_cache()

    def _send_trading(self) -> None:
        """What the ticket needs of the symbol and the backtest (kept for every
        page that connects)."""
        settings = self.session.settings
        info = settings["symbol_info"]
        size = settings.get("default_size") or ["lots", info.get("volume_min") or 0.01]
        self.owner._server.send(
            page_channel(self.bid),
            {
                "type": "trading",
                "symbol": self.symbol,
                "digits": self.digits,
                "point": 10.0**-self.digits,
                "contract": float(info.get("contract_size") or 1.0),
                "volume_min": float(info.get("volume_min") or 0.0),
                "volume_step": float(info.get("volume_step") or 0.0),
                "volume_max": float(info.get("volume_max") or 0.0),
                "currency": settings.get("currency"),
                "leverage": float(settings.get("leverage") or 1.0),
                "default_size": list(size),
            },
        )

    def _keep_settings(self) -> None:
        self.session._update_settings(
            replay={"speed": self.speed, "step": self.step, "pause": self.pause_on}
        )

    # ------------------------------------------------------------------
    # Playing
    # ------------------------------------------------------------------

    def _play(self) -> None:
        if self.session.clock >= self.session.end_ms:
            self.status = self._end_text()
            return
        self.playing = True
        self.status = ""
        self._next_due = time.monotonic()

    def _stop_playing(self) -> None:
        if self.playing:
            self.playing = False
            self.owner._after_pause(self)

    def _pause(self, status: str | None = None) -> None:
        """Stopped: by itself (a fill, a close, the end) or by what went wrong."""
        self.playing = False
        if status is not None:
            self.status = status
        self.owner._after_pause(self)

    def _tick(self) -> None:
        now = time.monotonic()
        # Ten steps a second; a step that took longer delays the next one rather than
        # making it bigger
        self._next_due = max(self._next_due + TICK_S, now)
        session = self.session
        clock = session.clock
        end = session.end_ms
        if clock >= end:
            self._pause(self._end_text())
            self._state()
            return
        jump = self._past_gap(clock)
        if jump > clock:  # no candle there: no time at all
            session._replay_to(jump)
            clock = session.clock
        target = min(clock + int(self.speed * TICK_S * 1000), end)
        if target > clock:
            self._move(target, halt=self.pause_on, kind="tick")
        elif clock >= end:
            self._pause(self._end_text())
        self._state()

    def _past_gap(self, clock: int) -> int:
        """Where the replay goes on from *clock*: the same place inside a candle,
        else just before the next candle's first tick (the end when none is left)."""
        minute = (clock + 1) // MIN * MIN
        i = self.candles.at_or_after(minute)
        if i >= len(self.candles):
            return self.session.end_ms
        first = int(self.candles.t[i])
        return clock if first == minute else min(first - 1, self.session.end_ms)

    def _step(self, step: str | None = None) -> None:
        """▶|: one tick, or to the end of the candle the replay is in, of *step*
        (the bar's, unless a trade asks for one tick)."""
        step = self.step if step is None else step
        self._stop_playing()
        session = self.session
        clock, end = session.clock, session.end_ms
        if clock >= end:
            self.status = self._end_text()
            return
        i = self.candles.at_or_after((clock + 1) // MIN * MIN)
        if i >= len(self.candles):
            target = end
        elif step == STEP_TICK:
            day = max(clock + 1, int(self.candles.t[i])) // DAY * DAY
            if not session._ticks_ready(day):
                self._pending = ("step", step)
                self._wait(day)
                return
            after = session._next_tick(clock)
            target = end if after is None else after
        else:
            size = step if step in TIMEFRAME_MS else self._steps()[-1]
            if size == STEP_TICK:
                size = "1m"
            anchor = max(clock + 1, int(self.candles.t[i]))
            opening = int(bucket_start(anchor, size, self.candles.origin))
            target = opening + bucket_length(size) - 1
        self._move(min(target, end), halt=self.pause_on, kind="step")

    def _goto(self, to: Any, confirm: bool, reply: Callable[[dict], None]) -> None:
        if isinstance(to, bool) or not isinstance(to, (int, float)) or not math.isfinite(to):
            raise _Refused("Go to: give a date and a time.")
        self._stop_playing()
        session = self.session
        target = int(to) - 1  # the replay stands at *to*: every tick before it played
        clock = session.clock
        if target == clock:
            return
        if target < clock:
            back, actions, positions = session._back_counts(target)
            if back >= clock:
                return
            if not confirm:
                reply(
                    {
                        "type": "back_preview",
                        "to": int(to),
                        "actions": actions,
                        "positions": positions,
                    }
                )
                return
            session.go_back(back)
            closed = {trade.trade_id for trade in session.trades}
            if not self.ticked <= closed:  # what went back never closed
                self.ticked &= closed
                self._make_doc()
                self._saver.soon()
            self._pending, self.waiting = None, None
            self._rebuild_all()
            self._trades_changed()
            self.status = f"Went back: {_removed(positions, actions)}."
            self.owner._after_pause(self)
            self._day = None
            self._ahead()
            return
        self._move(min(target, session.end_ms), halt=self.pause_on, kind="goto")

    def _move(self, target: int, *, halt: bool, kind: str) -> None:
        """Play to *target* — kind ``"tick"`` (playing), ``"step"`` or ``"goto"`` —
        once its ticks are there; then the charts, and what happened."""
        session = self.session
        clock = session.clock
        if target <= clock:
            return
        missing = self._missing(clock, target, kind)
        if missing:
            if kind == "tick":  # as far as the ticks go
                self._wait(missing[0])
                target = min(target, missing[0] - 1)
                if target <= clock:
                    return
            else:
                self._pending = ("move", target, halt, kind)
                self._wait(missing[0])
                for day in missing[1:]:
                    self._ask(day)
                return
        closed, events, halted = session._replay_to(target, stop=halt)
        clock = session.clock
        forming = self._forming(clock)
        for feed in list(self.feeds.values()):
            self._update(feed, clock, forming, whole=kind == "goto")
        self._trades_changed()
        if halted:
            what = self._what(closed, events)
            prefix = f"Stopped at {_hms(clock)}: " if kind == "goto" else "Paused: "
            self._pause(prefix + what)
        elif clock >= session.end_ms:
            self._pause(self._end_text())
        elif kind != "tick":
            if self.waiting is None:
                self.status = ""
            self.owner._after_pause(self)
        self._ahead()

    def _update(self, feed: ChartFeed, clock: int, forming: tuple | None, *, whole: bool) -> None:
        """One chart to *clock*: its candles folded on, its indicators followed;
        sent whole (a jump) or as what changed."""
        bars = feed.fold(self.candles, clock, forming)
        if whole:
            feed.indicator_points(force=True)
            self._show_strategy(feed, clock, whole=True, send=False)
            feed.chart._send_init()
            self._send_markers(feed)
            return
        self._show_strategy(feed, clock)
        points, new = feed.indicator_points()
        for payload in new:
            feed.view.send({"type": "add_indicator", "indicator": payload})
        # What a page that connects now is sent, before what changed goes out
        feed.chart._refresh_init_cache()
        if bars or points:
            feed.view.send({"type": "candles", "clock": clock, "bars": bars, "points": points})

    def _rebuild_all(self) -> None:
        clock = self.session.clock
        forming = self._forming(clock)
        for feed in self.feeds.values():
            feed.rebuild(self.candles, clock, forming)
            self._show_strategy(feed, clock, whole=True, send=False)
            feed.chart._send_init()
            self._send_markers(feed)

    def _forming(self, clock: int) -> tuple | None:
        """The minute being played at *clock*: ``(minute, open, high, low, close,
        ticks)`` of its bids so far, or ``None``."""
        minute = clock // MIN * MIN
        if clock - minute == MIN - 1 or not self.candles.has(minute):
            return None
        piece = self.session._forming(minute, clock)
        return None if piece is None else (minute, *piece)

    # ------------------------------------------------------------------
    # The ticks ahead
    # ------------------------------------------------------------------

    def _missing(self, clock: int, target: int, kind: str) -> list[int]:
        """The days from *clock* to *target* whose ticks are not there yet: every
        day with candles, or — a Go to with nothing open or pending — the day it
        lands on."""
        if not self._venue_ticks:
            return []
        days = self.candles.days((clock + 1) // MIN * MIN, target)
        if kind == "goto" and days:
            session = self.session
            if not session.positions and not session.orders:
                days = days[-1:]
        return [day for day in days if not self.session._ticks_ready(day)]

    def _wait(self, day: int) -> None:
        self.waiting = day
        self.status = f"Waiting for the ticks of {_date(day)}…"
        self._ask(day)

    def _ask(self, day: int) -> None:
        if day not in self._asked:
            self._asked.add(day)
            self.owner._queue_ticks(self, day)

    def _ahead(self) -> None:
        """The ticks of the replay's day and of the next day with candles, asked
        for once the replay is in a new day."""
        if not self._venue_ticks:
            return
        clock = self.session.clock
        day = (clock + 1) // DAY * DAY
        if day == self._day:
            return
        self._day = day
        at, end = day, self.session.end_ms
        for _ in range(2):
            i = self.candles.at_or_after(at)
            if i >= len(self.candles) or int(self.candles.t[i]) > end:
                break
            found = int(self.candles.t[i]) // DAY * DAY
            if not self.session._ticks_ready(found):
                self._ask(found)
            at = found + DAY

    def _ticks_done(self, day: int, error: str | None) -> None:
        self._asked.discard(day)
        if error:
            self.waiting, self._pending = None, None
            self._pause(error)
            self._state()
            return
        if self.waiting != day:
            return
        self.waiting = None
        self.status = ""
        pending, self._pending = self._pending, None
        if pending is not None:
            if pending[0] == "step":
                self._step(*pending[1:])
            else:
                _, target, halt, kind = pending
                self._move(target, halt=halt, kind=kind)
        elif self.playing:
            self._next_due = time.monotonic()
        self._state()

    # ------------------------------------------------------------------
    # The charts
    # ------------------------------------------------------------------

    def _new_feed(self, vid: str, timeframe: str) -> ChartFeed:
        return ChartFeed(
            vid,
            timeframe,
            symbol=self.symbol,
            digits=self.digits,
            key=self.owner.key,
            ticks_are_volume=self.session.settings.get("venue") == "metatrader",
        )

    def _attach(self, feed: ChartFeed) -> None:
        """The chart talks to its pages through the manual backtest's server."""
        view = ChartView(self.owner._server, self.bid, feed.view_id)
        view.on_message = lambda message, vid=feed.view_id: self.post("chart", vid, message)
        feed.view = view
        chart = feed.chart
        chart._server = view
        chart._shown = True
        if self._lines:  # a chart added later: the trades' lines as the others have them
            self._put_lines(feed, {}, self._lines)
        self._put_whatif(feed, send=False)  # and the what-if's boxes (Part 9)
        self._put_positions(feed, send=False)  # and its closed trades (v1.4.0)
        self._show_strategy(feed, self.session.clock, whole=True, send=False)
        chart._send_init()
        self._send_markers(feed)
        self._send_switch(feed)
        self._send_positions_switch(feed)

    def _add_chart(self, timeframe: Any) -> None:
        timeframe = _timeframe(timeframe)
        vid = f"v{self.next_view}"
        self.next_view += 1
        feed = self._new_feed(vid, timeframe)
        clock = self.session.clock
        feed.rebuild(self.candles, clock, self._forming(clock))
        self.feeds[vid] = feed
        self._attach(feed)
        self.rows.append([vid])
        if self.sizes is not None:
            self.sizes = None
        self._layout_changed()

    def _remove_chart(self, vid: str) -> None:
        if vid not in self.feeds:
            raise _Refused(f"No chart {vid} on this page.")
        del self.feeds[vid]
        self.rows = [row for row in ([v for v in r if v != vid] for r in self.rows) if row]
        self.sizes = None
        self._refresh_layout()
        self.owner._server.close_view(self.bid, vid)
        self._layout_changed()

    def _arrange(self, message: dict) -> None:
        if message.get("reset"):
            rows = [[v] for v in sorted(self.feeds, key=_view_number)]
        else:
            rows = message.get("rows")
            flat = [v for row in rows for v in row] if _rows_shape(rows) else None
            if flat is None or sorted(flat) != sorted(self.feeds) or len(set(flat)) != len(flat):
                raise _Refused("That arrangement does not hold every chart once.")
            rows = [list(row) for row in rows if row]
        self.rows = rows
        self.sizes = None
        self._layout_changed()

    def _set_sizes(self, sizes: Any) -> None:
        sizes = _sizes_ok(sizes, self.rows)
        if sizes is None:
            raise _Refused("Those sizes do not fit the arrangement.")
        self.sizes = sizes
        self._layout_changed()

    def _layout_changed(self) -> None:
        self._refresh_layout()
        self.owner._server.send(page_channel(self.bid), {"type": "layout_changed"})
        self._make_doc()
        self._saver.soon()

    def _refresh_layout(self) -> None:
        views = sorted(self.feeds, key=_view_number)
        self._layout = {
            "title": self.session.name,
            "theme": "dark",
            "sync": {"time": True, "crosshair": True},
            "stackUpright": True,
            "rows": [list(row) for row in self.rows],
            "views": [{"id": v, "title": self.feeds[v].title} for v in views],
            "replay": "server",
            "sizes": self.sizes,
        }
        self._views = frozenset(views)

    def _chart(self, vid: str, message: dict) -> None:
        feed = self.feeds.get(vid)
        if feed is None or not isinstance(message, dict):
            return
        kind = message.get("type")
        editor = message.get("_editor", True) is not False
        chart = feed.chart
        if kind == "replay_arm":
            return  # the chart's own replay is not this page's
        if kind == "strategy":  # the chart's «Strategy» switch
            if editor and self.walk is not None:
                feed.strategy_on = bool(message.get("on"))
                self._show_strategy(feed, self.session.clock, whole=True)
                self._send_switch(feed)
                self._changed()
            return
        if kind == "strategy_ticks":  # its menu (v1.4.0): which parts it shows
            ticks = message.get("ticks")
            if editor and self.walk is not None and isinstance(ticks, list):
                parts = self._parts()
                chosen = [p for p in parts if p in ticks]
                feed.strategy_on = bool(chosen)
                if chosen:
                    feed.strategy_ticks = None if len(chosen) == len(parts) else chosen
                self._show_strategy(feed, self.session.clock, whole=True)
                self._send_switch(feed)
                self._changed()
            return
        if kind == "positions":  # the chart's «POSITIONS» menu (v1.4.0)
            if editor and message.get("mode") in POSITIONS_MODES:
                feed.positions = message["mode"]
                self._put_positions(feed)
                self._send_positions_switch(feed)
                self._changed()
            return
        if kind == "set_timeframe":
            if not editor:
                return
            try:
                timeframe = _timeframe(message.get("tf") or "1m")
            except _Refused as refused:
                feed.view.send({"type": "timeframe_error", "message": str(refused)})
                return
            feed.timeframe = timeframe
            clock = self.session.clock
            feed.rebuild(self.candles, clock, self._forming(clock))
            self._show_strategy(feed, clock, whole=True, send=False)
            chart._send_init()
            self._send_markers(feed)
            self._layout_changed()
            self._state()
            return
        if kind == "compute_indicator":
            if editor:
                feed.add_spec(message.get("params") or {})
                self._changed()
            return
        if kind == "remove_indicator":
            if editor:
                chart._handle_browser_message(message)
                feed._sent.pop(str(message.get("name")), None)
                self._changed()
            return
        if kind in _DRAWING_MESSAGES:
            if editor:
                payload = message.get("drawing") if kind == "drawing_updated" else None
                did = payload.get("id") if isinstance(payload, dict) else message.get("id")
                if is_trade_line(did) and did in self._lines:
                    self._line_moved(feed, kind, did, message)
                elif did in feed.strategy_shown or did in feed.positions_shown:
                    self._strategy_drawing_edited(feed, kind, did)  # a picture: it goes back
                else:
                    self._drawing(feed, kind, message)
            return
        chart._handle_browser_message(message)

    def _drawing(self, feed: ChartFeed, kind: str, message: dict) -> None:
        """The viewer's drawing: kept, and shown on the chart's other pages."""
        chart = feed.chart
        payload = message.get("drawing") if kind == "drawing_updated" else None
        did = payload.get("id") if isinstance(payload, dict) else message.get("id")
        known = next((d for d in chart._drawings if d.id == did), None)
        if known is None:
            if kind == "drawing_updated" and _drawing_ok(payload):
                feed.add_drawing(payload)
                self._changed()
            return
        chart._handle_browser_message(message)
        if kind == "drawing_deleted":
            if all(d.id != did for d in chart._drawings):
                feed.view.send({"type": "remove_drawing", "id": did})
        else:
            feed.view.send({"type": "update_drawing", "drawing": known.to_dict()})
        self._changed()

    def _changed(self) -> None:
        self._make_doc()
        self._saver.soon()
        self._state()

    # ------------------------------------------------------------------
    # charts.json
    # ------------------------------------------------------------------

    def _read_charts(self) -> dict:
        path = self.session.path / CHARTS_FILE
        try:
            doc = read_json(path)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("manual backtest: %s is not readable (%s): one 1m chart", path, exc)
            return {}
        if not isinstance(doc, dict) or int(doc.get("format", 1)) > CHARTS_FORMAT:
            return {}
        charts = {}
        for vid, spec in (doc.get("charts") or {}).items():
            if _VIEW.match(str(vid)) and isinstance(spec, dict):
                if spec.get("timeframe") in TIMEFRAMES:
                    charts[str(vid)] = spec
        rows = doc.get("rows") if _rows_shape(doc.get("rows")) else []
        ticked = doc.get("ticked") if isinstance(doc.get("ticked"), list) else []
        return {
            "charts": charts,
            "rows": rows,
            "sizes": doc.get("sizes"),
            "next": doc.get("next"),
            "ticked": ticked,
        }

    def _make_doc(self) -> None:
        self._doc = {
            "format": CHARTS_FORMAT,
            "next": self.next_view,
            "rows": [list(row) for row in self.rows],
            "sizes": self.sizes,
            "charts": {vid: feed.snapshot() for vid, feed in self.feeds.items()},
            "ticked": sorted(self.ticked),
        }

    def _write_charts(self) -> None:
        doc = self._doc
        if doc is None:
            return
        session = self.session
        with session._lock:  # a rename moves the folder under it
            try:
                write_json(session.path / CHARTS_FILE, dict(doc, saved=int(time.time() * 1000)))
            except OSError as exc:
                log.warning("manual backtest: %s not written: %s", CHARTS_FILE, exc)

    # ------------------------------------------------------------------
    # What the page is sent
    # ------------------------------------------------------------------

    def _steps(self) -> list[str]:
        timeframes = sorted({f.timeframe for f in self.feeds.values()}, key=TIMEFRAME_MS.get)
        return [STEP_TICK, *timeframes]

    def _state(self) -> None:
        steps = self._steps()
        if self.step not in steps:
            self.step = steps[1] if len(steps) > 1 else STEP_TICK
        session = self.session
        self.owner._server.send(
            page_channel(self.bid),
            {
                "type": "replay",
                "clock": session.clock,
                "start": session.start_ms,
                "end": session.end_ms,
                "playing": self.playing,
                "speed": self.speed,
                "speeds": list(SPEEDS),
                "step": self.step,
                "steps": steps,
                "pause": self.pause_on,
                "status": self.status,
                "waiting": self.waiting is not None,
                "charts": {vid: feed.counts() for vid, feed in self.feeds.items()},
                "strategy": self._walk_state(),
                "whatif": self._whatif_state(),
                **self._account(),
            },
        )

    def _walk_state(self) -> dict | None:
        """The bar's word on the strategy: walking, ready or where it stopped; while it
        walks behind the replay, where it is (the charts show it as it stood there)."""
        walk = self.walk
        if walk is None:
            return None
        state = walk.status()
        if state["state"] == WALKING and walk.ready and self.session.clock > walk.walked_to:
            state = dict(state, text=f"walking — at {_minute(walk.walked_to + 1)}")
        return state

    def _whatif_state(self) -> dict | None:
        """The bar's selector: the scenarios, and the one the charts show."""
        worker = self.whatif
        if worker is None:
            return None
        store = worker.store
        shown = self._whatif_payload.get("id") if self._whatif_payload else None
        return {"options": store.options(), "shown": shown}

    def _account(self) -> dict[str, Any]:
        """The toolbox's Trade tab: the account, the positions and the orders at the
        last tick, and that tick's bid and ask (the ticket's market price)."""
        session = self.session
        quote = session.quote
        return {
            "account": {
                "balance": session.balance,
                "equity": session.equity,
                "margin": session.margin,
                "free_margin": session.free_margin,
            },
            "quote": None if quote is None else {"bid": quote[0], "ask": quote[1]},
            "positions": [position_row(p) for p in session.positions],
            "orders": [order_row(o, quote) for o in session.orders],
        }

    def _end_text(self) -> str:
        return (
            f"The end of the backtest ({_minute(self.session.end_ms)}): Extend it in the panel "
            "to go on."
        )

    def _what(self, closed: list, events: list[dict]) -> str:
        """What stopped the replay, in words."""
        kinds = self._kinds()
        parts = []
        for event in events:
            ticket = event["ticket"]
            name = kinds.get(ticket, "order")
            if event["event"] == "filled":
                parts.append(f"#{ticket} {name} filled at {self._price(event['price'])}")
            elif event["event"] == "cancelled":
                parts.append(f"#{ticket} {name} cancelled: {event['reason']}")
        for trade in closed:
            parts.append(
                f"#{trade.trade_id} closed {trade.size:.{self._lot_digits}f} at "
                f"{self._price(trade.exit_price)} "
                f"({reason_text(trade.close_reason, trade.rr_levels_hit)}), {trade.net_pnl:+,.2f}"
            )
        return "; ".join(parts)

    def _kinds(self) -> dict[int, str]:
        """Each ticket's order as words: «buy market», «buy limit», «sell stop»."""
        session = self.session
        with session._lock:
            places = [a for a in session._effective if a.get("action") == "place"]
        out = {}
        for action in places:
            order = action.get("order") or {}
            side, kind = order.get("side", ""), order.get("kind", "")
            out[int(action["ticket"])] = f"{side} {kind}"
        return out

    def _price(self, value: float) -> str:
        return f"{value:.{self.digits}f}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _whatif_groups(payload: dict | None) -> dict[int, dict]:
    """The scenario's trades, each as what draws it: ``{"closed": markers}`` (its
    slices together) or ``{"open": the open trade}``, by ticket."""
    if not payload:
        return {}
    groups: dict[int, dict] = {}
    for marker in payload.get("markers") or ():
        groups.setdefault(int(marker["trade_id"]), {"closed": []})["closed"].append(marker)
    for trade in payload.get("open") or ():
        groups[int(trade["ticket"])] = {"open": trade}
    return groups


def _draw_whatif(chart: Any, group: dict) -> None:
    """One trade of a scenario on *chart*: a closed one as a backtest's chart draws
    it (``draw_trade_group``), an open one as a box to the newest candle.  A trade
    without a stop draws its loss zone at its entry."""
    if "open" in group:
        trade = group["open"]
        entry = float(trade["price"])
        stop = trade.get("stop_loss")
        chart.add_position_box(
            open_time=int(trade["time"]) // 1000,
            close_time=None,
            entry_price=entry,
            stop_loss=entry if stop is None else float(stop),
            take_profit=trade.get("target"),
            direction="long" if trade["side"] == "buy" else "short",
            net_pnl=float(trade.get("profit") or 0.0),
            trade_id=int(trade["ticket"]),
            rr_ratio=float(trade.get("r") or 0.0),
            planned_tp=trade.get("first_target"),
        )
        return
    markers = []
    for marker in group["closed"]:
        marker = dict(marker)
        if marker.get("initial_stop_loss") is None:
            marker["initial_stop_loss"] = marker["entry_price"]
        history = marker.get("sl_history") or ()
        marker["sl_history"] = [state for state in history if state.get("sl") is not None]
        markers.append(marker)
    draw_trade_group(chart, markers)


class _Collect:
    """What drawing a trade puts on a chart, kept instead of drawn: a position box
    and ``draw_trade_group`` need only these two of a chart (the box is the chart's
    own method, its defaults included)."""

    def __init__(self) -> None:
        self.made: list = []

    def _add_drawing(self, drawing: Any) -> None:
        self.made.append(drawing)

    add_position_box = Chart.add_position_box


def _trade_drawings(
    prefix: str, tid: int, group: dict, label: str | None = None, title: str | None = None
) -> dict[str, dict]:
    """One trade's drawings as a chart's program drawings, by id ``<prefix>:<tid>:<n>``:
    a closed one (``{"closed": markers}``) as a backtest's chart draws it, an open one
    of the strategy's account (``{"account": position}``) as a box from its entry to
    the newest candle.  A picture: never dragged or deleted.  *label* goes before
    the box's own words; *title* shows on pointing at it with the right button."""
    made = _Collect()
    if "account" in group:
        body = group["account"]
        made.add_position_box(
            open_time=int(body["open_time"]) // 1000,
            close_time=None,
            entry_price=body["entry"],
            stop_loss=body["stop"],
            take_profit=body["target"],
            direction=body["direction"],
            net_pnl=0.0,
            trade_id=tid,
            planned_tp=body["planned"],
        )
    else:
        _draw_whatif(made, group)
    out: dict[str, dict] = {}
    for n, drawing in enumerate(made.made):
        d = dict(drawing.to_dict())
        d.update(
            id=f"{prefix}:{tid}:{n}", source="server", editable=False, deletable=False, locked=True
        )
        if title is not None:
            d["title"] = title
        if label is not None and d.get("type") == "position_box":
            d["label"] = f"{label} · {d['label']}" if d.get("label") else label
        out[d["id"]] = d
    return out


def _ticket_ok(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _strategy_drawing(sid: str, drawing: dict) -> dict:
    """A strategy's drawing as these charts show it: the program's, never the viewer's
    to change (Q7.2 a: the strategy is a picture)."""
    out = {k: v for k, v in drawing.items() if k not in ("key", "editable", "deletable")}
    out.update(id=sid, source="server", editable=False, deletable=False)
    if out.get("title") is not None and not isinstance(out["title"], str):
        out["title"] = str(out["title"])  # what the chart takes: never a refusal mid-replay
    return out


def _marker(feed: ChartFeed, marker: dict) -> dict:
    """A signal's marker on *feed*'s candles: at the candle of its timeframe that holds
    the signal's candle (Unix seconds)."""
    at = int(bucket_start(int(marker["time"]), feed.timeframe, feed._origin)) // 1000
    out = {k: v for k, v in marker.items() if k not in ("time", "closed")}
    out["time"] = at
    return out


def _answer(out: dict, request: Any) -> dict:
    """*out*, naming the request it answers when that request had an ``id`` (the
    ticket and the toolbox wait for their own answer)."""
    asked = request.get("id") if isinstance(request, dict) else None
    if isinstance(asked, (int, str)) and not isinstance(asked, bool):
        out["id"] = asked
    return out


def _view_number(vid: str) -> int:
    found = _VIEW.match(str(vid))
    return int(found.group(1)) if found else 0


def _timeframe(value: Any) -> str:
    try:
        timeframe = normalize_timeframe(str(value))
    except ValueError:
        timeframe = str(value)
    if timeframe not in TIMEFRAMES:
        raise _Refused(f"{value!r} is not a timeframe here: {' '.join(TIMEFRAMES)}.")
    return timeframe


def _rows_shape(rows: Any) -> bool:
    return isinstance(rows, list) and all(
        isinstance(row, list) and all(isinstance(v, str) for v in row) for row in rows
    )


def _sizes_ok(sizes: Any, rows: list[list[str]]) -> dict | None:
    """Sizes that fit *rows*: one positive number per row, and per chart."""
    if not isinstance(sizes, dict):
        return None
    flex_rows, cells = sizes.get("rows"), sizes.get("cells")
    if not isinstance(flex_rows, list) or len(flex_rows) != len(rows):
        return None
    if not isinstance(cells, dict):
        return None
    numbers = [*flex_rows, *cells.values()]
    if not all(_positive(n) for n in numbers):
        return None
    known = {v for row in rows for v in row}
    if not set(cells) <= known:
        return None
    return {"rows": [float(n) for n in flex_rows], "cells": {k: float(v) for k, v in cells.items()}}


def _positive(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0 < value < 1000
    )


def _drawing_ok(payload: Any) -> bool:
    """A drawing from a page that can be kept: a dict with an id and a type."""
    if not isinstance(payload, dict):
        return False
    did, kind = payload.get("id"), payload.get("type")
    return isinstance(did, str) and 0 < len(did) <= 100 and isinstance(kind, str) and bool(kind)


def _decimals(step: float) -> int:
    text = f"{step:.10f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


def _removed(positions: int, actions: int) -> str:
    def count(n: int, word: str) -> str:
        return f"no {word}" if n == 0 else f"{n} {word}{'' if n == 1 else 's'}"

    return f"{count(positions, 'position')} and {count(actions, 'action')} removed"


def _date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _minute(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _hms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%H:%M:%S")


def _words(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__
