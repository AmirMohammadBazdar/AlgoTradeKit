"""
AlgoTradeKit.manual._backtest
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
``ManualBacktest`` (v1.4.0): the manual backtest's small file is one line of it::

    from AlgoTradeKit import ManualBacktest
    from AlgoTradeKit.broker import Broker

    ManualBacktest(Broker("metatrader", mode="bridge")).run()

``run()`` prints one address: the panel.  It lists the venue's symbols and the
saved backtests; it makes a new backtest, and opens, extends, renames and
deletes the saved ones.  Each open backtest's chart page and its report are on
the same port, under its own address (``_server``); its charts move with its
replay, a clock of its own in Python (``_replay``).

The backtests are folders — ``ManualSession``'s — in ``manual_backtests/`` beside
the script, with the candles and ticks they share in ``manual_backtests/_data/``
and the deleted ones in ``manual_backtests/_deleted/``.  Downloads run one at a
time, on a thread of their own: a MetaTrader bridge serves every program on the
machine one call at a time.
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import queue
import re
import secrets
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pandas as pd

from ..broker import Broker, BrokerError
from ..data import _download, candles_between, ticks_between
from ..data._download import DAY_MS, is_final, is_metatrader, month_spans, safe_name, venue_folder
from ..report import build_report_payload
from ..simulate import SIZE_LOTS, SIZE_RISK_MONEY, SIZE_RISK_PERCENT, SIZE_VALUE, SimulateConfig
from ..strategy import BaseStrategy
from ._charts import TIMEFRAMES, Candles
from ._journal import JOURNAL_FILE, SESSION_FILE, read_json, read_lines, write_json
from ._replay import CHARTS_FILE, LOOK_ONLY, Replay, _view_number
from ._server import (
    ID_PATTERN,
    PANEL,
    ManualServer,
    chart_channel,
    page_channel,
    report_channel,
)
from ._session import TICKS_CANDLES, TICKS_VENUE, ManualSession, journal_state
from ._strategy import required_arguments
from ._symbols import PREFERRED_MAX, SymbolBook
from ._whatif import WhatIfWorker

log = logging.getLogger("algotradekit.manual")

#: The panel's defaults for a new backtest.
HISTORY_DAYS = 30
BALANCE = 10_000.0
LEVERAGE_METATRADER = 100.0
LEVERAGE_EXCHANGE = 1.0
#: A backtest's name: at most this many characters.
NAME_MAX = 120
#: After a close or a go-back the report (and the list) follow this much later.
REPORT_DELAY_S = 0.5
#: The finished jobs the panel still shows.
JOBS_KEPT = 10
SIZE_MODES = (SIZE_LOTS, SIZE_RISK_PERCENT, SIZE_RISK_MONEY, SIZE_VALUE)

#: Every trade server's clock is within this of UTC: the latest «today» a venue has.
_AHEAD_MS = 14 * 3_600_000
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EDITS = ("create", "open", "extend", "rename", "delete", "refresh_symbols", "strategy")


class _Refused(Exception):
    """A request refused, in the words the panel shows."""


class ManualBacktest:
    """
    A manual backtest (v1.4.0): one address, a panel that lists the venue's
    symbols and the saved backtests, and each open backtest's chart page and
    report on the same port.

    Parameters
    ----------
    broker : Broker | str
        The venue the candles and ticks come from: a ``Broker``, or a venue name
        (``"metatrader"``, ``"binance-spot"``, ``"binance-futures"``) from which
        one is made.
    strategy : type | callable | None
        A ``BaseStrategy`` subclass, a function with no arguments that returns a
        strategy, or a function of the backtest (v1.4.0: it is given a
        ``StrategyBacktest`` — the backtest's symbol, range and form — so each symbol
        can have its own settings): walked beside the replay as a live session walks
        it, and shown on the charts whose «STRATEGY» switch is on.  With one, the
        panel's form offers «Strategy on the charts».
    strategy_config : SimulateConfig | callable | None
        The strategy's own account (v1.4.0): its positions are worked out as a live
        session's are, and a chart's «STRATEGY» menu shows them («Positions»).  Your
        account, journal, report and what-if never see them.  A function of the
        backtest (a ``StrategyBacktest``) returns each backtest's.  ``None``: the
        backtest's balance, spread, commission, leverage and symbol, at 1 % risk a
        trade.
    strategy_stepper : callable | None
        ``function(strategy, stepper)``, called once before the walk's seed with the
        account's ``SimulationStepper``: for a strategy that manages its own
        positions, as a runner that hands it its simulator does.
    strategy_charts : dict | None
        The strategy's own charts, by name (v1.4.0): ``{name: function(strategy,
        chart)}``.  Each function is called once after the seed with a chart that
        is never shown; what the strategy draws on it from then on is kept with its
        times, and each name is a layer a chart's «STRATEGY» menu ticks.  The first
        is the strategy's own chart, as a live session's: the seed's drawings and
        what ``draw`` and ``erase`` make go there too.  ``None``: one layer,
        «Drawings», of what ``draw`` and ``erase`` make.
    folder : str | Path | None
        Where the backtests are kept: ``manual_backtests/`` beside the script that
        runs by default (the working folder when there is none: an interactive
        session, a notebook).
    host, port
        Where the server listens.  ``port=0`` takes the first free port from 8600.

        .. warning::
           ``host="0.0.0.0"`` serves the panel on every network interface: anyone
           who reaches it can open, make and delete backtests, unless *key* is set.
    key : str | None
        As a chart's edit key: a page opened without it only looks.  The address
        ``run()`` prints carries it.
    """

    def __init__(
        self,
        broker: Any,
        strategy: Any = None,
        *,
        strategy_config: SimulateConfig | Callable[..., SimulateConfig] | None = None,
        strategy_stepper: Callable[..., Any] | None = None,
        strategy_charts: dict[str, Callable[..., Any]] | None = None,
        folder: str | os.PathLike[str] | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        key: str | None = None,
    ) -> None:
        if key is not None and (not isinstance(key, str) or not key):
            raise ValueError(f"ManualBacktest: key must be a non-empty string, got {key!r}.")
        self.strategy = _check_strategy(strategy)
        self.strategy_config, self.strategy_stepper, self.strategy_charts = _check_strategy_parts(
            self.strategy, strategy_config, strategy_stepper, strategy_charts
        )
        self.broker = Broker(broker) if isinstance(broker, str) else broker
        self.folder = Path(folder) if folder is not None else _default_folder()
        self.key = key
        self._venue = venue_folder(self.broker)
        self._metatrader = is_metatrader(self.broker)
        self._venue_ticks = self._metatrader or (
            getattr(self.broker, "market", "") == "spot" and hasattr(self.broker, "_second_candles")
        )
        self._lock = threading.RLock()
        self._open: dict[str, _Open] = {}  # id → the open backtest
        self._ids: dict[str, str] = {}  # id → folder name, as last listed
        self._busy: dict[str, str] = {}  # folder name → what is being done to it
        self._jobs: list[_Job] = []
        self._job_ids = itertools.count(1)
        self._job_queue: queue.Queue = queue.Queue()
        self._inbox: queue.Queue = queue.Queue()
        self._idle = threading.Event()  # no download running: the symbols may be read
        self._idle.set()
        self._started = self._stopped = False
        self._server = ManualServer(self, host=host, port=port)
        self._symbols = SymbolBook(
            self.broker,
            self.folder / "_data",
            on_change=lambda message: self._server.send(PANEL, message),
            idle=self._idle,
        )

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------

    @property
    def url(self) -> str:
        """The panel's address, with the key when there is one."""
        base = f"{self._server.url}/"
        return f"{base}?key={quote(self.key, safe='')}" if self.key else base

    def start(self, open_browser: bool = True) -> ManualBacktest:
        """Serve the panel without blocking (``run()`` blocks)."""
        if self._stopped:
            raise RuntimeError("ManualBacktest: it has stopped; make a new one to start again.")
        if self._started:
            return self
        self.folder.mkdir(parents=True, exist_ok=True)
        self._server.start()
        for target, name in ((self._job_loop, "manual-jobs"), (self._panel_loop, "manual-panel")):
            threading.Thread(target=target, name=name, daemon=True).start()
        self._symbols.start()
        self._started = True
        if open_browser:
            webbrowser.open(self.url)
        return self

    def stop(self) -> None:
        """Save every open backtest and stop serving."""
        if not self._started or self._stopped:
            return
        self._stopped = True
        self._symbols.stop()
        self._job_queue.put(None)
        self._inbox.put(None)
        with self._lock:
            opened = list(self._open.values())
        for backtest in opened:
            backtest.stop()
        self._server.stop()

    def run(self, open_browser: bool = True) -> None:
        """Print the panel's address and serve it until Ctrl+C; every open
        backtest is saved at the end."""
        self.start(open_browser=False)
        print(f"Manual backtest: {self.url}", flush=True)
        if open_browser:
            webbrowser.open(self.url)
        try:
            _wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            print("Manual backtest: stopped — every backtest is saved.", flush=True)

    def __repr__(self) -> str:
        return f"<ManualBacktest {self._venue} {str(self.folder)!r} {self._server.url}/>"

    # ------------------------------------------------------------------
    # What the server asks (``_server``)
    # ------------------------------------------------------------------

    def _panel_first(self, editor: bool) -> list[dict]:
        return [
            self._hello(editor),
            {"type": "list", "backtests": self._rows()},
            self._symbols.snapshot(),
            self._jobs_message(),
        ]

    def _panel_message(self, message: dict, reply: Callable[[dict], None]) -> None:
        # Never on the server's loop: a message may wait on the venue
        self._inbox.put((message, reply))

    def _known(self, bid: str) -> bool:
        if not isinstance(bid, str) or not ID_PATTERN.match(bid):
            return False
        with self._lock:
            if bid in self._open or bid in self._ids:
                return True
        self._rows()  # a folder made since the panel was last listed
        with self._lock:
            return bid in self._ids

    def _is_open(self, bid: str) -> bool:
        with self._lock:
            return bid in self._open

    def _chart_target(self, bid: str, view: str) -> tuple | None:
        """A chart's handler (its messages go to the replay's thread) and its
        clock (none: the replay's charts have no countdown)."""
        with self._lock:
            backtest = self._open.get(bid)
        handler = backtest.replay.chart_target(view) if backtest is not None else None
        return None if handler is None else (handler, None)

    def _page_handler(self, bid: str) -> Callable[[dict, Callable[[dict], None]], None] | None:
        """The chart page's replay bar: its requests go to the replay's thread."""
        with self._lock:
            backtest = self._open.get(bid)
        return backtest.replay.page_message if backtest is not None else None

    def _report_opened(self, bid: str) -> None:
        """A report page connected: its «What if» section is worked out (Part 9)."""
        with self._lock:
            backtest = self._open.get(bid)
        if backtest is not None:
            backtest.whatif.request()

    def _report_message(self, bid: str, message: dict, reply: Callable[[dict], None]) -> None:
        """The report page's what-if requests go to the backtest's what-if thread."""
        with self._lock:
            backtest = self._open.get(bid)
        if backtest is not None and isinstance(message, dict):
            backtest.whatif.post("message", message, reply)

    def _layout(self, bid: str) -> dict | None:
        with self._lock:
            backtest = self._open.get(bid)
        if backtest is not None:
            return backtest.layout()
        if not self._known(bid):
            return None
        with self._lock:
            name = self._ids.get(bid)
        try:
            symbol = read_json(self.folder / name / SESSION_FILE)["symbol"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return _layout(name, symbol, _saved_charts(self.folder / name))

    # ------------------------------------------------------------------
    # The panel's messages (one at a time, on their own thread)
    # ------------------------------------------------------------------

    def _panel_loop(self) -> None:
        while True:
            item = self._inbox.get()
            if item is None:
                return
            message, reply = item
            about = message.get("type")
            try:
                self._handle(message, reply)
            except _Refused as refused:
                reply({"type": "refused", "about": about, "text": str(refused)})
            except Exception as exc:  # a venue's error, in its own words
                reply({"type": "refused", "about": about, "text": _words(exc)})

    def _handle(self, message: dict, reply: Callable[[dict], None]) -> None:
        kind = message.get("type")
        if kind == "search":
            self._symbols.prefer(list(message.get("names") or ())[:PREFERRED_MAX])
            return
        if kind == "pick":
            reply(self._pick(str(message.get("symbol") or "")))
            return
        if kind not in _EDITS:
            return
        if message.get("_editor", True) is False:
            raise _Refused(LOOK_ONLY)
        if kind == "refresh_symbols":
            self._symbols.refresh()
        elif kind == "create":
            spec = self._check_create(message)
            self._enqueue(
                "create",
                f"{spec['symbol']} {_date(spec['start_ms'])}",
                None,
                lambda job: self._create_now(spec, job),
            )
        elif kind == "open":
            self._queue_open(str(message.get("name") or ""))
        elif kind == "extend":
            self._queue_extend(str(message.get("name") or ""), message.get("end"))
        elif kind == "rename":
            self._rename(str(message.get("name") or ""), message.get("to"))
        elif kind == "delete":
            self._delete(str(message.get("name") or ""))
        elif kind == "strategy":
            self._set_strategy(str(message.get("name") or ""), bool(message.get("on")))

    def _hello(self, editor: bool) -> dict:
        name = str(getattr(self.broker, "name", "") or type(self.broker).__name__)
        server = str(getattr(self.broker, "trade_server", "") or "") if self._metatrader else ""
        return {
            "type": "hello",
            "edit": editor,
            "venue": {
                "name": name,
                "server": server,
                "label": _venue_label(name, server),
                "metatrader": self._metatrader,
            },
            "folder": str(self.folder),
            "strategy": _strategy_name(self.strategy),
            "defaults": {
                "history_days": HISTORY_DAYS,
                "balance": BALANCE,
                "leverage": LEVERAGE_METATRADER if self._metatrader else LEVERAGE_EXCHANGE,
                "commission": "per_lot" if self._metatrader else "percent",
                "ticks": [TICKS_VENUE, TICKS_CANDLES] if self._venue_ticks else [TICKS_CANDLES],
                "venue_ask": self._metatrader,
                "today": _date(_today_ms()),
            },
        }

    def _pick(self, symbol: str) -> dict:
        """A symbol's specification and the venue's costs, for the form."""
        symbol = symbol.strip()
        if not symbol:
            raise _Refused("Pick a symbol first.")
        try:
            info = self.broker.symbol_info(symbol)
        except (BrokerError, NotImplementedError) as exc:
            raise _Refused(f"{symbol}: {_words(exc)}") from None
        digits = int(info.digits)
        try:
            costs = self.broker.get_trading_costs(info.symbol)
            spread, commission = round(float(costs.spread), digits), float(costs.commission)
        except Exception:  # no quote now: the form keeps 0, which the person changes
            spread, commission = 0.0, 0.0
        return {
            "type": "symbol",
            "symbol": info.symbol,
            "description": info.description,
            "digits": digits,
            "currency": info.profit_currency,
            "volume_min": info.volume_min,
            "volume_step": info.volume_step,
            "spread": spread,
            # MetaTrader: money per lot, round turn; an exchange: % of each fill
            "commission": commission if self._metatrader else round(commission * 100, 6),
            "text": _spec_text(info, self._metatrader),
        }

    # ------------------------------------------------------------------
    # The list
    # ------------------------------------------------------------------

    def _rows(self) -> list[dict]:
        """Every saved backtest, newest opened first: from its folder's files, or
        from the session when it is open.  Nothing is replayed."""
        with self._lock:
            opened = {b.name: b for b in self._open.values()}
            busy = dict(self._busy)
        rows: list[dict] = []
        ids: dict[str, str] = {}
        paths = sorted(self.folder.iterdir()) if self.folder.is_dir() else []
        for path in paths:
            if path.name.startswith(("_", ".")) or not (path / SESSION_FILE).is_file():
                continue
            backtest = opened.get(path.name)
            try:
                if backtest is not None:
                    row = backtest.row(self.strategy is not None)
                else:
                    row = _file_row(path, self._venue, self.strategy is not None)
            except Exception as exc:  # a broken file: listed, with what is wrong
                row = {"name": path.name, "error": f"unreadable: {_words(exc)}"}
            row["busy"] = busy.get(path.name)
            if row.get("id") and ID_PATTERN.match(str(row["id"])):
                ids[row["id"]] = path.name
            rows.append(row)
        rows.sort(key=lambda r: (r.get("opened") or 0, r.get("created") or 0), reverse=True)
        with self._lock:
            for bid, backtest in self._open.items():
                ids[bid] = backtest.name
            self._ids = ids
        return rows

    def _send_list(self) -> None:
        self._server.send(PANEL, {"type": "list", "backtests": self._rows()})

    # ------------------------------------------------------------------
    # Jobs: one at a time
    # ------------------------------------------------------------------

    def _enqueue(self, kind: str, title: str, name: str | None, run: Callable) -> _Job:
        job = _Job(self, next(self._job_ids), kind, title, name, run)
        with self._lock:
            self._jobs.append(job)
        self._job_queue.put(job)
        self._send_jobs()
        return job

    def _job_loop(self) -> None:
        while True:
            job = self._job_queue.get()
            if job is None:
                return
            self._idle.clear()
            job.state, job.text = "running", "starting"
            self._send_jobs()
            try:
                job.run(job)
                job.state = "done"
            except Exception as exc:
                log.warning("manual backtest: %s failed: %s", job.title, exc)
                job.state = "failed"
                job.text = _words(exc)
            finally:
                with self._lock:
                    if job.name is not None:
                        self._busy.pop(job.name, None)
                    self._trim_jobs()
                self._idle.set()
                self._send_jobs()
                self._send_list()

    def _jobs_message(self) -> dict:
        with self._lock:
            return {"type": "jobs", "jobs": [job.as_dict() for job in self._jobs]}

    def _send_jobs(self) -> None:
        self._server.send(PANEL, self._jobs_message())

    def _claim(self, name: str, doing: str) -> None:
        """Mark a backtest busy, or refuse: one thing at a time is done to it."""
        with self._lock:
            if name in self._busy:
                raise _Refused(f"«{name}» is busy ({self._busy[name]}): wait until it is done.")
            self._busy[name] = doing

    # ------------------------------------------------------------------
    # Making a backtest
    # ------------------------------------------------------------------

    def _check_create(self, message: dict) -> dict:
        symbol = str(message.get("symbol") or "").strip()
        if not symbol:
            raise _Refused("Pick a symbol first.")
        start = _day_ms(message.get("start"), "Start")
        end = _day_ms(message.get("end"), "End")
        if end < start:
            raise _Refused(f"The end ({_date(end)}) is before the start ({_date(start)}).")
        if end > _today_ms():
            raise _Refused(f"{_date(end)} is after today: the venue has no candles there yet.")
        history = _whole(message.get("history_days", HISTORY_DAYS))
        ticks = message.get("ticks") or (TICKS_VENUE if self._venue_ticks else TICKS_CANDLES)
        if ticks not in (TICKS_VENUE, TICKS_CANDLES):
            raise _Refused("Ticks: «the venue's» or «made from 1m candles».")
        if ticks == TICKS_VENUE and not self._venue_ticks:
            raise _Refused(
                f"{_venue_label(self._venue, '')} has no ticks of its own: use ticks made from "
                "1m candles."
            )
        mode = message.get("size_mode") or SIZE_LOTS
        if mode not in SIZE_MODES:
            raise _Refused(
                "Default size: lots, % of balance at risk, money at risk or position value."
            )
        commission = _number(message.get("commission", 0), "Commission", "0 or more", 0, True)
        return {
            "symbol": symbol,
            "start_ms": start,
            "end_ms": end + DAY_MS - 1,
            "history_days": history,
            "balance": _number(message.get("balance"), "Initial balance", "a number above 0"),
            "leverage": _number(message.get("leverage"), "Leverage", "a number above 0"),
            "spread": _number(message.get("spread", 0), "Spread", "a price of 0 or more", 0, True),
            "commission": commission if self._metatrader else commission / 100,
            "ticks": ticks,
            "venue_ask": bool(message.get("venue_ask"))
            and ticks == TICKS_VENUE
            and self._metatrader,
            "default_size": [
                mode,
                _number(message.get("size_value"), "Default size", "a number above 0"),
            ],
            "strategy_on_charts": bool(message.get("strategy_on_charts"))
            and self.strategy is not None,
        }

    def _create_now(self, spec: dict, job: _Job) -> None:
        job.progress(f"{spec['symbol']}: the symbol's specification")
        info = self.broker.symbol_info(spec["symbol"])
        base = f"{safe_name(info.symbol)} {_date(spec['start_ms'])} to {_date(spec['end_ms'])}"
        with self._lock:
            name = base
            for copy in itertools.count(2):
                if not (self.folder / name).exists() and name not in self._busy:
                    break
                name = f"{base} ({copy})"
            self._busy[name] = "making"
            job.name = name
        session = ManualSession.create(
            self.folder / name,
            venue=self.broker,
            symbol=info.symbol,
            start_ms=spec["start_ms"],
            end_ms=spec["end_ms"],
            balance=spec["balance"],
            spread=spec["spread"],
            commission=spec["commission"],
            leverage=spec["leverage"],
            ticks=spec["ticks"],
            symbol_info=info,
            venue_ask=spec["venue_ask"],
            cache_dir=self.folder / "_data",
        )
        session._update_settings(
            history_days=spec["history_days"],
            default_size=spec["default_size"],
            strategy_on_charts=spec["strategy_on_charts"],
        )
        self._send_list()
        self._open_now(name, job, session)

    # ------------------------------------------------------------------
    # Opening a backtest
    # ------------------------------------------------------------------

    def _queue_open(self, name: str) -> None:
        path = self._folder_of(name)
        with self._lock:
            if any(b.name == name for b in self._open.values()):
                raise _Refused(f"«{name}» is open: its Chart and Report are in the list.")
        del path  # it exists: _folder_of checked its session.json
        self._claim(name, "opening")
        self._enqueue("open", name, name, lambda job: self._open_now(name, job))

    def _open_now(self, name: str, job: _Job, session: ManualSession | None = None) -> None:
        path = self.folder / name
        settings = session.settings if session is not None else read_json(path / SESSION_FILE)
        symbol = settings["symbol"]
        start, end = int(settings["start_ms"]), int(settings["end_ms"])
        here = _venue_of(settings) == self._venue
        cache = _cache_of(path, settings)
        source = self.broker if here else _cache_only(settings, cache)
        history = int(settings.get("history_days", HISTORY_DAYS))
        first = start - history * DAY_MS

        # The 1m candles from the history's start to the end, a month at a time
        months = month_spans(first, end)
        frames = []
        for number, (label, m_start, m_end) in enumerate(months, 1):
            job.progress(
                f"{symbol}: 1m candles {label} ({number} of {len(months)})", number - 1, len(months)
            )
            frames.append(
                candles_between(
                    source, symbol, max(m_start, first), min(m_end, end), "1m", cache_dir=cache
                )
            )
        full = [f for f in frames if not f.empty]
        candles = pd.concat(full, ignore_index=True) if full else frames[0]

        if session is None:
            records, _ = read_lines(path / JOURNAL_FILE)
            actions, _, clock = journal_state(
                records, int(settings.get("journal_lines", 0)), int(settings["clock_ms"])
            )
            clock = min(clock, end)
            # The venue's ticks up to where the replay stands, a day at a time; a day
            # that is not over yet is fetched by the session itself
            if settings.get("ticks") == TICKS_VENUE and clock >= start:
                days = list(range(start // DAY_MS * DAY_MS, clock // DAY_MS * DAY_MS + 1, DAY_MS))
                for number, day in enumerate(days, 1):
                    if not is_final(day + DAY_MS - 1):
                        continue
                    job.progress(
                        f"{symbol}: ticks {_date(day)} ({number} of {len(days)})",
                        number - 1,
                        len(days),
                    )
                    ticks_between(
                        source,
                        symbol,
                        max(day, start),
                        min(day + DAY_MS - 1, end),
                        source=TICKS_VENUE,
                        spread=float(settings["spread"]),
                        venue_ask=bool(settings.get("venue_ask")),
                        cache_dir=cache,
                    )
            count = len(actions)
            job.progress(
                f"{symbol}: the account made again from {count} action{'' if count == 1 else 's'}"
            )
            session = ManualSession.load(path, broker=source if here else None, cache_dir=cache)

        with self._lock:
            taken = set(self._open) | {i for i, n in self._ids.items() if n != name}
        bid = str(settings.get("id") or "")
        if not ID_PATTERN.match(bid) or bid in taken:
            bid = _new_id(taken)
        session._update_settings(id=bid, opened=int(time.time() * 1000))

        # The charts, made at where the replay stands (closed candles, and the
        # ticks of a minute begun): as charts.json keeps them, one 1m chart without it
        job.progress(f"{symbol}: the charts")
        replay = Replay(self, bid, session, Candles(candles))
        replay.build()
        backtest = _Open(self, bid, session, replay)
        with self._lock:
            self._open[bid] = backtest
            self._ids[bid] = name
        session._listen(backtest.changed)
        backtest.push_report()
        replay.start()
        backtest.whatif.start()
        replay.post("whatif_options")  # the bar's selector, now the what-if is there
        if session._whatif.shown is not None:  # the charts show a scenario (Part 9)
            backtest.whatif.request()
        if self.strategy is not None and session.settings.get("strategy_on_charts"):
            replay.post("strategy_setting", True)  # the walk, beside the replay (Part 8)
        if session.mismatches:
            more = (
                f" (and {len(session.mismatches) - 1} more)" if len(session.mismatches) > 1 else ""
            )
            job.text = f"Ready — changed since: {session.mismatches[0]}{more}"
        else:
            job.text = "Ready."
        job.done = job.total

    # ------------------------------------------------------------------
    # Extend, rename, delete
    # ------------------------------------------------------------------

    def _queue_extend(self, name: str, end_text: Any) -> None:
        path = self._folder_of(name)
        settings = read_json(path / SESSION_FILE)
        if _venue_of(settings) != self._venue:
            venue = _venue_label(
                str(settings.get("venue") or ""), settings.get("trade_server") or ""
            )
            raise _Refused(f"«{name}» is on {venue}: extend it from a program connected there.")
        day = _day_ms(end_text, "End")
        old = int(settings["end_ms"])
        if day + DAY_MS - 1 <= old:
            raise _Refused(
                f"The new end ({_date(day)}) is not after the end ({_date(old)}): the end can "
                "only move later."
            )
        if day > _today_ms():
            raise _Refused(f"{_date(day)} is after today: the venue has no candles there yet.")
        self._claim(name, "extending")
        self._enqueue(
            "extend", name, name, lambda job: self._extend_now(name, day + DAY_MS - 1, job)
        )

    def _extend_now(self, name: str, new_end: int, job: _Job) -> None:
        path = self.folder / name
        with self._lock:
            backtest = next((b for b in self._open.values() if b.name == name), None)
        if backtest is not None:
            old = backtest.session.end_ms
            backtest.session.extend(new_end)
            settings = backtest.session.settings
        else:
            settings = read_json(path / SESSION_FILE)
            old = int(settings["end_ms"])
            settings["end_ms"] = new_end
            write_json(path / SESSION_FILE, settings)
        symbol = settings["symbol"]
        cache = _cache_of(path, settings)
        months = month_spans(old + 1, new_end)
        for number, (label, m_start, m_end) in enumerate(months, 1):
            job.progress(
                f"{symbol}: 1m candles {label} ({number} of {len(months)})", number - 1, len(months)
            )
            candles_between(
                self.broker,
                symbol,
                max(m_start, old + 1),
                min(m_end, new_end),
                "1m",
                cache_dir=cache,
            )
        if backtest is not None:  # the replay goes on into the added days
            first = (
                int(settings["start_ms"]) - int(settings.get("history_days", HISTORY_DAYS)) * DAY_MS
            )
            frames = [
                candles_between(
                    self.broker, symbol, max(m_start, first), m_end, "1m", cache_dir=cache
                )
                for _, m_start, m_end in month_spans(first, new_end)
            ]
            full = [f for f in frames if not f.empty]
            if full:
                backtest.replay.post("extended", Candles(pd.concat(full, ignore_index=True)))
        job.text = f"It now ends on {_date(new_end)}."
        job.done = job.total

    def _rename(self, name: str, to: Any) -> None:
        to = str(to or "").strip()
        path = self._folder_of(name)
        if not to:
            raise _Refused("Give the new name.")
        if _BAD_NAME.search(to):
            raise _Refused('A name cannot hold \\ / : * ? " < > |.')
        if to.startswith(("_", ".")):
            raise _Refused("A name cannot start with _ or a dot.")
        if len(to) > NAME_MAX:
            raise _Refused(f"A name has at most {NAME_MAX} characters.")
        if to == name:
            return
        target = self.folder / to
        if target.exists():
            raise _Refused(f"A backtest named «{to}» exists already.")
        self._claim(name, "renaming")
        try:
            with self._lock:
                backtest = next((b for b in self._open.values() if b.name == name), None)
            if backtest is None:
                os.rename(path, target)
            else:
                session = backtest.session
                with session._lock:  # its saves wait, then write in the new folder
                    session.save()
                    os.rename(path, target)
                    session._move(target)
                # its pages: the new name on the chart page and on the report
                backtest.replay.post("renamed")
                self._server.send(page_channel(backtest.bid), {"type": "layout_changed"})
                for row in backtest.replay.layout()["rows"]:
                    for vid in row:
                        self._server.send(
                            chart_channel(backtest.bid, vid), {"type": "layout_changed"}
                        )
                backtest.push_report()
        finally:
            with self._lock:
                self._busy.pop(name, None)
        self._send_list()

    def _delete(self, name: str) -> None:
        path = self._folder_of(name)
        self._claim(name, "deleting")
        try:
            with self._lock:
                bid = next((i for i, b in self._open.items() if b.name == name), None)
                backtest = self._open.pop(bid, None) if bid is not None else None
            if backtest is not None:
                backtest.stop()
                self._server.close_backtest(backtest.bid)
            bin_ = self.folder / "_deleted"
            bin_.mkdir(parents=True, exist_ok=True)
            target = bin_ / name
            for copy in itertools.count(2):
                if not target.exists():
                    break
                target = bin_ / f"{name} ({copy})"
            os.rename(path, target)
        finally:
            with self._lock:
                self._busy.pop(name, None)
        self._send_list()

    # ------------------------------------------------------------------
    # For the replays (``_replay``)
    # ------------------------------------------------------------------

    def _queue_ticks(self, replay: Replay, day: int) -> None:
        """The venue's ticks of *day* for an open backtest's replay, fetched as a
        job (one at a time, as every download); the replay is told when done."""
        session = replay.session
        settings = session.settings
        symbol = settings["symbol"]
        start, end = int(settings["start_ms"]), int(settings["end_ms"])
        title = f"{symbol}: ticks {_date(day)}, for the replay"

        def run(job: _Job) -> None:
            error = None
            try:
                job.progress(title)
                ticks_between(
                    session._broker,
                    symbol,
                    max(day, start),
                    min(day + DAY_MS - 1, end),
                    source=TICKS_VENUE,
                    spread=float(settings["spread"]),
                    venue_ask=bool(settings.get("venue_ask")),
                    cache_dir=session._cache_dir,
                )
                job.text = "Ready."
            except Exception as exc:
                error = _words(exc)
                raise
            finally:
                replay.post("ticks_done", day, error)

        self._enqueue("ticks", title, None, run)

    def _after_pause(self, replay: Replay) -> None:
        """The replay paused or was moved: the report and the list follow."""
        with self._lock:
            backtest = self._open.get(replay.bid)
        if backtest is None or backtest.replay is not replay:
            return
        try:
            backtest.push_report()
        except Exception as exc:
            log.warning("manual backtest %s: the report: %s", backtest.name, exc)
        backtest.whatif.request()
        self._send_list()

    def _set_strategy(self, name: str, on: bool) -> None:
        """«Strategy on the charts» on a saved backtest (Q8.3 a): on, its strategy walks
        at each opening (and now, when it is open); off, it does not run there."""
        if self.strategy is None:
            raise _Refused("This program has no strategy.")
        path = self._folder_of(name)
        with self._lock:
            busy = self._busy.get(name)
            opened = next((b for b in self._open.values() if b.name == name), None)
        if busy:
            raise _Refused(f"«{name}» is busy ({busy}): wait until it is done.")
        if opened is not None:
            opened.session._update_settings(strategy_on_charts=on)
            opened.replay.post("strategy_setting", on)
        else:
            settings = read_json(path / SESSION_FILE)
            settings["strategy_on_charts"] = on
            write_json(path / SESSION_FILE, settings)
        self._send_list()

    def _walk_progressed(self, replay: Replay, walk: Any) -> None:
        """The strategy's walk in the panel's ACTIVITY (the walk's thread): a row of its
        own, beside the downloads, which it never holds up."""
        with self._lock:
            job = walk.job
            if walk.state == "walking" and (job is None or job.state != "running"):
                job = _Job(self, next(self._job_ids), "strategy",
                           f"{replay.symbol}: the strategy", None, lambda job: None)  # fmt: skip
                job.state = "running"
                walk.job = job
                self._jobs.append(job)
            if job is None:
                return
            if walk.state == "walking":
                job.text, job.done, job.total = walk.progress_text(), walk.done, walk.total
            elif job.state == "running":
                if walk.state == "done":
                    job.state, job.text = "done", "Ready."
                elif walk.state == "failed":
                    job.state, job.text = "failed", walk.text[:1].upper() + walk.text[1:]
                else:
                    job.state, job.text = "done", "Stopped."
                job.done = job.total
                self._trim_jobs()
        self._send_jobs()

    def _walk_ended(self, walk: Any) -> None:
        """«Strategy on the charts» turned off while it walked."""
        with self._lock:
            job = walk.job
            if job is None or job.state != "running":
                return
            job.state, job.text = "done", "Stopped: the strategy is off for this backtest."
            self._trim_jobs()
        self._send_jobs()

    def _trim_jobs(self) -> None:
        """The newest ``JOBS_KEPT`` finished jobs stay listed."""
        with self._lock:
            finished = [j for j in self._jobs if j.state in ("done", "failed")]
            for old in finished[:-JOBS_KEPT]:
                self._jobs.remove(old)

    def _folder_of(self, name: str) -> Path:
        if not name or name.startswith(("_", ".")) or _BAD_NAME.search(name):
            raise _Refused(f"No backtest «{name}» here.")
        path = self.folder / name
        if not (path / SESSION_FILE).is_file():
            raise _Refused(f"No backtest «{name}» here.")
        return path


# ---------------------------------------------------------------------------
# An open backtest
# ---------------------------------------------------------------------------


class _Open:
    """An open backtest: its session, its replay (the clock and the charts), and
    what its pages are sent."""

    def __init__(self, owner: ManualBacktest, bid: str, session: ManualSession, replay: Replay):
        self.owner = owner
        self.bid = bid
        self.session = session
        self.replay = replay
        self._timer: threading.Timer | None = None
        self._timer_lock = threading.Lock()
        self._stopped = False
        # The what-if (Part 9): its report page's section, and the scenario its
        # charts show; it works while a report page is open or a scenario is shown
        server = owner._server
        channel = report_channel(bid)
        self.whatif = WhatIfWorker(
            session,
            send=lambda message: server.send(channel, message),
            show=lambda payload: replay.post("whatif", payload),
            wanted=lambda: server.has_pages(channel),
            changed=lambda: replay.post("whatif_options"),
        )
        replay.whatif = self.whatif

    @property
    def name(self) -> str:
        return self.session.name

    def layout(self) -> dict:
        return self.replay.layout()

    def push_report(self) -> None:
        payload = build_report_payload(self.session.report())
        self.owner._server.send(report_channel(self.bid), {"type": "report_data", **payload})

    def changed(self) -> None:
        """The session closed a trade or went back (under its lock): the report and
        the list follow within about a second."""
        with self._timer_lock:
            if self._timer is not None or self._stopped:
                return
            self._timer = threading.Timer(REPORT_DELAY_S, self._follow)
            self._timer.daemon = True
            self._timer.start()

    def _follow(self) -> None:
        with self._timer_lock:
            self._timer = None
            if self._stopped:
                return
        try:
            self.push_report()
        except Exception as exc:
            log.warning("manual backtest %s: the report: %s", self.name, exc)
        self.whatif.request()
        self.owner._send_list()

    def stop(self) -> None:
        """Closed (deleted, or the program stops): saved, and no more updates."""
        with self._timer_lock:
            self._stopped = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        self.whatif.stop()
        self.replay.stop()
        self.session.save()

    def row(self, strategy: bool = False) -> dict:
        session = self.session
        settings = session.settings
        tickets = {t.trade_id for t in session.trades}
        return _row(
            session.name,
            settings,
            session.clock,
            len(tickets),
            session.balance - float(settings["balance"]),
            open_=True,
            other=False,
            strategy=strategy,
        ) | {"id": self.bid}


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


class _Job:
    """A download (making, opening, extending a backtest), with its progress."""

    def __init__(
        self,
        owner: ManualBacktest,
        number: int,
        kind: str,
        title: str,
        name: str | None,
        run: Callable[[_Job], None],
    ) -> None:
        self.owner = owner
        self.id = number
        self.kind = kind
        self.title = title
        self.name = name
        self.run = run
        self.state = "waiting"
        self.text = "waiting"
        self.done = 0
        self.total = 0

    def progress(self, text: str, done: int = 0, total: int = 0) -> None:
        self.text, self.done, self.total = text, done, total
        self.owner._send_jobs()

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "name": self.name,
            "state": self.state,
            "text": self.text,
            "done": self.done,
            "total": self.total,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wait() -> None:
    """Until Ctrl+C (the tests stand in for it)."""
    while True:
        time.sleep(1)


def _check_strategy(strategy: Any) -> Any:
    if strategy is None:
        return None
    if isinstance(strategy, type):
        if issubclass(strategy, BaseStrategy):
            return strategy
    elif callable(strategy) and not isinstance(strategy, BaseStrategy):
        if required_arguments(strategy) in (0, 1):  # v1.4.0: or a function of the backtest
            return strategy
    raise TypeError(
        "ManualBacktest: strategy must be a BaseStrategy subclass, or a function that returns "
        f"a strategy, got {strategy!r}; a function takes no argument, or one (the backtest)."
    )


def _check_strategy_parts(
    strategy: Any, config: Any, stepper: Any, charts: Any
) -> tuple[Any, Any, dict[str, Any] | None]:
    """``strategy_config``, ``strategy_stepper`` and ``strategy_charts``, checked."""
    if strategy is None and (config is not None or stepper is not None or charts is not None):
        raise ValueError(
            "ManualBacktest: strategy_config, strategy_stepper and strategy_charts belong to a "
            "strategy: give strategy= too."
        )
    if config is not None and not isinstance(config, SimulateConfig):
        if not callable(config) or required_arguments(config) != 1:
            raise TypeError(
                "ManualBacktest: strategy_config must be a SimulateConfig or a "
                f"function(backtest) that returns one, got {config!r}."
            )
    if stepper is not None and not callable(stepper):
        raise TypeError(
            "ManualBacktest: strategy_stepper must be a function(strategy, stepper), "
            f"got {stepper!r}."
        )
    if charts is None:
        return config, stepper, None
    if not isinstance(charts, dict) or not charts:
        raise TypeError(
            "ManualBacktest: strategy_charts must be a dict {name: function(strategy, chart)}, "
            f"got {charts!r}."
        )
    for name, function in charts.items():
        if not isinstance(name, str) or not name.strip() or len(name) > 40:
            raise ValueError(
                f"ManualBacktest: a strategy chart's name is 1 to 40 characters, got {name!r}."
            )
        if name in ("Signals", "Positions"):
            raise ValueError(
                f"ManualBacktest: {name!r} is a part of every strategy's menu: name the chart "
                "otherwise."
            )
        if not callable(function):
            raise TypeError(
                f"ManualBacktest: strategy_charts[{name!r}] must be a function(strategy, chart), "
                f"got {function!r}."
            )
    return config, stepper, dict(charts)


def _strategy_name(strategy: Any) -> str | None:
    if strategy is None:
        return None
    return str(getattr(strategy, "__name__", None) or type(strategy).__name__)


def _default_folder() -> Path:
    """``manual_backtests/`` beside the script that runs, else in the working folder."""
    script = getattr(sys.modules.get("__main__"), "__file__", None)
    base = Path(script).resolve().parent if script else Path.cwd()
    return base / "manual_backtests"


def _venue_label(name: str, server: str) -> str:
    if name.startswith("metatrader"):
        return f"MetaTrader · {server}" if server else "MetaTrader"
    labels = {"binance-spot": "Binance spot", "binance-futures": "Binance futures"}
    return labels.get(name, name)


def _venue_of(settings: dict) -> str:
    """The cache folder a backtest's venue has: ``metatrader-Alpari-MT5-Demo``."""
    venue = SimpleNamespace(
        name=str(settings.get("venue") or "?"), trade_server=settings.get("trade_server") or ""
    )
    return venue_folder(venue)


def _cache_of(path: Path, settings: dict) -> Path:
    """The backtest's cache, as ``session.json`` names it (``../_data``)."""
    cache = Path(settings.get("cache_dir") or "../_data")
    return cache if cache.is_absolute() else (path / cache).resolve()


def _cache_only(settings: dict, cache: Path) -> Any:
    from ._session import _CacheOnly

    return _CacheOnly(settings, cache)


def _file_row(path: Path, venue: str, strategy: bool = False) -> dict:
    """A backtest that is not open, from its files: its journal's check lines give
    its closes and the balance after them."""
    settings = read_json(path / SESSION_FILE)
    records, _ = read_lines(path / JOURNAL_FILE)
    _, checks, clock = journal_state(
        records, int(settings.get("journal_lines", 0)), int(settings["clock_ms"])
    )
    clock = min(clock, int(settings["end_ms"]))
    closes = [check for check in checks if int(check["at"]) <= clock]
    net = float(closes[-1]["balance"]) - float(settings["balance"]) if closes else 0.0
    return _row(
        path.name,
        settings,
        clock,
        len({int(check["ticket"]) for check in closes}),
        net,
        open_=False,
        other=_venue_of(settings) != venue,
        strategy=strategy,
    ) | {"id": settings.get("id")}


def _row(
    name: str,
    settings: dict,
    clock: int,
    trades: int,
    net: float,
    *,
    open_: bool,
    other: bool,
    strategy: bool = False,
) -> dict:
    start, end = int(settings["start_ms"]), int(settings["end_ms"])
    return {
        "name": name,
        "symbol": settings.get("symbol"),
        "venue": _venue_label(str(settings.get("venue") or ""), settings.get("trade_server") or ""),
        "other_venue": other,
        "start": _date(start),
        "end": _date(end),
        "clock": "not started" if clock < start else _minute(clock),
        "trades": trades,
        "net": round(net, 2),
        "currency": settings.get("currency") or "",
        "opened": settings.get("opened"),
        "created": settings.get("created"),
        "open": open_,
    } | (
        # Only when the program has a strategy: whether this backtest shows it (Part 8)
        {"strategy": bool(settings.get("strategy_on_charts"))}
        if strategy
        else {}
    )


def _saved_charts(path: Path) -> dict:
    """A closed backtest's ``charts.json``, or nothing."""
    try:
        doc = read_json(path / CHARTS_FILE)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _layout(name: str, symbol: str, doc: dict) -> dict:
    """The chart page's layout (``ChartPage``'s shape) of a backtest that is not
    open: its charts as ``charts.json`` keeps them, one 1m chart without it."""
    charts = {
        vid: spec["timeframe"]
        for vid, spec in (doc.get("charts") or {}).items()
        if isinstance(spec, dict) and spec.get("timeframe") in TIMEFRAMES
    }
    rows = doc.get("rows") if isinstance(doc.get("rows"), list) else []
    rows = [[v for v in row if v in charts] for row in rows if isinstance(row, list)]
    rows = [row for row in rows if row]
    placed = {v for row in rows for v in row}
    rows += [[v] for v in sorted(charts, key=_view_number) if v not in placed]
    if not charts:
        charts, rows = {"v1": "1m"}, [["v1"]]
    return {
        "title": name,
        "theme": "dark",
        "sync": {"time": True, "crosshair": True},
        "stackUpright": True,
        "rows": rows,
        "views": [
            {"id": vid, "title": f"{symbol} {charts[vid]}"}
            for vid in sorted(charts, key=_view_number)
        ],
        "replay": "server",
        "sizes": None,
    }


def _new_id(taken: set[str]) -> str:
    while True:
        bid = secrets.token_hex(4)
        if bid not in taken:
            return bid


def _today_ms() -> int:
    """The newest day a venue can have stamped: its clock is within 14 h of UTC."""
    now = _download._now_ms() + _AHEAD_MS
    return now // DAY_MS * DAY_MS


def _date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _minute(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _day_ms(text: Any, what: str) -> int:
    """A date «YYYY-MM-DD», as the venue stamps its midnight."""
    text = str(text or "").strip()
    if not _DATE.match(text):
        raise _Refused(f"{what}: give a date as YYYY-MM-DD.")
    try:
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise _Refused(f"{what}: {text} is not a date.") from None
    return int(day.timestamp() * 1000)


def _number(value: Any, what: str, rule: str, low: float = 0.0, equal: bool = False) -> float:
    """A number above *low* (or equal to it, when *equal*); refused in words otherwise."""
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError):
        raise _Refused(f"{what}: {rule}, got {_shown(value)}.") from None
    if not math.isfinite(number) or number < low or (number == low and not equal):
        raise _Refused(f"{what}: {rule}, got {_shown(value)}.")
    return number


def _whole(value: Any) -> int:
    rule = "History before the start: a whole number of days from 0 to 365"
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError):
        raise _Refused(f"{rule}, got {_shown(value)}.") from None
    if not number.is_integer() or not 0 <= number <= 365:
        raise _Refused(f"{rule}, got {_shown(value)}.")
    return int(number)


def _shown(value: Any) -> str:
    """A value as a refusal quotes it: ``nothing`` for an empty field."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "nothing"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value)}"
    return str(value)


def _amount(value: float) -> str:
    """A volume as people write it: 100,000 · 0.01 · 0.00001."""
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:.10f}".rstrip("0").rstrip(".")


def _spec_text(info: Any, metatrader: bool) -> str:
    head = f"{info.symbol} — {info.description}" if info.description else str(info.symbol)
    if metatrader:
        size = (
            f"contract {_amount(info.contract_size)}, lots from {_amount(info.volume_min)} "
            f"in steps of {_amount(info.volume_step)}"
        )
    else:
        size = (
            f"quantities from {_amount(info.volume_min)} {info.base_currency} in steps of "
            f"{_amount(info.volume_step)}"
        )
    return f"{head}: {info.digits} digits, {size}, profit in {info.profit_currency}"


def _words(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__
