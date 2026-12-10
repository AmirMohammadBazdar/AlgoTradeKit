"""
Hand orders on ticks (v1.4.0): ``SimulationStepper`` traded by hand.

``place`` takes market, limit and stop orders; ``modify``, ``close`` and ``cancel``
change them; ``step`` takes ticks ``{"timestamp", "bid", "ask"}``.  Every order,
stop and target fills at the price of the tick that triggers it — a buy at the
ask, a sell at the bid — as MetaTrader's tester fills on ticks.  A position
takes up to three targets, each closing its share, and its own stop rules.

Real candles: XAUUSD 1m of 2026-11-03 13:59–15:00 with their tick counts, in the
broker's clock (Europe/Athens), from a MetaTrader 5 demo account, made into
ticks along MetaTrader's path (``data.ticks_from_candles``).
"""

from __future__ import annotations

import pytest

import AlgoTradeKit.simulate._engine as engine_module
from AlgoTradeKit.data import ticks_from_candles
from AlgoTradeKit.simulate import (
    CLOSE_REASON_EOD,
    CLOSE_REASON_HAND,
    CLOSE_REASON_HAND_PARTIAL,
    CLOSE_REASON_RF,
    CLOSE_REASON_SL,
    CLOSE_REASON_TP,
    CLOSE_REASON_TP_PARTIAL,
    ORDER_LIMIT,
    ORDER_MARKET,
    ORDER_STOP,
    FromFill,
    OpenPosition,
    Order,
    OrderRefused,
    PendingOrder,
    SimulateConfig,
    SimulationStepper,
    Size,
    Target,
)
from AlgoTradeKit.strategy import Signal

_MIN = 60_000
_T = 1_793_714_400_000  # 2026-11-03 14:00 (broker time)
_T0 = _T - _MIN  # 13:59

# XAUUSD 1m, 2026-11-03 13:59–15:00: (minute, open, high, low, close, tick count)
_NOV3 = [
    ("13:59", 3905.38, 3906.62, 3905.14, 3905.84, 131),
    ("14:00", 3905.86, 3906.86, 3904.00, 3904.57, 175),
    ("14:01", 3904.59, 3905.37, 3903.88, 3904.48, 159),
    ("14:02", 3904.77, 3905.12, 3903.52, 3904.70, 152),
    ("14:03", 3904.40, 3904.86, 3903.18, 3903.26, 138),
    ("14:04", 3903.27, 3903.65, 3902.17, 3902.17, 135),
    ("14:05", 3902.07, 3902.51, 3900.43, 3901.42, 171),
    ("14:06", 3901.45, 3901.63, 3898.97, 3899.02, 148),
    ("14:07", 3899.01, 3900.63, 3899.01, 3900.63, 126),
    ("14:08", 3900.65, 3902.28, 3900.29, 3901.37, 137),
    ("14:09", 3901.66, 3901.70, 3900.82, 3901.35, 116),
    ("14:10", 3901.31, 3901.76, 3900.78, 3900.98, 129),
    ("14:11", 3901.00, 3902.10, 3900.60, 3901.89, 143),
    ("14:12", 3902.17, 3903.13, 3901.39, 3902.64, 157),
    ("14:13", 3902.62, 3904.92, 3902.20, 3904.92, 139),
    ("14:14", 3904.80, 3906.69, 3903.75, 3905.31, 220),
    ("14:15", 3905.14, 3908.56, 3904.25, 3906.44, 204),
    ("14:16", 3906.44, 3908.69, 3906.35, 3907.63, 205),
    ("14:17", 3907.51, 3909.91, 3907.39, 3909.24, 162),
    ("14:18", 3909.24, 3911.46, 3908.00, 3909.04, 185),
    ("14:19", 3909.29, 3910.12, 3908.65, 3909.64, 158),
    ("14:20", 3909.65, 3911.39, 3909.47, 3909.59, 173),
    ("14:21", 3909.57, 3911.06, 3907.61, 3910.63, 168),
    ("14:22", 3910.55, 3912.45, 3910.53, 3911.56, 189),
    ("14:23", 3911.51, 3913.28, 3910.88, 3912.85, 179),
    ("14:24", 3912.89, 3915.59, 3912.10, 3915.59, 180),
    ("14:25", 3915.29, 3916.62, 3913.59, 3914.47, 178),
    ("14:26", 3914.40, 3914.79, 3913.62, 3914.08, 155),
    ("14:27", 3914.08, 3914.53, 3912.53, 3913.49, 166),
    ("14:28", 3913.48, 3914.96, 3913.37, 3914.60, 167),
    ("14:29", 3914.62, 3915.26, 3912.90, 3913.25, 171),
    ("14:30", 3913.08, 3913.79, 3911.38, 3912.67, 195),
    ("14:31", 3913.11, 3914.55, 3912.76, 3914.33, 156),
    ("14:32", 3914.04, 3914.26, 3912.81, 3913.87, 171),
    ("14:33", 3913.98, 3915.23, 3913.77, 3914.05, 161),
    ("14:34", 3913.89, 3915.01, 3913.61, 3914.63, 152),
    ("14:35", 3914.63, 3914.63, 3912.92, 3913.58, 166),
    ("14:36", 3913.59, 3915.46, 3913.24, 3914.83, 170),
    ("14:37", 3914.83, 3915.82, 3913.88, 3915.82, 163),
    ("14:38", 3915.74, 3915.75, 3914.70, 3914.82, 153),
    ("14:39", 3914.81, 3916.29, 3914.24, 3916.17, 163),
    ("14:40", 3916.17, 3917.09, 3914.51, 3915.69, 187),
    ("14:41", 3915.69, 3916.80, 3915.28, 3916.24, 138),
    ("14:42", 3916.56, 3917.03, 3914.88, 3915.08, 146),
    ("14:43", 3915.20, 3916.05, 3914.98, 3915.64, 140),
    ("14:44", 3915.65, 3916.06, 3914.48, 3914.80, 151),
    ("14:45", 3914.82, 3917.10, 3914.82, 3916.75, 159),
    ("14:46", 3916.75, 3918.79, 3916.59, 3917.51, 163),
    ("14:47", 3917.30, 3928.30, 3917.30, 3920.72, 210),
    ("14:48", 3920.83, 3922.96, 3920.13, 3922.00, 193),
    ("14:49", 3921.71, 3924.80, 3920.68, 3924.19, 200),
    ("14:50", 3924.18, 3926.21, 3923.25, 3925.22, 188),
    ("14:51", 3925.50, 3926.60, 3924.59, 3925.69, 182),
    ("14:52", 3925.67, 3928.11, 3925.15, 3927.69, 169),
    ("14:53", 3928.03, 3928.59, 3926.43, 3926.86, 169),
    ("14:54", 3926.89, 3927.92, 3926.15, 3926.58, 164),
    ("14:55", 3926.60, 3927.55, 3926.00, 3927.23, 161),
    ("14:56", 3927.22, 3930.24, 3926.69, 3929.97, 166),
    ("14:57", 3930.36, 3930.46, 3928.86, 3929.82, 152),
    ("14:58", 3929.88, 3932.44, 3929.88, 3931.83, 170),
    ("14:59", 3932.16, 3933.69, 3931.91, 3932.51, 182),
    ("15:00", 3932.63, 3933.00, 3928.76, 3929.42, 230),
]


