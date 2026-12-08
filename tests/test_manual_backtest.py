"""
The manual backtest's panel and server (v1.4.0): ``AlgoTradeKit.ManualBacktest``.

One server, one port: the panel at ``/``, each open backtest's chart page at
``/s/<id>/`` and its report at ``/s/<id>/report/``, every socket with an outbox of
its own.  A real server on a free port, websocket clients, and the fake MetaTrader
terminal of ``test_data_ticks`` (no terminal, no network) with the XAUUSD candles
of 2026-11-03 13:59–15:00, a symbol list and the venue's costs.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
import types
import urllib.error
import urllib.request

import pytest
from test_data_ticks import FakeTerminal, candle, ms
from test_simulate_orders import _NOV3, _T0, _at, _buy
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

import AlgoTradeKit
import AlgoTradeKit.data._download as download
import AlgoTradeKit.manual._backtest as backtest_module
import AlgoTradeKit.manual._server as server_module
from AlgoTradeKit.broker import BrokerError, NotSupportedError, SymbolInfo, TradingCosts
from AlgoTradeKit.manual import ManualBacktest, ManualSession
from AlgoTradeKit.manual._symbols import SymbolBook, group_of
from AlgoTradeKit.simulate import Target
from AlgoTradeKit.strategy.builtin import MACDCrossoverStrategy

_MIN = 60_000
_END = _at("15:00") + 59_999
NAME = "XAUUSD 2026-11-03 to 2026-11-03"

PATHS = {
    "XAUUSD": ("Metals\\Spot Metals\\XAUUSD", "Gold (Spot)", 2, 100.0),
    "EURUSD": ("Forex\\Fx Majors\\EURUSD", "Euro vs US Dollar", 5, 100_000.0),
    "US30": ("Indices\\Indices CFD 1\\US30", "Wall Street 30", 1, 1.0),
}

FORM = dict(
    type="create",
    symbol="XAUUSD",
    start="2026-11-03",
    end="2026-11-03",
    history_days=0,
    balance=10_000,
    leverage=100,
    spread=0.30,
    commission=0,
    ticks="candles",
    size_mode="lots",
    size_value=0.01,
)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05 12:00 UTC: November is over) and no pause
    between the fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


class Venue(FakeTerminal):
    """The fake terminal with a symbol list, each symbol's path and the costs."""

    def __init__(self, *args, paths=None, **kw):
        super().__init__(*args, **kw)
        self.paths = dict(PATHS if paths is None else paths)

    def list_symbols(self, group="*"):
        self.calls.append(("symbols", group))
        return list(self.paths)

    def symbol_info(self, symbol):
        self.calls.append(("info", symbol))
        if symbol not in self.paths:
            raise BrokerError(f"symbol_info failed: no symbol {symbol}")
        path, description, digits, contract = self.paths[symbol]
        return SymbolInfo(
            symbol,
            description,
            path,
            digits,
            10.0**-digits,
            contract,
            0.01,
            0.01,
            100.0,
            symbol[:3],
            "USD",
        )

    def get_trading_costs(self, symbol):
        return TradingCosts(commission_type="per_lot", commission=0.0, spread=0.1)


def _venue(**kw) -> Venue:
    rows = [candle(_T0 + i * _MIN, o, h, lo, c, n) for i, (_, o, h, lo, c, n) in enumerate(_NOV3)]
    return Venue(rows, **kw)


@pytest.fixture()
def folder(tmp_path):
    return tmp_path / "manual_backtests"


@pytest.fixture()
def make(folder):
    made = []

    def make(venue=None, **kw):
        backtest = ManualBacktest(venue or _venue(), folder=folder, **kw)
        backtest.start(open_browser=False)
        made.append(backtest)
        return backtest

    yield make
    for backtest in made:
        backtest.stop()


class Socket:
    """A page's socket: reads until the message a test waits for."""

    def __init__(self, backtest, path="/ws", key=None):
        query = f"{'&' if '?' in path else '?'}key={key}" if key else ""
        self.ws = connect(f"ws://127.0.0.1:{backtest._server.port}{path}{query}")
        self.seen = []

    def until(self, kind, test=lambda m: True, timeout=15.0):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no {kind!r} in time; seen {[m['type'] for m in self.seen]}")
            try:
                message = json.loads(self.ws.recv(timeout=left))
            except TimeoutError:
                continue
            self.seen.append(message)
            if message["type"] == kind and test(message):
                return message

    def send(self, **message):
        self.ws.send(json.dumps(message))

    def close(self):
        self.ws.close()


def _strict(text):
    """*text* read as a page reads it: ``JSON.parse`` knows no NaN and no Infinity."""

    def refuse(word):
        raise AssertionError(f"a page cannot read {word}: not JSON")

    return json.loads(text, parse_constant=refuse)


def _row(listing, name):
    return next((b for b in listing["backtests"] if b["name"] == name), None)


