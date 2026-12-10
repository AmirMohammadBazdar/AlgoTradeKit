"""
AlgoTradeKit.manual._whatif
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
A manual backtest's what-if (v1.4.0): the same trades, managed other ways.

Every trade keeps its entry — the tick it filled on, its side, its price and its
lots — and its plan as it filled, or as edited in the what-if.  A scenario gives
its exits — at the trade's own TP1–TP3, or a number of R from its fill — with the
share of the lots each closes, and what the stop does after each.  The trades run
again through the library's engine, ``SimulationStepper`` (``enter`` opens each
where it filled, whatever the margin), on the backtest's own ticks, only while
one of them is open, up to where the replay stands: nothing past it, as no page
shows anything past it.

Four scenarios are always there: «As traded» — the backtest itself, the record
the others are measured against, never edited (Q9.1 a) — «All at TP1», «All at
TP2» and «Half at TP1, stop to entry, rest at TP2».  ``Scenario`` and ``Exit``
describe one's own.  ``whatif.json``, beside ``session.json``, keeps them, the
ready-made ones' «Keep my hand closes», the plans edited, and what the charts
show.

A trade is a position, all its slices together (Q9.3 a): the results count
trades, not slices — Q6.1's trade is one trade of +1.5R.
"""

from __future__ import annotations

import logging
import math
import numbers
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from ..broker import SymbolInfo
from ..data import TickData, ticks_between
from ..simulate import (
    SIDE_BUY,
    STOP_TO_ENTRY,
    STOP_TO_PREVIOUS,
    OpenPosition,
    OrderRefused,
    SimulateConfig,
    SimulateReport,
    SimulationStepper,
    Target,
    build_report,
)
from ..simulate._position_math import SIZE_EPSILON, check_stop_and_targets, price_text
from ._journal import read_json, write_json

log = logging.getLogger("algotradekit.manual.whatif")

WHATIF_FILE = "whatif.json"
#: The layout of ``whatif.json``; a later one raises its number.
WHATIF_FORMAT = 1

#: The ready-made scenarios' ids and names, in the order the page lists them.
TRADED, ALL_TP1, ALL_TP2, HALF = "traded", "tp1", "tp2", "half"
AS_TRADED = "As traded"
#: A scenario's name: at most this many characters.
NAME_MAX = 40
#: Scenarios of one's own, at most.
OWN_MAX = 8
#: An exit «x R»: x from … to ….
R_MIN, R_MAX = 0.1, 20.0
EXIT_TARGETS = ("tp1", "tp2", "tp3")
#: The progress line follows at most this often (seconds).
PROGRESS_EVERY_S = 0.5
#: What a page without the key is told when it asks for a change.
LOOK_ONLY = "This page only looks: open it with its key."

_HOUR = 3_600_000
_DAY = 86_400_000
_STOPS = (None, STOP_TO_ENTRY, STOP_TO_PREVIOUS)


# ---------------------------------------------------------------------------
# A scenario
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, numbers.Real)
        and math.isfinite(float(value))
    )


@dataclass(frozen=True)
class Exit:
    """
    One exit of a what-if scenario (v1.4.0).

    ``at`` is where: ``"tp1"``, ``"tp2"``, ``"tp3"`` — the trade's own target (a
    trade with fewer uses its last one) — or a number of R from the fill, 0.1 to
    20 (the fill ± x × the distance from the fill to the stop).  ``share`` is the
    part of the lots opened it closes, above 0 and at most 1; the last exit of a
    scenario closes what is left, whatever its share.  ``stop`` is what the stop
    does after it: ``None`` — it stays; ``"entry"`` — to the entry;
    ``"previous"`` — to the exit before it.  The stop only ever moves towards the
    price.
    """

    at: str | float
    share: float = 1.0
    stop: str | None = None

    def __post_init__(self) -> None:
        at = self.at
        if isinstance(at, str):
            low = at.strip().lower()
            if low not in EXIT_TARGETS:
                raise ValueError(f"Exit: at must be tp1, tp2, tp3 or a number of R, got {at!r}.")
            object.__setattr__(self, "at", low)
        elif not _is_number(at):
            raise ValueError(f"Exit: at must be tp1, tp2, tp3 or a number of R, got {at!r}.")
        elif not R_MIN <= float(at) <= R_MAX:
            raise ValueError(f"R must be from {R_MIN:g} to {R_MAX:g}, got {at!r}.")
        else:
            object.__setattr__(self, "at", float(at))
        share = self.share
        if not _is_number(share) or not 0 < float(share) <= 1:
            raise ValueError(
                f"Exit: share is a part of the lots opened, above 0 and at most 1, got {share!r}."
            )
        object.__setattr__(self, "share", float(share))
        if self.stop not in _STOPS:
            raise ValueError(
                f"Exit: stop is None (it stays), 'entry' or 'previous', got {self.stop!r}."
            )

    def label(self) -> str:
        """«TP1», «2R»."""
        if isinstance(self.at, str):
            return self.at.upper()
        return f"{self.at:g}R"


