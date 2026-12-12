"""
The strategy on a manual backtest's charts (v1.4.0 Part 8): walked beside the
replay as a live session walks it, each chart shows its drawings as they stood at
the replay's time and its signals once their candle has closed.

First the walk alone, over made-up candles on a grid of quarters (every mean of 4
or 8 of them is exact, so a cross never hangs on a rounding), checked against
what the strategy draws worked out by hand; then a real server on a free port,
websocket clients and the fake MetaTrader terminal of ``test_data_ticks`` fed the
same candles — no terminal, no network.  The answers this follows: the panel's
«Strategy on the charts» says whether the strategy runs for a backtest (Q8.3 a);
the strategy is a picture (Q7.2 a).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from test_data_ticks import candle, ms
from test_manual_backtest import NAME, Socket, Venue, _create
from test_manual_replay import Chart, Page

import AlgoTradeKit.data._download as download
from AlgoTradeKit.manual import ManualBacktest
from AlgoTradeKit.manual._strategy import StrategyBacktest, StrategyWalk, strategy_candles
from AlgoTradeKit.simulate import SimulateConfig, SimulationStepper
from AlgoTradeKit.strategy import BaseStrategy, ExitSignal, Signal
from AlgoTradeKit.visual import server as _visual_server
from AlgoTradeKit.visual.indicator_renderer import add_strategy_drawings

_MIN = 60_000
_15M = 15 * _MIN
_NOV2 = ms(2026, 11, 2)
_NOV3 = ms(2026, 11, 3)
_WALK = 120.0  # seconds a walk may take on a slow machine


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05 12:00 UTC: November is over) and no pause
    between the fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


# ---------------------------------------------------------------------------
# The strategy and its candles
# ---------------------------------------------------------------------------


class LinesCross(BaseStrategy):
    """A textbook moving-average cross on 15m closes, the mean of 4 over the mean of
    8.  Each crossing gets a line from its candle — at its low on a cross up, at its
    high on a cross down — and a signal; once a close takes the line out, the line
    is erased and an exit signal says so."""

    primary_timeframe = "15m"
    warmup_period = 8
    FAST, SLOW = 4, 8

    def prepare_indicators(self, data):
        df = data[self.primary_timeframe].copy()
        df["_fast"] = df["close"].rolling(self.FAST).mean()
        df["_slow"] = df["close"].rolling(self.SLOW).mean()
        data[self.primary_timeframe] = df
        return data

    def setup(self, data):
        self.lines = {}

    def generate_signals(self, i, data):
        df = data[self.primary_timeframe]
        fast, slow = df["_fast"], df["_slow"]
        before, now = fast.iat[i - 1] - slow.iat[i - 1], fast.iat[i] - slow.iat[i]
        if before <= 0 < now:
            side, price = "buy", float(df["low"].iat[i])
        elif before >= 0 > now:
            side, price = "sell", float(df["high"].iat[i])
        else:
            return []
        t, close = int(df["timestamp"].iat[i]), float(df["close"].iat[i])
        key = f"{side}{t}"
        self.lines[key] = (side, price)
        self.draw(
            {
                "type": "trendline",
                "time1": t // 1000,
                "price1": price,
                "time2": None,
                "price2": price,
                "key": key,
            }
        )
        if close == price:  # no room for a stop: the line, no signal
            return []
        risk = abs(close - price)
        return [
            Signal(
                direction="long" if side == "buy" else "short",
                entry_price=close,
                stop_loss=price,
                take_profit=close + 2 * risk if side == "buy" else close - 2 * risk,
                timestamp=t,
                candle_index=i,
                timeframe=self.primary_timeframe,
            )
        ]

    def detect_exit_signals(self, i, data):
        df = data[self.primary_timeframe]
        t, close = int(df["timestamp"].iat[i]), float(df["close"].iat[i])
        out = []
        for key, (side, price) in list(self.lines.items()):
            if (side == "buy" and close < price) or (side == "sell" and close > price):
                del self.lines[key]
                self.erase(key)
                out.append(ExitSignal("line taken out", close, t, i))
        return out


class QuickLinesCross(LinesCross):
    """The same, with the live hook: one new row's means, not the tail again."""

    def update_indicators(self, data, new_index):
        df = data[self.primary_timeframe]
        closes = df["close"].to_numpy()
        for column, n in (("_fast", self.FAST), ("_slow", self.SLOW)):
            if new_index + 1 >= n:
                df.loc[new_index, column] = closes[new_index + 1 - n : new_index + 1].mean()


def _rows(start, end):
    """Made-up 1m candles from *start* to *end* (left out): a wave on a grid of
    quarters, by the minute since 1970, each candle opening at the last close."""
    rows, last = [], None
    for t in range(start, end, _MIN):
        i = t // _MIN
        wave = 40 * math.sin(2 * math.pi * i / 150) + 12 * math.sin(2 * math.pi * i / 41)
        c = 3900.0 + 0.25 * round(wave)
        o = c if last is None else last
        rows.append(candle(t, o, max(o, c) + 0.25, min(o, c) - 0.25, c, 4))
        last = c
    return rows


def _frame(rows):
    return pd.DataFrame(rows)[["timestamp", "open", "high", "low", "close", "volume"]]