def _cfg(**kw) -> SimulateConfig:
    """XAUUSD at a MetaTrader broker: contract 100, lots of 0.01, leverage 100, spread
    0.30, no commission."""
    base = dict(
        initial_balance=10_000,
        symbol="XAUUSD",
        exchange_type="metatrader",
        leverage=100,
        spread=0.30,
        commission_type="per_lot",
        commission=0.0,
        contract_size=100.0,
        volume_min=0.01,
        volume_step=0.01,
        primary_timeframe="1m",
    )
    base.update(kw)
    return SimulateConfig(**base)


def _tick(second: int, bid: float, ask: float | None = None) -> dict:
    """A tick *second* seconds after 14:00; its ask the bid + 0.30 unless given."""
    return {
        "timestamp": _T + second * 1000,
        "bid": bid,
        "ask": round(bid + 0.30, 2) if ask is None else ask,
    }


def _stepper(bid: float = 3900.00, **kw) -> SimulationStepper:
    """A hand-traded stepper whose last tick (14:00:00) is *bid*."""
    stepper = SimulationStepper(_cfg(**kw), initial_trade_id=1, record_balance_history=False)
    stepper.digits = 2
    stepper.step(_tick(0, bid))
    return stepper


def _buy(kind=ORDER_MARKET, lots=0.20, price=None, **kw) -> Order:
    return Order(side="buy", kind=kind, price=price, size=Size("lots", lots), **kw)


def _sell(kind=ORDER_MARKET, lots=0.20, price=None, **kw) -> Order:
    return Order(side="sell", kind=kind, price=price, size=Size("lots", lots), **kw)


def _at(minute: str) -> int:
    return _T0 + [m for m, *_ in _NOV3].index(minute) * _MIN


def _nov3_ticks():
    candles = [
        {"timestamp": _T0 + i * _MIN, "open": o, "high": h, "low": lo, "close": c, "trades": n}
        for i, (_, o, h, lo, c, n) in enumerate(_NOV3)
    ]
    return ticks_from_candles(candles, spread=0.30, digits=2)


def _play(stepper, ticks, start_ms, end_ms):
    """Step the ticks from *start_ms* (included) to *end_ms* (excluded)."""
    closed = []
    for t, bid, ask in zip(ticks.time, ticks.bid, ticks.ask):
        if start_ms <= t < end_ms:
            closed += stepper.step({"timestamp": int(t), "bid": float(bid), "ask": float(ask)})
    return closed


def _refused(text: str):
    return pytest.raises(OrderRefused, match="^" + __import__("re").escape(text) + "$")


# ---------------------------------------------------------------------------
# The orders
# ---------------------------------------------------------------------------


