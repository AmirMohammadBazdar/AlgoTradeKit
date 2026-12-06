"""
Tests for v1.4.0 Part 3 — every broker's symbols, and MetaTrader's ticks.

Everything is faked: a fake ``MetaTrader5`` module (``test_broker_mt5``'s, given
``copy_ticks_range``) behind the real bridge protocol, and fake REST answers for
Binance's ``exchangeInfo`` and 1-second klines.  No terminal, no exchange.
"""

from __future__ import annotations

import dataclasses
import sys
from datetime import datetime, timezone

import numpy as np
import pytest
from test_broker_mt5 import _ScriptedTransport, _start_bridge, make_fake_mt5

import AlgoTradeKit.broker.exchange.binance._client as binance_client
import AlgoTradeKit.broker.metatrader.bridge_server as bridge_server
from AlgoTradeKit.broker import (
    BaseBroker,
    BrokerError,
    NotSupportedError,
    OrderError,
    SymbolInfo,
)
from AlgoTradeKit.broker.base import match_symbols
from AlgoTradeKit.broker.exchange.binance import BinanceBroker
from AlgoTradeKit.broker.metatrader import BridgeClient, MetaTraderBroker, NativeTransport
from AlgoTradeKit.broker.metatrader._ops import MT5Ops

# 2026-11-03 14:00:00 as the trade server stamps it (broker time, written as UTC)
_H14 = 1_793_714_400_000

# The dtype MetaTrader5's copy_ticks_* return
_TICK_DTYPE = [
    ("time", "<i8"),
    ("bid", "<f8"),
    ("ask", "<f8"),
    ("last", "<f8"),
    ("volume", "<u8"),
    ("time_msc", "<i8"),
    ("flags", "<u4"),
    ("volume_real", "<f8"),
]


def _tick(ms: int, bid: float, ask: float) -> dict:
    return {
        "time": ms // 1000,
        "bid": bid,
        "ask": ask,
        "last": 0.0,
        "volume": 0,
        "time_msc": ms,
        "flags": 6,
        "volume_real": 0.0,
    }


def _ticks_terminal(rows, *, as_array=False):
    """A fake MetaTrader5 whose copy_ticks_range answers *rows* and records its call."""
    fake = make_fake_mt5()
    fake.COPY_TICKS_ALL = -1
    fake.asked = []

    def copy_ticks_range(symbol, date_from, date_to, flags):
        fake.asked.append((symbol, date_from, date_to, flags))
        if rows is None:
            return None
        if as_array:
            return np.array([tuple(r[k] for k, _ in _TICK_DTYPE) for r in rows], dtype=_TICK_DTYPE)
        return list(rows)

    fake.copy_ticks_range = copy_ticks_range
    return fake


# ---------------------------------------------------------------------------
# The bridge call: ticks_range
# ---------------------------------------------------------------------------


