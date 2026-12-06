"""
Tests for v1.4.0 Part 3 — candles downloaded by time and kept on disk; ticks from
the venue or made from candles, kept a day at a time.

The venues are fakes: a MetaTrader terminal as ``data`` sees it (candles, ticks,
a trade server) and Binance's spot and futures connectors with their REST calls
replaced.  No network, no terminal.
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import AlgoTradeKit.data._download as download
from AlgoTradeKit.broker import BrokerError, NotSupportedError, SymbolInfo
from AlgoTradeKit.broker.exchange.binance import BinanceBroker
from AlgoTradeKit.data import (
    Collector,
    TickData,
    candles_between,
    ticks_between,
    ticks_from_candles,
)
from AlgoTradeKit.data._ticks import candle_ways, second_paths

MIN = 60_000
HOUR = 3_600_000
DAY = 86_400_000


def ms(*args) -> int:
    """A stamp: the venue's wall clock written as UTC (MetaTrader's broker time)."""
    return int(datetime(*args, tzinfo=timezone.utc).timestamp() * 1000)


def candle(ts, o=3900.0, h=3900.5, lo=3899.5, c=3900.2, trades=5):
    return {
        "timestamp": ts,
        "open": o,
        "high": h,
        "low": lo,
        "close": c,
        "volume": float(trades),
        "close_time": ts + MIN - 1,
        "quote_volume": 0.0,
        "trades": trades,
        "taker_buy_base": 0.0,
        "taker_buy_quote": 0.0,
    }


def week_candles(start_ms, end_ms):
    """Every minute's candle, Saturdays and Sundays left out (a broker's weekend)."""
    out = []
    for ts in range(start_ms, end_ms + 1, MIN):
        if datetime.fromtimestamp(ts / 1000, tz=timezone.utc).weekday() >= 5:
            continue
        base = 3900.0 + (ts // MIN % 97) * 0.01
        out.append(
            candle(
                ts, round(base, 2), round(base + 0.5, 2), round(base - 0.5, 2), round(base + 0.1, 2)
            )
        )
    return out


REFUSED = (
    "MetaTrader bridge error in candles_range: RuntimeError: copy_rates_range failed: "
    "(-1, 'Terminal: Call failed')"
)


class FakeTerminal:
    """A MetaTrader connection as ``data`` uses it, recording every call."""

    name = "metatrader"

    def __init__(
        self, candles=(), ticks=(), *, server="Alpari-MT5-Demo", digits=2, refusals=0, error=None
    ):
        self.trade_server = server
        self.candles = sorted(candles, key=lambda c: c["timestamp"])
        self.ticks = sorted(ticks, key=lambda t: t["time"])
        self.digits = digits
        self.refusals = refusals
        self.error = error
        self.calls = []

    def fetch_candles(self, symbol, timeframe, start_ms, end_ms):
        self.calls.append(("candles", symbol, timeframe, start_ms, end_ms))
        if self.error is not None:
            raise self.error
        if self.refusals:
            self.refusals -= 1
            raise BrokerError(REFUSED)
        return [dict(c) for c in self.candles if start_ms <= c["timestamp"] <= end_ms]

    def fetch_ticks(self, symbol, start_ms, end_ms):
        self.calls.append(("ticks", symbol, start_ms, end_ms))
        return [dict(t) for t in self.ticks if start_ms <= t["time"] <= end_ms]

    def symbol_info(self, symbol):
        return SymbolInfo(
            symbol, "", "", self.digits, 10.0**-self.digits, 100.0, 0.01, 0.01, 100.0, "XAU", "USD"
        )

    def asked(self, kind):
        return [call for call in self.calls if call[0] == kind]


class FakeExchange(FakeTerminal):
    """An exchange as ``data`` sees it: no trade server, no pause, no retry."""

    name = "binance-spot"


@pytest.fixture()
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(download, "_sleep", slept.append)
    return slept


@pytest.fixture()
def now(monkeypatch):
    """This machine's clock, for what is final: 2026-12-05 12:00 UTC by default."""
    clock = [ms(2026, 12, 5, 12)]
    monkeypatch.setattr(download, "_now_ms", lambda: clock[0])
    return clock