def _by_hand(rows):
    """What the strategy draws, erases and signals, worked out from the 15m candles
    without it: ``{key: [drawn, erased or None]}``, each the close (ms) of the candle
    that did it, and the signals' ``(time, close, kind)`` in order."""
    groups: dict[int, list] = {}
    for r in rows:
        groups.setdefault(r["timestamp"] // _15M * _15M, []).append(r)
    bars = [
        (t, max(r["high"] for r in g), min(r["low"] for r in g), g[-1]["close"])
        for t, g in sorted(groups.items())
    ]
    closes = [b[3] for b in bars]
    lines, standing, marks = {}, {}, []
    for i, (t, high, low, close) in enumerate(bars):
        if i < LinesCross.warmup_period:
            continue
        at = t + _15M - 1
        before = sum(closes[i - 4 : i]) / 4 - sum(closes[i - 8 : i]) / 8
        now = sum(closes[i - 3 : i + 1]) / 4 - sum(closes[i - 7 : i + 1]) / 8
        side = "buy" if before <= 0 < now else "sell" if before >= 0 > now else None
        if side is not None:
            key = f"{side}{t}"
            lines[key] = [at, None]
            standing[key] = (side, low if side == "buy" else high)
            if close != standing[key][1]:
                marks.append((t, at, "signal"))
        for key, (s, price) in list(standing.items()):
            if (s == "buy" and close < price) or (s == "sell" and close > price):
                lines[key][1] = at
                del standing[key]
                marks.append((t, at, "exit"))
    return lines, marks


def _demo():
    """examples/13 as a module: its panel starts only as a script."""
    path = Path(__file__).parents[1] / "examples" / "13_manual_backtest.py"
    spec = importlib.util.spec_from_file_location("demo_13", path)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    return demo


def _walked(strategy, rows, start, end, **kw):
    walk = StrategyWalk(strategy, _frame(rows), start, end, **kw)
    walk.start()
    assert walk.join(_WALK), "the walk did not end"
    return walk


@pytest.fixture(scope="module")
def walked():
    """Nov 2 is the history, Nov 3 00:00–12:00 the backtest: 96 candles of 15m seed
    the strategy, 48 are walked."""
    rows = _rows(_NOV2, _NOV3 + 12 * 60 * _MIN)
    end = _NOV3 + 12 * 60 * _MIN - 1
    return _walked(QuickLinesCross, rows, _NOV3, end), rows, end


def _standing(lines, clock):
    return {
        f"s:{key}"
        for key, (drawn, erased) in lines.items()
        if drawn <= clock and (erased is None or erased > clock)
    }


# ---------------------------------------------------------------------------
# The walk
# ---------------------------------------------------------------------------


class TestTheWalk:
    def test_at_any_clock_it_shows_what_stood_after_the_last_closed_candle(self, walked):
        walk, rows, end = walked
        assert walk.state == "done" and walk.ready
        lines, marks = _by_hand(rows)
        assert any(drawn >= _NOV3 and erased is not None for drawn, erased in lines.values())
        for close in range(_NOV3 - 1, end + 1, _15M):
            for clock in (close - 1, close, close + 1):
                if clock < _NOV3 - 1:
                    continue
                assert set(walk.drawings_at(clock)) == _standing(lines, clock), clock
                shown = [(m["time"], m["closed"], m["kind"]) for m in walk.markers_at(clock)]
                assert shown == [m for m in marks if m[1] <= clock], clock

    def test_a_line_erased_later_shows_before_its_erase(self, walked):
        walk, rows, _ = walked
        lines, _ = _by_hand(rows)
        key, (drawn, erased) = next(
            (k, v) for k, v in lines.items() if v[0] >= _NOV3 and v[1] is not None
        )
        sid = f"s:{key}"
        assert sid not in walk.drawings_at(drawn - 1)
        assert sid in walk.drawings_at(drawn)
        assert sid in walk.drawings_at(erased - 1)
        assert sid not in walk.drawings_at(erased)
        line = walk.drawings_at(drawn)[sid]
        assert line["type"] == "trendline" and line["time2"] is None
        assert line["time1"] * 1000 + _15M - 1 == drawn  # drawn from its own candle

    def test_a_signal_is_marked_once_its_candle_has_closed(self, walked):
        walk, _, _ = walked
        signals = [m for m in walk.markers if m["closed"] >= _NOV3]
        assert {m["kind"] for m in signals} == {"signal", "exit"}
        for marker in signals:
            assert marker["closed"] == marker["time"] + _15M - 1
            assert marker not in walk.markers_at(marker["closed"] - 1)
            assert marker in walk.markers_at(marker["closed"])
        buy = next(m for m in signals if m.get("side") == "buy")
        assert buy["stop"] < buy["entry"] < buy["target"]
        assert buy["target"] - buy["entry"] == 2 * (buy["entry"] - buy["stop"])
        sell = next(m for m in signals if m.get("side") == "sell")
        assert sell["target"] < sell["entry"] < sell["stop"]
        exit_ = next(m for m in signals if m["kind"] == "exit")
        assert exit_["reason"] == "line taken out" and exit_["price"] is not None

    def test_the_seed_s_drawings_and_signals_stand_from_the_start(self, walked):
        walk, rows, _ = walked
        lines, marks = _by_hand(rows)
        history = {k for k, (drawn, _) in lines.items() if drawn < _NOV3}
        standing = {f"s:{k}" for k in history if lines[k][1] is None or lines[k][1] >= _NOV3}
        gone = {f"s:{k}" for k in history} - standing
        assert standing and gone  # some still stand at the start, some were taken out
        assert set(walk.drawings_at(_NOV3 - 1)) == standing
        assert len(walk.markers_at(_NOV3 - 1)) == sum(1 for m in marks if m[1] < _NOV3)

    def test_the_walk_is_the_one_a_live_session_makes_without_the_hook(self, walked):
        """The fallback (``prepare_indicators`` over the tail again) and the hook walk
        alike: the walk is ``advance_live_candle``'s, either way."""
        quick, rows, end = walked
        rows = [r for r in rows if r["timestamp"] < _NOV3 + 3 * 60 * _MIN]
        slow = _walked(LinesCross, rows, _NOV3, _NOV3 + 3 * 60 * _MIN - 1)
        assert slow.state == "done"
        assert slow.events == [e for e in quick.events if e[0] < _NOV3 + 3 * 60 * _MIN]
        assert slow.markers == [m for m in quick.markers if m["closed"] < _NOV3 + 3 * 60 * _MIN]

    def test_an_extend_walks_on_from_where_it_ended(self, walked):
        whole, rows, end = walked
        six = _NOV3 + 6 * 60 * _MIN
        walk = _walked(QuickLinesCross, [r for r in rows if r["timestamp"] < six], _NOV3, six - 1)
        strategy, done = walk._strategy, walk.done
        assert done == 24 and walk.walked_to == six - 1
        walk.extend(_frame(rows), end)
        assert walk.join(_WALK) and walk.state == "done"
        assert walk._strategy is strategy  # not seeded again
        assert walk.done == done + 24 and walk.walked_to == end
        assert walk.events == whole.events and walk.markers == whole.markers

    def test_a_strategy_that_raises_stops_the_walk_where_it_raised(self, walked):
        whole, rows, end = walked
        two = _NOV3 + 2 * 60 * _MIN

        class Broken(QuickLinesCross):
            def generate_signals(self, i, data):
                if int(data["15m"]["timestamp"].iat[i]) == two:
                    return [1 / 0]
                return super().generate_signals(i, data)

        walk = _walked(Broken, rows, _NOV3, end)
        assert walk.state == "failed" and walk.ready
        assert walk.text == "stopped at 2026-11-03 02:15: ZeroDivisionError: division by zero"
        assert walk.status() == {"state": "failed", "text": walk.text}
        assert walk.walked_to == two - 1
        # What it drew until then stays, as it stood after the last candle it walked
        assert walk.drawings_at(end) == whole.drawings_at(two - 1)
        assert walk.markers_at(end) == whole.markers_at(two - 1)
        walk.extend(_frame(rows), end + _15M)  # an Extend does not wake a failed strategy
        assert walk.join(1) and walk.state == "failed"

    def test_without_history_its_first_candles_seed_it(self):
        """No candle closed before the start: the strategy's first ``warmup_period``
        candles seed it, so an indicator that refuses fewer is not refused."""
        rows = _rows(_NOV3, _NOV3 + 3 * 60 * _MIN)
        end = _NOV3 + 3 * 60 * _MIN - 1

        class Strict(QuickLinesCross):
            def prepare_indicators(self, data):
                if len(data["15m"]) < self.SLOW:
                    raise ValueError("SMA requires at least 8 data points")
                return super().prepare_indicators(data)

        walk = _walked(Strict, rows, _NOV3, end)
        assert walk.state == "done" and walk.done == 12 - 8
        lines, marks = _by_hand(rows)
        for clock in range(_NOV3 + 8 * _15M - 1, end + 1, _15M):
            assert set(walk.drawings_at(clock)) == _standing(lines, clock)
            assert len(walk.markers_at(clock)) == sum(1 for m in marks if m[1] <= clock)

    def test_a_function_that_returns_no_strategy_is_said_so(self):
        rows = _rows(_NOV3, _NOV3 + 60 * _MIN)
        walk = _walked(lambda: "macd", rows, _NOV3, _NOV3 + 60 * _MIN - 1)
        assert walk.state == "failed"
        assert walk.text.startswith("stopped at 2026-11-03 00:00: TypeError: the strategy function")

    def test_the_demos_strategy_walks(self):
        """examples/13's ``MovingAverageLines`` (``--strategy``), on a day's history and
        six hours: it draws, erases and signals, with no hook of its own."""
        demo = _demo()
        rows = _rows(_NOV2, _NOV3 + 6 * 60 * _MIN)
        walk = _walked(demo.MovingAverageLines, rows, _NOV3, _NOV3 + 6 * 60 * _MIN - 1)
        assert walk.state == "done" and walk.done == 24
        assert {what for _, what, _ in walk.events} == {"draw", "erase"}
        assert {m["kind"] for m in walk.markers} == {"signal", "exit"}
        line = next(payload for _, what, payload in walk.events if what == "draw")
        assert line["type"] == "trendline" and line["time2"] is None

    def test_the_demos_strategy_marks_each_cross_on_a_chart_of_its_own(self):
        """examples/13 with ``--strategy``: «Lines» (its draw and erase) and «Crosses» (a
        box at each cross on the chart it is handed), and its own account."""
        demo = _demo()
        rows = _rows(_NOV2, _NOV3 + 6 * 60 * _MIN)
        charts = {"Lines": lambda s, c: None, "Crosses": lambda s, c: s.attach_crosses(c)}
        end = _NOV3 + 6 * 60 * _MIN - 1
        walk = _walked(demo.MovingAverageLines, rows, _NOV3, end, charts=charts, config=_ACCOUNT)
        assert walk.state == "done" and walk.layers == ["Lines", "Crosses"]
        closes = range(_NOV3 + _15M - 1, end + 1, _15M)
        lines = [d for c in closes for d in walk.layer_at("Lines", c).values()]
        assert lines and all(d["type"] == "trendline" for d in lines)  # erased once taken out
        crosses = walk.layer_at("Crosses", end).values()
        assert crosses and {d["type"] for d in crosses} == {"box"}
        assert {d["label"] for d in crosses} <= {"buy", "sell"}
        assert walk.positions_at(end)

    def test_the_demos_cross_that_closes_on_its_line_gives_no_signal(self):
        """Found by the check on gold: a cross candle that closed at its low left no room
        for a stop, and ``Signal`` refuses a stop at the entry — the walk stopped."""
        strategy = _demo().MovingAverageLines()
        drawn = []
        strategy._draw_hook = lambda what, payload: drawn.append((what, payload))
        strategy.setup({})
        frame = pd.DataFrame(
            {
                "timestamp": [_NOV3, _NOV3 + _15M],
                "open": [1.0, 1.0],
                "high": [2.0, 2.0],
                "low": [0.5, 0.5],
                "close": [1.0, 0.5],  # a cross up, closing at its low
                "volume": [1.0, 1.0],
                "_fast": [1.0, 2.0],
                "_slow": [1.5, 1.5],
            }
        )
        assert strategy.generate_signals(1, {"15m": frame}) == []
        assert [(what, line["price1"]) for what, line in drawn] == [("draw", 0.5)]
        frame.loc[1, "close"] = 1.0  # room for a stop: a buy, its stop on the line
        [signal] = strategy.generate_signals(1, {"15m": frame})
        assert (signal.direction, signal.stop_loss, signal.take_profit) == ("long", 0.5, 2.0)

    def test_its_candles_are_the_venue_s_whatever_minute_is_missing(self):
        rows = _rows(_NOV3 + 5 * _MIN, _NOV3 + 60 * _MIN)
        del rows[20]  # 00:25: no trade that minute
        made = strategy_candles(_frame(rows), "15m")
        # 00:00 began before the first 1m candle: left out; 00:15 keeps its 14 minutes
        assert list(made["timestamp"]) == [_NOV3 + i * _15M for i in (1, 2, 3)]
        bucket = [r for r in rows if _NOV3 + _15M <= r["timestamp"] < _NOV3 + 2 * _15M]
        assert made["high"].iat[0] == max(r["high"] for r in bucket)
        assert made["close"].iat[0] == bucket[-1]["close"]
        assert list(strategy_candles(_frame(rows), "1m")["timestamp"]) == [
            r["timestamp"] for r in rows
        ]


# ---------------------------------------------------------------------------
# On the charts
# ---------------------------------------------------------------------------


@pytest.fixture()
def folder(tmp_path):
    return tmp_path / "manual_backtests"


@pytest.fixture()
def make(folder):
    made = []

    def make(venue=None, **kw):
        venue = venue or Venue(_rows(_NOV3, _NOV3 + 6 * 60 * _MIN))
        backtest = ManualBacktest(venue, folder=folder, **kw)
        backtest.start(open_browser=False)
        made.append(backtest)
        return backtest

    yield make
    for backtest in made:
        backtest.stop()


def _walk_of(backtest, bid):
    """The open backtest's walk, once it has walked."""
    end = time.monotonic() + 15
    while backtest._open[bid].replay.walk is None:
        assert time.monotonic() < end, "no walk"
        time.sleep(0.05)
    walk = backtest._open[bid].replay.walk
    assert walk.join(_WALK)
    return walk


def _strategy_jobs(backtest):
    """The walk's rows in the panel's ACTIVITY, as the panel is sent them."""
    return [j for j in backtest._jobs_message()["jobs"] if j["kind"] == "strategy"]


def _strategy_ids(drawings):
    return {d["id"] for d in drawings if str(d["id"]).startswith("s")}


def _drawn(chart):
    """The strategy's drawings a chart's socket has been sent, init and changes."""
    shown: dict[str, dict] = {}
    for m in chart.seen:
        if m["type"] == "init":
            shown = {d["id"]: d for d in m["drawings"]}
        elif m["type"] == "add_drawing":
            shown[m["drawing"]["id"]] = m["drawing"]
        elif m["type"] == "remove_drawing":
            shown.pop(m["id"], None)
    return {k: v for k, v in shown.items() if k.startswith("s")}


def _settle(chart, quiet=1.0):
    while chart.read(quiet) is not None:
        pass


def _expected_markers(walk, clock):
    return [
        {k: v for k, v in m.items() if k not in ("time", "closed")} | {"time": m["time"] // 1000}
        for m in walk.markers_at(clock)
    ]


class TestOnTheCharts:
    def test_each_chart_shows_the_walk_at_the_replay_s_clock(self, make, folder):
        backtest = make(strategy=QuickLinesCross)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        [job] = _strategy_jobs(backtest)
        assert (job["title"], job["state"], job["text"]) == (
            "XAUUSD: the strategy",
            "done",
            "Ready.",
        )
        state = page.state(lambda m: (m.get("strategy") or {}).get("state") == "done")
        assert state["strategy"] == {"state": "done", "text": ""}

        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        switch = chart.until("strategy_switch")
        assert switch == {"type": "strategy_switch", "available": True, "on": False}
        assert chart.until("markers")["markers"] == []
        _settle(chart)
        assert _drawn(chart) == {}  # each chart's switch is off at first

        chart.send(type="strategy", on=True)
        assert chart.until("strategy_switch")["on"] is True
        clock = backtest._open[bid].session.clock
        _settle(chart)
        assert set(_drawn(chart)) == set(walk.drawings_at(clock))

        # Just before a line is taken out, then the minute that takes it out
        erased, key = next((t, p) for t, what, p in walk.events if what == "erase")
        page.send(type="goto", to=erased - _MIN + 1)
        page.state(lambda m: m["clock"] == erased - _MIN)
        init = chart.until("init")
        assert _strategy_ids(init["drawings"]) == set(walk.drawings_at(erased - _MIN))
        assert f"s:{key}" in _strategy_ids(init["drawings"])
        markers = chart.until("markers")["markers"]
        assert markers == _expected_markers(walk, erased - _MIN)
        for d in init["drawings"]:
            if d["id"].startswith("s"):
                assert (d["editable"], d["deletable"], d["source"]) == (False, False, "server")
                assert "key" not in d
        chart.seen.clear()
        page.send(type="step")  # 1m: the candle that takes the line out closes
        page.state(lambda m: m["clock"] == erased)
        removed = chart.until("remove_drawing", lambda m: m["id"] == f"s:{key}")
        assert removed["id"] == f"s:{key}"
        _settle(chart)
        assert [m["type"] for m in chart.seen].count("init") == 0  # moved, not sent whole
        held = backtest._open[bid].replay.feeds["v1"].chart._drawings
        assert _strategy_ids(d.to_dict() for d in held) == set(walk.drawings_at(erased))

        # Go back (the page asks first): as they stood then
        page.send(type="goto", to=_NOV3 + 2 * 60 * _MIN, confirm=True)
        page.state(lambda m: m["clock"] == _NOV3 + 2 * 60 * _MIN - 1)
        init = chart.until("init")
        assert _strategy_ids(init["drawings"]) == set(walk.drawings_at(_NOV3 + 2 * 60 * _MIN - 1))

        for socket_ in (chart, page, panel):
            socket_.close()
        backtest.stop()
        kept = json.loads((folder / NAME / "charts.json").read_text())
        assert kept["charts"]["v1"]["strategy"] is True
        assert all(not d["id"].startswith("s") for d in kept["charts"]["v1"]["drawings"])

    def test_on_a_chart_of_another_timeframe_a_marker_sits_on_the_candle_that_holds_it(self, make):
        backtest = make(strategy=QuickLinesCross)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("strategy_switch")
        chart.send(type="set_timeframe", tf="1h")
        chart.until("init", lambda m: m["title"] == "XAUUSD 1h")
        chart.send(type="strategy", on=True)
        chart.until("strategy_switch", lambda m: m["on"])
        page.send(type="goto", to=_NOV3 + 6 * 60 * _MIN)
        page.state(lambda m: m["clock"] == _NOV3 + 6 * 60 * _MIN - 1)
        markers = chart.until("markers", lambda m: m["markers"])["markers"]
        hours = sorted({m["time"] for m in markers})
        assert all(t % 3600 == 0 for t in hours)
        assert [m["time"] for m in markers] == [
            m["time"] // 3_600_000 * 3600 for m in walk.markers_at(_NOV3 + 6 * 60 * _MIN - 1)
        ]
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_a_viewer_cannot_move_or_delete_the_strategy_s_drawings(self, make):
        backtest = make(strategy=QuickLinesCross)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        page.send(type="goto", to=_NOV3 + 6 * 60 * _MIN)
        page.state(lambda m: m["clock"] == _NOV3 + 6 * 60 * _MIN - 1)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("strategy_switch")
        chart.send(type="strategy", on=True)
        chart.until("strategy_switch", lambda m: m["on"])
        _settle(chart)
        sid, line = next(iter(_drawn(chart).items()))
        held = backtest._open[bid].replay.feeds["v1"].chart._drawings

        chart.send(type="drawing_deleted", id=sid)
        back = chart.until("add_drawing", lambda m: m["drawing"]["id"] == sid)
        assert back["drawing"] == line
        moved = dict(line, price1=line["price1"] + 5, price2=line["price2"] + 5)
        chart.send(type="drawing_updated", drawing=moved)
        back = chart.until("update_drawing", lambda m: m["drawing"]["id"] == sid)
        assert back["drawing"]["price1"] == line["price1"]
        assert sid in {d.id for d in held}
        assert walk.drawings_at(_NOV3 + 6 * 60 * _MIN - 1)  # the walk itself untouched
        state = page.state()
        assert state["charts"]["v1"]["drawings"] == 0  # none of them is the viewer's
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_with_the_option_off_the_strategy_does_not_run(self, make, folder):
        """Q8.3 (a): no walk, no switch; turning the option on in the panel starts it."""
        backtest = make(strategy=QuickLinesCross)
        panel = Socket(backtest)
        row = _create(panel)
        bid = row["id"]
        assert row["strategy"] is False
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        assert chart.until("strategy_switch")["available"] is False
        time.sleep(0.5)
        assert backtest._open[bid].replay.walk is None
        assert not any(j["kind"] == "strategy" for j in backtest._jobs_message()["jobs"])

        panel.send(type="strategy", name=NAME, on=True)
        listed = panel.until("list", lambda m: m["backtests"][0].get("strategy") is True)
        assert listed["backtests"][0]["strategy"] is True
        assert chart.until("strategy_switch", lambda m: m["available"])["on"] is False
        walk = _walk_of(backtest, bid)
        assert walk.state == "done"
        session = json.loads((folder / NAME / "session.json").read_text())
        assert session["strategy_on_charts"] is True

        chart.send(type="strategy", on=True)
        chart.until("strategy_switch", lambda m: m["on"])
        panel.send(type="strategy", name=NAME, on=False)
        assert chart.until("strategy_switch", lambda m: not m["available"])["on"] is True
        assert backtest._open[bid].replay.walk is None
        _settle(chart)
        assert _drawn(chart) == {}
        assert [m for m in chart.seen if m["type"] == "markers"][-1]["markers"] == []
        session = json.loads((folder / NAME / "session.json").read_text())
        assert session["strategy_on_charts"] is False
        for socket_ in (chart, panel):
            socket_.close()

    def test_the_option_is_changed_on_a_saved_backtest(self, make, folder):
        first = make(strategy=QuickLinesCross)
        panel = Socket(first)
        _create(panel)
        panel.close()
        first.stop()

        again = make(strategy=QuickLinesCross)
        panel = Socket(again)
        [row] = panel.until("list")["backtests"]
        assert (row["open"], row["strategy"]) == (False, False)
        panel.send(type="strategy", name=NAME, on=True)
        panel.until("list", lambda m: m["backtests"][0]["strategy"] is True)
        session = json.loads((folder / NAME / "session.json").read_text())
        assert session["strategy_on_charts"] is True
        panel.close()
        again.stop()

        # A program without a strategy: no switch on the rows, and none to turn on
        plain = make()
        panel = Socket(plain)
        [row] = panel.until("list")["backtests"]
        assert "strategy" not in row
        panel.send(type="strategy", name=NAME, on=False)
        refused = panel.until("refused")
        assert refused["text"] == "This program has no strategy."
        panel.close()

    def test_a_strategy_that_raises_says_where_it_stopped(self, make):
        two = _NOV3 + 2 * 60 * _MIN

        class Broken(QuickLinesCross):
            def generate_signals(self, i, data):
                if int(data["15m"]["timestamp"].iat[i]) == two:
                    return [1 / 0]
                return super().generate_signals(i, data)

        backtest = make(strategy=Broken)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        assert walk.state == "failed"
        state = page.state(lambda m: (m.get("strategy") or {}).get("state") == "failed")
        text = "stopped at 2026-11-03 02:15: ZeroDivisionError: division by zero"
        assert state["strategy"] == {"state": "failed", "text": text}
        [job] = _strategy_jobs(backtest)
        assert job["state"] == "failed"
        assert job["text"] == "S" + text[1:]
        # The charts show what it drew until then
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("strategy_switch")
        chart.send(type="strategy", on=True)
        chart.until("strategy_switch", lambda m: m["on"])
        page.send(type="goto", to=_NOV3 + 6 * 60 * _MIN)
        init = chart.until("init")
        assert _strategy_ids(init["drawings"]) == set(walk.drawings_at(two - 1))
        for socket_ in (chart, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# v1.4.0: the strategy's own account, its own charts, and the walk shown as far
# as it has gone (QUESTIONS-POSITIONS: QP.2 b and the decided list)
# ---------------------------------------------------------------------------

_ACCOUNT = SimulateConfig(
    initial_balance=10_000,
    symbol="XAUUSD",
    exchange_type="metatrader",
    contract_size=100.0,
    volume_min=0.01,
    volume_step=0.01,
    leverage=100,
    spread=0.2,
)


def _by_a_stepper(rows, end):
    """The account worked out without the walk: the strategy's signals over every
    15m candle to *end* (one backtest ``run()``), then a stepper candle by candle."""
    frame = strategy_candles(_frame(rows), "15m")
    frame = frame[frame["timestamp"] + _15M - 1 <= end].reset_index(drop=True)
    result = QuickLinesCross().run({"15m": frame})
    signals, exits = {}, {}
    for s in result.signals:
        signals.setdefault(s.candle_index, []).append(s)
    for e in result.exit_signals:
        exits.setdefault(e.candle_index, []).append(e)
    stepper = SimulationStepper(_ACCOUNT, record_balance_history=False)
    for i, r in enumerate(frame.itertuples(index=False)):
        candle = {"timestamp": int(r.timestamp), "open": r.open, "high": r.high, "low": r.low}
        candle.update(close=r.close, volume=r.volume)
        stepper.step(candle, signals.get(i, ()), exits.get(i, ()))
    return stepper


@pytest.fixture(scope="module")
def accounted():
    rows = _rows(_NOV2, _NOV3 + 12 * 60 * _MIN)
    end = _NOV3 + 12 * 60 * _MIN - 1
    return _walked(QuickLinesCross, rows, _NOV3, end, config=_ACCOUNT), rows, end


class TestTheAccount:
    def test_it_trades_the_strategy_s_signals_as_a_live_session_would(self, accounted):
        walk, rows, end = accounted
        stepper = _by_a_stepper(rows, end)
        final = walk.positions_at(end)
        closed = [m for kind, body in final.values() if kind == "closed" for m in body]
        mine = sorted(
            (m["trade_id"], m["open_time"], m["close_time"], m["net_pnl"]) for m in closed
        )
        theirs = sorted(
            (t.trade_id, t.open_time, t.close_time, t.net_pnl) for t in stepper.closed_trades
        )
        assert mine == theirs and len(mine) > 5
        still = sorted(t for t, (kind, _b) in final.items() if kind == "open")
        assert still == sorted(p.trade_id for p in stepper.open_positions)

    def test_a_trade_stands_at_each_clock_as_it_was_after_the_last_closed_candle(self, accounted):
        walk, _rows_, end = accounted
        kind, markers = next(
            s for s in walk.positions_at(end).values()
            if s[0] == "closed" and s[1][0]["open_time"] >= _NOV3
        )  # fmt: skip
        tid, opened, closed = (
            markers[0]["trade_id"],
            markers[0]["open_time"],
            markers[-1]["close_time"],
        )
        made = opened // _15M * _15M + _15M - 1  # the close of the candle that opened it
        gone = closed // _15M * _15M + _15M - 1
        assert tid not in walk.positions_at(made - 1)
        state, position = walk.positions_at(made)[tid]
        assert state == "open"
        assert (position["entry"], position["open_time"]) == (markers[0]["entry_price"], opened)
        assert walk.positions_at(gone - 1)[tid][0] == "open"
        assert walk.positions_at(gone)[tid] == ("closed", markers)

    def test_a_strategy_is_handed_its_account_before_the_seed_and_steps_before_it(self):
        calls = []

        class Watching(QuickLinesCross):
            def generate_signals(self, i, data):
                calls.append(("strategy", int(data["15m"]["timestamp"].iat[i])))
                return super().generate_signals(i, data)

        def hand(strategy, stepper):
            calls.append(("handed", strategy.lines if hasattr(strategy, "lines") else None))
            real = stepper.step

            def step(candle, signals=(), exit_signals=()):
                calls.append(("step", candle["timestamp"]))
                return real(candle, signals, exit_signals)

            stepper.step = step

        rows = _rows(_NOV2, _NOV3 + 3 * 60 * _MIN)
        walk = _walked(
            Watching, rows, _NOV3, _NOV3 + 3 * 60 * _MIN - 1, config=_ACCOUNT, stepper_hook=hand
        )
        assert walk.state == "done"
        assert calls[0] == ("handed", None)  # before the seed: setup() has not run
        steps = calls[1:]
        assert steps[0::2] == [("strategy", t) for _k, t in steps[1::2]]
        assert [k for k, _t in steps[1::2]] == ["step"] * (len(steps) // 2)
        times = [t for _k, t in steps[0::2]]
        assert times == sorted(times) and times[-1] == _NOV3 + 3 * 60 * _MIN - _15M
        assert len(times) == 96 - LinesCross.warmup_period + 12  # the seed's, then the walk's

    def test_without_an_account_there_are_no_positions(self, walked):
        walk, _rows_, end = walked
        assert walk.stepper is None and walk.positions_at(end) == {}


class MarkedCross(QuickLinesCross):
    """The cross with a chart of its own besides, as a program hands its strategy
    one: a box at each cross after the seed, greyed at the next cross and gone at
    the one after; an indicator put on it is not kept."""

    def setup(self, data):
        super().setup(data)
        self.marks = None
        self.count = 0

    def attach_marks(self, chart):
        self.marks = chart
        chart.add_indicator(pd.DataFrame({"time": [1], "value": [1.0]}), name="EMA 60")

    def generate_signals(self, i, data):
        out = super().generate_signals(i, data)
        df, chart = data["15m"], self.marks
        t = int(df["timestamp"].iat[i])
        if chart is not None and (f"buy{t}" in self.lines or f"sell{t}" in self.lines):
            n, self.count = self.count, self.count + 1
            box = {"type": "box", "id": f"mark{n}", "time1": t // 1000, "price1": 3950.0}
            box.update(time2=t // 1000 + 900, price2=3850.0, color="#ff9800")
            add_strategy_drawings(chart, SimpleNamespace(drawings=[box]))
            if n >= 1:
                chart.update_drawing(f"mark{n - 1}", color="#888888")
            if n >= 2:
                chart.remove_drawing(f"mark{n - 2}")
        return out


_CHARTS = {"Lines": lambda s, c: None, "Marks": lambda s, c: s.attach_marks(c)}


class TestItsOwnCharts:
    def test_each_chart_s_drawings_stand_as_they_did_after_each_closed_candle(self):
        rows = _rows(_NOV2, _NOV3 + 12 * 60 * _MIN)
        end = _NOV3 + 12 * 60 * _MIN - 1
        walk = _walked(MarkedCross, rows, _NOV3, end, charts=_CHARTS)
        assert walk.state == "done" and walk.layers == ["Lines", "Marks"]
        lines, _marks = _by_hand(rows)
        crosses = sorted(drawn for drawn, _e in lines.values() if drawn >= _NOV3)
        assert len(crosses) >= 3
        for clock in range(_NOV3 + _15M - 1, end + 1, _15M):
            # «Lines», the strategy's own chart: the seed's drawings, then draw() and erase()
            keys = {d["key"] for d in walk.layer_at("Lines", clock).values()}
            assert keys == {k[2:] for k in _standing(lines, clock)}
            # «Marks»: the newest cross's box, the one before it greyed
            k = sum(1 for c in crosses if c <= clock)
            want = {f"mark{k - 1}": "#ff9800"} if k else {}
            if k >= 2:
                want[f"mark{k - 2}"] = "#888888"
            got = walk.layer_at("Marks", clock)
            assert {i.split(":")[-1]: d["color"] for i, d in got.items()} == want
            assert all(i.startswith("s:Marks:") for i in got)
        assert all(
            r._server.port not in _visual_server._reserved_ports for r in walk._recorders.values()
        )

    def test_a_chart_function_that_raises_stops_the_walk_there(self):
        def broken(strategy, chart):
            raise RuntimeError("no such chart")

        rows = _rows(_NOV2, _NOV3 + 2 * 60 * _MIN)
        walk = _walked(MarkedCross, rows, _NOV3, _NOV3 + 2 * 60 * _MIN - 1, charts={"Z": broken})
        assert walk.state == "failed"
        assert walk.text == "stopped at 2026-11-03 00:00: RuntimeError: no such chart"


_GATE = threading.Event()
_HELD_AT = _NOV3 + 4 * 60 * _MIN  # the walk waits before this 15m candle


class HeldCross(QuickLinesCross):
    """The cross, held at 04:00 until the test lets it go."""

    def update_indicators(self, data, new_index):
        if int(data["15m"]["timestamp"].iat[new_index]) == _HELD_AT:
            assert _GATE.wait(_WALK), "never let go"
        super().update_indicators(data, new_index)


class TestShownWhileItWalks:
    def test_a_walk_is_shown_once_seeded_as_far_as_it_has_gone(self):
        _GATE.clear()
        rows = _rows(_NOV2, _NOV3 + 8 * 60 * _MIN)
        walk = StrategyWalk(HeldCross, _frame(rows), _NOV3, _NOV3 + 8 * 60 * _MIN - 1)
        walk.start()
        try:
            end = time.monotonic() + _WALK
            while walk.walked_to < _HELD_AT - 1:
                assert time.monotonic() < end, "it did not walk"
                time.sleep(0.05)
            assert (walk.ready, walk.state, walk.walked_to) == (True, "walking", _HELD_AT - 1)
        finally:
            _GATE.set()
        assert walk.join(_WALK) and walk.state == "done"

    def test_the_bar_says_where_the_walk_is_when_the_replay_is_ahead(self, make):
        _GATE.clear()
        try:
            backtest = make(strategy=HeldCross)
            panel = Socket(backtest)
            bid = _create(panel, strategy_on_charts=True)["id"]
            page = Page(backtest, bid)
            chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
            chart.until("strategy_switch", lambda m: m["available"])
            chart.send(type="strategy", on=True)
            chart.until("strategy_switch", lambda m: m["on"])
            walk = backtest._open[bid].replay.walk
            end = time.monotonic() + _WALK
            while walk.walked_to < _HELD_AT - 1:
                assert time.monotonic() < end, "it did not walk"
                time.sleep(0.05)
            page.send(type="goto", to=_NOV3 + 5 * 60 * _MIN)
            state = page.state(lambda m: m["clock"] == _NOV3 + 5 * 60 * _MIN - 1)
            assert state["strategy"] == {
                "state": "walking",
                "text": "walking — at 2026-11-03 04:00",
            }
            _settle(chart)
            assert set(_drawn(chart)) == set(walk.drawings_at(_HELD_AT - 1))
        finally:
            _GATE.set()
        assert walk.join(_WALK)
        page.state(lambda m: (m.get("strategy") or {}).get("state") == "done")
        _settle(chart)
        assert set(_drawn(chart)) == set(walk.drawings_at(_NOV3 + 5 * 60 * _MIN - 1))
        for socket_ in (chart, page, panel):
            socket_.close()


def _program_drawings(chart):
    """Every program drawing a chart's socket has been sent, init and changes."""
    shown: dict[str, dict] = {}
    for m in chart.seen:
        if m["type"] == "init":
            shown = {d["id"]: d for d in m["drawings"]}
        elif m["type"] == "add_drawing":
            shown[m["drawing"]["id"]] = m["drawing"]
        elif m["type"] == "remove_drawing":
            shown.pop(m["id"], None)
    return shown


class TestTheMenu:
    def test_its_ticks_say_which_parts_a_chart_shows(self, make, folder):
        backtest = make(strategy=QuickLinesCross)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        six = _NOV3 + 6 * 60 * _MIN
        page.send(type="goto", to=six)
        page.state(lambda m: m["clock"] == six - 1)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        parts = chart.until("strategy_parts")
        everything = ["Drawings", "Signals", "Positions"]
        assert parts == {"type": "strategy_parts", "parts": everything, "ticked": everything}

        chart.send(type="strategy_ticks", ticks=["Positions"])
        chart.until("strategy_parts", lambda m: m["ticked"] == ["Positions"])
        assert [m for m in chart.seen if m["type"] == "strategy_switch"][-1]["on"] is True
        _settle(chart)
        shown = _program_drawings(chart)
        trades = walk.positions_at(six - 1)
        assert trades and {i.split(":")[1] for i in shown if i.startswith("acct:")} == {
            str(t) for t in trades
        }
        assert not any(i.startswith("s") for i in shown)
        for tid, (kind, body) in trades.items():
            box = shown[f"acct:{tid}:0"]
            assert box["type"] == "position_box" and box["label"].startswith(f"Strategy #{tid} · ")
            assert box["title"].startswith(f"Strategy #{tid}: ")
            assert (box["editable"], box["deletable"]) == (False, False)
            assert (box["close_time"] is None) == (kind == "open")
        assert [m for m in chart.seen if m["type"] == "markers"][-1]["markers"] == []

        chart.send(type="strategy_ticks", ticks=["Signals", "Drawings"])
        chart.until("strategy_parts", lambda m: m["ticked"] == ["Drawings", "Signals"])
        _settle(chart)
        shown = _program_drawings(chart)
        assert not any(i.startswith("acct:") for i in shown)
        assert {i for i in shown if i.startswith("s")} == set(walk.drawings_at(six - 1))
        markers = [m for m in chart.seen if m["type"] == "markers"][-1]["markers"]
        assert markers == _expected_markers(walk, six - 1)

        # The switch keeps the ticks; None turns it off
        chart.send(type="strategy", on=False)
        chart.until("strategy_switch", lambda m: not m["on"])
        chart.send(type="strategy", on=True)
        assert chart.until("strategy_parts", lambda m: True)["ticked"] == ["Drawings", "Signals"]
        chart.send(type="strategy_ticks", ticks=[])
        chart.until("strategy_switch", lambda m: not m["on"])
        chart.send(type="strategy_ticks", ticks=["Drawings", "Signals"])
        chart.until("strategy_switch", lambda m: m["on"])
        for socket_ in (chart, page, panel):
            socket_.close()
        backtest.stop()
        kept = json.loads((folder / NAME / "charts.json").read_text())["charts"]["v1"]
        assert (kept["strategy"], kept["strategy_ticks"]) == (True, ["Drawings", "Signals"])

    def test_a_program_s_charts_are_its_layers(self, make):
        backtest = make(strategy=MarkedCross, strategy_charts=_CHARTS)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        page = Page(backtest, bid)
        walk = _walk_of(backtest, bid)
        six = _NOV3 + 6 * 60 * _MIN
        page.send(type="goto", to=six)
        page.state(lambda m: m["clock"] == six - 1)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        parts = chart.until("strategy_parts")["parts"]
        assert parts == ["Lines", "Marks", "Signals", "Positions"]
        chart.send(type="strategy_ticks", ticks=["Marks"])
        chart.until("strategy_parts", lambda m: m["ticked"] == ["Marks"])
        _settle(chart)
        shown = {i for i in _program_drawings(chart) if i.startswith("s")}
        assert shown == set(walk.layer_at("Marks", six - 1)) and shown
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_a_page_without_the_key_only_looks(self, make):
        backtest = make(strategy=QuickLinesCross, key="secret")
        panel = Socket(backtest, key="secret")
        bid = _create(panel, strategy_on_charts=True)["id"]
        _walk_of(backtest, bid)
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")  # no key
        chart.until("strategy_parts")
        chart.send(type="strategy_ticks", ticks=["Signals"])
        time.sleep(1.0)
        assert backtest._open[bid].replay.feeds["v1"].strategy_ticks is None
        for socket_ in (chart, panel):
            socket_.close()


class TestToldItsBacktest:
    """QUESTIONS-GOTO, QG.3 a: a strategy function and an account function of one
    argument are told the backtest they are made for."""

    def test_the_walk_tells_both_functions_its_backtest(self):
        told = []
        backtest = StrategyBacktest(
            name="XAUUSD 2026-11-03 to 2026-11-03",
            symbol="XAUUSD",
            venue="metatrader",
            start_ms=_NOV3,
            end_ms=_NOV3 + 3 * 60 * _MIN - 1,
            balance=5_000.0,
            spread=0.3,
            commission=4.5,
            leverage=20.0,
            symbol_info={"digits": 2},
        )

        def strategy(bt):
            told.append(("strategy", bt))
            return QuickLinesCross()

        def account(bt):
            told.append(("account", bt))
            return dataclasses.replace(_ACCOUNT, initial_balance=bt.balance, leverage=bt.leverage)

        rows = _rows(_NOV2, _NOV3 + 3 * 60 * _MIN)
        walk = _walked(strategy, rows, _NOV3, backtest.end_ms, config=account, backtest=backtest)
        assert walk.state == "done"
        assert told == [("strategy", backtest), ("account", backtest)]
        assert (walk.config.initial_balance, walk.config.leverage) == (5_000.0, 20.0)
        assert walk.stepper.config is walk.config and walk.has_account

    def test_an_account_function_that_returns_no_config_stops_the_walk(self):
        rows = _rows(_NOV2, _NOV3 + 2 * 60 * _MIN)
        walk = _walked(
            QuickLinesCross, rows, _NOV3, _NOV3 + 2 * 60 * _MIN - 1, config=lambda bt: None
        )
        assert walk.state == "failed"
        assert walk.text == (
            "stopped at 2026-11-03 00:00: TypeError: strategy_config(backtest) returned None, "
            "not a SimulateConfig"
        )

    def test_the_opened_backtest_is_the_one_they_are_told(self, make):
        seen = []

        def strategy(bt):
            seen.append(bt)
            return QuickLinesCross()

        backtest = make(strategy=strategy, strategy_config=lambda bt: _ACCOUNT)
        panel = Socket(backtest)
        bid = _create(panel, strategy_on_charts=True)["id"]
        walk = _walk_of(backtest, bid)
        session = backtest._open[bid].session
        settings = session.settings
        [bt] = seen
        assert (bt.name, bt.symbol, bt.start_ms, bt.end_ms) == (
            session.name,
            "XAUUSD",
            session.start_ms,
            session.end_ms,
        )
        assert (bt.balance, bt.spread, bt.commission, bt.leverage) == (
            float(settings["balance"]),
            float(settings["spread"]),
            float(settings["commission"]),
            float(settings["leverage"]),
        )
        assert bt.symbol_info["digits"] == 2 and bt.venue == settings["venue"]
        assert walk.config is _ACCOUNT
        panel.close()


class TestItsSettings:
    def test_a_function_of_more_than_the_backtest_is_refused(self):
        venue = Venue(_rows(_NOV3, _NOV3 + 60 * _MIN))
        with pytest.raises(TypeError, match=r"takes no argument, or one \(the backtest\)"):
            ManualBacktest(venue, lambda a, b: None)
        with pytest.raises(TypeError, match=r"takes no argument, or one \(the backtest\)"):
            ManualBacktest(venue, lambda *, kind: None)
        with pytest.raises(TypeError, match=r"SimulateConfig or a function\(backtest\)"):
            ManualBacktest(venue, QuickLinesCross, strategy_config=lambda: _ACCOUNT)
        with pytest.raises(TypeError, match=r"SimulateConfig or a function\(backtest\)"):
            ManualBacktest(venue, QuickLinesCross, strategy_config=lambda a, b: _ACCOUNT)

    def test_they_are_checked_when_the_backtest_is_made(self):
        venue = Venue(_rows(_NOV3, _NOV3 + 60 * _MIN))
        with pytest.raises(ValueError, match="belong to a strategy"):
            ManualBacktest(venue, strategy_config=_ACCOUNT)
        with pytest.raises(TypeError, match="strategy_config must be a SimulateConfig"):
            ManualBacktest(venue, QuickLinesCross, strategy_config={"initial_balance": 1})
        with pytest.raises(TypeError, match="strategy_stepper must be a function"):
            ManualBacktest(venue, QuickLinesCross, strategy_stepper="attach_stepper")
        with pytest.raises(ValueError, match="'Positions' is a part of every strategy's menu"):
            ManualBacktest(venue, QuickLinesCross, strategy_charts={"Positions": lambda s, c: 0})
        with pytest.raises(TypeError, match=r"strategy_charts\['Z'\] must be a function"):
            ManualBacktest(venue, QuickLinesCross, strategy_charts={"Z": "attach"})
        with pytest.raises(TypeError, match="strategy_charts must be a dict"):
            ManualBacktest(venue, QuickLinesCross, strategy_charts=[])
