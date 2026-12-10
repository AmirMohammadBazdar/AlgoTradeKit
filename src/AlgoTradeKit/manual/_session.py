"""
AlgoTradeKit.manual._session
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
``ManualSession`` (v1.4.0) — a manual backtest's account and its folder.

A session replays one symbol's ticks between two times through the library's
engine, ``simulate.SimulationStepper``, and is traded by hand: ``place``,
``modify``, ``close``, ``cancel``.  ``advance`` moves the replay forward,
``go_back`` returns to an earlier time and removes what was done after it, and
``extend`` moves the end later.

Everything is kept in the session's folder as it happens: the settings and
where the replay stands in ``session.json``, every action in ``journal.jsonl``.
Fills and closes are not kept.  Opening the folder makes them again from the
actions and the ticks, so the account is always what the ticks make of the
actions.  After each close a check line keeps its price and the balance, and a
backtest whose ticks have changed since says so when it opens: «trade #4 now
closes at 3906.10, was 3906.20».

Times are milliseconds as the venue stamps them — MetaTrader's in its trade
server's clock, an exchange's in UTC — as the candles and ticks are.  Money is
in the symbol's profit currency.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from ..broker import Broker, BrokerError, SymbolInfo
from ..data import TickData, ticks_between
from ..data._download import is_final, symbol_folder, venue_folder
from ..data._ticks import _day_path
from ..simulate import (
    ORDER_MARKET,
    OpenPosition,
    Order,
    OrderRefused,
    PendingOrder,
    SimulateConfig,
    SimulateReport,
    SimulationStepper,
    Size,
    Target,
    build_report,
)
from ..simulate._position_math import money_text
from ._journal import (
    FORMAT,
    JOURNAL_FILE,
    SESSION_FILE,
    Saver,
    append_line,
    level_json,
    level_of,
    read_json,
    read_lines,
    write_json,
)
from ._whatif import Inputs, Scenario, Trade, WhatIfStore, run_scenario

#: The two tick sources (``data.ticks_between``'s): the venue's, or made from 1m candles.
TICKS_VENUE = "venue"
TICKS_CANDLES = "candles"

_DAY = 86_400_000
_HOUR = 3_600_000
#: The order events a replay stops at (``SimulationStepper.order_events``): a fill,
#: and an order cancelled at its fill for want of margin.
_HALTS = ("filled", "cancelled")
_INFO_FIELDS = tuple(f.name for f in fields(SymbolInfo) if f.name != "raw")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class ManualSession:
    """
    A manual backtest (v1.4.0): one symbol's ticks between two times, an account
    traded by hand on them, and the folder that keeps it.

    Make one with :meth:`create`, open one with :meth:`load`.  Then::

        session.advance(t)                       # the replay to time t (ms)
        ticket = session.place(Order(side="buy", kind="market", size=Size("lots", 0.20),
                                     stop_loss=3897.31,
                                     targets=(Target(3901.31, 0.5), Target(3903.31)),
                                     stop_to_entry_after_tp1=True))
        session.modify(ticket, stop_loss=3898.50)
        session.close(ticket, lots=0.10)         # at the next tick
        session.go_back(t2)                      # undo what was done after t2
        session.report()                         # a SimulateReport of its trades

    The account is hedging, as MetaTrader's retail accounts are: every filled
    order is a position of its own, with its ticket (#1, #2, …).  Orders fill on
    ticks at the tick's own price — a buy at the ask, a sell at the bid — and a
    refusal raises ``simulate.OrderRefused`` with the reason in words.  A market
    order and a close fill at the next tick after the replay's time.

    Attributes
    ----------
    path : Path
        The session's folder.
    name : str
        The folder's name.
    clock : int
        Where the replay stands: every tick up to this time (ms) has been played.
    trades, orders, positions
        The closed trades (``ClosedTrade``: a partial close is a slice with its
        position's ``trade_id``), the pending orders (``PendingOrder``) and the
        open positions (``OpenPosition``).
    mismatches : list[str]
        What opening the folder found changed since the actions were taken.
    """

    def __init__(
        self,
        path: Path,
        settings: dict[str, Any],
        broker: Any,
        records: list[dict[str, Any]],
        *,
        cache_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.path = Path(path)
        self.name = self.path.name
        self._settings = settings
        self._broker = broker
        self._lock = threading.RLock()
        self._saver = Saver(self.save)
        self._journal_path = self.path / JOURNAL_FILE
        self._cache_dir = Path(cache_dir) if cache_dir is not None else self._settings_cache()
        self._days: dict[tuple[int, int, int], TickData] = {}
        self.mismatches: list[str] = []
        self._live = True
        self._remade: list[dict[str, Any]] = []
        self._ticked = False
        self._listeners: list[Callable[[], None]] = []
        # The replay's stop at an order's fill or a close (Part 6, _replay_to)
        self._halt = False
        self._halted_at: int | None = None
        # The what-if (Part 9): each trade's fill and its plan then, made again
        # with the account; whatif.json
        self._fills: dict[int, Trade] = {}
        self._whatif = WhatIfStore(self.path)

        # The journal: the actions in force, the checks in force, and where the
        # replay stood (journal_state).  The account is made again up to its last
        # action in any case.
        effective, checks, clock = journal_state(
            records, int(settings.get("journal_lines", 0)), int(settings["clock_ms"])
        )
        self._journal_count = len(records)
        self._effective = effective
        self._checks = checks
        self._remake(min(clock, self.end_ms))
        self._compare(checks)

    # ------------------------------------------------------------------
    # Making and opening
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        folder: str | os.PathLike[str],
        *,
        venue: Any,
        symbol: str,
        start_ms: int,
        end_ms: int,
        balance: float,
        spread: float,
        commission: float,
        leverage: float,
        ticks: str,
        symbol_info: SymbolInfo | dict[str, Any],
        venue_ask: bool = False,
        cache_dir: str | os.PathLike[str] | None = None,
    ) -> ManualSession:
        """
        Make a new backtest in *folder* (made; it must be new or empty) and open it.

        Parameters
        ----------
        venue
            The ``Broker`` its candles and ticks come from, or a venue name
            (``"metatrader"``, ``"binance-spot"``), from which one is made.
        symbol, start_ms, end_ms
            The symbol and the replay's range, both ends included (ms, as the
            venue stamps them).
        balance
            The initial balance, in the symbol's profit currency.
        spread
            The spread, in price: every tick's ask is its bid plus it — unless
            *venue_ask*, where the venue's ticks carry their own ask.
        commission
            MetaTrader: money per lot, the whole round turn, charged at the fill.
            An exchange: the rate of each fill's value (0.001 = 0.1 %).
        leverage
            The account's leverage: margin = lots × contract size × price ÷ it.
        ticks
            ``"venue"`` — the venue's own (MetaTrader's ticks, Binance spot's
            1-second candles; a day without them is made from 1m candles), or
            ``"candles"`` — made from 1m candles.
        symbol_info
            The venue's ``SymbolInfo``: digits, contract size, lot steps,
            currencies.
        venue_ask
            With the venue's ticks, use their own ask (MetaTrader's) instead of the
            bid plus *spread*.
        cache_dir
            Where candles and ticks are kept: ``_data/`` beside the folder by
            default, shared by every backtest there.
        """
        path = Path(folder)
        if path.exists() and any(path.iterdir()):
            raise FileExistsError(f"{path} is not empty: each backtest has a folder of its own.")
        start_ms, end_ms = int(start_ms), int(end_ms)
        if end_ms <= start_ms:
            raise ValueError(
                f"ManualSession: the end ({end_ms}) is not after the start ({start_ms})."
            )
        for name, value in (("balance", balance), ("leverage", leverage)):
            if not float(value) > 0:
                raise ValueError(f"ManualSession: {name} must be more than 0, got {value!r}.")
        for name, value in (("spread", spread), ("commission", commission)):
            if not float(value) >= 0:
                raise ValueError(f"ManualSession: {name} must be 0 or more, got {value!r}.")
        if ticks not in (TICKS_VENUE, TICKS_CANDLES):
            raise ValueError(f"ManualSession: ticks must be 'venue' or 'candles', got {ticks!r}.")
        info = _info_dict(symbol_info)
        broker = Broker(venue) if isinstance(venue, str) else venue
        name = str(getattr(broker, "name", "") or type(broker).__name__)
        path.mkdir(parents=True, exist_ok=True)
        cache = Path(cache_dir) if cache_dir is not None else path.parent / "_data"
        settings = {
            "format": FORMAT,
            "venue": name,
            "trade_server": str(getattr(broker, "trade_server", "") or ""),
            "market": str(getattr(broker, "market", "") or ""),
            "symbol": symbol,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "balance": float(balance),
            "currency": info["profit_currency"],
            "spread": float(spread),
            "venue_ask": bool(venue_ask),
            "commission": float(commission),
            "commission_type": "per_lot" if name == "metatrader" else "percentage",
            "leverage": float(leverage),
            "ticks": ticks,
            "symbol_info": info,
            "cache_dir": _relative(cache, path),
            "clock_ms": start_ms - 1,
            "journal_lines": 0,
            "created": _now_ms(),
            "saved": _now_ms(),
        }
        write_json(path / SESSION_FILE, settings)
        (path / JOURNAL_FILE).touch()
        return cls(path, settings, broker, [], cache_dir=cache)

    @classmethod
    def load(
        cls,
        path: str | os.PathLike[str],
        *,
        broker: Any = None,
        cache_dir: str | os.PathLike[str] | None = None,
    ) -> ManualSession:
        """
        Open the backtest in *path*: its settings, then its account made again
        from its journal and its ticks, up to where the replay stood.

        Without *broker* its candles and ticks come from the disk cache only: a
        month or a day the cache does not hold is named in a ``BrokerError``
        (open it with its broker then).  A ``session.json.tmp`` left by a killed
        program is never read; a journal line cut short by one is left out and
        named in ``mismatches``.
        """
        path = Path(path)
        settings = read_json(path / SESSION_FILE)
        if int(settings.get("format", 1)) > FORMAT:
            raise ValueError(f"{path} was written by a later AlgoTradeKit: update it to open it.")
        records, broken = read_lines(path / JOURNAL_FILE)
        if broker is None:
            broker = _CacheOnly(settings, cache_dir)
        session = cls(path, settings, broker, records, cache_dir=cache_dir)
        if broken is not None:
            text = f"the journal's last line was cut short and is left out: {broken[:60]!r}"
            session.mismatches.insert(0, text)
            print(f"[{session.name}] {text}")
        return session

    # ------------------------------------------------------------------
    # What it holds
    # ------------------------------------------------------------------

    @property
    def symbol(self) -> str:
        return self._settings["symbol"]

    @property
    def start_ms(self) -> int:
        return int(self._settings["start_ms"])

    @property
    def end_ms(self) -> int:
        return int(self._settings["end_ms"])

    @property
    def settings(self) -> dict[str, Any]:
        """A copy of ``session.json``'s settings."""
        with self._lock:
            return dict(self._settings)

    @property
    def clock(self) -> int:
        return self._clock

    @property
    def trades(self) -> list:
        with self._lock:
            return list(self._stepper.closed_trades)

    @property
    def orders(self) -> list[PendingOrder]:
        with self._lock:
            return self._stepper.orders

    @property
    def positions(self) -> list[OpenPosition]:
        with self._lock:
            return self._stepper.positions

    @property
    def balance(self) -> float:
        return self._stepper.balance

    @property
    def equity(self) -> float:
        return self._stepper.equity

    @property
    def margin(self) -> float:
        return self._stepper.margin

    @property
    def free_margin(self) -> float:
        return self._stepper.free_margin

    def what_if(self, scenario: str | Scenario) -> SimulateReport:
        """
        The backtest's trades under another way of managing them (v1.4.0, the
        what-if): *scenario* is a ``Scenario``, or the name of one — a ready-made
        one («All at TP1», «All at TP2», «Half at TP1, stop to entry, rest at
        TP2») or one kept on the report page.  «As traded» is the backtest itself:
        :meth:`report`.

        Every trade keeps its fill — its time, side, price and lots — and its plan
        as it filled, or as edited on the report page; the scenario's exits and
        stop rules manage it, through the engine, on the backtest's ticks, up to
        the replay's time.  The ``SimulateReport`` holds the scenario's closed
        trades (a partial close is a slice with its trade's ``trade_id``), the
        trades still open (``open_at_end``) and the balance after each close and
        once an hour.
        """
        found = self._whatif.find(scenario)
        if found is None:
            return self.report()
        return run_scenario(self._what_if_inputs(), found, self._whatif)

    @property
    def scenarios(self) -> list[str]:
        """The what-if's scenarios by name: «As traded», the three other ready-made
        ones, then those kept on the report page (``whatif.json``)."""
        return [name for _sid, name in self._whatif.options()]

    def report(self) -> SimulateReport:
        """
        A ``SimulateReport`` of the backtest up to the replay's time: its closed
        trades (a partial close is a slice with its position's ``trade_id``), the
        positions still open, and the balance after each trade and once an hour
        of replay time.
        """
        with self._lock:
            history = list(self._history)
            stepper = self._stepper
            if self._clock > history[-1]["timestamp"]:
                history.append(
                    {"timestamp": self._clock, "wallet": stepper.wallet, "equity": stepper.equity}
                )
            return build_report(
                list(stepper.closed_trades), list(stepper.open_positions), history, self._config
            )

    # ------------------------------------------------------------------
    # The replay
    # ------------------------------------------------------------------

    def advance(self, to_ms: int) -> list:
        """
        Play every tick up to *to_ms* (no further than the end): orders fill,
        stops and targets close.  Returns the trades closed on the way.
        """
        with self._lock:
            to = min(int(to_ms), self.end_ms)
            if to <= self._clock:
                return []
            closed = self._feed(self._clock, to)
            self._clock = to
            self._saver.soon()
            return closed

    def go_back(self, to_ms: int) -> dict[str, int]:
        """
        Return the replay to *to_ms* and remove everything done after it: the
        actions taken after it, and so the positions they made (Q3.2 b).  Returns
        what was removed: ``{"to", "actions", "positions"}`` — ``positions`` the
        tickets filled after *to_ms*.
        """
        with self._lock:
            to, actions, positions = self._back_counts(to_ms)
            if to >= self._clock:
                raise ValueError(
                    f"go_back: {_stamp(to)} is not before the replay's time {_stamp(self._clock)}."
                )
            self._write({"action": "back", "at": self._clock, "to": to})
            self._effective = [a for a in self._effective if a["at"] <= to]
            self._checks = [c for c in self._checks if c["at"] <= to]
            self._remake(to)
            self.save()
            self._tell()
            return {"to": to, "actions": actions, "positions": positions}

    def extend(self, end_ms: int) -> None:
        """Move the end later; the start and everything done stay."""
        with self._lock:
            end = int(end_ms)
            if end <= self.end_ms:
                raise ValueError(
                    f"extend: {_stamp(end)} is not after the end {_stamp(self.end_ms)}: "
                    "the end can only move later."
                )
            self._settings["end_ms"] = end
            self._days.clear()
            self.save()

    # ------------------------------------------------------------------
    # Trading by hand
    # ------------------------------------------------------------------

    def place(self, order: Order) -> int:
        """Place *order* at the replay's time; its ticket (#1, #2, …)."""
        with self._lock:
            self._ready()
            ticket = self._stepper.place(order, self._clock)
            lots = next(o.lots for o in self._stepper.orders if o.ticket == ticket)
            self._write(
                {
                    "action": "place",
                    "at": self._clock,
                    "ticket": ticket,
                    "lots": lots,
                    "order": _order_dict(order),
                }
            )
            return ticket

    def modify(self, ticket: int, **changes: Any) -> None:
        """
        Change a pending order (``price``, ``stop_loss``, ``targets``,
        ``stop_to_entry_after_tp1``, ``stop_to_tp1_after_tp2``, ``expiry``) or an
        open position (its stop, the targets it has not reached, its rules).
        """
        with self._lock:
            self._ready()
            unknown = set(changes) - set(_CHANGES)
            if unknown:
                raise TypeError(f"modify() takes {', '.join(_CHANGES)}; not {', '.join(unknown)}.")
            self._stepper.modify(ticket, at_ms=self._clock, **_changes_in(changes))
            self._write(
                {
                    "action": "modify",
                    "at": self._clock,
                    "ticket": ticket,
                    "changes": _changes_out(changes),
                }
            )

    def close(self, ticket: int, lots: float | None = None) -> None:
        """Close a position, all of it or *lots* of it, at the next tick."""
        with self._lock:
            self._ready()
            open_lots = next((p.lots for p in self._stepper.positions if p.ticket == ticket), None)
            self._stepper.close(ticket, lots)
            if lots is None or (open_lots is not None and float(lots) >= open_lots - 1e-9):
                self._write({"action": "close", "at": self._clock, "ticket": ticket})
            else:
                self._write(
                    {
                        "action": "close_part",
                        "at": self._clock,
                        "ticket": ticket,
                        "lots": float(lots),
                    }
                )

    def cancel(self, ticket: int) -> None:
        """Cancel a pending order."""
        with self._lock:
            self._ready()
            self._stepper.cancel(ticket)
            self._write({"action": "cancel", "at": self._clock, "ticket": ticket})

    def preview(self, order: Order) -> dict:
        """What :meth:`place` would make of *order* now, without placing it or
        writing anything: ``SimulationStepper.preview``'s numbers (v1.4.0 Part 7)."""
        with self._lock:
            self._ready()
            return self._stepper.preview(order, self._clock)

    @property
    def quote(self) -> tuple[float, float] | None:
        """The last tick's ``(bid, ask)``, or ``None`` before the first."""
        with self._lock:
            return self._stepper.last_quote

    # ------------------------------------------------------------------
    # For the replay (``_replay``, v1.4.0 Part 6)
    # ------------------------------------------------------------------

    def _replay_to(self, to_ms: int, *, stop: bool = False) -> tuple[list, list[dict], bool]:
        """
        Play every tick up to *to_ms*, as :meth:`advance` does.  With *stop*, stop
        at the first tick that fills an order, closes a position (all or part) or
        cancels an order at its fill: the replay then stands at that tick.
        Returns the trades closed, the order events (``SimulationStepper.
        order_events``) and whether it stopped before *to_ms*.
        """
        with self._lock:
            to = min(int(to_ms), self.end_ms)
            if to <= self._clock:
                return [], [], False
            seen = len(self._stepper.order_events)
            self._halt, self._halted_at = stop, None
            try:
                closed = self._feed(self._clock, to)
            finally:
                self._halt = False
            halted, self._halted_at = self._halted_at, None
            self._clock = halted if halted is not None else to
            self._saver.soon()
            return closed, list(self._stepper.order_events[seen:]), halted is not None

    def _back_counts(self, to_ms: int) -> tuple[int, int, int]:
        """Going back to *to_ms*: the time it goes to, and the actions and the
        positions it would remove (the actions taken after it, the tickets filled
        after it)."""
        with self._lock:
            to = max(int(to_ms), self.start_ms - 1)
            actions = sum(1 for a in self._effective if a["at"] > to)
            tickets = {t.trade_id for t in self._stepper.closed_trades if t.open_time > to}
            tickets |= {p.trade_id for p in self._stepper.open_positions if p.open_time > to}
            return to, actions, len(tickets)

    def _ticks_ready(self, day: int) -> bool:
        """Whether *day* (its midnight, ms) plays without a download: ticks made
        from candles, a day already read, a day kept in the cache — or one that is
        not over yet, which is read for the hours the replay reaches."""
        with self._lock:
            settings = self._settings
            if settings["ticks"] != TICKS_VENUE:
                return True
            if any(key[0] == day for key in self._days):
                return True
            if not is_final(day + _DAY - 1):
                return True
            broker = self._broker
            folder = (
                self._cache_dir
                / venue_folder(broker)
                / symbol_folder(broker, settings["symbol"])
                / "ticks"
            )
            return _day_path(folder, day).exists()

    def _forming(self, minute: int, upto: int) -> tuple[float, float, float, float, int] | None:
        """The bids played from *minute* to *upto* (both ms, one 1m candle's
        span): its open, high, low, close and tick count, or ``None`` before its
        first tick."""
        with self._lock:
            lo, hi = max(int(minute), self.start_ms), min(int(upto), self.end_ms)
            if hi < lo:
                return None
            day = lo // _DAY * _DAY
            ticks = self._ticks_of(day, max(day, self.start_ms), min(day + _DAY - 1, self.end_ms))
            a = int(np.searchsorted(ticks.time, lo, side="left"))
            b = int(np.searchsorted(ticks.time, hi, side="right"))
            if a >= b:
                return None
            bids = ticks.bid[a:b]
            return float(bids[0]), float(bids.max()), float(bids.min()), float(bids[-1]), b - a

    def _next_tick(self, after: int) -> int | None:
        """The time of the first tick after *after* (ms), up to the end; ``None``
        when there is none."""
        with self._lock:
            start, end = self.start_ms, self.end_ms
            day = (max(int(after), start - 1) + 1) // _DAY * _DAY
            while day <= end:
                d_lo, d_hi = max(day, start), min(day + _DAY - 1, end)
                if d_lo <= d_hi:
                    ticks = self._ticks_of(day, d_lo, d_hi)
                    i = int(np.searchsorted(ticks.time, after, side="right"))
                    if i < len(ticks.time):
                        return int(ticks.time[i])
                day += _DAY
            return None

    # ------------------------------------------------------------------
    # Saving
    # ------------------------------------------------------------------

    def save(self) -> None:
        """Write ``session.json`` now (it is written by itself at most 2 s after a change)."""
        with self._lock:
            self._saver.cancel()
            self._settings["clock_ms"] = self._clock
            self._settings["journal_lines"] = self._journal_count
            self._settings["saved"] = _now_ms()
            write_json(self.path / SESSION_FILE, self._settings)

    def __enter__(self) -> ManualSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.save()

    def __repr__(self) -> str:
        return (
            f"<ManualSession {self.name!r} {self.symbol} at {_stamp(self._clock)}: "
            f"{len(self._stepper.closed_trades)} closes, {len(self._stepper.open_positions)} open>"
        )

    # ------------------------------------------------------------------
    # For the manual backtest's server (``ManualBacktest``)
    # ------------------------------------------------------------------

    def _listen(self, callback: Callable[[], None]) -> None:
        """Call *callback()* after the replay closes a trade and after a go-back: the
        server keeps the report current by it.  It is called under the session's
        lock, so it only takes note."""
        self._listeners.append(callback)

    def _tell(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:  # a page's helper never stops the replay
                pass

    def _move(self, path: str | os.PathLike[str]) -> None:
        """The folder was renamed to *path* (the panel's Rename, under this session's
        lock): the files are written there from now on."""
        with self._lock:
            self.path = Path(path)
            self.name = self.path.name
            self._journal_path = self.path / JOURNAL_FILE
            self._config.config_id = self.name
            self._whatif.folder = self.path

    def _what_if_trades(self) -> tuple[Trade, ...]:
        """The trades filled by the replay's time, as they filled (Part 9)."""
        with self._lock:
            clock = self._clock
            filled = [t for t in self._fills.values() if t.time <= clock]
            return tuple(sorted(filled, key=lambda t: (t.time, t.ticket)))

    def _what_if_inputs(self) -> Inputs:
        """What the what-if reads of the backtest, where the replay stands (Part 9):
        its trades as they filled, its closes by hand in force, its own report and
        positions («As traded»), and what reads its ticks."""
        with self._lock:
            clock = self._clock
            closes = tuple(
                (
                    int(a["at"]),
                    int(a["ticket"]),
                    None if a["action"] == "close" else float(a["lots"]),
                )
                for a in self._effective
                if a["action"] in ("close", "close_part") and int(a["at"]) <= clock
            )
            return Inputs(
                clock=clock,
                start=self.start_ms,
                end=self.end_ms,
                name=self.name,
                settings=dict(self._settings),
                config=self._config,
                trades=self._what_if_trades(),
                closes=closes,
                report=self.report(),
                positions=self._stepper.positions,
                broker=self._broker,
                cache_dir=self._cache_dir,
            )

    def _update_settings(self, **values: Any) -> None:
        """Keep more settings in ``session.json`` (the panel's: ``id``,
        ``history_days``, ``default_size``, ``strategy_on_charts``, ``opened``), and
        write it now."""
        with self._lock:
            self._settings.update(values)
            self.save()

    # ------------------------------------------------------------------
    # Inside
    # ------------------------------------------------------------------

    def _settings_cache(self) -> Path:
        cache = Path(self._settings.get("cache_dir") or "../_data")
        return cache if cache.is_absolute() else (self.path / cache).resolve()

    def _new_stepper(self) -> SimulationStepper:
        settings = self._settings
        info = settings["symbol_info"]
        self._config = SimulateConfig(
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
            primary_timeframe="1m",
            config_id=self.name,
        )
        stepper = SimulationStepper(self._config, initial_trade_id=1, record_balance_history=False)
        stepper.currency = settings.get("currency") or None
        stepper.digits = int(info["digits"])
        return stepper

    def _remake(self, until: int) -> None:
        """Make the account again from the actions in force, up to *until*."""
        self._stepper = self._new_stepper()
        self._fills = {}
        self._ticked = False
        start = self.start_ms
        balance = float(self._settings["balance"])
        self._history = [{"timestamp": start, "wallet": balance, "equity": balance}]
        self._next_hour = (start // _HOUR + 1) * _HOUR
        self._remade = []
        self._live = False
        clock = start - 1
        try:
            for action in self._effective:
                at = int(action["at"])
                if at > clock:
                    self._feed(clock, at)
                    clock = at
                self._apply(action)
            if until > clock:
                self._feed(clock, until)
                clock = until
        finally:
            self._live = True
        self._clock = clock

    def _apply(self, action: dict[str, Any]) -> None:
        """One journal action, again (opening the folder, going back)."""
        stepper = self._stepper
        kind = action["action"]
        ticket = int(action["ticket"])
        at = int(action["at"])
        try:
            if kind == "place":
                stepper.trade_id_seq = ticket
                order = _order_from(action["order"], float(action["lots"]))
                try:
                    stepper.place(order, at)
                finally:
                    stepper.trade_id_seq = ticket + 1
            elif kind == "modify":
                stepper.modify(ticket, at_ms=at, **_changes_in(action["changes"]))
            elif kind == "close":
                stepper.close(ticket)
            elif kind == "close_part":
                stepper.close(ticket, float(action["lots"]))
            elif kind == "cancel":
                stepper.cancel(ticket)
        except OrderRefused as exc:
            what = {"place": "placing", "modify": "the change of", "cancel": "cancelling"}.get(
                kind, "closing"
            )
            text = f"{what} #{ticket} at {_stamp(at)} is refused now: {exc}"
            self.mismatches.append(text)
            print(f"[{self.name}] {text}")

    def _ready(self) -> None:
        if not self._ticked:
            raise OrderRefused("No price yet: the replay has not reached its first tick.")
        if self._clock >= self.end_ms:
            raise OrderRefused("The replay is at its end: extend it to trade on.")

    def _write(self, record: dict[str, Any]) -> None:
        record = dict(record, wall=_now_ms())
        append_line(self._journal_path, record)
        self._journal_count += 1
        if "action" in record:
            if record["action"] != "back":
                self._effective.append(record)
        self._saver.soon()

    # -- the ticks ---------------------------------------------------------

    def _ticks_of(self, day: int, lo: int, hi: int) -> TickData:
        key = (day, lo, hi)
        ticks = self._days.get(key)
        if ticks is None:
            settings = self._settings
            ticks = ticks_between(
                self._broker,
                settings["symbol"],
                lo,
                hi,
                source=settings["ticks"],
                spread=settings["spread"],
                venue_ask=settings["venue_ask"],
                cache_dir=self._cache_dir,
            )
            if len(self._days) >= 2:
                self._days.pop(next(iter(self._days)))
            self._days[key] = ticks
        return ticks

    def _feed(self, lo: int, hi: int) -> list:
        """Play the ticks after *lo* up to *hi*, a day at a time.  Once nothing is
        open or pending, no tick can change the account: only the last one is
        played (it sets the price an order is placed at), and the days between
        are not read at all."""
        closed: list = []
        start, end = self.start_ms, self.end_ms
        day = (lo + 1) // _DAY * _DAY
        while day <= hi:
            if not self._stepper.open_positions and not self._stepper.orders:
                self._last_tick(lo, hi, day)
                break
            d_lo, d_hi = max(day, start), min(day + _DAY - 1, end)
            if d_lo <= d_hi:
                ticks = self._ticks_of(day, d_lo, d_hi)
                a = int(np.searchsorted(ticks.time, lo, side="right"))
                b = int(np.searchsorted(ticks.time, hi, side="right"))
                if a < b:
                    closed.extend(self._play(ticks, a, b))
                    if self._halted_at is not None:
                        break
            day += _DAY
        self._hours(self._halted_at if self._halted_at is not None else hi)
        return closed

    def _last_tick(self, lo: int, hi: int, first_day: int) -> None:
        """Play the last tick after *lo* up to *hi*, looking from *hi*'s day back
        to *first_day*."""
        start, end = self.start_ms, self.end_ms
        day = hi // _DAY * _DAY
        while day >= first_day:
            d_lo, d_hi = max(day, start), min(day + _DAY - 1, end)
            if d_lo <= d_hi:
                ticks = self._ticks_of(day, d_lo, d_hi)
                a = int(np.searchsorted(ticks.time, lo, side="right"))
                b = int(np.searchsorted(ticks.time, hi, side="right"))
                if a < b:
                    self._play(ticks, b - 1, b)
                    return
            day -= _DAY

    def _play(self, ticks: TickData, a: int, b: int) -> list:
        """Step ticks ``[a, b)``.  While nothing is open or pending only the last
        one is stepped: it sets the price an order is placed at."""
        stepper = self._stepper
        times, bids, asks = ticks.time, ticks.bid, ticks.ask
        closed: list = []
        i = a
        while i < b:
            if not stepper.open_positions and not stepper.orders:
                i = b - 1
            t = int(times[i])
            if t >= self._next_hour:
                self._hours(t - 1)
            seen = len(stepper.order_events)
            done = stepper.step({"timestamp": t, "bid": float(bids[i]), "ask": float(asks[i])})
            self._ticked = True
            if len(stepper.order_events) > seen:
                self._note_fills(stepper.order_events[seen:])
            if done:
                closed.extend(done)
                self._closed(done, t)
            if self._halt and (
                done or any(e["event"] in _HALTS for e in stepper.order_events[seen:])
            ):
                self._halted_at = t  # the replay stands at this tick
                break
            i += 1
        return closed

    def _note_fills(self, events: list[dict]) -> None:
        """The orders that filled on the tick just played: each trade's fill and its
        plan then, for the what-if (Part 9)."""
        stepper = self._stepper
        for event in events:
            if event["event"] != "filled":
                continue
            ticket = int(event["ticket"])
            pos = next((p for p in stepper.open_positions if p.trade_id == ticket), None)
            hand = pos.hand if pos is not None else None
            if hand is None:
                continue
            self._fills[ticket] = Trade(
                ticket=ticket,
                time=int(event["time"]),
                side="buy" if pos.direction == "long" else "sell",
                price=float(event["price"]),
                lots=float(event["lots"]),
                kind=hand.kind,
                stop_loss=pos.stop_loss,
                targets=tuple(t.price for t in hand.targets),
                shares=tuple(t.share for t in hand.targets),
                rules=(hand.stop_to_entry_after_tp1, hand.stop_to_tp1_after_tp2),
                comment=hand.comment,
            )

    def _hours(self, upto: int) -> None:
        """The balance once an hour of replay time, up to *upto*."""
        stepper = self._stepper
        while self._next_hour <= upto:
            self._history.append(
                {"timestamp": self._next_hour, "wallet": stepper.wallet, "equity": stepper.equity}
            )
            self._next_hour += _HOUR

    def _closed(self, trades: list, t: int) -> None:
        """After a tick that closed trades: the balance, and a check line each."""
        stepper = self._stepper
        balance = stepper.balance
        self._history.append({"timestamp": t, "wallet": stepper.wallet, "equity": stepper.equity})
        for trade in trades:
            check = {
                "ticket": trade.trade_id,
                "at": trade.close_time,
                "price": trade.exit_price,
                "lots": trade.size,
                "reason": trade.close_reason,
                "balance": balance,
            }
            if self._live:
                self._checks.append(check)
                self._write({"check": check})
            else:
                self._remade.append(check)
        if self._live:
            self._tell()

    def _compare(self, checks: list[dict[str, Any]]) -> None:
        """Opening the folder: the closes made again against the check lines."""
        clock = self._clock
        digits = int(self._settings["symbol_info"]["digits"])
        currency = self._settings.get("currency")
        was = _by_ticket([c for c in checks if c["at"] <= clock])
        now = _by_ticket(self._remade)
        found = []
        for ticket in sorted(set(was) | set(now)):
            old, new = was.get(ticket, []), now.get(ticket, [])
            for k in range(max(len(old), len(new))):
                o = old[k] if k < len(old) else None
                n = new[k] if k < len(new) else None
                text = _difference(ticket, o, n, digits, currency)
                if text:
                    found.append(text)
        if found:
            for text in found:
                self.mismatches.append(text)
                print(f"[{self.name}] {text}")
            # Kept, so the next opening compares with what the ticks make now
            self._checks = list(self._remade)
            self._write({"checks": self._remade})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def journal_state(
    records: list[dict[str, Any]], known: int, clock: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """
    A journal read in order: the actions in force, the check lines in force, and
    where the replay stood — *clock*, ``session.json``'s, unless the journal went
    on after its first *known* lines: a close shows the replay got that far, a
    go-back where it went.
    """
    effective: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for number, record in enumerate(records):
        later = number >= known
        if "check" in record:
            checks.append(record["check"])
            if later:
                clock = max(clock, int(record["check"]["at"]))
        elif "checks" in record:
            checks = list(record["checks"])
        elif record.get("action") == "back":
            to = int(record["to"])
            effective = [a for a in effective if a["at"] <= to]
            checks = [c for c in checks if c["at"] <= to]
            if later:
                clock = to
        else:
            effective.append(record)
    return effective, checks, clock


_CHANGES = (
    "price",
    "stop_loss",
    "targets",
    "stop_to_entry_after_tp1",
    "stop_to_tp1_after_tp2",
    "expiry",
)


def _info_dict(info: SymbolInfo | dict[str, Any]) -> dict[str, Any]:
    raw = asdict(info) if isinstance(info, SymbolInfo) else dict(info)
    missing = [name for name in _INFO_FIELDS if name not in raw]
    if missing:
        raise ValueError(f"ManualSession: symbol_info lacks {', '.join(missing)}.")
    return {name: raw[name] for name in _INFO_FIELDS}


def _relative(target: Path, folder: Path) -> str:
    try:
        return os.path.relpath(Path(target).resolve(), Path(folder).resolve())
    except ValueError:  # another drive (Windows)
        return str(Path(target).resolve())


def _order_dict(order: Order) -> dict[str, Any]:
    return {
        "side": order.side,
        "kind": order.kind,
        "price": order.price,
        "size": [order.size.mode, order.size.value],
        "stop_loss": level_json(order.stop_loss),
        "targets": [[level_json(t.price), t.share] for t in order.targets],
        "stop_to_entry_after_tp1": order.stop_to_entry_after_tp1,
        "stop_to_tp1_after_tp2": order.stop_to_tp1_after_tp2,
        "expiry": order.expiry,
        "comment": order.comment,
    }


def _order_from(data: dict[str, Any], lots: float) -> Order:
    """The journal's order, placed again in the lots it was placed in."""
    return Order(
        side=data["side"],
        kind=data["kind"],
        price=data["price"] if data["kind"] != ORDER_MARKET else None,
        size=Size("lots", lots),
        stop_loss=level_of(data["stop_loss"]),
        targets=tuple(Target(level_of(price), share) for price, share in data["targets"]),
        stop_to_entry_after_tp1=data["stop_to_entry_after_tp1"],
        stop_to_tp1_after_tp2=data["stop_to_tp1_after_tp2"],
        expiry=data["expiry"],
        comment=data["comment"],
    )


def _changes_out(changes: dict[str, Any]) -> dict[str, Any]:
    out = dict(changes)
    if "stop_loss" in out:
        out["stop_loss"] = level_json(out["stop_loss"])
    if "targets" in out:
        out["targets"] = [[level_json(t.price), t.share] for t in (out["targets"] or ())]
    return out


def _changes_in(changes: dict[str, Any]) -> dict[str, Any]:
    out = dict(changes)
    if "stop_loss" in out:
        out["stop_loss"] = level_of(out["stop_loss"])
    if "targets" in out and out["targets"] is not None:
        out["targets"] = tuple(
            t if isinstance(t, Target) else Target(level_of(t[0]), t[1]) for t in out["targets"]
        )
    return out


def _by_ticket(checks: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for check in checks:
        out.setdefault(int(check["ticket"]), []).append(check)
    return out


def _difference(
    ticket: int,
    was: dict[str, Any] | None,
    now: dict[str, Any] | None,
    digits: int,
    currency: str | None,
) -> str | None:
    """A check line against the close made again, in words; ``None`` when equal."""

    def price(value: float) -> str:
        return f"{value:.{digits}f}"

    if now is None:
        return f"trade #{ticket} no longer closes (it closed at {price(was['price'])})"
    if was is None:
        return f"trade #{ticket} now closes at {price(now['price'])} (it did not before)"
    if abs(now["price"] - was["price"]) > 1e-9:
        return f"trade #{ticket} now closes at {price(now['price'])}, was {price(was['price'])}"
    if now["at"] != was["at"]:
        return f"trade #{ticket} now closes at {_stamp(now['at'])}, was {_stamp(was['at'])}"
    if abs(now["lots"] - was["lots"]) > 1e-9:
        return f"trade #{ticket} now closes {now['lots']:g} lots there, was {was['lots']:g}"
    if abs(now["balance"] - was["balance"]) > 0.005:
        return (
            f"after trade #{ticket} the balance is {money_text(now['balance'], currency)}, "
            f"was {money_text(was['balance'], currency)}"
        )
    return None


class _CacheOnly:
    """
    A broker that reads the disk cache only (``ManualSession.load`` without one):
    the venue's name, its trade server and the symbol's specification come from
    ``session.json``; asking the venue for anything raises a ``BrokerError``
    that names what is missing.
    """

    def __init__(self, settings: dict[str, Any], cache_dir: Any) -> None:
        self.name = settings["venue"]
        self.trade_server = settings.get("trade_server") or ""
        self.market = settings.get("market") or ""
        self._info = SymbolInfo(**settings["symbol_info"])
        self._where = cache_dir or settings.get("cache_dir") or "_data"

    def symbol_info(self, symbol: str) -> SymbolInfo:
        return self._info

    def _missing(self, what: str, start_ms: int) -> BrokerError:
        return BrokerError(
            f"{self._info.symbol} {what} from {_stamp(start_ms)} are not in the cache "
            f"({self._where}): open the backtest with its broker, "
            "ManualSession.load(path, broker=…)."
        )

    def fetch_candles(self, symbol: str, timeframe: str, start_ms: int, end_ms: int):
        raise self._missing("candles", start_ms)

    def fetch_ticks(self, symbol: str, start_ms: int, end_ms: int):
        raise self._missing("ticks", start_ms)

    def _second_candles(self, symbol: str, start_ms: int, end_ms: int):
        raise self._missing("1-second candles", start_ms)