@dataclass(frozen=True)
class Scenario:
    """
    A what-if scenario (v1.4.0): a name, one to three exits (``Exit``), and
    whether a close by hand happens again at its moment (``keep_hand_closes``,
    Q8.1 c) — else every exit and every stop move comes from the scenario.

    Every trade keeps its entry and its plan (its stop, its targets); the
    scenario says how it leaves::

        Scenario("Thirds", (
            Exit("tp1", 1 / 3, stop="entry"),     # a third at TP1, then the stop to the entry
            Exit("tp2", 1 / 3, stop="previous"),  # a third at TP2, then the stop to TP1
            Exit(3.0),                            # the rest at 3R
        ))
    """

    name: str
    exits: tuple[Exit, ...]
    keep_hand_closes: bool = False

    def __post_init__(self) -> None:
        name = self.name.strip() if isinstance(self.name, str) else ""
        if not name:
            raise ValueError("Give it a name.")
        if len(name) > NAME_MAX:
            raise ValueError(f"A scenario's name has at most {NAME_MAX} characters.")
        object.__setattr__(self, "name", name)
        exits = self.exits
        if isinstance(exits, Exit):
            exits = (exits,)
        exits = tuple(exits)
        if not 1 <= len(exits) <= 3:
            raise ValueError("A scenario has 1 to 3 exits.")
        for exit_ in exits:
            if not isinstance(exit_, Exit):
                raise ValueError(f"A scenario's exits are Exit values, got {exit_!r}.")
        if exits[0].stop == STOP_TO_PREVIOUS:
            raise ValueError(
                "After exit 1 there is no exit before it: the stop stays or goes to the entry."
            )
        if len(exits) > 1 and sum(e.share for e in exits[:-1]) >= 1.0 - 1e-9:
            before = "Exit 1 closes" if len(exits) == 2 else "Exits 1 and 2 close"
            raise ValueError(f"{before} 100 %: exit {len(exits)} gets nothing.")
        last = exits[-1]
        if last.share != 1.0 or last.stop is not None:  # the last closes the rest
            exits = exits[:-1] + (Exit(last.at),)
        object.__setattr__(self, "exits", exits)
        object.__setattr__(self, "keep_hand_closes", bool(self.keep_hand_closes))

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "exits": [[e.at, e.share, e.stop] for e in self.exits],
            "keep": self.keep_hand_closes,
        }

    @classmethod
    def from_json(cls, data: Any) -> Scenario:
        """The page's and ``whatif.json``'s shape: ``{name, exits: [[at, share,
        stop], …], keep}``; ``ValueError`` in words."""
        if not isinstance(data, dict):
            raise ValueError("A scenario: its name and its exits.")
        raw = data.get("exits")
        if not isinstance(raw, (list, tuple)):
            raise ValueError("A scenario has 1 to 3 exits.")
        exits = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError("An exit: where, its share and the stop after it.")
            exits.append(Exit(item[0], item[1], item[2]))
        return cls(str(data.get("name") or ""), tuple(exits), bool(data.get("keep")))


#: The ready-made scenarios but «As traded» (the backtest itself), by id.
READY = {
    ALL_TP1: Scenario("All at TP1", (Exit("tp1"),)),
    ALL_TP2: Scenario("All at TP2", (Exit("tp2"),)),
    HALF: Scenario(
        "Half at TP1, stop to entry, rest at TP2",
        (Exit("tp1", 0.5, STOP_TO_ENTRY), Exit("tp2")),
    ),
}
_RESERVED = {AS_TRADED.lower(), *(s.name.lower() for s in READY.values())}


# ---------------------------------------------------------------------------
# A trade, as it filled
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    """A trade of the backtest as it filled: its ticket, the tick it filled on
    (``time``), its side, price and lots, the order's kind, and its plan then —
    the stop and the targets' prices and shares, the two stop rules."""

    ticket: int
    time: int
    side: str
    price: float
    lots: float
    kind: str
    stop_loss: float | None
    targets: tuple[float, ...]
    shares: tuple[float, ...]
    rules: tuple[bool, bool]
    comment: str = ""

    @property
    def buy(self) -> bool:
        return self.side == SIDE_BUY


@dataclass(frozen=True)
class _Entry:
    """A trade as a scenario opens it: its fill, and its exits as targets with
    the stop's rule after each."""

    time: int
    ticket: int
    side: str
    price: float
    lots: float
    kind: str
    stop_loss: float | None
    targets: tuple[Target, ...]
    stops_after: tuple[str | None, ...]
    comment: str


def exits_of(
    trade: Trade,
    stop: float | None,
    prices: tuple[float, ...],
    scenario: Scenario,
    digits: int,
) -> tuple[tuple[Target, ...], tuple[str | None, ...]]:
    """*scenario*'s exits for *trade* with the plan *stop* / *prices*: each as a
    target (its price, its share) and the stop's rule after it.  «TPk» is the
    trade's own (its last one where it has fewer), «x R» the fill ± x × R; an exit
    the trade has no price for (no target, no stop) is left out, and the last one
    kept closes what is left."""
    kept: list[tuple[float, float, str | None]] = []
    for exit_ in scenario.exits:
        if isinstance(exit_.at, str):
            if not prices:
                continue
            price = prices[min(int(exit_.at[2]), len(prices)) - 1]
        else:
            if stop is None or stop == trade.price:
                continue
            side = 1.0 if trade.buy else -1.0
            price = round(trade.price + side * exit_.at * abs(trade.price - stop), digits)
            if price <= 0:
                continue
        kept.append((price, exit_.share, exit_.stop))
    if not kept:
        return (), ()
    price, _share, _stop = kept[-1]
    kept[-1] = (price, 1.0, None)
    return (
        tuple(Target(price, share) for price, share, _rule in kept),
        tuple(rule for _price, _share, rule in kept),
    )


# ---------------------------------------------------------------------------
# What the session gives a run
# ---------------------------------------------------------------------------