class TestOrders:
    def test_a_market_buy_fills_at_the_next_ticks_ask(self):
        stepper = _stepper()
        ticket = stepper.place(_buy(), _T)
        assert ticket == 1
        [pending] = stepper.orders
        assert isinstance(pending, PendingOrder)
        assert (pending.ticket, pending.kind, pending.price, pending.lots) == (
            1,
            "market",
            None,
            0.20,
        )
        assert stepper.positions == []
        stepper.step(_tick(1, 3900.50))
        [pos] = stepper.positions
        assert isinstance(pos, OpenPosition)
        assert (pos.ticket, pos.side, pos.price, pos.lots, pos.time) == (
            1,
            "buy",
            3900.80,
            0.20,
            _T + 1000,
        )
        assert stepper.orders == []
        assert stepper.order_events[-1]["event"] == "filled"

    def test_a_market_sell_fills_at_the_bid(self):
        stepper = _stepper()
        stepper.place(_sell(), _T)
        stepper.step(_tick(1, 3900.50))
        assert stepper.positions[0].price == 3900.50

    def test_a_buy_limit_fills_when_the_ask_reaches_it_at_its_price(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.step(_tick(1, 3899.50))  # ask 3899.80: not yet
        assert stepper.positions == []
        stepper.step(_tick(2, 3899.20))  # ask 3899.50: its price
        assert stepper.positions[0].price == 3899.50

    def test_a_gap_fills_a_limit_better(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.step(_tick(1, 3898.90))  # the ask jumps to 3899.20, under the limit
        assert stepper.positions[0].price == 3899.20

    def test_a_sell_limit_fills_when_the_bid_reaches_it(self):
        stepper = _stepper()
        stepper.place(_sell(ORDER_LIMIT, price=3901.00), _T)
        stepper.step(_tick(1, 3900.90))
        assert stepper.positions == []
        stepper.step(_tick(2, 3901.00))
        assert stepper.positions[0].price == 3901.00

    def test_a_buy_stop_fills_at_the_ticks_ask(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_STOP, price=3901.00), _T)
        stepper.step(_tick(1, 3900.60))  # ask 3900.90: not yet
        assert stepper.positions == []
        stepper.step(_tick(2, 3901.10))  # ask 3901.40: past it, filled there (worse)
        assert stepper.positions[0].price == 3901.40

    def test_a_sell_stop_fills_at_the_ticks_bid(self):
        stepper = _stepper()
        stepper.place(_sell(ORDER_STOP, price=3899.00), _T)
        stepper.step(_tick(1, 3898.80))
        assert stepper.positions[0].price == 3898.80

    def test_a_pending_order_expires_at_its_time(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50, expiry=_T + 5_000), _T)
        stepper.step(_tick(5, 3899.00))  # at its expiry: gone before it could fill
        assert stepper.orders == [] and stepper.positions == []
        assert [e["event"] for e in stepper.order_events] == ["expired"]

    def test_an_order_fills_before_its_expiry(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50, expiry=_T + 5_000), _T)
        stepper.step(_tick(4, 3899.00))
        assert stepper.positions[0].price == 3899.30

    def test_a_cancelled_order_is_gone(self):
        stepper = _stepper()
        ticket = stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.cancel(ticket)
        stepper.step(_tick(1, 3899.00))
        assert stepper.orders == [] and stepper.positions == []
        assert stepper.order_events[-1]["event"] == "cancelled"

    def test_prices_on_the_wrong_side_are_refused(self):
        stepper = _stepper()  # bid 3900.00, ask 3900.30
        with _refused("A buy limit must be below the ask 3900.30"):
            stepper.place(_buy(ORDER_LIMIT, price=3900.30), _T)
        with _refused("A buy stop must be above the ask 3900.30"):
            stepper.place(_buy(ORDER_STOP, price=3900.10), _T)
        with _refused("A sell limit must be above the bid 3900.00"):
            stepper.place(_sell(ORDER_LIMIT, price=3899.90), _T)
        with _refused("A sell stop must be below the bid 3900.00"):
            stepper.place(_sell(ORDER_STOP, price=3900.00), _T)
        with _refused("The stop loss of a buy must be below the bid 3900.00"):
            stepper.place(_buy(stop_loss=3900.10), _T)
        with _refused("TP1 of a buy must be above the bid 3900.00"):
            stepper.place(_buy(targets=(Target(3899.90),)), _T)
        with _refused("TP2 must be above TP1"):
            stepper.place(_buy(targets=(Target(3902.00, 0.5), Target(3901.00))), _T)
        with _refused("The stop loss of a sell must be above the ask 3900.30"):
            stepper.place(_sell(stop_loss=3900.20), _T)
        with _refused("The stop loss of a sell must be above its price 3901.00"):
            stepper.place(_sell(ORDER_LIMIT, price=3901.00, stop_loss=3900.50), _T)
        with _refused("The expiry must be later than the time the order is placed"):
            stepper.place(_buy(ORDER_LIMIT, price=3899.50, expiry=_T), _T)
        assert stepper.orders == [] and stepper.trade_id_seq == 1

    def test_a_buy_and_a_sell_are_open_together(self):
        stepper = _stepper()
        assert stepper.place(_buy(), _T) == 1
        assert stepper.place(_sell(), _T) == 2
        stepper.step(_tick(1, 3901.00))
        buy, sell = stepper.positions
        assert (buy.ticket, buy.price, sell.ticket, sell.price) == (1, 3901.30, 2, 3901.00)
        # valued as they close: the buy at the bid, the sell at the ask
        assert (buy.price_now, sell.price_now) == (3901.00, 3901.30)
        assert buy.profit == pytest.approx(-0.30 * 100 * 0.20)
        assert sell.profit == pytest.approx(-0.30 * 100 * 0.20)
        margin = (3901.30 + 3901.00) * 100 * 0.20 / 100
        assert stepper.margin == pytest.approx(margin)
        assert stepper.balance == pytest.approx(10_000)
        assert stepper.equity == pytest.approx(10_000 - 12.0)
        assert stepper.free_margin == pytest.approx(10_000 - 12.0 - margin)


# ---------------------------------------------------------------------------
# Q6.1: one position, two targets (QUESTIONS.md)
# ---------------------------------------------------------------------------