# ---------------------------------------------------------------------------
# Downloads by time
# ---------------------------------------------------------------------------


class TestByTime:
    def test_metatrader_goes_seven_days_a_call_across_weekends(self, sleeps):
        first, last = ms(2026, 11, 2), ms(2026, 11, 20, 23, 59)
        venue = FakeTerminal(week_candles(first, last))
        df = candles_between(venue, "XAUUSD", first, last)
        assert len(df) == len(venue.candles) == 15 * 1440  # three weeks of weekdays
        assert [(c[3], c[4]) for c in venue.asked("candles")] == [
            (first, first + 7 * DAY - 1),
            (first + 7 * DAY, first + 14 * DAY - 1),
            (first + 14 * DAY, last),
        ]
        assert sleeps == [0.2, 0.2]  # between calls, not before

    def test_an_exchange_page_that_comes_back_short_is_not_the_end(self, sleeps):
        first = ms(2026, 11, 3)
        rows = [candle(first + k * MIN) for k in range(3_000)]
        rows = [r for r in rows if not first + 400 * MIN <= r["timestamp"] < first + 500 * MIN]
        venue = FakeExchange(rows)  # a halt of 100 minutes
        df = candles_between(venue, "BTCUSDT", first, first + 3_000 * MIN - 1)
        assert len(df) == 2_900
        assert [(c[3] - first) // MIN for c in venue.asked("candles")] == [0, 1_000, 2_000]
        assert sleeps == []  # an exchange is not paced

    def test_a_refusal_is_asked_again(self, sleeps):
        first = ms(2026, 11, 3)
        venue = FakeTerminal(week_candles(first, first + DAY - 1), refusals=2)
        df = candles_between(venue, "XAUUSD", first, first + DAY - 1)
        assert len(df) == 1440 and len(venue.asked("candles")) == 3
        assert sleeps == [5.0, 5.0]

    def test_the_fourth_refusal_is_raised(self, sleeps):
        first = ms(2026, 11, 3)
        venue = FakeTerminal(week_candles(first, first + DAY - 1), refusals=4)
        with pytest.raises(BrokerError, match="Call failed"):
            candles_between(venue, "XAUUSD", first, first + DAY - 1)
        assert len(venue.asked("candles")) == 4 and sleeps == [5.0, 5.0, 5.0]

    def test_any_other_error_is_raised_at_once(self, sleeps):
        venue = FakeTerminal(error=BrokerError("symbol_select(XAUUSD) failed"))
        with pytest.raises(BrokerError, match="symbol_select"):
            candles_between(venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 4))
        assert len(venue.asked("candles")) == 1 and sleeps == []

    def test_an_exchange_refusal_is_not_retried(self, sleeps):
        venue = FakeExchange(refusals=1)
        with pytest.raises(BrokerError):
            candles_between(venue, "BTCUSDT", ms(2026, 11, 3), ms(2026, 11, 4))
        assert sleeps == []

    def test_the_frame_is_the_librarys_columns_sorted_and_cut(self):
        first = ms(2026, 11, 3)
        venue = FakeTerminal(week_candles(first, first + DAY - 1))
        df = candles_between(venue, "XAUUSD", first + 10 * MIN, first + 20 * MIN)
        assert list(df.columns) == download.COLUMNS
        assert df["timestamp"].dtype == np.int64
        assert df["timestamp"].tolist() == [first + k * MIN for k in range(10, 21)]

    def test_the_collector_no_longer_stops_at_a_weekend(self, tmp_path, sleeps, capsys):
        first, last = ms(2026, 11, 5), ms(2026, 11, 11, 23, 59)  # Thursday to Wednesday
        venue = FakeTerminal(week_candles(first, last))
        collector = Collector("metatrader", "XAUUSD", "1m", broker=venue)
        collector.destination = str(tmp_path)
        collector.starttime, collector.endtime = first, last
        saved = pd.read_csv(collector.collect())
        assert len(saved) == len(venue.candles) == 5 * 1440
        assert saved["timestamp"].iloc[-1] == venue.candles[-1]["timestamp"]