def _open_row(panel, name=NAME):
    """The list once *name* is open (its Chart and Report links are there)."""
    listing = panel.until("list", lambda m: (_row(m, name) or {}).get("open"))
    return _row(listing, name)


def _create(panel, name=NAME, **changes) -> dict:
    panel.send(**{**FORM, **changes})
    return _open_row(panel, name)


def _get(backtest, path):
    url = f"http://127.0.0.1:{backtest._server.port}{path}"
    with urllib.request.urlopen(url) as answer:
        return answer.status, answer.geturl(), answer.read().decode("utf-8")


def _status(backtest, path):
    try:
        return _get(backtest, path)[0]
    except urllib.error.HTTPError as error:
        return error.code


def _q61():
    return _buy(
        stop_loss=3897.31,
        targets=(Target(3901.31, 0.5), Target(3903.31)),
        stop_to_entry_after_tp1=True,
    )


def _traded(folder, venue=None):
    """A backtest made by a script (Part 4) and traded: Q6.1's buy, +$60 in two slices."""
    venue = venue or _venue()
    session = ManualSession.create(
        folder / "XAUUSD 2026-11-03",
        venue=venue,
        symbol="XAUUSD",
        start_ms=_at("13:59"),
        end_ms=_END,
        balance=10_000,
        spread=0.30,
        commission=0.0,
        leverage=100,
        ticks="candles",
        symbol_info=venue.symbol_info("XAUUSD"),
    )
    session.advance(_at("14:07") - 1)
    session.place(_q61())
    session.advance(_END)
    session.save()
    return session


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------


class TestThePanel:
    def test_what_a_panel_is_sent_first(self, make):
        backtest = make()
        panel = Socket(backtest)
        hello = panel.until("hello")
        assert hello["edit"] is True
        assert hello["venue"] == {
            "name": "metatrader",
            "server": "Alpari-MT5-Demo",
            "label": "MetaTrader · Alpari-MT5-Demo",
            "metatrader": True,
        }
        assert hello["defaults"] == {
            "history_days": 30,
            "balance": 10_000.0,
            "leverage": 100.0,
            "commission": "per_lot",
            "ticks": ["venue", "candles"],
            "venue_ask": True,
            "today": "2026-12-06",  # this machine's 12:00 UTC + 14 h
        }
        assert hello["strategy"] is None
        assert panel.until("list")["backtests"] == []
        assert panel.until("jobs")["jobs"] == []
        panel.close()

    def test_the_list_is_read_from_the_folders_without_a_replay(self, make, folder):
        _traded(folder)
        (folder / "_data").mkdir(exist_ok=True)
        (folder / "_deleted" / "old").mkdir(parents=True)
        (folder / "notes").mkdir()
        (folder / ".hidden").mkdir()
        venue = _venue()
        backtest = make(venue)
        panel = Socket(backtest)
        [row] = panel.until("list")["backtests"]
        assert row == {
            "name": "XAUUSD 2026-11-03",
            "id": None,
            "symbol": "XAUUSD",
            "venue": "MetaTrader · Alpari-MT5-Demo",
            "other_venue": False,
            "start": "2026-11-03",
            "end": "2026-11-03",
            "clock": "2026-11-03 15:00",
            "trades": 1,  # one position, closed in two slices
            "net": 60.0,
            "currency": "USD",
            "opened": None,
            "created": row["created"],
            "open": False,
            "busy": None,
        }
        assert venue.asked("candles") == [] and venue.asked("ticks") == []
        panel.close()

    def test_create_makes_the_folder_and_opens_it(self, make, folder):
        backtest = make()
        panel = Socket(backtest)
        row = _create(panel, size_mode="risk_percent", size_value=1.5)
        assert row["open"] is True and len(row["id"]) == 8
        texts = [job["text"] for m in panel.seen if m["type"] == "jobs" for job in m["jobs"]]
        assert "XAUUSD: 1m candles 2026-11 (1 of 1)" in texts
        assert texts[-1] == "Ready."
        settings = json.loads((folder / NAME / "session.json").read_text())
        assert settings["id"] == row["id"]
        assert (settings["start_ms"], settings["end_ms"]) == (ms(2026, 11, 3), ms(2026, 11, 4) - 1)
        assert settings["history_days"] == 0
        assert settings["default_size"] == ["risk_percent", 1.5]
        assert settings["strategy_on_charts"] is False
        assert settings["spread"] == 0.30 and settings["commission"] == 0.0
        assert settings["leverage"] == 100.0 and settings["ticks"] == "candles"
        assert settings["cache_dir"] == "../_data"
        assert settings["opened"] > 0
        panel.close()

    def test_a_name_that_is_taken_gets_a_number(self, make, folder):
        backtest = make()
        panel = Socket(backtest)
        _create(panel)
        _create(panel, name=f"{NAME} (2)")
        assert sorted(p.name for p in folder.iterdir() if not p.name.startswith("_")) == [
            NAME,
            f"{NAME} (2)",
        ]
        panel.close()

    @pytest.mark.parametrize(
        ("changes", "text"),
        [
            ({"symbol": ""}, "Pick a symbol first."),
            ({"start": "3 Nov"}, "Start: give a date as YYYY-MM-DD."),
            ({"start": "2026-11-31"}, "Start: 2026-11-31 is not a date."),
            ({"end": "2026-11-02"}, "The end (2026-11-02) is before the start (2026-11-03)."),
            (
                {"end": "2026-12-07"},
                "2026-12-07 is after today: the venue has no candles there yet.",
            ),
            ({"balance": 0}, "Initial balance: a number above 0, got 0."),
            ({"balance": None}, "Initial balance: a number above 0, got nothing."),
            ({"leverage": -5}, "Leverage: a number above 0, got -5."),
            ({"spread": -0.1}, "Spread: a price of 0 or more, got -0.1."),
            (
                {"history_days": 400},
                "History before the start: a whole number of days from 0 to 365, got 400.",
            ),
            ({"size_value": 0}, "Default size: a number above 0, got 0."),
            (
                {"size_mode": "contracts"},
                "Default size: lots, % of balance at risk, money at risk or position value.",
            ),
            ({"ticks": "seconds"}, "Ticks: «the venue's» or «made from 1m candles»."),
        ],
    )
    def test_the_forms_refusals(self, make, folder, changes, text):
        backtest = make()
        panel = Socket(backtest)
        panel.send(**{**FORM, **changes})
        assert panel.until("refused")["text"] == text
        assert not folder.exists() or [p for p in folder.iterdir() if p.name != "_data"] == []
        panel.close()

    def test_a_symbol_the_venue_does_not_have_fails_the_job_in_its_words(self, make):
        backtest = make()
        panel = Socket(backtest)
        panel.send(**{**FORM, "symbol": "XAGUSD"})
        jobs = panel.until("jobs", lambda m: m["jobs"] and m["jobs"][-1]["state"] == "failed")
        assert jobs["jobs"][-1]["text"] == "symbol_info failed: no symbol XAGUSD"
        panel.close()

    def test_a_pick_gives_the_specification_and_the_costs(self, make):
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="pick", symbol="EURUSD")
        picked = panel.until("symbol")
        assert picked["text"] == (
            "EURUSD — Euro vs US Dollar: 5 digits, contract 100,000, lots from 0.01 in steps "
            "of 0.01, profit in USD"
        )
        assert (picked["spread"], picked["commission"], picked["currency"]) == (0.1, 0.0, "USD")
        panel.send(type="pick", symbol="NOPE")
        assert panel.until("refused")["text"] == "NOPE: symbol_info failed: no symbol NOPE"
        panel.close()