class TestOnePositionTwoTargets:
    def test_half_at_tp1_the_stop_to_entry_the_rest_at_tp2(self):
        """A buy of 0.20 at 14:07 (ask 3899.31), stop 3897.31, TP1 3901.31 for half
        with the stop to the entry after it, TP2 3903.31: +$20 at 14:08, +$40 at
        14:13 — one trade, #1, in two slices, +$60, +1.5R."""
        ticks = _nov3_ticks()
        stepper = SimulationStepper(_cfg(), initial_trade_id=1, record_balance_history=False)
        _play(stepper, ticks, _T0, _at("14:07"))
        order = _buy(
            stop_loss=3897.31,
            targets=(Target(3901.31, 0.5), Target(3903.31)),
            stop_to_entry_after_tp1=True,
        )
        assert stepper.place(order, _at("14:07") - 1) == 1
        closed = _play(stepper, ticks, _at("14:07"), _at("14:15"))
        first, second = closed
        assert stepper.closed_trades[0].entry_price == 3899.31
        assert (first.close_reason, first.exit_price, first.size) == (
            CLOSE_REASON_TP_PARTIAL,
            3901.31,
            0.10,
        )
        assert (second.close_reason, second.exit_price, second.size) == (
            CLOSE_REASON_TP,
            3903.31,
            0.10,
        )
        assert _at("14:08") <= first.close_time < _at("14:09")
        assert _at("14:13") <= second.close_time < _at("14:14")
        assert first.net_pnl == pytest.approx(20.0) and second.net_pnl == pytest.approx(40.0)
        assert first.trade_id == second.trade_id == 1
        net = first.net_pnl + second.net_pnl
        assert net / (first.risk_amount + second.risk_amount) == pytest.approx(1.5)
        assert first.risk_amount + second.risk_amount == pytest.approx(40.0)
        # after TP1 the stop stood at the entry
        assert second.final_stop_loss == 3899.31
        assert [h["sl"] for h in second.sl_history] == [3897.31, 3899.31, 3899.31]
        assert stepper.positions == [] and stepper.balance == pytest.approx(10_060.0)

    def test_without_the_rule_the_stop_stays(self):
        ticks = _nov3_ticks()
        stepper = SimulationStepper(_cfg(), initial_trade_id=1, record_balance_history=False)
        _play(stepper, ticks, _T0, _at("14:07"))
        order = _buy(stop_loss=3897.31, targets=(Target(3901.31, 0.5), Target(3903.31)))
        stepper.place(order, _at("14:07") - 1)
        _play(stepper, ticks, _at("14:07"), _at("14:09"))
        [pos] = stepper.positions
        assert (pos.lots, pos.stop_loss, pos.targets_hit) == (0.10, 3897.31, 1)


# ---------------------------------------------------------------------------
# The stop rules
# ---------------------------------------------------------------------------


class TestStopRules:
    def _three(self, **rules):
        stepper = _stepper()
        targets = (Target(3901.30, 0.4), Target(3902.30, 0.3), Target(3903.30))
        stepper.place(_buy(lots=0.30, stop_loss=3899.00, targets=targets, **rules), _T)
        stepper.step(_tick(1, 3900.00))  # filled at 3900.30
        return stepper

    def test_after_tp2_the_stop_goes_to_tp1(self):
        stepper = self._three(stop_to_entry_after_tp1=True, stop_to_tp1_after_tp2=True)
        stepper.step(_tick(2, 3901.40))
        assert stepper.positions[0].stop_loss == 3900.30
        stepper.step(_tick(3, 3902.40))
        [pos] = stepper.positions
        assert (pos.stop_loss, pos.lots, pos.targets_hit) == (3901.30, 0.09, 2)
        [stopped] = stepper.step(_tick(4, 3901.20))
        assert (stopped.close_reason, stopped.exit_price) == (CLOSE_REASON_RF, 3901.20)
        assert [t.size for t in stepper.closed_trades] == [0.12, 0.09, 0.09]

    def test_a_stop_further_on_is_not_moved_back(self):
        stepper = self._three(stop_to_entry_after_tp1=True)
        stepper.step(_tick(2, 3901.00))
        stepper.modify(1, stop_loss=3900.60, at_ms=_T + 2_000)
        stepper.step(_tick(3, 3901.40))  # TP1: the entry (3900.30) is behind 3900.60
        assert stepper.positions[0].stop_loss == 3900.60

    def test_a_tick_past_two_targets_closes_both_at_its_bid(self):
        stepper = self._three()
        closed = stepper.step(_tick(2, 3902.50))
        assert [(t.close_reason, t.exit_price, t.size) for t in closed] == [
            (CLOSE_REASON_TP_PARTIAL, 3902.50, 0.12),
            (CLOSE_REASON_TP_PARTIAL, 3902.50, 0.09),
        ]


# ---------------------------------------------------------------------------
# Sizes
# ---------------------------------------------------------------------------