# ---------------------------------------------------------------------------
# The month cache
# ---------------------------------------------------------------------------


class TestCandleCache:
    def test_a_finished_month_is_kept_and_never_asked_again(self, tmp_path, now, sleeps):
        first, last = ms(2026, 11, 2), ms(2026, 11, 30, 23, 59)
        venue = FakeTerminal(week_candles(first, last))
        df = candles_between(
            venue, "XAUUSD", ms(2026, 11, 20), ms(2026, 11, 25), cache_dir=tmp_path
        )
        month = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "1m" / "2026-11.csv"
        assert month.exists() and not month.with_name("2026-11.partial.csv").exists()
        assert venue.asked("candles")[0][3] == ms(2026, 11, 1)  # the whole month is fetched
        assert len(pd.read_csv(month)) == len(venue.candles)
        calls = len(venue.calls)
        again = candles_between(
            venue, "XAUUSD", ms(2026, 11, 20), ms(2026, 11, 25), cache_dir=tmp_path
        )
        assert len(venue.calls) == calls  # read from the disk
        pd.testing.assert_frame_equal(df, again)

    def test_the_current_month_is_fetched_again_from_its_last_candle(self, tmp_path, now):
        now[0] = ms(2026, 12, 3, 10, 30)
        first = ms(2026, 12, 1)
        venue = FakeTerminal(week_candles(first, ms(2026, 12, 3, 10, 29)))
        venue.candles[-1]["close"] = 1.0  # still forming
        candles_between(venue, "XAUUSD", first, ms(2026, 12, 3, 23, 59), cache_dir=tmp_path)
        folder = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "1m"
        assert (folder / "2026-12.partial.csv").exists() and not (folder / "2026-12.csv").exists()

        venue.candles[-1]["close"] = 3900.3  # it closed …
        venue.candles += week_candles(ms(2026, 12, 3, 10, 30), ms(2026, 12, 3, 11, 59))
        venue.calls.clear()
        df = candles_between(venue, "XAUUSD", first, ms(2026, 12, 3, 23, 59), cache_dir=tmp_path)
        assert venue.asked("candles")[0][3] == ms(2026, 12, 3, 10, 29)  # from its last candle
        assert df["close"][df["timestamp"] == ms(2026, 12, 3, 10, 29)].tolist() == [3900.3]
        assert df["timestamp"].iloc[-1] == ms(2026, 12, 3, 11, 59)

        now[0] = ms(2027, 1, 1, 14)  # the month is over
        candles_between(venue, "XAUUSD", first, ms(2026, 12, 3, 23, 59), cache_dir=tmp_path)
        assert (folder / "2026-12.csv").exists() and not (folder / "2026-12.partial.csv").exists()
        venue.calls.clear()
        candles_between(venue, "XAUUSD", first, ms(2026, 12, 3, 23, 59), cache_dir=tmp_path)
        assert venue.calls == []

    def test_a_month_is_final_fourteen_hours_after_its_end(self, tmp_path, now):
        venue = FakeTerminal(week_candles(ms(2026, 11, 30), ms(2026, 11, 30, 23, 59)))
        folder = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "1m"
        now[0] = ms(2026, 12, 1, 13, 59)
        candles_between(venue, "XAUUSD", ms(2026, 11, 30), ms(2026, 11, 30, 1), cache_dir=tmp_path)
        assert (folder / "2026-11.partial.csv").exists()
        now[0] = ms(2026, 12, 1, 14)
        candles_between(venue, "XAUUSD", ms(2026, 11, 30), ms(2026, 11, 30, 1), cache_dir=tmp_path)
        assert (folder / "2026-11.csv").exists()

    def test_a_month_without_candles_is_kept_empty_and_asked_once(self, tmp_path, now):
        venue = FakeTerminal([])
        df = candles_between(venue, "XAUUSD", ms(2024, 12, 2), ms(2024, 12, 3), cache_dir=tmp_path)
        assert df.empty and list(df.columns) == download.COLUMNS
        calls = len(venue.calls)
        candles_between(venue, "XAUUSD", ms(2024, 12, 2), ms(2024, 12, 3), cache_dir=tmp_path)
        assert len(venue.calls) == calls

    def test_each_account_and_venue_has_its_folder(self, tmp_path, now):
        span = (ms(2026, 11, 3), ms(2026, 11, 3, 0, 9))
        rows = week_candles(*span)
        candles_between(FakeTerminal(rows, server=""), "XAUUSD", *span, cache_dir=tmp_path)
        candles_between(
            FakeTerminal(rows, server="Other:Broker"), "XAUUSD", *span, cache_dir=tmp_path
        )
        candles_between(FakeExchange(rows), "btcusdt", *span, cache_dir=tmp_path)
        made = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.csv"))
        assert made == [
            "binance-spot/BTCUSDT/1m/2026-11.csv",
            "metatrader-Other_Broker/XAUUSD/1m/2026-11.csv",
            "metatrader/XAUUSD/1m/2026-11.csv",
        ]

    def test_monthly_candles_are_never_cached(self, tmp_path):
        with pytest.raises(ValueError, match="no cache of monthly candles"):
            candles_between(FakeExchange([]), "BTCUSDT", 0, 1, "1M", cache_dir=tmp_path)

    def test_a_left_over_temporary_file_is_ignored(self, tmp_path, now):
        folder = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "1m"
        folder.mkdir(parents=True)
        (folder / "2026-11.csv.tmp").write_text("timestamp,open\n1,2\n")  # a killed write
        venue = FakeTerminal(week_candles(ms(2026, 11, 3), ms(2026, 11, 3, 0, 9)))
        df = candles_between(
            venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 0, 9), cache_dir=tmp_path
        )
        assert len(df) == 10 and venue.calls