class TestTicksRangeOp:
    ROWS = [
        _tick(_H14 - 1, 3905.80, 3906.10),  # a millisecond before the range
        _tick(_H14, 3905.86, 3906.16),  # its first millisecond
        _tick(_H14 + 1_250, 3905.90, 3906.20),
        _tick(_H14 + 59_999, 3904.57, 3904.87),  # its last millisecond
        _tick(_H14 + 60_000, 3904.60, 3904.90),  # the next minute
    ]

    def test_rows_are_cut_to_the_milliseconds_asked_for(self):
        fake = _ticks_terminal(self.ROWS)
        rows = MT5Ops(fake).ticks_range("XAUUSD", _H14, _H14 + 59_999)
        assert rows == [
            [_H14, 3905.86, 3906.16],
            [_H14 + 1_250, 3905.90, 3906.20],
            [_H14 + 59_999, 3904.57, 3904.87],
        ]

    def test_the_terminal_is_asked_for_the_whole_seconds_around_the_range(self):
        fake = _ticks_terminal([])
        MT5Ops(fake).ticks_range("XAUUSD", _H14 + 400, _H14 + 59_999)
        symbol, frm, to, flags = fake.asked[0]
        assert symbol == "XAUUSD" and flags == fake.COPY_TICKS_ALL  # every tick
        assert frm == datetime.fromtimestamp(_H14 // 1000, tz=timezone.utc)
        assert to == datetime.fromtimestamp(_H14 // 1000 + 60, tz=timezone.utc)
        assert frm.tzinfo is not None and to.tzinfo is not None

    def test_numpy_rows_as_the_terminal_gives_them(self):
        fake = _ticks_terminal(self.ROWS, as_array=True)
        rows = MT5Ops(fake).ticks_range("XAUUSD", _H14, _H14 + 59_999)
        assert rows == [
            [_H14, 3905.86, 3906.16],
            [_H14 + 1_250, 3905.90, 3906.20],
            [_H14 + 59_999, 3904.57, 3904.87],
        ]
        assert all(type(v) in (int, float) for row in rows for v in row)  # JSON-ready

    def test_no_tick_is_an_empty_list(self):
        assert MT5Ops(_ticks_terminal([])).ticks_range("XAUUSD", _H14, _H14 + 1) == []

    def test_a_refusal_is_an_error(self):
        with pytest.raises(RuntimeError, match="copy_ticks_range failed"):
            MT5Ops(_ticks_terminal(None)).ticks_range("XAUUSD", _H14, _H14 + 1)

    def test_the_symbol_is_selected_first(self):
        fake = _ticks_terminal([])
        fake.symbol_select = lambda symbol, enable=True: False
        with pytest.raises(RuntimeError, match="symbol_select"):
            MT5Ops(fake).ticks_range("XAUUSD", _H14, _H14 + 1)
        assert fake.asked == []

    def test_native_and_bridge_give_the_same_rows(self, monkeypatch):
        fake = _ticks_terminal(self.ROWS, as_array=True)
        monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
        native = NativeTransport()
        srv, port = _start_bridge(bridge_server.MT5Dispatcher())
        client = BridgeClient("127.0.0.1", port, timeout=5.0)
        try:
            args = ("ticks_range", "XAUUSD", _H14, _H14 + 59_999)
            assert native.call(*args) == client.call(*args)
            assert len(client.call(*args)) == 3
        finally:
            client.close()
            srv.close()


# ---------------------------------------------------------------------------
# MetaTrader: SymbolInfo, the trade server, ticks
# ---------------------------------------------------------------------------

# The bridge's XAUUSD as read on 2026-12-03 (v140 BRIEF): 2 digits, contract 100, 0.01 lots.
_XAU_INFO = {
    "name": "XAUUSD",
    "description": "Gold vs US Dollar",
    "path": "Metals\\Spot Metals\\XAUUSD",
    "digits": 2,
    "point": 0.01,
    "trade_tick_size": 0.01,
    "trade_contract_size": 100.0,
    "volume_min": 0.01,
    "volume_step": 0.01,
    "volume_max": 100.0,
    "currency_base": "XAU",
    "currency_profit": "USD",
    "spread": 10,
}


def _mt(transport, **kw):
    return MetaTraderBroker(transport=transport, connect=False, **kw)


class TestMetaTraderSymbols:
    def test_symbol_info_maps_the_terminals_fields(self):
        tr = _ScriptedTransport([_XAU_INFO])
        info = _mt(tr).symbol_info("XAUUSD")
        assert info == SymbolInfo(
            symbol="XAUUSD",
            description="Gold vs US Dollar",
            group="Metals\\Spot Metals\\XAUUSD",
            digits=2,
            tick_size=0.01,
            contract_size=100.0,
            volume_min=0.01,
            volume_step=0.01,
            volume_max=100.0,
            base_currency="XAU",
            profit_currency="USD",
            raw=_XAU_INFO,
        )
        assert tr.calls == [("symbol_info", ("XAUUSD",))]

    def test_tick_size_is_the_point_when_the_terminal_gives_none(self):
        us30 = {**_XAU_INFO, "name": "US30", "digits": 1, "point": 0.1, "trade_tick_size": 0.0}
        assert _mt(_ScriptedTransport([us30])).symbol_info("US30").tick_size == 0.1

    def test_symbol_info_is_frozen(self):
        info = _mt(_ScriptedTransport([_XAU_INFO])).symbol_info("XAUUSD")
        with pytest.raises(dataclasses.FrozenInstanceError):
            info.digits = 3

    def test_an_unknown_symbol_raises_as_the_terminal_answers(self):
        tr = _ScriptedTransport([BrokerError("symbol_info failed: (-1, 'not found')")])
        with pytest.raises(BrokerError, match="symbol_info failed"):
            _mt(tr).symbol_info("NOPE")

    def test_list_symbols_hands_the_pattern_to_the_terminal(self):
        tr = _ScriptedTransport([["EURUSD", "EURJPY"]])
        assert _mt(tr).list_symbols("EUR*") == ["EURUSD", "EURJPY"]
        assert tr.calls == [("symbols", ("EUR*",))]

    def test_the_trade_server_is_read_with_the_account(self):
        account = {"login": 42, "currency": "USD", "server": "Alpari-MT5-Demo"}
        mt = MetaTraderBroker(transport=_ScriptedTransport([account]), connect=True)
        assert mt.trade_server == "Alpari-MT5-Demo"
        assert _mt(_ScriptedTransport([account])).trade_server == ""  # never asked

    def test_fetch_ticks_maps_the_bridge_rows(self):
        tr = _ScriptedTransport([[[_H14, 3905.86, 3906.16], [_H14 + 1_250, 3905.9, 3906.2]]])
        ticks = _mt(tr).fetch_ticks("XAUUSD", _H14, _H14 + 59_999)
        assert ticks == [
            {"time": _H14, "bid": 3905.86, "ask": 3906.16},
            {"time": _H14 + 1_250, "bid": 3905.9, "ask": 3906.2},
        ]
        assert tr.calls == [("ticks_range", ("XAUUSD", _H14, _H14 + 59_999))]

    def test_fetch_ticks_end_to_end_over_the_bridge(self, monkeypatch):
        rows = [_tick(_H14 + 10, 3905.86, 3906.16), _tick(_H14 + 900, 3905.87, 3906.17)]
        monkeypatch.setitem(sys.modules, "MetaTrader5", _ticks_terminal(rows))
        srv, port = _start_bridge(bridge_server.MT5Dispatcher())
        mt = MetaTraderBroker(mode="bridge", port=port, connect=False)
        try:
            ticks = mt.fetch_ticks("XAUUSD", _H14, _H14 + 999)
        finally:
            mt.close()
            srv.close()
        assert ticks == [
            {"time": _H14 + 10, "bid": 3905.86, "ask": 3906.16},
            {"time": _H14 + 900, "bid": 3905.87, "ask": 3906.17},
        ]

    def test_a_bridge_without_the_tick_call_says_what_to_copy(self):
        class MT5Dispatcher:  # a bridge started before 1.4.0: every call but ticks_range
            def symbols(self, group="*"):
                return ["XAUUSD"]

        srv, port = _start_bridge(MT5Dispatcher())
        mt = MetaTraderBroker(mode="bridge", port=port, connect=False)
        try:
            assert mt.list_symbols() == ["XAUUSD"]
            with pytest.raises(NotSupportedError) as err:
                mt.fetch_ticks("XAUUSD", _H14, _H14 + 59_999)
        finally:
            mt.close()
            srv.close()
        assert str(err.value) == (
            f"The MetaTrader bridge at 127.0.0.1:{port} has no tick call (ticks_range): copy "
            "the new bridge_server.py and _ops.py beside it (MT5_WINE_SETUP.md Part E) and "
            "restart it (Part G), or use ticks made from candles."
        )


# ---------------------------------------------------------------------------
# Binance: exchangeInfo, symbols, 1-second candles
# ---------------------------------------------------------------------------


def _entry(name, base, quote, tick, step, min_qty, max_qty, status="TRADING"):
    return {
        "symbol": name,
        "status": status,
        "baseAsset": base,
        "quoteAsset": quote,
        "filters": [
            {
                "filterType": "PRICE_FILTER",
                "minPrice": tick,
                "maxPrice": "1000000",
                "tickSize": tick,
            },
            {"filterType": "LOT_SIZE", "minQty": min_qty, "maxQty": max_qty, "stepSize": step},
        ],
    }


# BTCUSDT's filters as Binance served them on 2026-12-05 (spot and futures)
_SPOT_INFO = {
    "symbols": [
        _entry("ETHUSDT", "ETH", "USDT", "0.01000000", "0.00010000", "0.00010000", "9000.0"),
        _entry("BTCUSDT", "BTC", "USDT", "0.01000000", "0.00001000", "0.00001000", "9000.0"),
        _entry("BTCUPUSDT", "BTCUP", "USDT", "0.00100000", "0.01000000", "0.01000000", "9e6"),
        _entry("ETHBTC", "ETH", "BTC", "0.00001000", "0.00010000", "0.00010000", "100000"),
        _entry("LUNAUSDT", "LUNA", "USDT", "0.00010000", "0.01", "0.01", "9e6", status="BREAK"),
    ]
}
_FUTURES_INFO = {"symbols": [_entry("BTCUSDT", "BTC", "USDT", "0.10", "0.001", "0.001", "1000")]}


def _binance(market, payload):
    broker = BinanceBroker(market)
    broker.asked = []

    def public(method, url, params=None):
        broker.asked.append((url.rsplit("/", 1)[-1], dict(params or {})))
        assert url == broker._ep.exchange_info
        return payload

    broker._rest.public = public
    return broker


class TestBinanceSymbols:
    def test_symbol_info_from_the_price_and_lot_filters(self):
        broker = _binance("spot", _SPOT_INFO)
        info = broker.symbol_info("btcusdt")
        assert (info.symbol, info.description, info.group) == ("BTCUSDT", "BTC/USDT", "USDT")
        assert (info.digits, info.tick_size, info.contract_size) == (2, 0.01, 1.0)
        assert (info.volume_min, info.volume_step, info.volume_max) == (0.00001, 0.00001, 9000.0)
        assert (info.base_currency, info.profit_currency) == ("BTC", "USDT")
        assert info.raw["symbol"] == "BTCUSDT"
        assert broker.asked == [("exchangeInfo", {"symbolStatus": "TRADING"})]

    def test_futures_digits_follow_its_own_tick(self):
        broker = _binance("futures", _FUTURES_INFO)
        info = broker.symbol_info("BTCUSDT")
        assert (info.digits, info.tick_size) == (1, 0.1)
        assert (info.volume_min, info.volume_step, info.volume_max) == (0.001, 0.001, 1000.0)
        assert broker.asked == [("exchangeInfo", {})]  # futures has no status filter

    def test_a_symbol_that_does_not_trade_here(self):
        broker = _binance("spot", _SPOT_INFO)
        for name in ("XYZUSDT", "LUNAUSDT"):
            with pytest.raises(BrokerError) as err:
                broker.symbol_info(name)
            assert str(err.value) == f"binance-spot has no symbol '{name}'"

    @pytest.mark.parametrize(
        ("group", "names"),
        [
            ("*", ["BTCUPUSDT", "BTCUSDT", "ETHBTC", "ETHUSDT"]),
            ("*USDT", ["BTCUPUSDT", "BTCUSDT", "ETHUSDT"]),
            ("*USDT,!*UP*", ["BTCUSDT", "ETHUSDT"]),
            ("btc*", ["BTCUPUSDT", "BTCUSDT"]),
            ("ETH*, BTCUSDT", ["BTCUSDT", "ETHBTC", "ETHUSDT"]),
            ("!*", []),
            ("?TCUSDT", []),  # only * is a wildcard
            ("", ["BTCUPUSDT", "BTCUSDT", "ETHBTC", "ETHUSDT"]),
        ],
    )
    def test_list_symbols_reads_metatraders_pattern_syntax(self, group, names):
        assert _binance("spot", _SPOT_INFO).list_symbols(group) == names

    def test_exchange_info_is_read_once_an_hour(self, monkeypatch):
        now = [1_000.0]
        monkeypatch.setattr(binance_client, "_clock", lambda: now[0])
        broker = _binance("spot", _SPOT_INFO)
        broker.list_symbols()
        broker.symbol_info("BTCUSDT")
        now[0] += 3_599.0
        broker.symbol_info("ETHUSDT")
        assert len(broker.asked) == 1
        now[0] += 1.0
        broker.list_symbols()
        assert len(broker.asked) == 2

    def test_a_venue_that_does_not_know_the_status_filter(self):
        broker = BinanceBroker("spot")
        asked = []

        def public(method, url, params=None):
            asked.append(dict(params or {}))
            if params:
                raise OrderError("Binance rejected the request (400): code=-1104")
            return _SPOT_INFO

        broker._rest.public = public
        assert broker.list_symbols("ETH*") == ["ETHBTC", "ETHUSDT"]
        assert asked == [{"symbolStatus": "TRADING"}, {}]

    def test_one_second_candles_page_by_time(self):
        broker = BinanceBroker("spot")
        pages = []
        t0 = 1_796_392_800_000  # 2026-12-04 14:00 UTC

        def fetch_klines(symbol, interval, start, end, limit):
            pages.append((symbol, interval, start, end, limit))
            return [_kline_1s(start)] if len(pages) != 2 else []  # a short page in between

        broker._rest.fetch_klines = fetch_klines
        rows = broker._second_candles("btcusdt", t0 + 400, t0 + 2_499_999)
        assert pages == [
            ("BTCUSDT", "1s", t0, t0 + 999_999, 1000),
            ("BTCUSDT", "1s", t0 + 1_000_000, t0 + 1_999_999, 1000),
            ("BTCUSDT", "1s", t0 + 2_000_000, t0 + 2_499_999, 1000),
        ]
        assert [row["timestamp"] for row in rows] == [t0, t0 + 2_000_000]

    def test_futures_has_no_one_second_candles(self):
        with pytest.raises(NotSupportedError, match="binance-futures has no 1-second candles"):
            BinanceBroker("futures")._second_candles("BTCUSDT", 0, 1_000)


def _kline_1s(ts):
    return [ts, "1.0", "2.0", "0.5", "1.5", "10.0", ts + 999, "100.0", 5, "5.0", "50.0"]


# ---------------------------------------------------------------------------
# What every broker answers by default
# ---------------------------------------------------------------------------


class _Plain(BaseBroker):
    """A connector of a program's own that knows nothing of 1.4.0."""

    name = "my-venue"

    def fetch_candles(self, symbol, timeframe, start_ms, end_ms):
        return []

    def get_ticker(self, symbol):
        raise NotImplementedError

    def server_time(self):
        return 0

    def get_balance(self):
        return []

    def create_order(self, symbol, side, quantity, **kw):
        raise NotImplementedError

    def cancel_order(self, order_id, symbol):
        return False

    def open_orders(self, symbol=None):
        return []


class TestDefaults:
    def test_a_programs_own_broker_still_builds(self):
        venue = _Plain()
        with pytest.raises(NotSupportedError, match="my-venue cannot list its symbols"):
            venue.list_symbols()
        with pytest.raises(NotSupportedError, match="my-venue gives no symbol specification"):
            venue.symbol_info("X")

    @pytest.mark.parametrize(
        ("broker", "name"),
        [
            (_Plain(), "my-venue"),
            (BinanceBroker("spot"), "binance-spot"),
            (BinanceBroker("futures"), "binance-futures"),
        ],
    )
    def test_no_tick_history_names_the_venue(self, broker, name):
        with pytest.raises(NotImplementedError) as err:
            broker.fetch_ticks("BTCUSDT", 0, 1)
        assert str(err.value) == f"{name} has no tick history: use ticks made from candles"

    def test_symbol_info_is_exported(self):
        import AlgoTradeKit.broker as broker_module

        assert "SymbolInfo" in broker_module.__all__
        assert broker_module.SymbolInfo is SymbolInfo

    def test_match_symbols_keeps_the_given_order(self):
        names = ["XAUUSD", "EURUSD", "US30", "EURJPY"]
        assert match_symbols(names, "*USD*") == ["XAUUSD", "EURUSD"]
        assert match_symbols(names, "*,!EUR*") == ["XAUUSD", "US30"]
        assert match_symbols(names, "EURUSD,US30") == ["EURUSD", "US30"]