class TestSizing:
    def _stepper(self):
        return _stepper(3899.01)  # ask 3899.31

    def test_40_dollars_at_a_2_00_stop_is_0_20_lots(self):
        stepper = self._stepper()
        stepper.place(
            Order(side="buy", kind="market", size=Size("risk_money", 40), stop_loss=3897.31), _T
        )
        assert stepper.orders[0].lots == 0.20

    def test_a_percent_of_the_balance(self):
        stepper = self._stepper()
        size = Size("risk_percent", 0.4)  # 0.4 % of 10,000 = $40
        stepper.place(Order(side="buy", kind="market", size=size, stop_loss=3897.31), _T)
        assert stepper.orders[0].lots == 0.20

    def test_a_value(self):
        stepper = self._stepper()
        stepper.place(Order(side="buy", kind="market", size=Size("value", 78_000)), _T)
        assert stepper.orders[0].lots == 0.20  # 78,000 / (100 × 3899.31) = 0.2000…

    def test_a_pending_orders_risk_is_measured_from_its_price(self):
        stepper = self._stepper()
        size = Size("risk_money", 40)
        stepper.place(
            Order(side="buy", kind="limit", price=3898.00, size=size, stop_loss=3896.00), _T
        )
        assert stepper.orders[0].lots == 0.20

    def test_0_004_lots_is_refused(self):
        stepper = self._stepper()
        order = Order(side="buy", kind="market", size=Size("risk_money", 0.80), stop_loss=3897.31)
        with _refused("0.004 lots is below the minimum 0.01"):
            stepper.place(order, _T)

    def test_lots_given_are_a_multiple_of_the_step(self):
        stepper = self._stepper()
        with _refused("0.015 lots is not a multiple of the lot step 0.01"):
            stepper.place(_buy(lots=0.015), _T)

    def test_a_size_by_risk_needs_a_stop(self):
        stepper = self._stepper()
        with _refused("A size by risk needs a stop loss."):
            stepper.place(Order(side="buy", kind="market", size=Size("risk_money", 40)), _T)

    def test_each_targets_lots(self):
        stepper = self._stepper()
        with _refused("TP1 closes 50% of 0.01 lots: 0.005, below the minimum 0.01"):
            stepper.place(_buy(lots=0.01, targets=(Target(3902.0, 0.5), Target(3903.0))), _T)
        with _refused("TP1 closes the whole position: TP2 gets nothing"):
            stepper.place(_buy(targets=(Target(3902.0, 1.0), Target(3903.0))), _T)
        stepper = _stepper(3899.01, volume_min=0.10)
        with _refused("TP1 would leave 0.08 lots open, below the minimum 0.1"):
            stepper.place(_buy(targets=(Target(3902.0, 0.6), Target(3903.0))), _T)


# ---------------------------------------------------------------------------
# Margin
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A market order's stop and targets counted from its fill (Q7.6 a, 2026-12-10)
# ---------------------------------------------------------------------------
# The check of P7.3: the ticket counted a market buy's «S/L 200 points, TP1 2R» from the
# ask it showed (3906.59, 8 s of the replay old) and the order filled at the next tick's
# ask, 3905.16: its stop 0.57 from the fill, TP1 at 9.5R.  Counted from the fill, the
# position is what the ticket said, wherever the next tick is.


class TestFromTheFill:
    def test_a_market_buys_stop_and_targets_count_from_the_next_ticks_ask(self):
        stepper = _stepper(3906.29)  # the ask the page showed: 3906.59
        targets = (Target(FromFill(r=2), 0.5), Target(FromFill(6.0)))
        stepper.place(_buy(stop_loss=FromFill(2.0), targets=targets), _T)
        stepper.step(_tick(1, 3904.86))  # the next tick: its ask 3905.16
        (pos,) = stepper.positions
        assert pos.price == 3905.16
        assert pos.stop_loss == 3903.16  # 200 points under the fill
        assert [t.price for t in pos.targets] == [3909.16, 3911.16]  # 2R, and 6.00
        assert [t.share for t in pos.targets] == [0.5, 1.0]
        assert pos.risk == pytest.approx(40.0)  # 0.20 lots × 100 × 2.00

    def test_a_sells_count_the_other_way_from_the_bid(self):
        stepper = _stepper(3906.29)
        stepper.place(_sell(stop_loss=FromFill(2.0), targets=(Target(FromFill(r=2)),)), _T)
        stepper.step(_tick(1, 3904.86))
        (pos,) = stepper.positions
        assert (pos.price, pos.stop_loss, pos.targets[0].price) == (3904.86, 3906.86, 3900.86)

    def test_an_r_counts_from_a_stop_given_as_a_price(self):
        stepper = _stepper(3905.16)  # #2's: the ask 3905.46
        stepper.place(_buy(stop_loss=3903.46, targets=(Target(FromFill(r=2)),)), _T)
        stepper.step(_tick(1, 3904.73))  # its fill: 3905.03
        (pos,) = stepper.positions
        assert pos.stop_loss == 3903.46  # a price stays a price
        assert pos.targets[0].price == 3908.17  # 3905.03 + 2 × 1.57

    def test_before_the_fill_they_count_from_the_price_it_would_fill_at_now(self):
        stepper = _stepper(3906.29)
        order = _buy(stop_loss=FromFill(2.0), targets=(Target(FromFill(r=2)),))
        preview = stepper.preview(order, _T)
        assert preview["risk"] == pytest.approx(40.0)
        assert preview["target_r"] == [pytest.approx(2.0)]
        stepper.place(order, _T)
        (pending,) = stepper.orders
        assert (pending.stop_loss, pending.targets[0].price) == (3904.59, 3910.59)

    def test_a_size_by_risk_risks_that_wherever_it_fills(self):
        stepper = _stepper(3906.29)
        size = Size("risk_money", 40)
        stepper.place(Order(side="buy", kind="market", size=size, stop_loss=FromFill(2.0)), _T)
        stepper.step(_tick(1, 3904.86))
        (pos,) = stepper.positions
        assert pos.lots == 0.20
        assert pos.risk == pytest.approx(40.0)

    def test_the_checks_are_a_prices(self):
        stepper = _stepper(3906.29)  # bid 3906.29, ask 3906.59
        with _refused("The stop loss of a buy must be below the bid 3906.29"):
            stepper.place(_buy(stop_loss=FromFill(0.20)), _T)  # 3906.39: over the bid
        with pytest.raises(ValueError, match="^Only a market order's stop and targets count"):
            _buy(ORDER_LIMIT, price=3900.0, stop_loss=FromFill(2.0))
        with pytest.raises(ValueError, match="^Only a market order's stop and targets count"):
            _buy(ORDER_STOP, price=3910.0, targets=(Target(FromFill(4.0)),))
        with pytest.raises(ValueError, match="^A target in R needs a stop loss"):
            _buy(targets=(Target(FromFill(r=2)),))
        with pytest.raises(ValueError, match="by a distance, not in R"):
            _buy(stop_loss=FromFill(r=1))
        with pytest.raises(ValueError, match="^FromFill takes a distance or an r"):
            FromFill()
        with pytest.raises(ValueError, match="^FromFill.distance must be a number > 0"):
            FromFill(0)

    def test_a_position_takes_prices_only(self):
        stepper = _stepper(3906.29)
        ticket = stepper.place(_buy(stop_loss=FromFill(2.0)), _T)
        stepper.step(_tick(1, 3904.86))
        with _refused(f"#{ticket} is a position: its stop is a price, it has filled"):
            stepper.modify(ticket, stop_loss=FromFill(1.0))
        with _refused("Only a market order's targets count from its fill: give this one a price"):
            stepper.modify(ticket, targets=(Target(FromFill(r=2)),))