# ---------------------------------------------------------------------------
# An open backtest's pages
# ---------------------------------------------------------------------------


class TestTheChartPage:
    def test_its_addresses_and_its_chart(self, make):
        backtest = make()
        panel = Socket(backtest)
        # The history (one day) holds the candles of 3 November; the replay starts on the 4th
        row = _create(
            panel,
            name="XAUUSD 2026-11-04 to 2026-11-04",
            start="2026-11-04",
            end="2026-11-04",
            history_days=1,
        )
        bid = row["id"]
        status, url, page = _get(backtest, f"/s/{bid}?key=abc")
        assert status == 200 and url.endswith(f"/s/{bid}/?key=abc") and "CHART PAGE SHELL" in page
        assert "function wsConnect" in _get(backtest, f"/s/{bid}/view")[2]
        layout = json.loads(_get(backtest, f"/s/{bid}/layout")[2])
        assert layout["title"] == "XAUUSD 2026-11-04 to 2026-11-04"
        assert (layout["rows"], layout["views"]) == ([["v1"]], [{"id": "v1", "title": "XAUUSD 1m"}])
        status, url, page = _get(backtest, f"/s/{bid}/report")
        assert url.endswith(f"/s/{bid}/report/") and "report_data" in page

        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        init = chart.until("init")
        assert (init["title"], init["pricePrecision"], init["candleCountLimit"]) == (
            "XAUUSD 1m",
            2,
            20_000,
        )
        assert len(init["bars"]) == len(_NOV3)
        assert init["bars"][-1]["time"] == _at("15:00") // 1000
        assert chart.until("access") == {"type": "access", "edit": True}
        chart.send(type="set_timeframe", tf="15m")  # the chart's own handler answers
        assert chart.until("init")["displayTimeframe"] == "15m"
        chart.close()
        panel.close()

    def test_only_the_candles_that_closed_before_the_replays_time(self, make, folder):
        _traded(folder)  # its replay stands at 15:00:59.999
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        bid = _open_row(panel, "XAUUSD 2026-11-03")["id"]
        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        bars = chart.until("init")["bars"]
        assert [bars[0]["time"], bars[-1]["time"]] == [_at("13:59") // 1000, _at("15:00") // 1000]
        chart.close()
        panel.close()

    def test_an_unknown_backtest_is_not_found(self, make):
        backtest = make()
        for path in (
            "/s/abcd1234/",
            "/s/abcd1234/view",
            "/s/abcd1234/layout",
            "/s/abcd1234/report/",
            "/s/../etc/",
            "/s/ABCD1234/",
        ):
            assert _status(backtest, path) == 404, path

    def test_a_page_of_a_backtest_that_is_not_open_waits_for_it(self, make, folder):
        _traded(folder)
        first = make()
        panel = Socket(first)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        bid = _open_row(panel, "XAUUSD 2026-11-03")["id"]
        panel.close()
        first.stop()

        second = make()
        assert _status(second, f"/s/{bid}/") == 200  # known: on the disk
        page = Socket(second, f"/s/{bid}/ws?view=v1")
        with pytest.raises(ConnectionClosed) as closed:
            page.ws.recv(timeout=5)
        assert closed.value.rcvd.code == 1013  # not open: the page tries again
        panel = Socket(second)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        assert _open_row(panel, "XAUUSD 2026-11-03")["id"] == bid  # the same address
        again = Socket(second, f"/s/{bid}/ws?view=v1")
        assert again.until("init")["title"] == "XAUUSD 1m"
        again.close()
        panel.close()


class TestTheReport:
    def test_it_follows_the_trades_as_they_close(self, make):
        backtest = make()
        panel = Socket(backtest)
        bid = _create(panel)["id"]
        report = Socket(backtest, f"/s/{bid}/report/ws")
        first = report.until("report_data")
        assert first["summary"]["total_trades"] == 0
        assert first["config"]["config_id"] == NAME
        assert first["has_chart"] is False

        session = backtest._open[bid].session
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_END)
        after = report.until("report_data", lambda m: m["summary"]["total_trades"] == 2)
        assert after["summary"]["total_pnl"] == pytest.approx(60.0)
        row = _row(panel.until("list", lambda m: _row(m, NAME)["trades"] == 1), NAME)
        assert (row["trades"], row["net"], row["clock"]) == (1, 60.0, "2026-11-03 15:00")

        session.go_back(_at("14:05"))  # the trade was placed at 14:06:59.999
        report.until("report_data", lambda m: m["summary"]["total_trades"] == 0)
        report.close()
        panel.close()

    def test_every_socket_gets_every_message_in_order(self, make):
        backtest = make()
        panel = Socket(backtest)
        bid = _create(panel)["id"]
        pages = [Socket(backtest, f"/s/{bid}/report/ws") for _ in range(2)]
        for page in pages:
            page.until("report_data")
        for n in range(30):
            backtest._server.send(("report", bid), {"type": "report_data", "n": n})
        for page in pages:
            got = [page.until("report_data")["n"] for _ in range(30)]
            assert got == list(range(30))
            page.close()
        panel.close()

    def test_what_a_page_is_sent_is_strict_json(self, make):
        """A backtest with no trade has a profit factor of inf: Python wrote it as
        Infinity, the page's JSON.parse refused the whole message, and the report
        stayed on «Loading report data…».  A number that is not finite goes as null."""
        backtest = make()
        panel = Socket(backtest)
        bid = _create(panel)["id"]
        port = backtest._server.port
        page = connect(f"ws://127.0.0.1:{port}/s/{bid}/report/ws", max_size=None)
        first = _strict(page.recv(timeout=15))
        assert (first["type"], first["summary"]["total_trades"]) == ("report_data", 0)
        assert first["summary"]["profit_factor"] is None

        odd = {"a": float("inf"), "b": [float("nan"), 1.5], "c": {"d": float("-inf")}}
        backtest._server.send(("report", bid), {"type": "report_data", **odd})
        got = _strict(page.recv(timeout=15))
        while got["type"] != "report_data":  # a heartbeat
            got = _strict(page.recv(timeout=15))
        assert (got["a"], got["b"], got["c"]) == (None, [None, 1.5], {"d": None})
        page.close()
        panel.close()