@dataclass
class Inputs:
    """A session as the what-if reads it (``ManualSession._what_if_inputs``, under
    its lock): where the replay stands, the trades filled by then, the closes by
    hand in force, its own report and open positions («As traded»), and what is
    needed to read its ticks."""

    clock: int
    start: int
    end: int
    name: str
    settings: dict[str, Any]
    config: SimulateConfig
    trades: tuple[Trade, ...]
    closes: tuple[tuple[int, int, float | None], ...]  # (at, ticket, lots | None: all)
    report: SimulateReport
    positions: list[OpenPosition]
    broker: Any
    cache_dir: Path

    @property
    def digits(self) -> int:
        return int(self.settings["symbol_info"]["digits"])

    @property
    def balance(self) -> float:
        return float(self.settings["balance"])


class _Quiet:
    """The session's broker, asked nothing it need not be asked: the symbol's
    specification (``ticks_between`` reads its digits for every day) comes from
    ``session.json``.  Everything else goes to the broker."""

    def __init__(self, broker: Any, info: dict[str, Any]) -> None:
        self._broker = broker
        self._info = SymbolInfo(**info)

    def symbol_info(self, symbol: str) -> SymbolInfo:
        return self._info

    def __getattr__(self, name: str) -> Any:
        return getattr(self._broker, name)


class _Days:
    """The backtest's ticks a day at a time, read as the session reads them — the
    same days, the same bounds, the same cache — the last two days kept."""

    def __init__(self, inputs: Inputs) -> None:
        settings = inputs.settings
        self._broker = _Quiet(inputs.broker, settings["symbol_info"])
        self._symbol = settings["symbol"]
        self._source = settings["ticks"]
        self._spread = float(settings["spread"])
        self._venue_ask = bool(settings.get("venue_ask"))
        self._cache = inputs.cache_dir
        self._start, self._end = inputs.start, inputs.end
        self._kept: dict[int, TickData] = {}

    def __call__(self, day: int) -> TickData:
        ticks = self._kept.get(day)
        if ticks is None:
            ticks = ticks_between(
                self._broker,
                self._symbol,
                max(day, self._start),
                min(day + _DAY - 1, self._end),
                source=self._source,
                spread=self._spread,
                venue_ask=self._venue_ask,
                cache_dir=self._cache,
            )
            if len(self._kept) >= 2:
                self._kept.pop(next(iter(self._kept)))
            self._kept[day] = ticks
        return ticks


# ---------------------------------------------------------------------------
# One scenario's account
# ---------------------------------------------------------------------------