# ---------------------------------------------------------------------------
# The made path
# ---------------------------------------------------------------------------

# XAUUSD, 3 November 2026, the 14:00 candle (broker time) and its 175 ticks
H14 = ms(2026, 11, 3, 14)
C14 = candle(H14, 3905.86, 3906.86, 3904.00, 3904.57, trades=175)


class TestMadePath:
    def test_the_14_00_candle_of_3_november(self):
        ticks = ticks_from_candles([C14], digits=2)
        assert len(ticks) == 175
        assert ticks.bid[0] == 3905.86 and ticks.bid[-1] == 3904.57
        top, bottom = int(np.argmax(ticks.bid)), int(np.argmin(ticks.bid))
        assert ticks.bid[top] == 3906.86 and ticks.bid[bottom] == 3904.00
        assert top < bottom  # it closed down: high first
        assert ticks.time.tolist() == [H14 + k * MIN // 175 for k in range(175)]
        assert ticks.made_days == ("2026-11-03",)

    def test_the_legs_share_the_points_by_length(self):
        ticks = ticks_from_candles([C14], digits=2)
        # 1.00 up, 2.86 down, 0.57 up: 171 points between the vertices → 39, 110, 22
        assert (int(np.argmax(ticks.bid)), int(np.argmin(ticks.bid))) == (40, 151)
        legs = np.diff(ticks.bid)
        assert (legs[:40] >= 0).all() and (legs[40:151] <= 0).all() and (legs[151:] >= 0).all()

    def test_an_up_candle_goes_to_its_low_first(self):
        up = candle(H14, 3904.57, 3906.86, 3904.00, 3905.86, trades=40)
        ticks = ticks_from_candles([up])
        assert int(np.argmin(ticks.bid)) < int(np.argmax(ticks.bid))

    def test_a_doji_goes_the_other_way_from_the_candle_before(self):
        up = candle(H14, 1.0, 1.4, 0.8, 1.2, trades=4)
        doji = candle(H14 + MIN, 1.2, 1.5, 1.1, 1.2, trades=4)
        second = candle(H14 + 2 * MIN, 1.2, 1.5, 1.1, 1.2, trades=4)
        ticks = ticks_from_candles([up, doji, second])
        assert ticks.bid.tolist() == [
            1.0,
            0.8,
            1.4,
            1.2,  # up: low first
            1.2,
            1.5,
            1.1,
            1.2,  # a doji after it: falls
            1.2,
            1.1,
            1.5,
            1.2,
        ]  # the next doji: rises
        first_doji = ticks_from_candles([doji])
        assert first_doji.bid.tolist() == [1.2, 1.1, 1.5, 1.2]  # the first doji rises

    def test_candle_ways_are_the_engines(self):
        opens = [1.0, 1.2, 1.2, 1.2, 1.3, 1.3, 1.1, 1.1]
        closes = [1.2, 1.2, 1.2, 1.3, 1.3, 1.1, 1.1, 1.1]
        expected, prev = [], False  # SimulationStepper.step
        for o, c in zip(opens, closes, strict=True):
            rising = c > o if c != o else not prev
            expected.append(rising)
            prev = rising
        assert candle_ways(np.array(opens), np.array(closes)).tolist() == expected

    def test_at_least_four_points_and_at_most_the_cap(self):
        assert len(ticks_from_candles([candle(H14, trades=1)])) == 4
        assert len(ticks_from_candles([candle(H14, trades=0)])) == 4
        assert len(ticks_from_candles([candle(H14, trades=2_562)], max_points=60)) == 60
        assert len(ticks_from_candles([candle(H14, trades=2_562)])) == 2_562
        with pytest.raises(ValueError, match="max_points must be at least 4"):
            ticks_from_candles([C14], max_points=3)

    def test_spread_digits_and_a_frame_in(self):
        ticks = ticks_from_candles(pd.DataFrame([C14]), spread=0.3, digits=2)
        assert np.allclose(ticks.ask - ticks.bid, 0.3)
        assert (np.round(ticks.bid, 2) == ticks.bid).all()
        assert ticks_from_candles([]).time.size == 0

    def test_a_flat_candle(self):
        ticks = ticks_from_candles([candle(H14, 5.0, 5.0, 5.0, 5.0, trades=9)])
        assert ticks.bid.tolist() == [5.0] * 9

    def test_one_second_candles_make_four_point_paths(self):
        t0 = ms(2026, 12, 4, 14)
        seconds = [
            candle(t0, 100.0, 101.0, 99.0, 100.5),  # up: low first
            candle(t0 + 1000, 100.5, 100.5, 100.5, 100.5),  # flat: one point
            candle(t0 + 2000, 100.5, 100.5, 99.5, 99.8),  # down, opened at its high
        ]
        times, prices = second_paths(seconds)
        assert prices.tolist() == [100.0, 99.0, 101.0, 100.5, 100.5, 100.5, 99.5, 99.8]
        assert (times - t0).tolist() == [0, 250, 500, 750, 1000, 2000, 2500, 2750]


# ---------------------------------------------------------------------------
# Ticks for a range
# ---------------------------------------------------------------------------


def hour_ticks(hour_ms, bid=3905.0, n=3):
    return [
        {
            "time": hour_ms + k * 20_000 + 100,
            "bid": round(bid + 0.01 * k, 2),
            "ask": round(bid + 0.01 * k + 0.1, 2),
        }
        for k in range(n)
    ]


def two_days():
    """XAUUSD, Tuesday 3 and Wednesday 4 November 2026: candles 10:00–11:59 each day;
    ticks for both hours on the Tuesday, none on the Wednesday."""
    rows = week_candles(ms(2026, 11, 3, 10), ms(2026, 11, 3, 11, 59)) + week_candles(
        ms(2026, 11, 4, 10), ms(2026, 11, 4, 11, 59)
    )
    ticks = hour_ticks(ms(2026, 11, 3, 10)) + hour_ticks(ms(2026, 11, 3, 11), 3906.0)
    return FakeTerminal(rows, ticks)


class TestTicksBetween:
    def test_metatraders_ticks_an_hour_a_call_after_a_month_at_a_time(self, now, sleeps):
        venue = two_days()
        ticks = ticks_between(venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 23, 59), spread=0.3)
        asked = [(c[2], c[3]) for c in venue.asked("ticks")]
        assert asked == [
            (ms(2026, 12, 1), ms(2026, 12, 1) + 999),  # this month, then back
            (ms(2026, 11, 1), ms(2026, 11, 1) + 999),
            (ms(2026, 11, 3, 10), ms(2026, 11, 3, 11) - 1),  # only hours with candles
            (ms(2026, 11, 3, 11), ms(2026, 11, 3, 12) - 1),
        ]
        assert len(ticks) == 6 and ticks.made_days == ()
        assert np.allclose(ticks.ask - ticks.bid, 0.3)
        assert all(s == 0.2 for s in sleeps) and len(sleeps) == len(venue.calls) - 1

    def test_the_venues_own_ask(self, now):
        ticks = ticks_between(
            two_days(),
            "XAUUSD",
            ms(2026, 11, 3),
            ms(2026, 11, 3, 23, 59),
            spread=0.3,
            venue_ask=True,
        )
        assert np.allclose(ticks.ask - ticks.bid, 0.1)

    def test_a_day_without_ticks_is_made_and_named(self, now):
        venue = two_days()
        ticks = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 4, 23, 59), spread=0.3, venue_ask=True
        )
        assert ticks.made_days == ("2026-11-04",)
        wednesday = ticks.time >= ms(2026, 11, 4)
        assert len(ticks.time[wednesday]) == 120 * 5  # its candles' tick counts
        assert np.allclose(ticks.ask[wednesday] - ticks.bid[wednesday], 0.3)
        assert np.all(np.diff(ticks.time) >= 0)

    def test_days_are_kept_and_not_asked_again(self, tmp_path, now):
        venue = two_days()
        first = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 4, 23, 59), cache_dir=tmp_path
        )
        folder = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "ticks"
        with np.load(folder / "2026-11-03.npz") as day:
            assert str(day["kind"]) == "venue" and int(day["digits"]) == 2
            assert day["bid"].dtype == np.int64 and day["bid"][0] == 390500  # whole points
            assert day["time"].tolist() == [t["time"] for t in venue.ticks]
        with np.load(folder / "2026-11-04.npz") as day:
            assert str(day["kind"]) == "none" and day["time"].size == 0
        venue.calls.clear()
        again = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 4, 23, 59), cache_dir=tmp_path
        )
        assert venue.calls == []
        assert again.made_days == first.made_days == ("2026-11-04",)
        assert np.array_equal(again.time, first.time) and np.array_equal(again.bid, first.bid)

    def test_a_day_not_over_is_not_kept(self, tmp_path, now):
        now[0] = ms(2026, 11, 3, 23)
        ticks_between(
            two_days(), "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 23, 59), cache_dir=tmp_path
        )
        assert not list(tmp_path.rglob("*.npz"))

    def test_a_left_over_temporary_day_is_ignored(self, tmp_path, now):
        folder = tmp_path / "metatrader-Alpari-MT5-Demo" / "XAUUSD" / "ticks"
        folder.mkdir(parents=True)
        (folder / "2026-11-03.tmp.npz").write_bytes(b"half")
        ticks = ticks_between(
            two_days(), "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 23, 59), cache_dir=tmp_path
        )
        assert len(ticks) == 6

    def test_ticks_made_from_candles_on_request(self, now):
        venue = two_days()
        ticks = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 23, 59), source="candles", spread=0.3
        )
        assert venue.asked("ticks") == [] and ticks.made_days == ("2026-11-03",)
        assert len(ticks) == 120 * 5

    def test_the_range_cuts_the_days(self, now):
        ticks = ticks_between(two_days(), "XAUUSD", ms(2026, 11, 3, 11), ms(2026, 11, 3, 11, 0, 30))
        assert ticks.time.tolist() == [ms(2026, 11, 3, 11) + 100, ms(2026, 11, 3, 11) + 20_100]

    def test_an_old_bridge_says_so(self, now):
        venue = two_days()

        def no_call(symbol, start_ms, end_ms):
            raise NotSupportedError("The MetaTrader bridge at 127.0.0.1:18812 has no tick call")

        venue.fetch_ticks = no_call
        with pytest.raises(NotSupportedError, match="no tick call"):
            ticks_between(venue, "XAUUSD", ms(2026, 11, 3), ms(2026, 11, 3, 23, 59))

    def test_bad_arguments(self):
        with pytest.raises(ValueError, match="source must be 'venue' or 'candles'"):
            ticks_between(two_days(), "XAUUSD", 0, 1, source="ticks")
        with pytest.raises(ValueError, match="spread must be 0 or more"):
            ticks_between(two_days(), "XAUUSD", 0, 1, spread=-0.1)