# ---------------------------------------------------------------------------
# Open, Extend, Rename, Delete
# ---------------------------------------------------------------------------


class TestTheActions:
    def test_open_after_a_restart_makes_the_same_account(self, make, folder):
        _traded(folder)
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        row = _open_row(panel, "XAUUSD 2026-11-03")
        texts = [job["text"] for m in panel.seen if m["type"] == "jobs" for job in m["jobs"]]
        assert "XAUUSD: the account made again from 1 action" in texts
        assert (row["trades"], row["net"]) == (1, 60.0)
        report = Socket(backtest, f"/s/{row['id']}/report/ws")
        assert report.until("report_data")["summary"]["total_pnl"] == pytest.approx(60.0)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        assert panel.until("refused")["text"] == (
            "«XAUUSD 2026-11-03» is open: its Chart and Report are in the list."
        )
        report.close()
        panel.close()

    def test_extend_moves_the_end_of_a_closed_and_of_an_open_backtest(self, make, folder):
        _traded(folder)
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="extend", name="XAUUSD 2026-11-03", end="2026-11-05")
        panel.until("list", lambda m: _row(m, "XAUUSD 2026-11-03")["end"] == "2026-11-05")
        settings = json.loads((folder / "XAUUSD 2026-11-03" / "session.json").read_text())
        assert settings["end_ms"] == ms(2026, 11, 6) - 1
        panel.send(type="extend", name="XAUUSD 2026-11-03", end="2026-11-04")
        assert panel.until("refused")["text"] == (
            "The new end (2026-11-04) is not after the end (2026-11-05): the end can only move "
            "later."
        )
        panel.send(type="extend", name="XAUUSD 2026-11-03", end="2026-12-10")
        assert panel.until("refused")["text"] == (
            "2026-12-10 is after today: the venue has no candles there yet."
        )

        bid = _create(panel)["id"]
        panel.send(type="extend", name=NAME, end="2026-11-04")
        panel.until("list", lambda m: _row(m, NAME)["end"] == "2026-11-04")
        assert backtest._open[bid].session.end_ms == ms(2026, 11, 5) - 1
        assert (folder / NAME).is_dir()  # the name stays
        panel.close()

    def test_rename_a_closed_and_an_open_backtest(self, make, folder):
        _traded(folder)
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="rename", name="XAUUSD 2026-11-03", to="Gold, my first")
        panel.until("list", lambda m: _row(m, "Gold, my first") is not None)
        assert not (folder / "XAUUSD 2026-11-03").exists()

        bid = _create(panel)["id"]
        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("access")
        panel.send(type="rename", name=NAME, to="Gold, the second")
        row = _row(
            panel.until("list", lambda m: _row(m, "Gold, the second") is not None),
            "Gold, the second",
        )
        assert (row["id"], row["open"]) == (bid, True)  # its pages keep their address
        chart.until("layout_changed")
        session = backtest._open[bid].session
        session.advance(_at("14:07") - 1)
        session.place(_q61())  # written in the renamed folder
        lines = (folder / "Gold, the second" / "journal.jsonl").read_text().splitlines()
        assert json.loads(lines[-1])["action"] == "place"
        assert json.loads(_get(backtest, f"/s/{bid}/layout")[2])["title"] == "Gold, the second"
        chart.close()

        for to, text in [
            ("Gold, my first", "A backtest named «Gold, my first» exists already."),
            ("a/b", 'A name cannot hold \\ / : * ? " < > |.'),
            ("_hidden", "A name cannot start with _ or a dot."),
            ("x" * 121, "A name has at most 120 characters."),
        ]:
            panel.send(type="rename", name="Gold, the second", to=to)
            assert panel.until("refused")["text"] == text
        panel.close()

    def test_delete_moves_the_folder_aside_and_closes_its_pages(self, make, folder):
        backtest = make()
        panel = Socket(backtest)
        bid = _create(panel)["id"]
        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("access")
        panel.send(type="delete", name=NAME)
        panel.until("list", lambda m: _row(m, NAME) is None)
        assert (folder / "_deleted" / NAME / "session.json").is_file()
        with pytest.raises(ConnectionClosed):
            while True:
                chart.ws.recv(timeout=5)
        assert _status(backtest, f"/s/{bid}/") == 404

        _create(panel)  # the same range again: deleted again, as « (2)» there
        panel.send(type="delete", name=NAME)
        panel.until("list", lambda m: _row(m, NAME) is None)
        assert sorted(p.name for p in (folder / "_deleted").iterdir()) == [NAME, f"{NAME} (2)"]
        panel.send(type="delete", name=NAME)
        assert panel.until("refused")["text"] == f"No backtest «{NAME}» here."
        panel.close()


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------