class TestMargin:
    def test_an_order_that_needs_more_than_the_free_margin_is_refused(self):
        stepper = _stepper(3899.01, leverage=1)  # 0.20 lots of gold: $77,986.20
        with _refused("Not enough free margin: needs $77,986.20, free $10,000.00"):
            stepper.place(_buy(), _T)

    def test_in_the_accounts_currency(self):
        stepper = _stepper(3899.01, leverage=1)
        stepper.currency = "USDT"
        with _refused("Not enough free margin: needs 77,986.20 USDT, free 10,000.00 USDT"):
            stepper.place(_buy(), _T)

    def test_margin_is_lots_contract_price_over_leverage(self):
        stepper = _stepper(3899.01)
        stepper.place(_buy(), _T)
        stepper.step(_tick(1, 3899.01))
        assert stepper.positions[0].margin == pytest.approx(0.20 * 100 * 3899.31 / 100)

    def test_an_order_that_no_longer_fits_at_its_fill_is_cancelled(self):
        """Each limit needs $7,800 of margin, so both fit alone; filled at the same
        tick, the second finds $2,200 free and is cancelled."""
        stepper = _stepper(3900.00, leverage=10)
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.step(_tick(1, 3899.20))
        assert [p.ticket for p in stepper.positions] == [1]
        [event] = [e for e in stepper.order_events if e["event"] == "cancelled"]
        assert event["ticket"] == 2
        assert event["reason"].startswith("Not enough free margin: needs $7,799.00, free $2,")


# ---------------------------------------------------------------------------
# Closes and changes by hand
# ---------------------------------------------------------------------------