def _binance_with(market, minutes, seconds):
    """A Binance connector whose REST answers *minutes* (1m) and *seconds* (1s) klines."""
    broker = BinanceBroker(market)
    broker.pages = []

    def fetch_klines(symbol, interval, start, end, limit):
        broker.pages.append((interval, start, end))
        rows = minutes if interval == "1m" else seconds
        return [r for r in rows if start <= r[0] <= end][:limit]

    def public(method, url, params=None):
        return {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "status": "TRADING",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.00001",
                            "stepSize": "0.00001",
                            "maxQty": "9000",
                        },
                    ],
                }
            ]
        }

    broker._rest.fetch_klines = fetch_klines
    broker._rest.public = public
    return broker


def _kline(ts, o, h, lo, c, trades, span):
    return [ts, str(o), str(h), str(lo), str(c), "1.0", ts + span - 1, "1.0", trades, "0", "0"]


class TestBinanceTicks:
    T0 = ms(2026, 12, 4, 14)

    def test_spot_ticks_are_its_one_second_candles(self, now):
        minutes = [_kline(self.T0, 100, 101, 99, 100.5, 2_562, MIN)]
        seconds = [
            _kline(self.T0, 100, 101, 99, 100.5, 9, 1000),
            _kline(self.T0 + 1000, 100.5, 100.5, 100.5, 100.5, 1, 1000),
        ]
        broker = _binance_with("spot", minutes, seconds)
        ticks = ticks_between(
            broker, "BTCUSDT", self.T0, self.T0 + MIN - 1, spread=0.02, venue_ask=True
        )
        assert ticks.bid.tolist() == [100.0, 99.0, 101.0, 100.5, 100.5]
        assert np.allclose(ticks.ask - ticks.bid, 0.02)  # Binance gives no ask
        assert ticks.made_days == ()
        assert [p[0] for p in broker.pages] == [
            "1m",
            "1m",
            "1s",
            "1s",
            "1s",
            "1s",
        ]  # a day, an hour

    def test_a_spot_day_without_one_second_candles_is_made(self, now):
        broker = _binance_with("spot", [_kline(self.T0, 100, 101, 99, 100.5, 2_562, MIN)], [])
        ticks = ticks_between(broker, "BTCUSDT", self.T0, self.T0 + MIN - 1)
        assert ticks.made_days == ("2026-12-04",) and len(ticks) == 60  # trades, at most 60

    def test_futures_ticks_are_made_from_its_minutes(self, now):
        broker = _binance_with("futures", [_kline(self.T0, 100, 101, 99, 100.5, 2_562, MIN)], [])
        ticks = ticks_between(broker, "BTCUSDT", self.T0, self.T0 + MIN - 1)
        assert ticks.made_days == ("2026-12-04",) and len(ticks) == 60
        assert [p[0] for p in broker.pages] == ["1m", "1m"]

    def test_spot_days_are_kept(self, tmp_path, now):
        now[0] = ms(2026, 12, 6)  # the day is over
        minutes = [_kline(self.T0, 100, 101, 99, 100.5, 2_562, MIN)]
        seconds = [_kline(self.T0, 100, 101, 99, 100.5, 9, 1000)]
        broker = _binance_with("spot", minutes, seconds)
        ticks_between(broker, "BTCUSDT", self.T0, self.T0 + MIN - 1, cache_dir=tmp_path)
        day = tmp_path / "binance-spot" / "BTCUSDT" / "ticks" / "2026-12-04.npz"
        with np.load(day) as data:
            assert str(data["kind"]) == "seconds" and data["bid"].tolist() == [
                10000,
                9900,
                10100,
                10050,
            ]