class TestTheKey:
    def test_a_page_without_the_key_only_looks(self, make, folder):
        backtest = make(key="s3cret word")
        assert backtest.url.endswith("/?key=s3cret%20word")
        editor = Socket(backtest, key="s3cret%20word")
        assert editor.until("hello")["edit"] is True
        bid = _create(editor)["id"]

        looker = Socket(backtest)
        assert looker.until("hello")["edit"] is False
        row = _row(looker.until("list"), NAME)
        assert (row["open"], row["id"]) == (True, bid)  # it sees the links
        for message in (
            FORM,
            {"type": "open", "name": NAME},
            {"type": "extend", "name": NAME, "end": "2026-11-04"},
            {"type": "rename", "name": NAME, "to": "x"},
            {"type": "delete", "name": NAME},
            {"type": "refresh_symbols"},
        ):
            looker.send(**message)
            assert looker.until("refused")["text"] == "This page only looks: open it with its key."
        assert (folder / NAME).is_dir()

        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        assert chart.until("access") == {"type": "access", "edit": False}
        chart.close()
        chart = Socket(backtest, f"/s/{bid}/ws?view=v1", key="s3cret%20word")
        assert chart.until("access") == {"type": "access", "edit": True}
        chart.close()
        looker.close()
        editor.close()