class _Run:
    """
    One scenario's account: its trades entered where they filled and walked by
    the engine on the backtest's ticks, only while one is open.  Its history is
    the session's: the start, the balance after each tick that closed something,
    once an hour of replay time, and where it stands.
    """

    def __init__(
        self,
        inputs: Inputs,
        scenario: Scenario,
        entries: tuple[_Entry, ...],
        closes: tuple[tuple[int, int, float | None], ...],
    ) -> None:
        self.scenario = scenario
        self.config = inputs.config
        stepper = SimulationStepper(self.config, initial_trade_id=1, record_balance_history=False)
        stepper.currency = inputs.settings.get("currency") or None
        stepper.digits = inputs.digits
        self.stepper = stepper
        balance = inputs.balance
        self.history = [{"timestamp": inputs.start, "wallet": balance, "equity": balance}]
        self.next_hour = (inputs.start // _HOUR + 1) * _HOUR
        self.clock = inputs.start - 1
        self.entries: deque[_Entry] = deque(entries)
        self.entered: list[_Entry] = []
        self.closes: deque = deque(closes)
        self.closes_given = list(closes)

    def continues(
        self,
        scenario: Scenario,
        entries: tuple[_Entry, ...],
        closes: tuple[tuple[int, int, float | None], ...],
        clock: int,
    ) -> bool:
        """Whether this run goes on to *clock* with these inputs: nothing it has
        played is different (a go-back, an edit or a changed scenario starts it
        again)."""
        if scenario != self.scenario or clock < self.clock:
            return False
        before = [e for e in entries if e.time <= self.clock]
        if before != self.entered + [e for e in self.entries if e.time <= self.clock]:
            return False
        given = [c for c in self.closes_given if c[0] <= self.clock]
        return [c for c in closes if c[0] <= self.clock] == given

    def add(
        self, entries: tuple[_Entry, ...], closes: tuple[tuple[int, int, float | None], ...]
    ) -> None:
        """What came after the run's time (it ``continues``)."""
        known = {e.ticket for e in self.entered} | {e.ticket for e in self.entries}
        for entry in entries:
            if entry.time > self.clock and entry.ticket not in known:
                self.entries.append(entry)
        for close in closes:
            if close[0] > self.clock and close not in self.closes_given:
                self.closes.append(close)
                self.closes_given.append(close)

    def needs(self, hi: int) -> bool:
        """Whether the run has a tick to play up to *hi*: a trade open, or one
        entering by then."""
        return bool(self.stepper.open_positions) or (
            bool(self.entries) and self.entries[0].time <= hi
        )

    def idle_to(self, hi: int) -> None:
        """Nothing open and nothing entering: only the hours go by."""
        self._hours(hi)
        self.clock = max(self.clock, hi)

    def play(self, ticks: TickData, hi: int) -> None:
        """Step the ticks after the run's time up to *hi* — every one while a trade
        is open; while none is, on to the next trade's fill."""
        stepper = self.stepper
        times, bids, asks = ticks.time, ticks.bid, ticks.ask
        i = int(np.searchsorted(times, self.clock, side="right"))
        b = int(np.searchsorted(times, hi, side="right"))
        while i < b:
            if not stepper.open_positions:
                if not self.entries or self.entries[0].time > hi:
                    break
                i = max(i, int(np.searchsorted(times, self.entries[0].time, side="left")))
                if i >= b:
                    break
            t = int(times[i])
            if t >= self.next_hour:
                self._hours(t - 1)
            while self.closes and self.closes[0][0] < t:  # asked before this tick
                self._close(self.closes.popleft())
            done = stepper.step({"timestamp": t, "bid": float(bids[i]), "ask": float(asks[i])})
            while self.entries and self.entries[0].time <= t:
                self._enter(self.entries.popleft(), t)
            if done:
                self.history.append(
                    {"timestamp": t, "wallet": stepper.wallet, "equity": stepper.equity}
                )
            i += 1
        self._hours(hi)
        self.clock = max(self.clock, hi)

    def _enter(self, entry: _Entry, t: int) -> None:
        self.stepper.enter(
            entry.ticket,
            entry.side,
            entry.price,
            entry.lots,
            t,
            stop_loss=entry.stop_loss,
            targets=entry.targets,
            stops_after=entry.stops_after,
            kind=entry.kind,
            comment=entry.comment,
        )
        self.entered.append(entry)

    def _close(self, close: tuple[int, int, float | None]) -> None:
        """A close by hand, again (``Keep my hand closes``): the same lots, at
        most what is open, all of it where the rest would be under the minimum;
        nothing where the scenario closed the trade before."""
        _at, ticket, lots = close
        stepper = self.stepper
        pos = next((p for p in stepper.open_positions if p.trade_id == ticket), None)
        if pos is None:
            return
        vmin = self.config.volume_min
        part = lots
        if part is not None:
            rest = round(pos.size - part, 10)
            if rest <= SIZE_EPSILON or (vmin is not None and rest < vmin * (1.0 - 1e-9)):
                part = None
        try:
            stepper.close(ticket, part)
        except OrderRefused:  # «is closing already»: a close at the same tick
            pass

    def _hours(self, upto: int) -> None:
        stepper = self.stepper
        while self.next_hour <= upto:
            self.history.append(
                {"timestamp": self.next_hour, "wallet": stepper.wallet, "equity": stepper.equity}
            )
            self.next_hour += _HOUR

    def report(self) -> SimulateReport:
        """A ``SimulateReport`` of the scenario where the run stands, as
        ``ManualSession.report`` makes the backtest's."""
        stepper = self.stepper
        history = list(self.history)
        if self.clock > history[-1]["timestamp"]:
            history.append(
                {"timestamp": self.clock, "wallet": stepper.wallet, "equity": stepper.equity}
            )
        return build_report(
            list(stepper.closed_trades), list(stepper.open_positions), history, self.config
        )


class _Stopped(Exception):
    """The worker stopped while it worked a scenario out."""


def advance(
    runs: list[_Run],
    target: int,
    days: Callable[[int], TickData],
    *,
    progress: Callable[[int, int, int], None] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> None:
    """Every run to *target* (ms): the days between are read once for all of them,
    and only where a run has a trade open or entering."""
    active = [run for run in runs if run.clock < target]
    if not active:
        return
    day = (min(run.clock for run in active) + 1) // _DAY * _DAY
    last = target // _DAY * _DAY
    total = (last - day) // _DAY + 1
    done = 0
    while day <= last:
        if stopped is not None and stopped():
            raise _Stopped()
        hi = min(day + _DAY - 1, target)
        need = [run for run in active if run.clock < hi and run.needs(hi)]
        if need:
            ticks = days(day)
            for run in need:
                run.play(ticks, hi)
        for run in active:
            if run.clock < hi:
                run.idle_to(hi)
        done += 1
        if progress is not None:
            progress(day, done, total)
        day += _DAY


# ---------------------------------------------------------------------------
# whatif.json
# ---------------------------------------------------------------------------


class WhatIfStore:
    """
    ``whatif.json``: the scenarios of one's own (in order, each with an id), the
    ready-made ones' «Keep my hand closes», the plans edited in the what-if (by
    ticket, with the fill's time), and the scenario the charts show.  Written as
    ``session.json`` is: beside its name, then renamed into place.
    """

    def __init__(self, folder: Path) -> None:
        self._lock = threading.RLock()
        self.folder = Path(folder)
        self.own: dict[str, Scenario] = {}
        self.keep: dict[str, bool] = {sid: False for sid in READY}
        self.plans: dict[int, dict[str, Any]] = {}
        self.shown: str | None = None
        self.next = 1
        self._read()

    @property
    def path(self) -> Path:
        return self.folder / WHATIF_FILE

    def _read(self) -> None:
        path = self.path
        if not path.exists():
            return
        try:
            doc = read_json(path)
        except (OSError, ValueError) as exc:
            log.warning("what-if: %s does not read (%s): it starts empty", path, exc)
            return
        if int(doc.get("format", 1)) > WHATIF_FORMAT:
            raise ValueError(f"{path} was written by a later AlgoTradeKit: update it to open it.")
        for item in doc.get("scenarios") or ():
            try:
                sid = str(item["id"])
                self.own[sid] = Scenario.from_json(item)
            except (KeyError, TypeError, ValueError) as exc:
                log.warning("what-if: a scenario of %s is left out: %s", path, exc)
        keep = doc.get("keep") or {}
        for sid in READY:
            self.keep[sid] = bool(keep.get(sid))
        for ticket, plan in (doc.get("plans") or {}).items():
            try:
                self.plans[int(ticket)] = {
                    "time": int(plan["time"]),
                    "stop_loss": _price_or_none(plan.get("stop_loss")),
                    "targets": [float(p) for p in plan.get("targets") or ()][:3],
                }
            except (KeyError, TypeError, ValueError):
                continue
        shown = doc.get("shown")
        self.shown = shown if shown in self.ids() else None
        numbers_ = [int(sid[1:]) for sid in self.own if sid[1:].isdigit()]
        self.next = max([int(doc.get("next") or 1), *[n + 1 for n in numbers_]])

    def save(self) -> None:
        with self._lock:
            doc = {
                "format": WHATIF_FORMAT,
                "scenarios": [{"id": sid, **sc.to_json()} for sid, sc in self.own.items()],
                "keep": dict(self.keep),
                "plans": {str(t): plan for t, plan in sorted(self.plans.items())},
                "shown": self.shown,
                "next": self.next,
            }
            self.folder.mkdir(parents=True, exist_ok=True)
            write_json(self.path, doc)

    # -- the scenarios ------------------------------------------------------

    def ids(self) -> list[str]:
        with self._lock:
            return [TRADED, *READY, *self.own]

    def scenarios(self) -> list[tuple[str, Scenario | None]]:
        """Every scenario in the page's order, by id; «As traded» is ``None`` (the
        backtest itself)."""
        with self._lock:
            out: list[tuple[str, Scenario | None]] = [(TRADED, None)]
            for sid, scenario in READY.items():
                out.append((sid, _with_keep(scenario, self.keep[sid])))
            out.extend(self.own.items())
            return out

    def options(self) -> list[list[str]]:
        """``[[id, name], …]``: the charts' selector."""
        return [[sid, AS_TRADED if sc is None else sc.name] for sid, sc in self.scenarios()]

    def find(self, wanted: str | Scenario) -> Scenario | None:
        """A scenario by its name (or itself); ``None`` for «As traded»."""
        if isinstance(wanted, Scenario):
            return wanted
        if not isinstance(wanted, str):
            raise TypeError(f"what_if() takes a Scenario or a scenario's name, got {wanted!r}.")
        key = wanted.strip().lower()
        for sid, scenario in self.scenarios():
            name = AS_TRADED if scenario is None else scenario.name
            if name.lower() == key or sid == key:
                return scenario
        names = ", ".join(f"«{AS_TRADED if s is None else s.name}»" for _i, s in self.scenarios())
        raise ValueError(f"No scenario «{wanted}» here: {names}.")

    def put(self, sid: str | None, scenario: Scenario) -> str:
        """Keep one's own scenario: a new one (*sid* ``None``) or a change of *sid*."""
        with self._lock:
            if sid is not None and sid not in self.own:
                raise ValueError("That scenario is not one of your own: it cannot change.")
            name = scenario.name.lower()
            if name in _RESERVED or any(
                other.name.lower() == name for oid, other in self.own.items() if oid != sid
            ):
                raise ValueError(f"A scenario named «{scenario.name}» exists already.")
            if sid is None:
                if len(self.own) >= OWN_MAX:
                    raise ValueError(f"At most {OWN_MAX} scenarios of your own: delete one first.")
                sid = f"u{self.next}"
                self.next += 1
            self.own[sid] = scenario
            self.save()
            return sid

    def delete(self, sid: str) -> None:
        with self._lock:
            if sid not in self.own:
                raise ValueError("Only a scenario of your own can be deleted.")
            del self.own[sid]
            if self.shown == sid:
                self.shown = None
            self.save()

    def set_keep(self, sid: str, on: bool) -> None:
        """A ready-made scenario's «Keep my hand closes» (Q8.1 c)."""
        with self._lock:
            if sid == TRADED:
                raise ValueError("«As traded» is what you did: it keeps everything.")
            if sid in READY:
                self.keep[sid] = bool(on)
            elif sid in self.own:
                own = self.own[sid]
                self.own[sid] = Scenario(own.name, own.exits, bool(on))
            else:
                raise ValueError("No such scenario.")
            self.save()

    def set_shown(self, sid: str | None) -> None:
        with self._lock:
            if sid is not None and sid not in self.ids():
                raise ValueError("No such scenario.")
            self.shown = sid
            self.save()

    # -- the plans ----------------------------------------------------------

    def plan_of(self, trade: Trade) -> tuple[float | None, tuple[float, ...], bool]:
        """*trade*'s stop and targets' prices in the scenarios, and whether they
        were edited in the what-if (an edit of another trade with its ticket — one
        a go-back removed — does not count)."""
        with self._lock:
            plan = self.plans.get(trade.ticket)
        if plan is None or plan["time"] != trade.time:
            return trade.stop_loss, trade.targets, False
        return plan["stop_loss"], tuple(plan["targets"]), True

    def set_plan(
        self, trade: Trade, stop_loss: float | None, targets: list[float], digits: int
    ) -> None:
        """Edit *trade*'s plan in the what-if (Q8.2 a), checked as MetaTrader checks
        a position's: a buy's stop under its entry, its targets over it and in
        order; a sell's the other way."""
        stop = _price_or_none(stop_loss)
        prices = tuple(float(p) for p in targets)
        if len(prices) > 3:
            raise ValueError("A trade takes at most 3 targets.")
        for price in prices:
            if not price > 0:
                raise ValueError("A target must be above 0.")
        where = f"its entry {price_text(trade.price, digits)}"
        check_stop_and_targets(
            trade.buy, stop, tuple(Target(p) for p in prices), trade.price, where
        )
        with self._lock:
            if stop == trade.stop_loss and prices == trade.targets:
                self.plans.pop(trade.ticket, None)  # as it filled: no edit
            else:
                self.plans[trade.ticket] = {
                    "time": trade.time,
                    "stop_loss": stop,
                    "targets": list(prices),
                }
            self.save()

    def reset_plan(self, ticket: int) -> None:
        with self._lock:
            if self.plans.pop(ticket, None) is not None:
                self.save()

    def prune(self, trades: tuple[Trade, ...]) -> None:
        """A trade a go-back removed takes its edit with it."""
        filled = {t.ticket: t.time for t in trades}
        with self._lock:
            gone = [t for t, plan in self.plans.items() if filled.get(t) != plan["time"]]
            for ticket in gone:
                del self.plans[ticket]
            if gone:
                self.save()


def _with_keep(scenario: Scenario, keep: bool) -> Scenario:
    if scenario.keep_hand_closes == keep:
        return scenario
    return Scenario(scenario.name, scenario.exits, keep)


def _price_or_none(value: Any) -> float | None:
    if value is None:
        return None
    if not _is_number(value) or not float(value) > 0:
        raise ValueError(f"A price must be a number above 0, got {value!r}.")
    return float(value)


# ---------------------------------------------------------------------------
# Running scenarios
# ---------------------------------------------------------------------------


def entries_for(inputs: Inputs, scenario: Scenario, store: WhatIfStore) -> tuple[_Entry, ...]:
    """Every trade filled by the replay's time, as *scenario* opens it: its fill,
    its plan (as it filled, or as edited in the what-if) and the scenario's
    exits."""
    out = []
    for trade in inputs.trades:
        stop, prices, _edited = store.plan_of(trade)
        targets, rules = exits_of(trade, stop, prices, scenario, inputs.digits)
        out.append(
            _Entry(
                trade.time,
                trade.ticket,
                trade.side,
                trade.price,
                trade.lots,
                trade.kind,
                stop,
                targets,
                rules,
                trade.comment,
            )
        )
    return tuple(out)


def closes_for(inputs: Inputs, scenario: Scenario) -> tuple:
    return inputs.closes if scenario.keep_hand_closes else ()


def run_scenario(inputs: Inputs, scenario: Scenario, store: WhatIfStore) -> SimulateReport:
    """*scenario* worked out from the start to where the replay stands."""
    run = _Run(inputs, scenario, entries_for(inputs, scenario, store), closes_for(inputs, scenario))
    advance([run], inputs.clock, _Days(inputs))
    return run.report()


# ---------------------------------------------------------------------------
# The results
# ---------------------------------------------------------------------------


@dataclass
class _Account:
    """A scenario's trades and account where the replay stands."""

    report: SimulateReport
    positions: list[OpenPosition]
    by_trade: dict[int, dict[str, Any]] = field(default_factory=dict)


def account(report: SimulateReport, positions: list[OpenPosition]) -> _Account:
    """Each trade's money so far — its slices, and the open part's profit less its
    share of the commission — its risk, and whether it is still open."""
    by: dict[int, dict[str, Any]] = {}
    for part in report.closed_trades:
        row = by.setdefault(part.trade_id, {"net": 0.0, "risk": 0.0, "open": False})
        row["net"] += part.net_pnl
        row["risk"] += part.risk_amount
    for pos in positions:
        row = by.setdefault(pos.ticket, {"net": 0.0, "risk": 0.0, "open": False})
        row["net"] += pos.profit - pos.commission
        row["risk"] += pos.risk
        row["open"] = True
    for row in by.values():
        row["r"] = row["net"] / row["risk"] if row["risk"] > 1e-12 else None
    return _Account(report, positions, by)


def summary(acc: _Account, initial: float) -> dict[str, Any]:
    """A scenario's row (Q9.3 a: a trade is a position, all its slices together):
    the trades closed by the replay's time and those still open, the win rate, the
    net (as the report's Total PnL: the balance's change and the open trades'
    profit), the largest drawdown from a peak (the report's) and below the start,
    the profit factor and the average R of the trades closed."""
    report = acc.report
    closed = [row for row in acc.by_trade.values() if not row["open"]]
    wins = [row["net"] for row in closed if row["net"] > 0]
    losses = [row["net"] for row in closed if row["net"] < 0]
    rs = [row["r"] for row in closed if row["r"] is not None]
    lowest = min((h["equity"] for h in report.balance_history), default=initial)
    max_dd = report.max_drawdown
    return {
        "trades": len(closed),
        "open": len(acc.by_trade) - len(closed),
        "win_rate": len(wins) / len(closed) * 100.0 if closed else None,
        "net": report.total_pnl,
        "dd_peak": max_dd.drawdown_percent if max_dd is not None else 0.0,
        "dd_peak_amount": max_dd.drawdown_amount if max_dd is not None else 0.0,
        "dd_start": max(0.0, (initial - lowest) / initial * 100.0) if initial > 0 else 0.0,
        "dd_start_amount": max(0.0, initial - lowest),
        "profit_factor": sum(wins) / abs(sum(losses)) if losses else None,
        "avg_r": sum(rs) / len(rs) if rs else None,
    }


def curve(report: SimulateReport) -> list[list[float]]:
    """The balance curve: ``[[time, equity], …]``."""
    return [[int(h["timestamp"]), round(float(h["equity"]), 2)] for h in report.balance_history]


def chart_payload(sid: str, name: str, acc: _Account) -> dict[str, Any]:
    """What the charts draw of a scenario (Q9.2 a): its trades closed by the
    replay's time (their markers, slices together) and those still open."""
    markers = list(acc.report.trade_markers)
    open_ = [
        {
            "ticket": p.ticket,
            "time": p.time,
            "side": p.side,
            "price": p.price,
            "stop_loss": p.stop_loss,
            "target": p.targets[p.targets_hit].price if p.targets_hit < len(p.targets) else None,
            "first_target": p.targets[0].price if p.targets else None,
            "profit": p.profit - p.commission,
            "r": acc.by_trade.get(p.ticket, {}).get("r"),
        }
        for p in acc.positions
    ]
    closed_ids = {m["trade_id"] for m in markers} - {p["ticket"] for p in open_}
    return {
        "id": sid,
        "name": name,
        "markers": [m for m in markers if m["trade_id"] in closed_ids],
        "open": open_,
    }


# ---------------------------------------------------------------------------
# The worker (an open backtest's, for its report page and its charts)
# ---------------------------------------------------------------------------


class WhatIfWorker:
    """
    The what-if of one open backtest, on a thread of its own: what its report
    page shows (``send``) and the scenario its charts show (``show``).  It works
    only while ``wanted()`` (a report page is open) or a scenario is shown: when
    asked (the page opens, the replay pauses, a trade closes, a go-back) and after
    a change.  Each scenario goes on from where it stood; one whose past changed
    starts again.  The results are not saved.
    """

    def __init__(
        self,
        session: Any,
        *,
        send: Callable[[dict], None],
        show: Callable[[dict | None], None],
        wanted: Callable[[], bool],
        changed: Callable[[], None] | None = None,
    ) -> None:
        self.session = session
        self._send = send
        self._show = show
        self._wanted = wanted
        self._changed = changed
        self._queue: queue.Queue = queue.Queue()
        self._runs: dict[str, _Run] = {}
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._sent_any = False
        self._shown_payload: dict | None = None
        self._progress_at = 0.0

    @property
    def store(self) -> WhatIfStore:
        return self.session._whatif

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="manual-whatif", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped = True
        self._queue.put(None)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)

    def request(self) -> None:
        """Work the scenarios out again (when they are wanted)."""
        if not self._stopped:
            self._queue.put(("compute", ()))

    def post(self, kind: str, *args: Any) -> None:
        """A page's request (``message``: the report page's; ``show``: the charts'
        selector), handled on the worker's thread."""
        if not self._stopped:
            self._queue.put((kind, args))

    # -- the thread ---------------------------------------------------------

    def _loop(self) -> None:
        while not self._stopped:
            item = self._queue.get()
            if item is None:
                return
            items = [item]
            while True:  # what came meanwhile: handled in order, worked out once
                try:
                    more = self._queue.get_nowait()
                except queue.Empty:
                    break
                if more is None:
                    return
                items.append(more)
            compute = False
            for kind, args in items:
                try:
                    if kind == "compute":
                        compute = True
                    elif kind == "message":
                        compute = self._message(*args) or compute
                    elif kind == "show":
                        compute = self._set_shown(*args) or compute
                except Exception as exc:  # a page's request never stops the worker
                    log.warning("what-if: %s failed: %s", kind, exc)
            if compute:
                try:
                    self._compute()
                except _Stopped:
                    return
                except Exception as exc:
                    log.warning("what-if of %s: %s", self.session.name, exc)
                    self._progress(f"What if: {type(exc).__name__}: {exc}", force=True)

    def _message(self, message: dict, reply: Callable[[dict], None]) -> bool:
        """The report page's request: a scenario kept, changed or deleted, a
        ready-made one's switch, a plan edited or put back.  Answered with
        ``done`` or ``refused`` (and the request's ``id``)."""
        kind = message.get("type")
        if kind not in _REQUESTS:
            return False
        asked = message.get("id")
        try:
            if message.get("_editor", True) is False:
                raise ValueError(LOOK_ONLY)
            store = self.store
            if kind == "whatif_scenario":
                scenario = Scenario.from_json(message.get("scenario"))
                sid = message.get("scenario_id")
                sid = store.put(str(sid) if sid else None, scenario)
            elif kind == "whatif_delete":
                sid = str(message.get("scenario_id") or "")
                shown = store.shown == sid
                store.delete(sid)
                if shown:  # the charts showed it: they show nothing of the what-if now
                    self._shown_payload = None
                    self._show(None)
            elif kind == "whatif_keep":
                store.set_keep(str(message.get("scenario_id") or ""), bool(message.get("on")))
            elif kind in ("whatif_plan", "whatif_reset"):
                trade = self._trade(message.get("ticket"))
                if kind == "whatif_reset":
                    store.reset_plan(trade.ticket)
                else:
                    targets = message.get("targets") or []
                    if not isinstance(targets, (list, tuple)):
                        raise ValueError("The targets: a list of prices.")
                    store.set_plan(
                        trade, message.get("stop_loss"), list(targets), _digits(self.session)
                    )
        except (ValueError, TypeError) as exc:  # OrderRefused is a ValueError
            reply(_answer({"type": "refused", "text": str(exc)}, asked))
            return False
        reply(_answer({"type": "done", "about": kind}, asked))
        if self._changed is not None and kind in ("whatif_scenario", "whatif_delete"):
            self._changed()  # the charts' selector lists the scenarios
        return True

    def _trade(self, ticket: Any) -> Trade:
        if isinstance(ticket, bool) or not isinstance(ticket, int):
            raise ValueError("Which trade?")
        inputs_trades = self.session._what_if_trades()
        trade = next((t for t in inputs_trades if t.ticket == ticket), None)
        if trade is None:
            raise ValueError(f"#{ticket} is not a trade of the backtest at the replay's time.")
        return trade

    def _set_shown(self, sid: str | None) -> bool:
        self.store.set_shown(sid)
        if sid is None:
            self._shown_payload = None
            self._show(None)
        return sid is not None or self._wanted()

    def _progress(self, text: str, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._progress_at >= PROGRESS_EVERY_S:
            self._progress_at = now
            self._send({"type": "whatif_progress", "text": text})

    def _compute(self) -> None:
        wanted = self._wanted()
        store = self.store
        shown = store.shown
        if not wanted and shown is None:
            return
        inputs = self.session._what_if_inputs()
        store.prune(inputs.trades)
        every = store.scenarios()
        if wanted:
            todo = [(sid, sc) for sid, sc in every if sc is not None]
        else:
            todo = [(sid, sc) for sid, sc in every if sid == shown and sc is not None]
        if wanted and not self._sent_any:  # the section at once, its rows to come
            self._send(self.message(inputs, {}, working=True))
        runs: list[_Run] = []
        for sid, scenario in todo:
            entries = entries_for(inputs, scenario, store)
            closes = closes_for(inputs, scenario)
            run = self._runs.get(sid)
            if run is None or not run.continues(scenario, entries, closes, inputs.clock):
                run = _Run(inputs, scenario, entries, closes)
                self._runs[sid] = run
            else:
                run.add(entries, closes)
            runs.append(run)
        for sid in list(self._runs):
            if sid not in {s for s, _sc in every}:
                del self._runs[sid]
        working = [run for run in runs if run.clock < inputs.clock]
        what = f"«{working[0].scenario.name}»" if len(working) == 1 else f"{len(working)} scenarios"

        def progress(day: int, done: int, total: int) -> None:
            stamp = datetime.fromtimestamp(day / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            self._progress(f"Working out {what}: {stamp} ({done * 100 // max(total, 1)} %)")

        if working:
            advance(
                working,
                inputs.clock,
                _Days(inputs),
                progress=progress if wanted else None,
                stopped=lambda: self._stopped,
            )
        accounts = {
            sid: account(self._runs[sid].report(), self._runs[sid].stepper.positions)
            for sid, _sc in todo
        }
        if wanted:
            self._send(self.message(inputs, accounts))
            self._sent_any = True
            self._progress("", force=True)
        if shown is not None:
            self._send_shown(inputs, shown, accounts)

    def _send_shown(self, inputs: Inputs, sid: str, accounts: dict[str, _Account]) -> None:
        if sid == TRADED:
            acc = account(inputs.report, inputs.positions)
            name = AS_TRADED
        elif sid in accounts:
            acc = accounts[sid]
            name = dict(self.store.options()).get(sid, sid)
        else:
            return
        payload = chart_payload(sid, name, acc)
        if payload != self._shown_payload:
            self._shown_payload = payload
            self._show(payload)

    # -- the page's message -------------------------------------------------

    def message(
        self, inputs: Inputs, accounts: dict[str, _Account], *, working: bool = False
    ) -> dict:
        """The report page's «What if» section: each scenario's row and curve,
        and the trade table."""
        store = self.store
        initial = inputs.balance
        traded = account(inputs.report, inputs.positions)
        rows = []
        for sid, scenario in store.scenarios():
            acc = traded if scenario is None else accounts.get(sid)
            row: dict[str, Any] = {
                "id": sid,
                "name": AS_TRADED if scenario is None else scenario.name,
                "ready": sid == TRADED or sid in READY,
                "keep": None if scenario is None else scenario.keep_hand_closes,
                "exits": None if scenario is None else _exits_json(scenario),
                "state": "done" if acc is not None else "working",
            }
            if acc is not None:
                row.update(summary(acc, initial))
                row["curve"] = curve(acc.report)
            rows.append(row)
        trades = []
        for trade in inputs.trades:
            stop, prices, edited = store.plan_of(trade)
            cells = {}
            for sid, _sc in store.scenarios():
                acc = traded if sid == TRADED else accounts.get(sid)
                got = acc.by_trade.get(trade.ticket) if acc is not None else None
                if got is not None:
                    cells[sid] = {"r": got["r"], "net": got["net"], "open": got["open"]}
            trades.append(
                {
                    "ticket": trade.ticket,
                    "time": trade.time,
                    "side": trade.side,
                    "lots": trade.lots,
                    "entry": trade.price,
                    "stop_loss": stop,
                    "targets": list(prices),
                    "edited": edited,
                    "filled": {"stop_loss": trade.stop_loss, "targets": list(trade.targets)},
                    "cells": cells,
                }
            )
        return {
            "type": "whatif",
            "clock": inputs.clock,
            "currency": inputs.settings.get("currency"),
            "digits": inputs.digits,
            "balance": initial,
            "working": working,
            "scenarios": rows,
            "trades": trades,
            "shown": store.shown,
            "own_max": OWN_MAX,
        }


_REQUESTS = ("whatif_scenario", "whatif_delete", "whatif_keep", "whatif_plan", "whatif_reset")


def _exits_json(scenario: Scenario) -> list[list]:
    return [[e.at, e.share, e.stop] for e in scenario.exits]


def _answer(out: dict, asked: Any) -> dict:
    if asked is not None:
        out["id"] = asked
    return out


def _digits(session: Any) -> int:
    return int(session.settings["symbol_info"]["digits"])
