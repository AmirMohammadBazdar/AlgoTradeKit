"""
The manual backtest's charts and replay (v1.4.0): one clock, in Python, for every
chart and every browser of a backtest.

A real server on a free port, websocket clients, and the fake MetaTrader terminal
of ``test_data_ticks`` with the XAUUSD candles of 2026-11-03 13:59–15:00 (broker
time), made into ticks — no terminal, no network.  The answers this follows: the
clock runs in Python (Q5.1 a); a week is stamped at its Monday (Q6.2 b); with the
pause switch on a Go to stops at the first fill or close (Q6.3 a).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types
import urllib.request

import numpy as np
import pandas as pd
import pytest
from test_data_ticks import candle, ms
from test_manual_backtest import NAME, PATHS, Socket, Venue, _create, _venue
from test_simulate_orders import _NOV3, _T0, _at, _nov3_ticks
from websockets.exceptions import ConnectionClosed

import AlgoTradeKit.data._download as download
import AlgoTradeKit.manual._charts as charts_module
import AlgoTradeKit.manual._replay as replay_module
import AlgoTradeKit.manual._server as server_module
from AlgoTradeKit.data import resample_ohlcv
from AlgoTradeKit.manual import ManualBacktest
from AlgoTradeKit.manual._charts import TIMEFRAMES, Candles, ChartFeed, bucket_start, resample
from AlgoTradeKit.simulate import Order, Size, Target

_MIN = 60_000
_DAY = 86_400_000
_14 = _at("14:00")
_1345 = _T0 - 14 * _MIN  # 13:45: before the candles of 3 November begin
_LIMIT = dict(side="buy", kind="limit", price=3899.31, size=Size("lots", 0.20))
ACK = '{"type":"ack"}'


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05 12:00 UTC: November is over) and no pause
    between the fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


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


class Chart(Socket):
    """A chart's socket that answers each update once read, as a page does once it has
    drawn it (the server holds the next one until then)."""

    def until(self, kind, test=lambda m: True, timeout=15.0):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no {kind!r} in time; seen {[m['type'] for m in self.seen]}")
            message = self.read(left)
            if message is not None and message["type"] == kind and test(message):
                return message

    def read(self, timeout):
        try:
            message = json.loads(self.ws.recv(timeout=timeout))
        except TimeoutError:
            return None
        self.seen.append(message)
        if message["type"] in ("candles", "replay"):
            self.ws.send(ACK)
        return message


class Page(Chart):
    """The chart page's own socket: the replay bar."""

    def __init__(self, backtest, bid, key=None):
        super().__init__(backtest, f"/s/{bid}/ws?view=page", key=key)

    def state(self, test=lambda m: True, timeout=15.0):
        return self.until("replay", test, timeout)


def _opened(make, *, key=None, **form):
    """A new backtest of 3 November (its replay at the start), its panel and its page."""
    backtest = make(key=key)
    panel = Socket(backtest, key=key)
    bid = _create(panel, **form)["id"]
    page = Page(backtest, bid, key=key)
    page.until("access")
    return backtest, bid, panel, page


def _get_json(backtest, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{backtest._server.port}{path}") as answer:
        return json.loads(answer.read().decode("utf-8"))


def _limit(session, **kw):
    """Q6.3's buy limit: 0.20 lots at 3899.31, its stop 3897.31, its target 3901.31."""
    return session.place(Order(**{**_LIMIT, **kw}, stop_loss=3897.31, targets=(Target(3901.31),)))


def _at_14(page):
    """Go to 14:00: the replay stands there, the 13:59 candle's ticks played."""
    page.send(type="goto", to=_14)
    return page.state(lambda m: m["clock"] == _14 - 1)


class _reading:
    """Chart sockets read on threads while the test drives the page, each update
    answered as it comes; on leaving, until each is a second without a message."""

    def __init__(self, *sockets):
        self.got = {socket_: [] for socket_ in sockets}
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._read, args=(s,)) for s in sockets]

    def _read(self, socket_):
        quiet = 0.0
        while quiet < 1.0:
            message = socket_.read(0.25)
            if message is not None:
                self.got[socket_].append(message)
                quiet = 0.0
            elif self._stop.is_set():
                quiet += 0.25

    def __enter__(self):
        for thread in self._threads:
            thread.start()
        return self.got

    def __exit__(self, *exc):
        self._stop.set()
        for thread in self._threads:
            thread.join(30)


# ---------------------------------------------------------------------------
# The fold: the same candles resample_ohlcv makes
# ---------------------------------------------------------------------------


def _gappy_frame(seed: int, n: int = 2_500) -> pd.DataFrame:
    """1m candles over about a fortnight, with missing minutes, breaks and weekends."""
    rng = np.random.default_rng(seed)
    start = ms(2026, 10, 7) + int(rng.integers(0, 3 * 1440)) * _MIN
    steps = rng.choice([1, 1, 1, 1, 2, 7, 300, 2_000], size=n)
    t = start + np.cumsum(steps) * _MIN
    o = 3_900 + rng.random(n) * 10
    return pd.DataFrame(
        {
            "timestamp": t,
            "open": o,
            "high": o + 1 + rng.random(n),
            "low": o - 1 - rng.random(n),
            "close": o + rng.random(n) - 0.5,
            "volume": rng.integers(1, 200, n).astype(float),
        }
    )


def _rows(bars):
    return [
        (b["time"], round(b["open"], 9), round(b["high"], 9), round(b["low"], 9),
         round(b["close"], 9), round(b["volume"], 6))
        for b in bars
    ]  # fmt: skip