# ---------------------------------------------------------------------------
# The venue's symbols
# ---------------------------------------------------------------------------


class TestTheSymbols:
    def test_metatraders_paths_are_read_once_and_kept(self, make, folder):
        venue = _venue()
        backtest = make(venue)
        panel = Socket(backtest)
        snapshot = panel.until("symbols")
        if not snapshot["done"]:
            panel.until("symbols_update", lambda m: m["done"])
        backtest.stop()
        kept = json.loads(
            (folder / "_data" / "metatrader-Alpari-MT5-Demo" / "symbols.json").read_text()
        )
        assert kept["symbols"] == {
            "EURUSD": ["Euro vs US Dollar", "Forex\\Fx Majors"],
            "US30": ["Wall Street 30", "Indices\\Indices CFD 1"],
            "XAUUSD": ["Gold (Spot)", "Metals\\Spot Metals"],
        }
        assert sorted(call[1] for call in venue.asked("info")) == ["EURUSD", "US30", "XAUUSD"]

        later = _venue(
            paths={**PATHS, "XAGUSD": ("Metals\\Spot Metals\\XAGUSD", "Silver", 3, 5000.0)}
        )
        backtest = make(later)
        panel = Socket(backtest)
        done = panel.until("symbols")
        if not done["done"]:
            done = panel.until("symbols_update", lambda m: m["done"])
        assert [call[1] for call in later.asked("info")] == ["XAGUSD"]  # only the new name
        panel.close()

    def test_the_search_is_read_first_and_nothing_beside_a_download(self, tmp_path):
        venue = _venue()
        idle = threading.Event()
        messages = []
        book = SymbolBook(venue, tmp_path, on_change=messages.append, idle=idle)
        book.start()
        try:
            for _ in range(200):
                if book.snapshot()["total"] == 3:
                    break
                time.sleep(0.01)
            time.sleep(0.2)
            assert venue.asked("info") == []  # a download runs: nothing is read
            book.prefer(["XAUUSD", "nope"])
            idle.set()
            for _ in range(500):
                if book.snapshot()["done"]:
                    break
                time.sleep(0.01)
            assert [call[1] for call in venue.asked("info")] == ["XAUUSD", "EURUSD", "US30"]
            assert book.snapshot()["symbols"] == [
                ["EURUSD", "Euro vs US Dollar", "Forex\\Fx Majors"],
                ["US30", "Wall Street 30", "Indices\\Indices CFD 1"],
                ["XAUUSD", "Gold (Spot)", "Metals\\Spot Metals"],
            ]
            book.refresh()  # ↻: every path again
            for _ in range(500):
                if len(venue.asked("info")) == 6 and book.snapshot()["done"]:
                    break
                time.sleep(0.01)
            assert len(venue.asked("info")) == 6
        finally:
            book.stop()

    def test_a_venue_that_lists_no_symbols_says_so(self, tmp_path):
        class Quiet(Venue):
            def list_symbols(self, group="*"):
                raise NotSupportedError("not here")

        messages = []
        idle = threading.Event()
        idle.set()
        book = SymbolBook(Quiet([]), tmp_path, on_change=messages.append, idle=idle)
        book.start()
        try:
            for _ in range(200):
                if messages:
                    break
                time.sleep(0.01)
            assert messages[-1]["error"] == "metatrader lists no symbols: type the symbol's name."
        finally:
            book.stop()

    def test_an_exchanges_groups_are_its_quote_assets_at_once(self, tmp_path):
        class Exchange(Venue):
            name = "binance-spot"

            def symbol_info(self, symbol):
                return SymbolInfo(
                    symbol,
                    f"{symbol[:-4]}/USDT",
                    "USDT",
                    2,
                    0.01,
                    1.0,
                    1e-05,
                    1e-05,
                    9000.0,
                    symbol[:-4],
                    "USDT",
                )

        idle = threading.Event()
        idle.set()
        messages = []
        book = SymbolBook(
            Exchange([], paths={"BTCUSDT": None, "ETHUSDT": None}),
            tmp_path,
            on_change=messages.append,
            idle=idle,
        )
        book.start()
        try:
            for _ in range(200):
                if book.snapshot()["done"] and book.snapshot()["read"] == 2:
                    break
                time.sleep(0.01)
            assert book.snapshot()["symbols"] == [
                ["BTCUSDT", "BTC/USDT", "USDT"],
                ["ETHUSDT", "ETH/USDT", "USDT"],
            ]
            assert book.snapshot()["groups"] == "quote"
            # never «done» before the groups are there
            done = [m for m in messages if m.get("done")]
            assert done and all(row[2] == "USDT" for m in done for row in m["symbols"])
        finally:
            book.stop()

    def test_a_group_is_the_path_without_the_name(self):
        assert group_of("XAUUSD", "Metals\\Spot Metals\\XAUUSD") == "Metals\\Spot Metals"
        assert group_of("US30", "US30") == ""
        assert group_of("EURUSD", "") == ""