class TestByHand:
    def _open(self, side="buy", **kw):
        stepper = _stepper()
        stepper.place(_buy(**kw) if side == "buy" else _sell(**kw), _T)
        stepper.step(_tick(1, 3900.00))  # a buy at 3900.30, a sell at 3900.00
        return stepper

    def test_a_close_fills_at_the_next_ticks_bid(self):
        stepper = self._open()
        stepper.close(1)
        assert stepper.closed_trades == []
        [trade] = stepper.step(_tick(2, 3901.00))
        assert (trade.close_reason, trade.exit_price, trade.size) == (
            CLOSE_REASON_HAND,
            3901.00,
            0.20,
        )
        assert trade.net_pnl == pytest.approx(0.70 * 100 * 0.20)
        assert stepper.positions == []

    def test_a_sell_closes_at_the_ask(self):
        stepper = self._open("sell")
        stepper.close(1)
        [trade] = stepper.step(_tick(2, 3899.00))
        assert trade.exit_price == 3899.30

    def test_half_then_the_rest(self):
        stepper = self._open()
        stepper.close(1, 0.10)
        [half] = stepper.step(_tick(2, 3901.00))
        assert (half.close_reason, half.size, half.trade_id) == (CLOSE_REASON_HAND_PARTIAL, 0.10, 1)
        assert stepper.positions[0].lots == 0.10
        stepper.close(1)
        [rest] = stepper.step(_tick(3, 3902.00))
        assert (rest.close_reason, rest.size, rest.trade_id) == (CLOSE_REASON_HAND, 0.10, 1)

    def test_what_a_close_refuses(self):
        stepper = self._open()
        stepper.place(_buy(ORDER_LIMIT, price=3899.00), _T + 1_000)
        with _refused("0.3 lots is more than the 0.2 lots #1 has open"):
            stepper.close(1, 0.30)
        with _refused("0.004 lots is below the minimum 0.01"):
            stepper.close(1, 0.004)
        with _refused("#2 is a pending order: cancel it"):
            stepper.close(2)
        with _refused("#9 is not an open order or position of this account"):
            stepper.close(9)
        with _refused("#1 is a position: close it"):
            stepper.cancel(1)
        stepper.close(1)
        with _refused("#1 is closing already"):
            stepper.close(1, 0.10)
        stepper = _stepper(volume_min=0.10)
        stepper.place(_buy(), _T)
        stepper.step(_tick(1, 3900.00))
        with _refused("Closing 0.15 of 0.2 lots would leave 0.05, below the minimum 0.1"):
            stepper.close(1, 0.15)

    def test_a_stop_moved_by_hand_fills_at_the_tick_that_reaches_it(self):
        stepper = self._open(stop_loss=3898.00)
        stepper.modify(1, stop_loss=3899.50, at_ms=_T + 1_500)
        assert stepper.positions[0].stop_loss == 3899.50
        [trade] = stepper.step(_tick(2, 3899.40))  # under the stop: its bid (worse)
        assert (trade.close_reason, trade.exit_price) == (CLOSE_REASON_SL, 3899.40)
        assert trade.initial_stop_loss == 3898.00 and trade.final_stop_loss == 3899.50
        assert {"time": _T + 1_500, "sl": 3899.50, "next_tp": None} in trade.sl_history

    def test_a_stop_at_the_entry_or_further_on_closes_as_risk_free(self):
        stepper = self._open(stop_loss=3898.00)
        stepper.step(_tick(2, 3901.00))
        stepper.modify(1, stop_loss=3900.50)
        [trade] = stepper.step(_tick(3, 3900.40))
        assert trade.close_reason == CLOSE_REASON_RF

    def test_a_target_reached_by_a_jump_fills_at_the_ticks_bid(self):
        stepper = self._open(targets=(Target(3901.00),))
        [trade] = stepper.step(_tick(2, 3901.25))
        assert (trade.close_reason, trade.exit_price) == (CLOSE_REASON_TP, 3901.25)

    def test_targets_changed_after_tp1(self):
        stepper = self._open(targets=(Target(3901.00, 0.5), Target(3902.00)))
        stepper.step(_tick(2, 3901.00))
        with _refused("TP2 closes the whole position: TP3 gets nothing"):
            stepper.modify(1, targets=(Target(3904.00, 0.5), Target(3905.00)))  # 0.10 of 0.10
        stepper.modify(1, targets=(Target(3904.00, 0.25), Target(3905.00)))
        [pos] = stepper.positions
        assert pos.targets == (Target(3901.00, 0.5), Target(3904.00, 0.25), Target(3905.00))
        assert pos.targets_hit == 1
        stepper.step(_tick(3, 3904.00))  # TP2: a quarter of the 0.20 opened
        assert stepper.positions[0].lots == 0.05
        stepper.step(_tick(4, 3905.00))
        assert stepper.positions == []
        assert [(t.close_reason, t.size) for t in stepper.closed_trades] == [
            (CLOSE_REASON_TP_PARTIAL, 0.10),
            (CLOSE_REASON_TP_PARTIAL, 0.05),
            (CLOSE_REASON_TP, 0.05),
        ]

    def test_a_pending_orders_price_changes(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        stepper.modify(1, price=3899.00)
        stepper.step(_tick(1, 3899.20))  # ask 3899.50: no longer enough
        assert stepper.positions == []
        stepper.step(_tick(2, 3898.70))
        assert stepper.positions[0].price == 3899.00

    def test_what_a_change_refuses(self):
        stepper = self._open(stop_loss=3898.00)
        with _refused("#1 is a position: its price cannot change"):
            stepper.modify(1, price=3901.00)
        with _refused("The stop loss of a buy must be below the bid 3900.00"):
            stepper.modify(1, stop_loss=3900.10)
        stepper.place(_buy(ORDER_STOP, price=3901.00), _T + 1_000)
        with _refused("A buy stop must be above the ask 3900.30"):
            stepper.modify(2, price=3900.20)

    def test_a_strategys_position_changes_its_stop_only(self):
        stepper = SimulationStepper(_cfg(position_sizing="fixed_lot", fixed_lot=0.10))
        signal = Signal(
            direction="long",
            entry_price=3900.00,
            stop_loss=3898.00,
            take_profit=3905.00,
            timestamp=_T,
            candle_index=0,
            timeframe="1m",
        )
        stepper.step(
            {"timestamp": _T, "open": 3900.0, "high": 3900.0, "low": 3900.0, "close": 3900.0},
            [signal],
        )
        stepper.step(_tick(60, 3900.50))
        ticket = stepper.open_positions[0].trade_id
        with _refused(f"#{ticket} is a strategy's position: only its stop can change"):
            stepper.modify(ticket, targets=(Target(3906.00),))
        stepper.modify(ticket, stop_loss=3899.00)
        assert stepper.open_positions[0].stop_loss == 3899.00


# ---------------------------------------------------------------------------
# Commission
# ---------------------------------------------------------------------------


class TestCommission:
    def test_per_lot_is_the_round_turn_charged_at_the_fill(self):
        stepper = _stepper(commission=7.0)
        stepper.place(_buy(), _T)
        stepper.step(_tick(1, 3900.00))
        assert stepper.balance == pytest.approx(10_000 - 1.40)
        stepper.close(1, 0.10)
        [half] = stepper.step(_tick(2, 3900.30))
        assert half.commission == pytest.approx(0.70)  # its share

    def test_an_exchanges_percentage_is_of_each_fills_value(self):
        cfg = dict(
            symbol="BTCUSDT",
            exchange_type="exchange",
            leverage=1,
            spread=0.02,
            commission_type="percentage",
            commission=0.001,
            contract_size=1.0,
            volume_min=0.00001,
            volume_step=0.00001,
        )
        stepper = SimulationStepper(_cfg(**cfg), initial_trade_id=1, record_balance_history=False)
        stepper.step({"timestamp": _T, "bid": 90_000.00, "ask": 90_000.02})
        stepper.place(_buy(lots=0.01), _T)
        stepper.step({"timestamp": _T + 1_000, "bid": 90_000.00, "ask": 90_000.02})
        entry_fee = 0.01 * 90_000.02 * 0.001
        assert stepper.balance == pytest.approx(10_000 - entry_fee)
        stepper.close(1)
        [trade] = stepper.step({"timestamp": _T + 2_000, "bid": 91_000.00, "ask": 91_000.02})
        exit_fee = 0.01 * 91_000.00 * 0.001
        assert trade.commission == pytest.approx(entry_fee + exit_fee)
        assert trade.net_pnl == pytest.approx(0.01 * (91_000.00 - 90_000.02) - entry_fee - exit_fee)
        assert stepper.balance == pytest.approx(10_000 + trade.net_pnl)


# ---------------------------------------------------------------------------
# The engine around it
# ---------------------------------------------------------------------------


class TestTheEngine:
    def test_hand_orders_follow_metatraders_rules(self):
        stepper = _stepper(rules="classic")
        with _refused("Hand orders follow MetaTrader's rules: SimulateConfig(rules='metatrader')."):
            stepper.place(_buy(), _T)

    def test_metatrader_needs_the_contract_size(self):
        stepper = _stepper(contract_size=None)
        with _refused(
            "Hand orders need the venue's contract size: SimulateConfig(contract_size=…)."
        ):
            stepper.place(_buy(), _T)

    def test_no_tick_no_order(self):
        stepper = SimulationStepper(_cfg())
        with pytest.raises(OrderRefused, match="^No tick yet"):
            stepper.place(_buy(), _T)

    def test_an_order_is_placed_at_or_after_the_last_tick(self):
        stepper = _stepper()
        with pytest.raises(ValueError, match="before the last tick"):
            stepper.place(_buy(), _T - 1)

    def test_a_candle_never_fills_hand_orders(self):
        stepper = _stepper()
        stepper.place(_buy(ORDER_LIMIT, price=3899.50), _T)
        candle = {
            "timestamp": _T + _MIN,
            "open": 3900.0,
            "high": 3900.0,
            "low": 3899.0,
            "close": 3899.5,
        }
        with pytest.raises(RuntimeError, match="hand orders and closes fill on ticks"):
            stepper.step(candle)

    def test_a_tick_takes_no_signals(self):
        stepper = _stepper()
        with pytest.raises(ValueError, match="a tick carries no signals"):
            stepper.step(_tick(1, 3900.0), [object()])

    def test_a_programs_check_close_sees_one_point_candles_at_the_bid(self, monkeypatch):
        seen = []
        library = engine_module.check_close

        def hook(pos, o, h, lo, c, config, ts):
            seen.append((o, h, lo, c, ts))
            return library(pos, o, h, lo, c, config, ts)

        monkeypatch.setattr(engine_module, "check_close", hook)
        stepper = _stepper()
        stepper.place(_sell(), _T)
        stepper.step(_tick(1, 3900.00))
        stepper.step(_tick(2, 3901.00))
        assert seen == [(3901.00, 3901.00, 3901.00, 3901.00, _T + 2_000)]

    def test_the_end_of_data_closes_hand_positions_and_drops_orders(self):
        stepper = _stepper()
        stepper.place(_buy(), _T)
        stepper.step(_tick(1, 3900.00))
        stepper.place(_buy(ORDER_LIMIT, price=3899.00), _T + 1_000)
        [eod] = stepper.finalize()
        assert (eod.close_reason, eod.exit_price) == (CLOSE_REASON_EOD, 3900.00)
        assert stepper.orders == []

    def test_a_candle_step_is_as_before_with_no_hand_orders(self):
        """The candle path is untouched: a stepper that never placed an order
        steps candles exactly as Part 2 left it (the suite's backtests pin it)."""
        stepper = SimulationStepper(_cfg())
        stepper.step({"timestamp": _T, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
        assert stepper.positions == [] and stepper.orders == [] and stepper.order_events == []


class TestOrderValues:
    def test_what_an_order_is_made_of(self):
        with pytest.raises(ValueError, match="takes no price"):
            Order(side="buy", kind="market", price=1.0, size=Size("lots", 0.1))
        with pytest.raises(ValueError, match="has no expiry"):
            Order(side="buy", kind="market", size=Size("lots", 0.1), expiry=1)
        with pytest.raises(ValueError, match="Order.price must be a number > 0"):
            Order(side="buy", kind="limit", size=Size("lots", 0.1))
        with pytest.raises(ValueError, match="at most 3 targets"):
            Order(side="buy", kind="market", size=Size("lots", 0.1), targets=[Target(2.0)] * 4)
        with pytest.raises(ValueError, match="Size.mode"):
            Size("percent", 1.0)
        with pytest.raises(ValueError, match="Target.share must be at most 1"):
            Target(1.0, 1.5)
        order = Order(
            side="sell",
            kind="stop",
            price=3899,
            size=Size("risk_percent", 1),
            targets=[Target(3890.0)],
        )
        assert order.targets == (Target(3890.0),) and order.price == 3899.0


def test_the_names_are_exported_from_simulate():
    import AlgoTradeKit.simulate as simulate

    for name in (
        "Order",
        "Size",
        "Target",
        "OrderRefused",
        "OpenPosition",
        "PendingOrder",
        "ORDER_MARKET",
        "ORDER_LIMIT",
        "ORDER_STOP",
        "SIDE_BUY",
        "SIDE_SELL",
        "SIZE_LOTS",
        "SIZE_RISK_PERCENT",
        "SIZE_RISK_MONEY",
        "SIZE_VALUE",
        "CLOSE_REASON_HAND",
        "CLOSE_REASON_HAND_PARTIAL",
        "FromFill",
    ):
        assert name in simulate.__all__ and hasattr(simulate, name), name
    # the values of broker's constants of the same names
    from AlgoTradeKit import broker

    for name in ("ORDER_MARKET", "ORDER_LIMIT", "ORDER_STOP", "SIDE_BUY", "SIDE_SELL"):
        assert getattr(simulate, name) == getattr(broker, name)