class TestTheFold:
    @pytest.mark.parametrize("timeframe", TIMEFRAMES)
    def test_folded_on_or_made_whole_a_chart_holds_resample_ohlcvs_candles(self, timeframe):
        frame = _gappy_frame(seed=TIMEFRAMES.index(timeframe))
        candles = Candles(frame)
        feed = ChartFeed("v1", timeframe, symbol="XAUUSD", digits=2, key=None,
                         ticks_are_volume=True)  # fmt: skip
        t = candles.t
        rng = np.random.default_rng(99)
        clock = int(t[len(t) // 3]) + _MIN - 1
        feed.rebuild(candles, clock, None)
        while clock < int(t[-1]) + _MIN - 1:
            clock = min(int(t[-1]) + _MIN - 1, clock + int(rng.integers(1, 300)) * _MIN)
            feed.fold(candles, clock, None)
        want = resample(candles.frame, timeframe)
        assert _rows(feed.chart._bars) == _rows(
            {"time": int(r.timestamp) // 1000, "open": r.open, "high": r.high, "low": r.low,
             "close": r.close, "volume": r.volume}
            for r in want.itertuples()
        )  # fmt: skip

    def test_a_forming_minute_rides_on_its_candle_until_the_minute_closes(self):
        rows = [(_T0 + i * _MIN, o, h, lo, c, n) for i, (_, o, h, lo, c, n) in enumerate(_NOV3)]
        frame = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
        candles = Candles(frame)
        feed = ChartFeed("v1", "15m", symbol="XAUUSD", digits=2, key=None, ticks_are_volume=True)
        feed.rebuild(candles, _at("14:05") - 1, None)  # 14:00–14:04 closed
        bar = feed.chart._bars[-1]
        assert (bar["time"], bar["open"], bar["high"], bar["low"]) == (
            _14 // 1000,
            3905.86,
            3906.86,
            3902.17,
        )
        # 14:05 forming: its ticks so far went to 3898.50 and back to 3900.00
        changed = feed.fold(candles, _at("14:05") + 30_000, (_at("14:05"), 3902.07, 3902.51,
                                                             3898.50, 3900.00, 80))  # fmt: skip
        assert [(b["time"], b["low"], b["close"], b["volume"]) for b in changed] == [
            (_14 // 1000, 3898.50, 3900.00, 175 + 159 + 152 + 138 + 135 + 80)
        ]
        # The minute closes: the venue's candle takes its place
        changed = feed.fold(candles, _at("14:06") - 1, None)
        assert [(b["low"], b["close"]) for b in changed] == [(3900.43, 3901.42)]
        # A 15m candle joins the indicators' list once its time runs out: 13:45 at
        # 14:00, 14:00 at 14:15
        assert [b["time"] for b in feed._hist] == [_1345 // 1000]
        feed.fold(candles, _at("14:15") - 1, None)
        assert [b["time"] for b in feed._hist] == [_1345 // 1000, _14 // 1000]

    def test_a_week_is_stamped_at_its_monday_and_never_past_the_clock(self):
        """Q6.2 (b): resample_ohlcv stamps a week with its Sunday; the replay's charts
        with its Monday, the same candles."""
        t = np.arange(ms(2026, 11, 4), ms(2026, 11, 11, 10), _MIN)
        frame = pd.DataFrame({"timestamp": t, "open": 1.0, "high": 2.0, "low": 0.5,
                              "close": 1.5, "volume": 1.0})  # fmt: skip
        clock = ms(2026, 11, 11, 10) - 1  # Wednesday 11 November, 10:00
        feed = ChartFeed("v1", "1w", symbol="XAUUSD", digits=2, key=None, ticks_are_volume=True)
        feed.rebuild(Candles(frame), clock, None)
        assert [b["time"] for b in feed.chart._bars] == [ms(2026, 11, 2) // 1000,
                                                          ms(2026, 11, 9) // 1000]  # fmt: skip
        assert all(b["time"] * 1000 <= clock for b in feed.chart._bars)
        library = resample_ohlcv(frame, "1w", drop_incomplete=False)
        assert library["timestamp"].tolist() == [ms(2026, 11, 8), ms(2026, 11, 15)]
        assert [b["volume"] for b in feed.chart._bars] == library["volume"].tolist()
        assert bucket_start(ms(2026, 11, 8, 23, 59), "1w", 0) == ms(2026, 11, 2)
        assert bucket_start(ms(2026, 11, 9), "1w", 0) == ms(2026, 11, 9)


# ---------------------------------------------------------------------------
# The page: its socket, its state, the charts
# ---------------------------------------------------------------------------


class TestThePage:
    def test_its_layout_says_the_clock_is_the_servers_and_its_state_comes_first(self, make):
        backtest, bid, panel, page = _opened(make)
        layout = _get_json(backtest, f"/s/{bid}/layout")
        assert (layout["rows"], layout["views"]) == ([["v1"]], [{"id": "v1", "title": "XAUUSD 1m"}])
        assert layout["replay"] == "server"
        state = page.state()
        assert {k: state[k] for k in ("clock", "start", "playing", "speed", "step", "steps",
                                      "pause", "status")} == {  # fmt: skip
            "clock": ms(2026, 11, 3) - 1,
            "start": ms(2026, 11, 3),
            "playing": False,
            "speed": 10,
            "step": "1m",
            "steps": ["tick", "1m"],
            "pause": True,
            "status": "",
        }
        assert state["speeds"] == [1, 2, 5, 10, 30, 60, 300, 900, 3600]
        assert state["charts"] == {
            "v1": {"title": "XAUUSD 1m", "timeframe": "1m", "drawings": 0, "indicators": 0}
        }
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        init = chart.until("init")
        assert init["serverReplay"] is True and init["bars"] == []
        assert (init["sourceTimeframe"], init["displayTimeframe"]) == ("1m", None)
        assert init["timeframes"] == list(TIMEFRAMES)
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_a_page_without_the_key_only_looks(self, make):
        backtest, bid, panel, editor = _opened(make, key="s3cret")
        looker = Page(backtest, bid)
        assert looker.until("access") == {"type": "access", "edit": False}
        for message in ({"type": "play"}, {"type": "step"}, {"type": "goto", "to": _14},
                        {"type": "add_chart", "timeframe": "15m"}, {"type": "speed", "speed": 60},
                        {"type": "remove_chart", "view": "v1"}):  # fmt: skip
            looker.send(**message)
            assert looker.until("refused")["text"] == "This page only looks: open it with its key."
        assert _get_json(backtest, f"/s/{bid}/layout")["rows"] == [["v1"]]
        assert backtest._open[bid].session.clock == ms(2026, 11, 3) - 1
        for socket_ in (looker, editor, panel):
            socket_.close()

    def test_charts_are_added_switched_and_removed_and_their_numbers_never_come_back(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        page.send(type="add_chart", timeframe="15m")
        page.until("layout_changed")
        page.send(type="add_chart", timeframe="3m")
        page.until("layout_changed")
        layout = _get_json(backtest, f"/s/{bid}/layout")
        assert layout["rows"] == [["v1"], ["v2"], ["v3"]]
        assert [v["title"] for v in layout["views"]] == ["XAUUSD 1m", "XAUUSD 15m", "XAUUSD 3m"]
        assert page.state(lambda m: len(m["charts"]) == 3)["steps"] == ["tick", "1m", "3m", "15m"]
        v2 = Chart(backtest, f"/s/{bid}/ws?view=v2")
        init = v2.until("init")
        assert (init["title"], init["displayTimeframe"]) == ("XAUUSD 15m", "15m")
        assert [b["time"] for b in init["bars"]] == [_1345 // 1000]

        v2.send(type="set_timeframe", tf="5m")  # the chart's own menu
        init = v2.until("init", lambda m: m["displayTimeframe"] == "5m")
        assert init["title"] == "XAUUSD 5m"
        page.until("layout_changed")
        assert _get_json(backtest, f"/s/{bid}/layout")["views"][1]["title"] == "XAUUSD 5m"
        v2.send(type="set_timeframe", tf="6m")
        assert "is not a timeframe here" in v2.until("timeframe_error")["message"]

        page.send(type="remove_chart", view="v2")
        page.until("layout_changed")
        with pytest.raises(ConnectionClosed):
            while True:
                v2.ws.recv(timeout=5)
        page.send(type="add_chart", timeframe="1h")
        page.until("layout_changed")
        assert _get_json(backtest, f"/s/{bid}/layout")["rows"] == [["v1"], ["v3"], ["v4"]]
        page.send(type="add_chart", timeframe="2m")
        assert "is not a timeframe here" in page.until("refused")["text"]
        for socket_ in (page, panel):
            socket_.close()

    def test_the_wide_arrangement_and_its_sizes_are_the_backtests(self, make):
        backtest, bid, panel, page = _opened(make)
        for timeframe in ("3m", "15m"):
            page.send(type="add_chart", timeframe=timeframe)
            page.until("layout_changed")
        other = Page(backtest, bid)  # a second browser hears it
        other.until("access")
        page.send(type="arrange", rows=[["v1", "v2"], ["v3"]])
        other.until("layout_changed")
        page.send(type="sizes", sizes={"rows": [2, 1], "cells": {"v1": 1, "v2": 3, "v3": 1}})
        other.until("layout_changed")
        layout = _get_json(backtest, f"/s/{bid}/layout")
        assert layout["rows"] == [["v1", "v2"], ["v3"]]
        assert layout["sizes"] == {"rows": [2.0, 1.0], "cells": {"v1": 1.0, "v2": 3.0, "v3": 1.0}}
        page.send(type="arrange", rows=[["v1"], ["v3"]])
        assert page.until("refused")["text"] == "That arrangement does not hold every chart once."
        page.send(type="arrange", reset=True)
        other.until("layout_changed")
        layout = _get_json(backtest, f"/s/{bid}/layout")
        assert (layout["rows"], layout["sizes"]) == ([["v1"], ["v2"], ["v3"]], None)
        for socket_ in (other, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# The clock
# ---------------------------------------------------------------------------


class TestTheClock:
    def test_a_step_is_speed_times_a_tenth_of_a_second_and_a_slow_one_is_not_bigger(
        self, make, monkeypatch
    ):
        backtest, bid, panel, page = _opened(make)
        page.state()
        replay = backtest._open[bid].replay
        now = [1_000.0]
        monkeypatch.setattr(
            replay_module, "time", types.SimpleNamespace(monotonic=lambda: now[0], time=time.time)
        )
        # The replay's thread waits for a message (it is paused): its steps are taken here
        replay.speed, replay.playing = 300, True
        replay._next_due = now[0]
        replay._tick()  # nothing before 13:59: no time at all, then 30 s
        assert replay.session.clock == _at("13:59") + 29_999
        now[0] += 0.1
        replay._tick()
        assert replay.session.clock == _at("13:59") + 59_999
        now[0] += 5.0  # a step that took five seconds
        replay._tick()
        assert replay.session.clock == _at("14:00") + 29_999  # still 30 s
        assert replay._next_due == now[0]  # and no catching up
        replay.speed = 1
        replay._tick()
        assert replay.session.clock == _at("14:00") + 30_099
        replay.playing = False
        for socket_ in (page, panel):
            socket_.close()

    def test_a_play_sends_nothing_past_the_clock(self, make):
        """Every message of a play, on a 1m and a 15m chart: no candle stamped past
        the clock it was sent at, and a forming candle made of the ticks up to it."""
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        page.send(type="add_chart", timeframe="15m")
        page.until("layout_changed")
        one, fifteen = (Chart(backtest, f"/s/{bid}/ws?view={v}") for v in ("v1", "v2"))
        one.until("init")
        fifteen.until("init")
        page.send(type="speed", speed=300)
        page.state(lambda m: m["speed"] == 300)
        with _reading(one, fifteen) as got:  # read and answered as they come, as a page does
            page.send(type="play")
            page.state(lambda m: m["clock"] >= _at("14:10"), timeout=30)
            page.send(type="pause")
            end = page.state(lambda m: not m["playing"])["clock"]
        session = backtest._open[bid].session
        candles = {_T0 + i * _MIN: (o, h, lo, c) for i, (_, o, h, lo, c, _n) in enumerate(_NOV3)}
        seen = 0
        for socket_, span in ((one, _MIN), (fifteen, 15 * _MIN)):
            for message in got[socket_]:
                if message["type"] != "candles":
                    continue
                clock = message["clock"]
                assert clock <= end
                for bar in message["bars"]:
                    seen += 1
                    assert bar["time"] * 1000 <= clock  # never past the clock
                    if span == _MIN:
                        start = bar["time"] * 1000
                        if start + _MIN - 1 <= clock:  # closed: the venue's candle
                            o, h, lo, c = candles[start]
                            assert (bar["open"], bar["high"], bar["low"], bar["close"]) == (
                                o,
                                h,
                                lo,
                                c,
                            )
                        else:  # forming: the ticks played up to the clock
                            piece = session._forming(start, clock)
                            assert (bar["open"], bar["high"], bar["low"], bar["close"]) == (
                                piece[:4]
                            )
        assert seen > 20
        for socket_ in (one, fifteen, page, panel):
            socket_.close()

    def test_it_pauses_at_a_fill_and_at_a_close_and_not_with_the_switch_off(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        _limit(session)
        page.send(type="speed", speed=300)
        page.state(lambda m: m["speed"] == 300)
        page.send(type="play")
        state = page.state(lambda m: m["status"].startswith("Paused"), timeout=30)
        assert state["status"] == "Paused: #1 buy limit filled at 3899.31"
        assert (state["playing"], state["clock"]) == (False, _at("14:06") + 57_567)
        page.send(type="play")
        state = page.state(lambda m: m["status"].startswith("Paused: #1 closed"), timeout=30)
        assert state["status"] == "Paused: #1 closed 0.20 at 3901.31 (tp), +40.00"
        assert state["clock"] == _at("14:08") + 25_401
        assert session.balance == pytest.approx(10_040.0)

        # #2, a buy limit the ask comes down to at 14:09; its target far above
        session.place(
            Order(**{**_LIMIT, "price": 3901.50, "size": Size("lots", 0.10)},
                  stop_loss=3897.31, targets=(Target(3920.00),))
        )  # fmt: skip
        page.send(type="pause_switch", on=False)
        page.state(lambda m: m["pause"] is False)
        page.send(type="play")
        page.state(lambda m: m["clock"] >= _at("14:20"), timeout=30)
        page.send(type="pause")
        state = page.state(lambda m: not m["playing"])
        assert state["status"] == ""
        assert [p.ticket for p in session.positions] == [2]
        for socket_ in (page, panel):
            socket_.close()

    def test_the_steps(self, make):
        backtest, bid, panel, page = _opened(make)
        page.send(type="add_chart", timeframe="15m")
        page.until("layout_changed")
        session = backtest._open[bid].session
        page.send(type="step")  # 1m, from the start: nothing until 13:59
        assert page.state(lambda m: m["clock"] > ms(2026, 11, 3))["clock"] == _at("13:59") + 59_999
        page.send(type="size", size="tick")
        page.state(lambda m: m["step"] == "tick")
        page.send(type="step")
        clock = page.state(lambda m: m["clock"] > _at("14:00") - 1)["clock"]
        assert clock == session._next_tick(_at("14:00") - 1) and clock < _at("14:00") + 1_000
        page.send(type="size", size="15m")
        page.state(lambda m: m["step"] == "15m")
        page.send(type="step")  # to the end of the 14:00 candle of 15m
        assert page.state(lambda m: m["clock"] > clock)["clock"] == _at("14:15") - 1
        page.send(type="step")
        assert page.state(lambda m: m["clock"] > _at("14:15"))["clock"] == _at("14:30") - 1
        page.send(type="goto", to=_END_TO)
        state = page.state(lambda m: m["status"].startswith("The end"))
        assert state["status"] == (
            "The end of the backtest (2026-11-03 23:59): Extend it in the panel to go on."
        )
        page.send(type="play")
        assert page.state()["playing"] is False
        for socket_ in (page, panel):
            socket_.close()


_END_TO = ms(2026, 11, 4)


class TestGoTo:
    def test_with_the_switch_on_it_stops_at_the_first_fill(self, make):
        """Q6.3 (a), the questions' example: the limit fills at 14:06:57.567."""
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("init")
        _limit(backtest._open[bid].session)
        page.send(type="goto", to=_at("14:30"))
        state = page.state(lambda m: m["status"].startswith("Stopped"))
        assert state["status"] == "Stopped at 14:06:57: #1 buy limit filled at 3899.31"
        assert state["clock"] == _at("14:06") + 57_567
        init = chart.until("init")  # a jump: the chart sent whole
        assert init["bars"][-1]["time"] == _at("14:06") // 1000
        assert all(b["time"] * 1000 <= state["clock"] for b in init["bars"])
        page.send(type="goto", to=_at("14:30"))
        state = page.state(lambda m: m["status"].startswith("Stopped at 14:08"))
        assert state["status"] == "Stopped at 14:08:25: #1 closed 0.20 at 3901.31 (tp), +40.00"
        page.send(type="goto", to=_at("14:30"))
        assert page.state(lambda m: m["clock"] == _at("14:30") - 1)["status"] == ""
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_with_the_switch_off_it_reaches_its_time(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        _limit(session)
        page.send(type="pause_switch", on=False)
        page.state(lambda m: m["pause"] is False)
        page.send(type="goto", to=_at("14:30"))
        state = page.state(lambda m: m["clock"] == _at("14:30") - 1)
        assert state["status"] == ""
        assert [(t.trade_id, t.close_reason) for t in session.trades] == [(1, "tp")]
        for socket_ in (page, panel):
            socket_.close()

    def test_an_earlier_time_goes_back_once_the_page_says_so(self, make):
        backtest, bid, panel, page = _opened(make)
        page.send(type="goto", to=_at("14:05"))
        page.state(lambda m: m["clock"] == _at("14:05") - 1)
        session = backtest._open[bid].session
        _limit(session)  # placed at 14:04:59.999; it fills at 14:06:57.567
        page.send(type="pause_switch", on=False)
        page.state(lambda m: m["pause"] is False)
        page.send(type="goto", to=_at("14:30"))
        page.state(lambda m: m["clock"] == _at("14:30") - 1)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("init")
        report = Socket(backtest, f"/s/{bid}/report/ws")
        report.until("report_data")

        page.send(type="goto", to=_at("14:04"))  # the page asks first
        assert page.until("back_preview") == {
            "type": "back_preview",
            "to": _at("14:04"),
            "actions": 1,
            "positions": 1,
        }
        assert session.clock == _at("14:30") - 1  # nothing moved yet
        page.send(type="goto", to=_at("14:04"), confirm=True)
        state = page.state(lambda m: m["clock"] == _at("14:04") - 1)
        assert state["status"] == "Went back: 1 position and 1 action removed."
        init = chart.until("init")
        assert init["bars"][-1]["time"] == _at("14:03") // 1000
        assert session.trades == [] and session.orders == []
        report.until("report_data", lambda m: m["summary"]["total_trades"] == 0)
        for socket_ in (report, chart, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# What is kept, and a page that comes back
# ---------------------------------------------------------------------------


class TestTheWindow:
    def test_a_viewers_drawing_stays_when_the_window_moves_past_it(self, monkeypatch):
        """A chart holds its newest ``CANDLE_LIMIT`` candles; the viewer's drawings
        stay with it however far the replay goes, so ``charts.json`` keeps them and a
        go-back shows them again."""
        monkeypatch.setattr(charts_module, "CANDLE_LIMIT", 50)
        monkeypatch.setattr(charts_module, "WARMUP", 10)
        start = ms(2026, 11, 3, 1)
        t = start + np.arange(400) * _MIN
        frame = pd.DataFrame(
            {"timestamp": t, "open": 3900.0, "high": 3901.0, "low": 3899.0, "close": 3900.5,
             "volume": 1.0}
        )  # fmt: skip
        candles = Candles(frame)
        feed = ChartFeed("v1", "1m", symbol="XAUUSD", digits=2, key=None, ticks_are_volume=True)
        forming = (start + 100 * _MIN, 3900.0, 3900.4, 3899.9, 3900.2, 3)
        feed.rebuild(candles, start + 100 * _MIN + 30_000, forming)  # the 100th minute begun
        assert len(feed.chart._bars) == 50
        first = feed.chart._bars[0]["time"]
        line = {"type": "trendline", "id": "tline_1", "time1": first, "price1": 3899.0,
                "time2": first + 120, "price2": 3901.0}  # fmt: skip
        feed.add_drawing(line)
        feed.fold(candles, start + 300 * _MIN - 1, None)  # 200 minutes on: the line is far behind
        assert len(feed.chart._bars) == 50
        assert [d["id"] for d in feed.drawings()] == ["tline_1"]
        feed.rebuild(candles, start + 350 * _MIN - 1, None)  # a Go to
        assert [d["id"] for d in feed.drawings()] == ["tline_1"]
        feed.rebuild(candles, start + 60 * _MIN - 1, None)  # a go-back: in sight again
        assert feed.chart._bars[0]["time"] <= first
        assert [d["id"] for d in feed.drawings()] == ["tline_1"]


class TestKept:
    def test_charts_json_keeps_the_charts_their_indicators_drawings_and_arrangement(
        self, make, folder
    ):
        backtest, bid, panel, page = _opened(make)
        page.send(type="goto", to=_at("14:30"))
        page.state(lambda m: m["clock"] == _at("14:30") - 1)
        for timeframe in ("3m", "15m"):
            page.send(type="add_chart", timeframe=timeframe)
            page.until("layout_changed")
        page.send(type="arrange", rows=[["v1", "v2"], ["v3"]])
        page.until("layout_changed")
        page.send(type="sizes", sizes={"rows": [3, 1], "cells": {"v1": 1, "v2": 2, "v3": 1}})
        page.until("layout_changed")
        v2 = Chart(backtest, f"/s/{bid}/ws?view=v2")
        v2.until("init")
        v2.send(type="compute_indicator", params={"kind": "ema", "period": 3})
        assert v2.until("add_indicator")["indicator"]["name"].startswith("EMA")
        v1 = Chart(backtest, f"/s/{bid}/ws?view=v1")
        v1.until("init")
        line = {
            "type": "hline",
            "id": "hline_1",
            "price": 3905.5,
            "color": "#ef5350",
            "lineWidth": 1,
            "lineStyle": 0,
            "label": "",
            "locked": False,
            "source": "user",
        }
        v1.send(type="drawing_updated", drawing=line)  # fmt: skip
        page.state(lambda m: m["charts"]["v1"]["drawings"] == 1)
        for socket_ in (v1, v2, page, panel):
            socket_.close()
        backtest.stop()  # Ctrl+C

        kept = json.loads((folder / NAME / "charts.json").read_text())
        assert kept["rows"] == [["v1", "v2"], ["v3"]] and kept["next"] == 4
        assert [kept["charts"][v]["timeframe"] for v in ("v1", "v2", "v3")] == ["1m", "3m", "15m"]
        assert kept["charts"]["v2"]["indicators"][0]["kind"] == "ema"
        assert kept["charts"]["v1"]["drawings"][0]["price"] == 3905.5

        again = make()
        panel = Socket(again)
        panel.send(type="open", name=NAME)
        panel.until("list", lambda m: any(b["name"] == NAME and b["open"] for b in m["backtests"]))
        layout = _get_json(again, f"/s/{bid}/layout")
        assert (layout["rows"], layout["sizes"]) == (
            [["v1", "v2"], ["v3"]],
            {"rows": [3.0, 1.0], "cells": {"v1": 1.0, "v2": 2.0, "v3": 1.0}},
        )
        v2 = Chart(again, f"/s/{bid}/ws?view=v2")
        init = v2.until("init")
        assert init["displayTimeframe"] == "3m"
        assert any(i["name"].startswith("EMA") and i["data"] for i in init["indicators"])
        v1 = Chart(again, f"/s/{bid}/ws?view=v1")
        assert [d["id"] for d in v1.until("init")["drawings"]] == ["hline_1"]
        for socket_ in (v1, v2, panel):
            socket_.close()

    def test_the_viewers_drawings_are_kept_and_shown_to_the_charts_other_pages(self, make):
        backtest, bid, panel, page = _opened(make, key="k")
        editor = Chart(backtest, f"/s/{bid}/ws?view=v1", key="k")
        editor.until("init")
        other = Chart(backtest, f"/s/{bid}/ws?view=v1", key="k")
        other.until("init")
        looker = Chart(backtest, f"/s/{bid}/ws?view=v1")
        looker.until("init")
        line = {
            "type": "trendline",
            "id": "tline_7",
            "time1": _T0 // 1000,
            "price1": 3905.0,
            "time2": _14 // 1000,
            "price2": 3906.0,
            "color": "#2196f3",
            "source": "user",
        }
        editor.send(type="drawing_updated", drawing=line)  # fmt: skip
        assert other.until("add_drawing")["drawing"]["id"] == "tline_7"
        looker.send(type="drawing_updated", drawing={**line, "id": "tline_8"})  # not kept
        editor.send(type="drawing_updated", drawing={**line, "price2": 3907.0})
        assert other.until("update_drawing")["drawing"]["price2"] == 3907.0
        chart = backtest._open[bid].replay.feeds["v1"].chart
        page.state(lambda m: m["charts"]["v1"]["drawings"] == 1)
        assert [d.id for d in chart._drawings] == ["tline_7"]
        editor.send(type="drawing_deleted", id="tline_7")  # «Clear» sends one each
        assert other.until("remove_drawing")["id"] == "tline_7"
        page.state(lambda m: m["charts"]["v1"]["drawings"] == 0)
        for socket_ in (looker, other, editor, page, panel):
            socket_.close()

    def test_a_page_that_comes_back_in_a_play_misses_nothing(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        page.send(type="speed", speed=300)
        page.state(lambda m: m["speed"] == 300)
        page.send(type="play")
        page.state(lambda m: m["clock"] >= _at("14:03"), timeout=30)
        late = Chart(backtest, f"/s/{bid}/ws?view=v1")  # a reload, in the middle
        bars = {b["time"]: b for b in late.until("init")["bars"]}
        page.state(lambda m: m["clock"] >= _at("14:12"), timeout=30)
        page.send(type="pause")
        page.state(lambda m: not m["playing"])
        while True:
            message = late.read(2)
            if message is None:
                break
            if message["type"] == "candles":
                bars.update({b["time"]: b for b in message["bars"]})
        fresh = Chart(backtest, f"/s/{bid}/ws?view=v1")
        whole = fresh.until("init")["bars"]
        assert [bars[t] for t in sorted(bars)] == whole
        for socket_ in (fresh, late, page, panel):
            socket_.close()

    def test_the_layout_of_a_backtest_that_is_not_open_is_its_charts_json(self, make, folder):
        backtest, bid, panel, page = _opened(make)
        page.send(type="add_chart", timeframe="4h")
        page.until("layout_changed")
        for socket_ in (page, panel):
            socket_.close()
        backtest.stop()
        again = make()
        layout = _get_json(again, f"/s/{bid}/layout")
        assert (layout["rows"], layout["views"], layout["replay"]) == (
            [["v1"], ["v2"]],
            [{"id": "v1", "title": "XAUUSD 1m"}, {"id": "v2", "title": "XAUUSD 4h"}],
            "server",
        )


# ---------------------------------------------------------------------------
# The venue's ticks, a day ahead
# ---------------------------------------------------------------------------


class _Gated(Venue):
    """The fake terminal whose ticks wait until the test lets them go."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.gate = threading.Event()

    def fetch_ticks(self, symbol, start_ms, end_ms):
        self.gate.wait(30)
        return super().fetch_ticks(symbol, start_ms, end_ms)


class _SlowNextDay(Venue):
    """The fake terminal whose ticks of 4 November wait until the test lets them go
    (its one-second calls that warm the terminal answer at once)."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.gate = threading.Event()
        self.fetching = threading.Event()

    def fetch_ticks(self, symbol, start_ms, end_ms):
        if ms(2026, 11, 4) <= start_ms < ms(2026, 11, 5) and end_ms - start_ms > 999:
            self.fetching.set()
            self.gate.wait(60)
        return super().fetch_ticks(symbol, start_ms, end_ms)


class TestTicksAhead:
    def test_the_replay_waits_for_a_day_whose_ticks_are_not_there_yet(self, make, folder):
        rows = [
            {"timestamp": _T0 + i * _MIN, "open": o, "high": h, "low": lo, "close": c,
             "volume": float(n), "close_time": _T0 + i * _MIN + _MIN - 1}
            for i, (_, o, h, lo, c, n) in enumerate(_NOV3)
        ]  # fmt: skip
        ticks = [
            {"time": row["timestamp"] + k * 15_000 + 100, "bid": row["open"] + 0.01 * k,
             "ask": row["open"] + 0.01 * k + 0.1}
            for row in rows for k in range(4)
        ]  # fmt: skip
        venue = _Gated(rows, ticks, paths=PATHS)
        backtest = make(venue)
        panel = Socket(backtest)
        bid = _create(panel, ticks="venue")["id"]
        page = Page(backtest, bid)
        page.until("access")
        jobs = panel.until("jobs", lambda m: any("for the replay" in j["title"] for j in m["jobs"]))
        assert [j["title"] for j in jobs["jobs"] if "for the replay" in j["title"]] == [
            "XAUUSD: ticks 2026-11-03, for the replay"
        ]
        page.send(type="step")
        state = page.state(lambda m: m["waiting"])
        assert state["status"] == "Waiting for the ticks of 2026-11-03…"
        assert state["clock"] == ms(2026, 11, 3) - 1
        venue.gate.set()
        state = page.state(lambda m: m["clock"] == _at("13:59") + 59_999, timeout=30)
        assert (state["waiting"], state["status"]) == (False, "")
        tick_files = list((folder / "_data").rglob("ticks/2026-11-03.npz"))
        assert len(tick_files) == 1
        for socket_ in (page, panel):
            socket_.close()

    def test_the_next_days_download_does_not_hold_the_replay(self, make):
        """While the ticks of the day after are downloaded (a job, through the same
        venue), the replay plays the day it is in: it stops at the fill and the close."""
        nov3 = _nov3_ticks()
        one = [
            {"time": int(t), "bid": float(b), "ask": float(a)}
            for t, b, a in zip(nov3.time, nov3.bid, nov3.ask)
        ]
        rows = [
            candle(_T0 + day + i * _MIN, o, h, lo, c, n)
            for day in (0, _DAY)
            for i, (_, o, h, lo, c, n) in enumerate(_NOV3)
        ]
        venue = _SlowNextDay(rows, one + [dict(t, time=t["time"] + _DAY) for t in one], paths=PATHS)
        backtest = make(venue)
        panel = Socket(backtest)
        name = "XAUUSD 2026-11-03 to 2026-11-04"
        bid = _create(panel, name=name, ticks="venue", end="2026-11-04")["id"]
        page = Page(backtest, bid)
        page.until("access")
        try:
            assert venue.fetching.wait(30)  # the job of 4 November is in the venue
            _at_14(page)
            _limit(backtest._open[bid].session)
            page.send(type="speed", speed=300)
            page.state(lambda m: m["speed"] == 300)
            page.send(type="play")
            state = page.state(lambda m: m["status"].startswith("Paused"), timeout=30)
            assert state["status"] == "Paused: #1 buy limit filled at 3899.31"
            page.send(type="play")
            state = page.state(lambda m: "closed" in m["status"], timeout=30)
            assert state["status"] == "Paused: #1 closed 0.20 at 3901.31 (tp), +40.00"
            assert not venue.gate.is_set()  # all of it while the download waited
        finally:
            venue.gate.set()
        for socket_ in (page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# A slow page gets the newest state
# ---------------------------------------------------------------------------


class _Gate:
    """A socket whose sends wait until the test opens it."""

    def __init__(self):
        self.got = []
        self.at = []  # when each was sent
        self.open = asyncio.Event()
        self.closed = None

    async def send_text(self, text):
        await self.open.wait()
        self.got.append(json.loads(text))
        self.at.append(time.monotonic())

    async def close(self, code=1000):
        self.closed = code


class TestTheOutbox:
    def test_a_page_that_cannot_keep_up_gets_the_newest_state_not_a_backlog(self):
        async def scenario():
            socket_ = _Gate()
            peer = server_module.Peer(socket_, "slow")

            def put(message):
                kind = message["type"]
                peer.put(json.dumps(message), kind, message if kind == "candles" else None)

            def bar(t, c):
                return {"time": t, "open": 1, "high": 2, "low": 0, "close": c}

            put({"type": "access", "edit": True})  # in flight: waits for the gate
            await asyncio.sleep(0)
            put({"type": "candles", "clock": 1, "bars": [bar(60, 1.0)], "points": {}})
            put({"type": "candles", "clock": 2, "bars": [bar(60, 1.5), bar(120, 2.0)],
                 "points": {"EMA(3)": [{"time": 60, "value": 1.2}]}})  # fmt: skip
            put({"type": "replay", "clock": 1})
            put({"type": "replay", "clock": 2})
            merged = [m for m in (json.loads(item[1]) for item in peer.queue)]
            socket_.open.set()
            await _until(lambda: len(socket_.got) == 2)
            peer.ack()  # the page has drawn the candles
            await _until(lambda: len(socket_.got) == 3)
            peer.stop()
            return merged, socket_.got

        merged, got = asyncio.run(scenario())
        assert [m["type"] for m in got] == ["access", "candles", "replay"]
        assert got[1] == {
            "type": "candles",
            "clock": 2,
            "bars": [
                {"time": 60, "open": 1, "high": 2, "low": 0, "close": 1.5},
                {"time": 120, "open": 1, "high": 2, "low": 0, "close": 2.0},
            ],
            "points": {"EMA(3)": [{"time": 60, "value": 1.2}]},
        }
        assert got[2] == {"type": "replay", "clock": 2}
        assert len(merged) == 3  # access, one candles, one replay

    def test_a_new_init_takes_the_place_of_what_waited_before_it(self):
        async def scenario():
            socket_ = _Gate()
            peer = server_module.Peer(socket_, "slow")
            peer.put(json.dumps({"type": "access"}))
            await asyncio.sleep(0)
            for message in ({"type": "init", "n": 1}, {"type": "candles", "bars": []},
                            {"type": "add_drawing"}, {"type": "init", "n": 2}):  # fmt: skip
                kind = message["type"]
                peer.put(json.dumps(message), kind, message if kind == "candles" else None)
            socket_.open.set()
            await _until(lambda: len(socket_.got) == 3)
            peer.stop()
            return socket_.got

        got = asyncio.run(scenario())
        assert got == [{"type": "access"}, {"type": "add_drawing"}, {"type": "init", "n": 2}]

    def test_an_update_waits_until_the_page_has_drawn_the_one_before(self, monkeypatch):
        """A browser reads its socket as fast as the network brings it: without an
        answer, a page slower than the replay would fall further behind for as long
        as it played.  The update after one sent waits for the page's ``ack``, and
        what comes meanwhile is merged into it; with no answer it goes after
        ``ACK_WAIT_S``."""
        monkeypatch.setattr(server_module, "ACK_WAIT_S", 0.5)

        async def scenario():
            socket_ = _Gate()
            socket_.open.set()
            peer = server_module.Peer(socket_, "slow")

            def candles(clock, close):
                message = {"type": "candles", "clock": clock,
                           "bars": [{"time": 60, "close": close}], "points": {}}  # fmt: skip
                peer.put(json.dumps(message), "candles", message)

            async def got(n):
                await _until(lambda: len(socket_.got) == n)

            candles(1, 1.0)
            await got(1)
            for clock in (2, 3, 4):  # the page has not answered: these wait, merged
                candles(clock, float(clock))
            await asyncio.sleep(0.2)
            waiting = (len(socket_.got), len(peer.queue))
            peer.ack()
            await got(2)
            peer.ack()
            candles(5, 5.0)  # answered: it goes at once
            await got(3)
            candles(6, 6.0)  # never answered: it goes after ACK_WAIT_S
            await got(4)
            peer.stop()
            return waiting, socket_.got, socket_.at[3] - socket_.at[2]

        waiting, got, held = asyncio.run(scenario())
        assert waiting == (1, 1)
        assert [m["clock"] for m in got] == [1, 4, 5, 6]
        assert got[1]["bars"] == [{"time": 60, "close": 4.0}]
        assert 0.45 < held < 3.0

    def test_a_page_that_does_not_answer_is_sent_one_update_until_it_does(self, make, monkeypatch):
        """Through the server: a chart socket that reads nothing gets the first update
        of a play, then the newest one when it answers.  Its answer reaches no
        handler (a page that only looks answers too)."""
        monkeypatch.setattr(server_module, "ACK_WAIT_S", 60.0)
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        chart = Socket(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("init")
        _drain(chart, 0.5)  # what a page is sent on connecting
        page.send(type="speed", speed=60)
        page.state(lambda m: m["speed"] == 60)
        page.send(type="play")
        page.state(lambda m: m["clock"] >= _at("14:03"), timeout=30)
        page.send(type="pause")
        end = page.state(lambda m: not m["playing"])["clock"]
        first = _drain(chart)
        assert [m["type"] for m in first] == ["candles"]
        assert first[0]["clock"] < _at("14:01")
        chart.ws.send(ACK)
        then = _drain(chart)
        assert [m["type"] for m in then] == ["candles"]
        assert then[0]["clock"] == end
        times = [b["time"] for b in then[0]["bars"]]
        assert times == sorted(set(times)) and times[-1] * 1000 <= end < times[-1] * 1000 + _MIN
        chart.ws.send(ACK)
        assert _drain(chart) == []  # nothing new, and no answer to the answer
        for socket_ in (chart, page, panel):
            socket_.close()


def _drain(socket_, quiet=1.0):
    """What *socket_* is sent until it is *quiet* seconds without a message (no heartbeat)."""
    got = []
    while True:
        try:
            message = json.loads(socket_.ws.recv(timeout=quiet))
        except TimeoutError:
            return got
        if message["type"] != "heartbeat":
            got.append(message)


async def _until(test, timeout=10.0):
    end = time.monotonic() + timeout
    while not test() and time.monotonic() < end:
        await asyncio.sleep(0.01)