# ---------------------------------------------------------------------------
# The sockets' outboxes
# ---------------------------------------------------------------------------


class _Stuck:
    """A socket whose sends never leave (a phone gone quiet)."""

    def __init__(self):
        self.closed = None

    async def send_text(self, text):
        await asyncio.Event().wait()

    async def close(self, code=1000):
        self.closed = code


class _Quick:
    def __init__(self):
        self.got = []
        self.closed = None

    async def send_text(self, text):
        self.got.append(text)

    async def close(self, code=1000):
        self.closed = code


async def _until(test, timeout=10.0):
    """Wait for what a test checks, not for a fixed time."""
    end = time.monotonic() + timeout
    while not test() and time.monotonic() < end:
        await asyncio.sleep(0.01)


class TestTheOutboxes:
    def test_a_socket_that_falls_behind_is_closed_and_the_others_go_on(self, monkeypatch):
        monkeypatch.setattr(server_module, "BACKLOG_BYTES", 1_000)

        async def scenario():
            stuck, quick = _Stuck(), _Quick()
            slow = server_module.Peer(stuck, "slow")
            fast = server_module.Peer(quick, "fast")
            for n in range(40):
                text = json.dumps({"type": "stream", "n": n, "pad": "x" * 20})
                slow.put(text)
                fast.put(text)
                await asyncio.sleep(0)
            await _until(lambda: stuck.closed is not None and len(quick.got) == 40)
            result = (slow.dead, stuck.closed, len(quick.got), fast.dead)
            slow.stop()
            fast.stop()
            return result

        assert asyncio.run(scenario()) == (True, 1013, 40, False)

    def test_a_message_that_waits_too_long_closes_its_socket(self, monkeypatch):
        monkeypatch.setattr(server_module, "LAG_LIMIT_S", 0.05)

        class Slow(_Quick):
            async def send_text(self, text):
                await asyncio.sleep(0.2)
                self.got.append(text)

        async def scenario():
            socket_ = Slow()
            peer = server_module.Peer(socket_, "slow")
            peer.put("a")
            peer.put("b")
            await _until(lambda: socket_.closed is not None)
            peer.stop()
            return socket_.got, socket_.closed

        assert asyncio.run(scenario()) == (["a"], 1013)


# ---------------------------------------------------------------------------
# The object
# ---------------------------------------------------------------------------


class TestTheObject:
    def test_it_is_one_line_from_the_package(self):
        assert AlgoTradeKit.ManualBacktest is ManualBacktest
        assert "ManualBacktest" in AlgoTradeKit.__all__

    def test_the_session_alone_loads_no_server(self):
        import subprocess

        code = (
            "import sys, AlgoTradeKit.manual as m; "
            "print(sorted(k for k in ('AlgoTradeKit.manual._backtest', "
            "'AlgoTradeKit.manual._server') if k in sys.modules))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        assert out.stdout.strip() == "[]"

    def test_the_strategy_it_takes(self, folder):
        assert ManualBacktest(_venue(), MACDCrossoverStrategy, folder=folder).strategy is (
            MACDCrossoverStrategy
        )
        factory = lambda: MACDCrossoverStrategy()  # noqa: E731
        assert ManualBacktest(_venue(), factory, folder=folder).strategy is factory
        for wrong in (object(), MACDCrossoverStrategy(), 5):
            with pytest.raises(
                TypeError,
                match="strategy must be a BaseStrategy subclass, or a "
                "function that returns a strategy, got",
            ):
                ManualBacktest(_venue(), wrong, folder=folder)
        with pytest.raises(ValueError, match="key must be a non-empty string"):
            ManualBacktest(_venue(), folder=folder, key="")

    def test_the_form_offers_the_strategy(self, make):
        backtest = make(strategy=MACDCrossoverStrategy)
        panel = Socket(backtest)
        assert panel.until("hello")["strategy"] == "MACDCrossoverStrategy"
        panel.send(**{**FORM, "strategy_on_charts": True})
        _open_row(panel)
        settings = json.loads((backtest.folder / NAME / "session.json").read_text())
        assert settings["strategy_on_charts"] is True
        panel.close()

    def test_the_folder_is_beside_the_script(self, monkeypatch, tmp_path):
        script = types.ModuleType("__main__")
        script.__file__ = str(tmp_path / "small_file.py")
        monkeypatch.setitem(sys.modules, "__main__", script)
        assert ManualBacktest(_venue()).folder == tmp_path / "manual_backtests"
        monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))
        monkeypatch.chdir(tmp_path)
        assert ManualBacktest(_venue()).folder == tmp_path / "manual_backtests"

    def test_run_prints_one_address_and_saves_at_ctrl_c(self, monkeypatch, folder, capsys):
        backtest = ManualBacktest(_venue(), folder=folder, key="k")
        answered = []

        def ctrl_c():
            answered.append(_status(backtest, "/"))
            raise KeyboardInterrupt

        monkeypatch.setattr(backtest_module, "_wait", ctrl_c)
        backtest.run(open_browser=False)
        lines = capsys.readouterr().out.splitlines()
        assert lines == [
            f"Manual backtest: http://127.0.0.1:{backtest._server.port}/?key=k",
            "Manual backtest: stopped — every backtest is saved.",
        ]
        assert answered == [200]
        with pytest.raises(RuntimeError, match="it has stopped"):
            backtest.start(open_browser=False)

    def test_a_port_in_use_is_said(self, folder):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            backtest = ManualBacktest(_venue(), folder=folder, port=port)
            with pytest.raises(
                RuntimeError,
                match=f"did not start on 127.0.0.1:{port} " r"\(is the port in use\?\)",
            ):
                backtest._server.start()