# ---------------------------------------------------------------------------
# TickData
# ---------------------------------------------------------------------------


class TestTickData:
    def test_its_arrays_are_read_only(self):
        ticks = TickData([1, 2], [1.0, 2.0], [1.1, 2.1], ["2026-11-03"])
        assert len(ticks) == 2 and ticks.made_days == ("2026-11-03",)
        assert ticks.time.dtype == np.int64 and ticks.bid.dtype == np.float64
        with pytest.raises(ValueError):
            ticks.bid[0] = 5.0
        with pytest.raises(AttributeError):
            ticks.bid = np.zeros(2)
        assert repr(ticks) == "<TickData 2 ticks, made_days=['2026-11-03']>"

    def test_one_length(self):
        with pytest.raises(ValueError, match="one length"):
            TickData([1, 2], [1.0], [1.0, 2.0])


class TestHoursAsked:
    def test_a_day_that_is_not_kept_is_asked_only_where_the_range_is(self, now):
        venue = two_days()
        ticks_between(venue, "XAUUSD", ms(2026, 11, 3, 11), ms(2026, 11, 3, 11, 30))
        hours = [c[2] for c in venue.asked("ticks") if c[3] - c[2] == HOUR - 1]
        assert hours == [ms(2026, 11, 3, 11)]

    def test_a_day_that_is_kept_is_asked_whole(self, tmp_path, now):
        venue = two_days()
        ticks = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 3, 11), ms(2026, 11, 3, 11, 30), cache_dir=tmp_path
        )
        hours = [c[2] for c in venue.asked("ticks") if c[3] - c[2] == HOUR - 1]
        assert hours == [ms(2026, 11, 3, 10), ms(2026, 11, 3, 11)]
        assert ticks.time.min() >= ms(2026, 11, 3, 11)

    def test_a_range_without_a_candle_asks_nothing(self, now):
        venue = two_days()
        ticks = ticks_between(venue, "XAUUSD", ms(2026, 11, 3, 14), ms(2026, 11, 3, 15))
        assert len(ticks) == 0 and venue.asked("ticks") == [] and ticks.made_days == ()

    def test_the_current_month_asks_nothing_of_the_future(self, tmp_path, now):
        now[0] = ms(2026, 12, 3, 21)  # a Thursday
        venue = FakeExchange(week_candles(ms(2026, 12, 1), ms(2026, 12, 3, 20, 59)))
        candles_between(
            venue, "BTCUSDT", ms(2026, 12, 1), ms(2026, 12, 3, 20, 59), cache_dir=tmp_path
        )
        assert max(c[4] for c in venue.asked("candles")) <= now[0] + 14 * HOUR
        venue.calls.clear()
        candles_between(
            venue, "BTCUSDT", ms(2026, 12, 1), ms(2026, 12, 3, 20, 59), cache_dir=tmp_path
        )
        assert len(venue.asked("candles")) == 1  # from its last candle, to now

    def test_a_days_first_doji_goes_the_other_way_from_the_day_before(self, now):
        friday = candle(ms(2026, 11, 6, 23, 58), 1.0, 1.4, 0.8, 1.2, trades=4)  # up
        monday = candle(ms(2026, 11, 9, 0, 0), 1.2, 1.5, 1.1, 1.2, trades=4)  # a doji
        venue = FakeTerminal([friday, monday])
        ticks = ticks_between(
            venue, "XAUUSD", ms(2026, 11, 6), ms(2026, 11, 9, 23, 59), source="candles"
        )
        assert ticks.bid.tolist() == [1.0, 0.8, 1.4, 1.2, 1.2, 1.5, 1.1, 1.2]  # it falls
        assert ticks.made_days == ("2026-11-06", "2026-11-09")