# ---------------------------------------------------------------------------
# In a real browser
# ---------------------------------------------------------------------------


def _browser_or_skip():
    """The pictures' headless Chromium; skipped where Playwright or its Chromium is not
    installed, as ``test_snapshot`` is."""
    from AlgoTradeKit.visual import _snapshot

    try:
        _snapshot.check_engine()
    except (ImportError, _snapshot.SnapshotError) as exc:
        pytest.skip(str(exc))
    return _snapshot


# The report's title, and its Profit Factor box's text (its label, its value, its note)
_TITLE_AND_FACTOR = (
    "() => [document.getElementById('report-title').textContent,"
    " [...document.querySelectorAll('.kpi')].map(k => k.innerText)"
    ".find(t => /^profit factor/i.test(t))]"
)


class TestInTheBrowser:
    """What only a browser shows: a message its JSON.parse refuses, a field too narrow
    for its number."""

    def test_the_default_size_shows_its_number(self, make):
        """A <select> is as wide as its longest choice («% of balance at risk»): beside
        it the number had 39 px, and 0.01 showed as «0.(»."""
        snapshot = _browser_or_skip()
        backtest = make()
        url = f"http://127.0.0.1:{backtest._server.port}/"

        def look(playwright, get_browser):
            seen = []
            for width, height in ((1366, 900), (1920, 1080), (390, 844)):
                context = get_browser().new_context(viewport={"width": width, "height": height})
                try:
                    page = context.new_page()
                    page.goto(url)
                    page.fill("#f-search", "XAU")
                    page.click("[data-act=pick][data-symbol=XAUUSD]")
                    page.wait_for_function("document.getElementById('f-size-value').value")
                    for mode in ("lots", "risk_percent", "risk_money", "value"):
                        page.select_option("#f-size-mode", mode)
                        seen.append(
                            (width, mode)
                            + tuple(
                                page.evaluate(
                                    "() => { const i = document.getElementById('f-size-value');"
                                    " return [i.value, i.scrollWidth <= i.clientWidth,"
                                    " i.clientWidth]; }"
                                )
                            )
                        )
                finally:
                    context.close()
            return seen

        seen = snapshot._engine.run(look, 90.0)
        assert [s[2] for s in seen[:4]] == ["0.01", "1", "100", "10000"]
        for width, mode, value, fits, room in seen:
            assert fits and room >= 80, (width, mode, value, room)

    def test_the_report_of_a_backtest_with_no_trade_shows(self, make):
        snapshot = _browser_or_skip()
        backtest = make()
        panel = Socket(backtest)
        bid = _create(panel)["id"]
        url = f"http://127.0.0.1:{backtest._server.port}/s/{bid}/report/"

        def look(playwright, get_browser):
            context = get_browser().new_context(viewport={"width": 1280, "height": 800})
            errors = []
            try:
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(url)
                if page.evaluate("typeof Chart === 'undefined'"):
                    return None  # this machine cannot reach cdn.jsdelivr.net
                page.wait_for_function(
                    "getComputedStyle(document.getElementById('loading')).display === 'none'",
                    timeout=30_000,
                )
                return page.evaluate(_TITLE_AND_FACTOR), errors
            finally:
                context.close()

        answer = snapshot._engine.run(look, 90.0)
        panel.close()
        if answer is None:
            pytest.skip(snapshot.NO_JSDELIVR)
        (title, factor), errors = answer
        assert title.endswith(NAME)
        assert factor.split("\n")[1] == "—"
        assert errors == []
