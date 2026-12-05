"""
MetaTrader's rules in the engine (v1.4.0): ``SimulateConfig.rules``.

A buy opens at the ask and closes at the bid; a sell opens at the bid and closes
at the ask.  Each candle is walked along MetaTrader's path — open, the low (a
candle that closed up) or the high (one that closed down), the other extreme,
the close — with the stop, the targets, then break-even and trailing at each
point.  ``rules="classic"`` gives 1.3.0's results to the cent.  The venue's
contract (``contract_size``, ``volume_min``, ``volume_step``) replaces the fixed
lot table for MetaTrader.  ``TraderConfig`` mirrors all four, so ``run_live``'s
paper trading and the live trader follow the same rules.

Real candles: XAUUSD 1m of 2026-11-03 13:59–14:15 and the 15m candle of
2026-08-28 17:00, both in the broker's clock (Europe/Athens), from a MetaTrader 5
demo account.
"""

from __future__ import annotations

from dataclasses import asdict

import pytest
from test_simulate import (
    _drive_stepper,
    _make_result,
    _random_walk_df,
    _report_blob,
    _TableStrategy,
    _walk_signal,
)
from test_trader import (
    _l_cfg,
    _l_order_id,
    _p_candle,
    _p_flat,
    _p_ts,
    _paper_cfg,
    _PaperBroker,
    _PaperPlanStrategy,
    _x_cfg,
    _x_engine,
    _x_sig,
    _XMT5Broker,
)

import AlgoTradeKit.simulate._engine as engine_module
import AlgoTradeKit.trader._run_live as run_live_module
from AlgoTradeKit.broker import TradingCosts
from AlgoTradeKit.simulate import (
    CLOSE_REASON_EOD,
    CLOSE_REASON_FC,
    CLOSE_REASON_RF,
    CLOSE_REASON_SL,
    CLOSE_REASON_TP,
    CLOSE_REASON_TP_PARTIAL,
    RULES_CLASSIC,
    RULES_METATRADER,
    LiveSimulation,
    Simulate,
    SimulateConfig,
    SimulationStepper,
    run_multi,
)
from AlgoTradeKit.simulate import _position_math as pm
from AlgoTradeKit.strategy import Signal
from AlgoTradeKit.strategy._types import ExitSignal
from AlgoTradeKit.trader import TraderConfig, run_live

_MIN = 60_000
_HOUR = 3_600_000
_T0 = 1_793_714_340_000  # 2026-11-03 13:59 (broker time)

# XAUUSD 1m, 2026-11-03 13:59–14:15: (minute, open, high, low, close)
_NOV3 = [
    ("13:59", 3905.38, 3906.62, 3905.14, 3905.84),
    ("14:00", 3905.86, 3906.86, 3904.00, 3904.57),
    ("14:01", 3904.59, 3905.37, 3903.88, 3904.48),
    ("14:02", 3904.77, 3905.12, 3903.52, 3904.70),
    ("14:03", 3904.40, 3904.86, 3903.18, 3903.26),
    ("14:04", 3903.27, 3903.65, 3902.17, 3902.17),
    ("14:05", 3902.07, 3902.51, 3900.43, 3901.42),
    ("14:06", 3901.45, 3901.63, 3898.97, 3899.02),
    ("14:07", 3899.01, 3900.63, 3899.01, 3900.63),
    ("14:08", 3900.65, 3902.28, 3900.29, 3901.37),
    ("14:09", 3901.66, 3901.70, 3900.82, 3901.35),
    ("14:10", 3901.31, 3901.76, 3900.78, 3900.98),
    ("14:11", 3901.00, 3902.10, 3900.60, 3901.89),
    ("14:12", 3902.17, 3903.13, 3901.39, 3902.64),
    ("14:13", 3902.62, 3904.92, 3902.20, 3904.92),
    ("14:14", 3904.80, 3906.69, 3903.75, 3905.31),
    ("14:15", 3905.14, 3908.56, 3904.25, 3906.44),
]


def _nov3_candles() -> list[dict]:
    return [
        {"timestamp": _T0 + i * _MIN, "open": o, "high": h, "low": low, "close": c}
        for i, (_, o, h, low, c) in enumerate(_NOV3)
    ]


def _at(minute: str) -> int:
    """The opening time of the 3 November candle stamped *minute*."""
    return _T0 + [m for m, *_ in _NOV3].index(minute) * _MIN


def _xau_cfg(**kw) -> SimulateConfig:
    """XAUUSD at a MetaTrader broker: 0.10 lots on the lot table ($10 a dollar),
    spread 0.30, no commission."""
    base = dict(
        initial_balance=10_000,
        symbol="XAUUSD",
        exchange_type="metatrader",
        spread=0.30,
        commission_type="per_lot",
        commission=0.0,
        position_sizing="fixed_lot",
        fixed_lot=0.10,
        primary_timeframe="1m",
    )
    base.update(kw)
    return SimulateConfig(**base)


def _bars(*ohlc: tuple, start: int = _T0, step: int = _HOUR) -> list[dict]:
    """Candles from ``(open, high, low, close)`` tuples, one *step* apart."""
    return [
        {"timestamp": start + i * step, "open": o, "high": h, "low": low, "close": c}
        for i, (o, h, low, c) in enumerate(ohlc)
    ]


def _run(config, candles, signals_at_first, exits=None, finalize=True):
    """Step *candles*; the signals go with the first one, ``exits`` maps a candle
    index to its exit signals.  Returns the stepper."""
    stepper = SimulationStepper(config)
    for i, candle in enumerate(candles):
        stepper.step(candle, signals_at_first if i == 0 else (), (exits or {}).get(i, ()))
    if finalize:
        stepper.finalize()
    return stepper


def _sig(direction, entry, sl, tp=None, ts=_T0, index=0, tf="1h") -> Signal:
    return Signal(direction, entry, sl, tp, ts, index, tf)


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


class TestRulesSetting:
    def test_metatrader_by_default_and_both_exported(self):
        assert RULES_METATRADER == "metatrader" and RULES_CLASSIC == "classic"
        assert SimulateConfig().rules == RULES_METATRADER
        import AlgoTradeKit.simulate as simulate_pkg

        assert {"RULES_METATRADER", "RULES_CLASSIC"} <= set(simulate_pkg.__all__)

    def test_anything_else_is_refused(self):
        with pytest.raises(ValueError) as raised:
            SimulateConfig(rules="mt5")
        assert str(raised.value) == (
            "SimulateConfig.rules must be 'metatrader' or 'classic', got 'mt5'."
        )

    def test_the_id_says_classic_and_only_then(self):
        mt = SimulateConfig(symbol="xauusd", leverage=10)
        classic = SimulateConfig(symbol="xauusd", leverage=10, rules="classic")
        assert mt.config_id == "XAUUSD_risk1.0pct_lev10x_tp_signal"  # 1.3.0's id
        assert classic.config_id == "XAUUSD_risk1.0pct_lev10x_tp_signal_classic"

    @pytest.mark.parametrize("name", ["contract_size", "volume_min", "volume_step"])
    @pytest.mark.parametrize("value", [0, -1.0, float("nan"), "100", True])
    def test_the_venue_numbers_are_positive_numbers(self, name, value):
        with pytest.raises(ValueError, match=f"SimulateConfig.{name} must be a number > 0"):
            SimulateConfig(**{name: value})

    def test_the_venue_numbers_default_to_none_and_become_floats(self):
        cfg = SimulateConfig()
        assert (cfg.contract_size, cfg.volume_min, cfg.volume_step) == (None, None, None)
        cfg = SimulateConfig(contract_size=100, volume_min=1, volume_step=1)
        assert (cfg.contract_size, cfg.volume_min, cfg.volume_step) == (100.0, 1.0, 1.0)

    def test_trader_config_mirrors_them(self):
        cfg = TraderConfig(
            symbol="XAUUSD",
            min_candles=5,
            rules="classic",
            contract_size=100,
            volume_min=0.01,
            volume_step=0.01,
        )
        sim = cfg.to_simulate_config(
            _PaperBroker([]), initial_balance=5_000, primary_timeframe="1m"
        )
        assert sim.rules == "classic"
        assert (sim.contract_size, sim.volume_min, sim.volume_step) == (100.0, 0.01, 0.01)
        assert TraderConfig(symbol="XAUUSD", min_candles=5).rules == RULES_METATRADER

    def test_trader_config_refuses_with_its_own_name(self):
        with pytest.raises(ValueError) as raised:
            TraderConfig(symbol="XAUUSD", min_candles=5, rules="mt5")
        assert str(raised.value) == (
            "TraderConfig.rules must be 'metatrader' or 'classic', got 'mt5'."
        )
        with pytest.raises(ValueError, match="TraderConfig.volume_step must be a number > 0"):
            TraderConfig(symbol="XAUUSD", min_candles=5, volume_step=0)


# ---------------------------------------------------------------------------
# Q3.1: a sell's stop and target are reached by the ask
# ---------------------------------------------------------------------------


class TestTheSellOfThirdNovember:
    """Sold 0.10 at the bid 3905.86 (the 14:00 open), stop 3908.00, target 3899.00,
    spread 0.30.  The bid's low was 3898.97 at 14:06, never 3898.70 before the bid's
    high of 3908.56 at 14:15 (the ask 3908.86)."""

    def _trade(self, rules):
        stepper = _run(
            _xau_cfg(rules=rules),
            _nov3_candles(),
            [_sig("short", 3905.86, 3908.00, 3899.00, tf="1m")],
        )
        (trade,) = stepper.closed_trades
        return trade

    def test_metatrader_stops_it_at_1415(self):
        trade = self._trade("metatrader")
        assert trade.entry_price == 3905.86  # the bid it sold at
        assert trade.close_reason == CLOSE_REASON_SL
        assert trade.exit_price == 3908.00
        assert trade.close_time == _at("14:15")
        assert trade.net_pnl == pytest.approx(-21.40)

    def test_classic_reaches_the_target_at_1406(self):
        trade = self._trade("classic")
        assert trade.entry_price == pytest.approx(3905.56)  # the bid − the spread
        assert trade.close_reason == CLOSE_REASON_TP
        assert trade.exit_price == 3899.00
        assert trade.close_time == _at("14:06")
        assert trade.net_pnl == pytest.approx(65.60)

    def test_the_same_with_the_venues_contract(self):
        stepper = _run(
            _xau_cfg(contract_size=100, volume_min=0.01, volume_step=0.01, leverage=100),
            _nov3_candles(),
            [_sig("short", 3905.86, 3908.00, 3899.00, tf="1m")],
        )
        (trade,) = stepper.closed_trades
        assert trade.size == pytest.approx(0.10)
        assert trade.net_pnl == pytest.approx(-21.40)


# ---------------------------------------------------------------------------
# The candle's path
# ---------------------------------------------------------------------------


class TestThePath:
    def test_a_down_candle_reaches_a_buys_target_first(self):
        """XAUUSD 15m, 28 August 17:00: a buy filled at 4601.28 (stop 4587.35, target
        4628.24) meets a candle that reaches both and closes down."""
        candles = _bars((4600.90, 4601.50, 4600.60, 4600.98), (4604.68, 4631.40, 4543.75, 4546.33))
        sig = _sig("long", 4600.98, 4587.35, 4628.24)
        mt = _run(_xau_cfg(), candles, [sig]).closed_trades
        classic = _run(_xau_cfg(rules="classic"), candles, [sig]).closed_trades
        assert [(t.close_reason, t.exit_price) for t in mt] == [(CLOSE_REASON_TP, 4628.24)]
        assert mt[0].net_pnl == pytest.approx(269.60)
        assert [(t.close_reason, t.exit_price) for t in classic] == [(CLOSE_REASON_SL, 4587.35)]
        assert classic[0].net_pnl == pytest.approx(-139.30)

    def test_an_up_candle_reaches_a_buys_stop_first(self):
        candles = _bars((100.0, 100.2, 99.8, 100.0), (100.5, 106.0, 94.0, 105.0))
        sig = _sig("long", 100.0, 95.0, 105.5)
        cfg = dict(
            exchange_type="exchange",
            spread=0.0,
            commission=0.0,
            position_sizing="fixed_lot",
            fixed_lot=1.0,
        )
        (mt,) = _run(SimulateConfig(**cfg), candles, [sig]).closed_trades
        (classic,) = _run(SimulateConfig(**cfg, rules="classic"), candles, [sig]).closed_trades
        assert (mt.close_reason, mt.exit_price) == (CLOSE_REASON_SL, 95.0)
        assert (classic.close_reason, classic.exit_price) == (CLOSE_REASON_TP, 105.5)

    @pytest.mark.parametrize(
        ("before", "reason"),
        [
            ((99.0, 100.2, 98.8, 100.0), CLOSE_REASON_TP),  # after a rise: high first
            ((101.0, 101.2, 99.8, 100.0), CLOSE_REASON_SL),  # after a fall: low first
        ],
    )
    def test_a_doji_goes_the_other_way_from_the_candle_before(self, before, reason):
        candles = _bars(before, (100.0, 106.0, 94.0, 100.0))
        sig = _sig("long", 100.0, 95.0, 105.0)
        cfg = SimulateConfig(spread=0.0, commission=0.0, position_sizing="fixed_lot", fixed_lot=1.0)
        (trade,) = _run(cfg, candles, [sig]).closed_trades
        assert trade.close_reason == reason

    def test_a_first_doji_counts_as_rising(self):
        cfg = SimulateConfig(
            spread=0.0, commission=0.0, position_sizing="fixed_lot", fixed_lot=1.0, tp_mode="signal"
        )
        stepper = SimulationStepper(cfg)
        stepper.step(_bars((100.0, 100.0, 100.0, 100.0))[0], [_sig("long", 100.0, 95.0, 105.0)])
        stepper.step(_bars((100.0, 106.0, 94.0, 100.0), start=_T0 + _HOUR)[0])
        # the candle before the doji was itself a doji, and the first: rising, so
        # this one falls — the high first
        assert [t.close_reason for t in stepper.closed_trades] == [CLOSE_REASON_TP]

    def test_a_gap_fills_at_the_open(self):
        candles = _bars((100.0, 100.2, 99.8, 100.0), (93.0, 93.5, 92.0, 93.2))
        cfg = SimulateConfig(spread=0.0, commission=0.0, position_sizing="fixed_lot", fixed_lot=1.0)
        (trade,) = _run(cfg, candles, [_sig("long", 100.0, 95.0, 105.0)]).closed_trades
        assert (trade.close_reason, trade.exit_price) == (CLOSE_REASON_SL, 93.0)
        candles = _bars((100.0, 100.2, 99.8, 100.0), (107.0, 108.0, 106.5, 107.5))
        (trade,) = _run(cfg, candles, [_sig("long", 100.0, 95.0, 105.0)]).closed_trades
        assert (trade.close_reason, trade.exit_price) == (CLOSE_REASON_TP, 107.0)


class TestBreakEvenAndTrailingInsideACandle:
    def _cfg(self, **kw):
        base = dict(
            spread=0.0,
            commission=0.0,
            position_sizing="fixed_lot",
            fixed_lot=1.0,
            tp_mode="none",
            risk_free_enabled=True,
            risk_free_at_rr=1.0,
        )
        base.update(kw)
        return SimulateConfig(**base)

    def test_reached_at_the_high_of_a_down_candle_then_stopped_on_the_way_down(self):
        candles = _bars((100.0, 100.2, 99.8, 100.0), (102.0, 106.0, 99.0, 101.0))
        stepper = _run(self._cfg(), candles, [_sig("long", 100.0, 95.0)], finalize=False)
        (trade,) = stepper.closed_trades
        assert (trade.close_reason, trade.exit_price) == (CLOSE_REASON_RF, 100.0)
        assert trade.close_time == _T0 + _HOUR
        assert trade.net_pnl == pytest.approx(0.0)

    def test_on_an_up_candle_the_low_came_first(self):
        candles = _bars((100.0, 100.2, 99.8, 100.0), (101.0, 106.0, 99.0, 102.0))
        stepper = _run(self._cfg(), candles, [_sig("long", 100.0, 95.0)], finalize=False)
        assert stepper.closed_trades == []
        (pos,) = stepper.open_positions
        assert pos.stop_loss == 100.0 and pos.risk_free_triggered
        # classic moves the stop at the high first, then stops at the low
        classic = _run(
            self._cfg(rules="classic"), candles, [_sig("long", 100.0, 95.0)], finalize=False
        )
        assert [t.close_reason for t in classic.closed_trades] == [CLOSE_REASON_RF]

    def test_a_sells_break_even_is_measured_at_the_ask(self):
        # sold at the bid 100.0, stop 105.0 (5.00 away), spread 0.5: 1R needs the ask
        # at 95.0, the bid at 94.5
        cfg = self._cfg(spread=0.5)
        near = _bars((100.0, 100.2, 99.8, 100.0), (99.0, 99.5, 94.6, 95.0))
        stepper = _run(cfg, near, [_sig("short", 100.0, 105.0)], finalize=False)
        assert stepper.open_positions[0].stop_loss == 105.0
        far = _bars((100.0, 100.2, 99.8, 100.0), (99.0, 99.5, 94.5, 95.0))
        stepper = _run(cfg, far, [_sig("short", 100.0, 105.0)], finalize=False)
        assert stepper.open_positions[0].stop_loss == 100.0

    def test_trailing_keeps_one_record_per_candle(self):
        cfg = self._cfg(risk_free_enabled=False, sl_mode="trailing", trailing_sl_percent=1.0)
        # a gap up: the open trails the stop, the high trails it again
        candles = _bars((100.0, 100.2, 99.8, 100.0), (102.0, 104.0, 101.9, 103.0))
        stepper = _run(cfg, candles, [_sig("long", 100.0, 95.0)], finalize=False)
        (pos,) = stepper.open_positions
        assert [h["sl"] for h in pos.sl_history] == [95.0, pytest.approx(104.0 * 0.99)]
        assert pos.peak_price == 104.0

    def test_a_trail_from_the_open_can_stop_at_the_low(self):
        cfg = self._cfg(risk_free_enabled=False, sl_mode="trailing", trailing_sl_percent=1.0)
        # gap to 110 trails the stop to 108.9; the up candle's low 108.5 comes next
        candles = _bars((100.0, 100.2, 99.8, 100.0), (110.0, 112.0, 108.5, 111.0))
        stepper = _run(cfg, candles, [_sig("long", 100.0, 95.0)], finalize=False)
        (trade,) = stepper.closed_trades
        assert trade.close_reason == CLOSE_REASON_SL
        assert trade.exit_price == pytest.approx(108.9)
        assert trade.peak_price == 110.0


class TestLevelsInsideACandle:
    def test_a_level_then_the_stop_at_entry_in_the_same_candle(self):
        cfg = SimulateConfig(
            spread=0.0,
            commission=0.0,
            position_sizing="fixed_lot",
            fixed_lot=2.0,
            tp_mode="multi_rr",
            tp_levels=[1.0, 2.0],
            tp_level_close_fractions=[0.5, 0.5],
        )
        candles = _bars((100.0, 100.2, 99.8, 100.0), (101.0, 106.0, 99.0, 100.5))
        stepper = _run(cfg, candles, [_sig("long", 100.0, 95.0)], finalize=False)
        assert [(t.close_reason, t.exit_price, t.size) for t in stepper.closed_trades] == [
            (CLOSE_REASON_TP_PARTIAL, 105.0, 1.0),
            (CLOSE_REASON_RF, 100.0, 1.0),
        ]
        assert {t.trade_id for t in stepper.closed_trades} == {0}
        assert stepper.open_positions == []
        # classic takes the level and stops checking until the next candle
        classic = _run(
            SimulateConfig(**{**cfg.__dict__, "config_id": "", "rules": "classic"}),
            candles,
            [_sig("long", 100.0, 95.0)],
            finalize=False,
        )
        assert [t.close_reason for t in classic.closed_trades] == [CLOSE_REASON_TP_PARTIAL]

    def test_a_gap_through_two_levels_fills_both_at_the_open(self):
        cfg = SimulateConfig(
            spread=0.0,
            commission=0.0,
            position_sizing="fixed_lot",
            fixed_lot=2.0,
            tp_mode="multi_rr",
            tp_levels=[1.0, 2.0],
            tp_level_close_fractions=[0.5, 0.5],
        )
        candles = _bars((100.0, 100.2, 99.8, 100.0), (111.0, 112.0, 110.5, 111.5))
        stepper = _run(cfg, candles, [_sig("long", 100.0, 95.0)], finalize=False)
        assert [(t.close_reason, t.exit_price) for t in stepper.closed_trades] == [
            (CLOSE_REASON_TP_PARTIAL, 111.0),
            (CLOSE_REASON_TP, 111.0),
        ]


# ---------------------------------------------------------------------------
# A sell closes at the ask everywhere
# ---------------------------------------------------------------------------


class TestSellsCloseAtTheAsk:
    def _cfg(self, **kw):
        base = dict(
            spread=0.5,
            commission=0.0,
            position_sizing="fixed_lot",
            fixed_lot=1.0,
            tp_mode="none",
            force_close_on_exit_signal=True,
        )
        base.update(kw)
        return SimulateConfig(**base)

    def test_a_force_close_and_the_end_of_data(self):
        candles = _bars(
            (100.0, 100.2, 99.8, 100.0), (99.0, 99.5, 98.0, 98.5), (98.5, 99.0, 97.5, 98.0)
        )
        exits = {
            1: [ExitSignal(reason="flip", exit_price=None, timestamp=_T0 + _HOUR, candle_index=1)]
        }
        sells = [_sig("short", 100.0, 110.0), _sig("short", 100.0, 110.0)]
        cfg = self._cfg(max_positions=2, max_short_positions=2)
        fc, _ = _run(cfg, candles, sells, exits=exits).closed_trades
        assert (fc.close_reason, fc.exit_price) == (CLOSE_REASON_FC, 99.0)  # 98.5 + 0.5
        stepper = _run(
            self._cfg(force_close_on_exit_signal=False), candles, [_sig("short", 100.0, 110.0)]
        )
        (eod,) = stepper.closed_trades
        assert (eod.close_reason, eod.exit_price) == (CLOSE_REASON_EOD, 98.5)  # 98.0 + 0.5
        classic = _run(
            self._cfg(force_close_on_exit_signal=False, rules="classic"),
            candles,
            [_sig("short", 100.0, 110.0)],
        ).closed_trades
        assert (classic[0].entry_price, classic[0].exit_price) == (99.5, 98.0)

    def test_the_equity_values_an_open_sell_at_the_ask(self):
        candles = _bars((100.0, 100.2, 99.8, 100.0), (99.0, 99.5, 98.0, 98.5))
        stepper = _run(self._cfg(), candles, [_sig("short", 100.0, 110.0)], finalize=False)
        assert stepper.balance_history[-1]["equity"] == pytest.approx(10_000 + 1.0)
        classic = _run(
            self._cfg(rules="classic"), candles, [_sig("short", 100.0, 110.0)], finalize=False
        )
        assert classic.balance_history[-1]["equity"] == pytest.approx(10_000 + 1.0)

    def test_a_ticks_own_ask(self):
        """A tick is a candle whose four prices are equal; its ``ask`` sets that step's
        spread (config 0.30, the ticks 0.50)."""

        def tick(i, bid, ask):
            return {
                "timestamp": _T0 + i * 1_000,
                "open": bid,
                "high": bid,
                "low": bid,
                "close": bid,
                "ask": ask,
            }

        cfg = self._cfg(
            spread=0.30,
            max_positions=2,
            max_short_positions=2,
            max_long_positions=2,
            force_close_on_exit_signal=False,
        )
        stepper = SimulationStepper(cfg)
        stepper.step(
            tick(0, 100.00, 100.50), [_sig("long", 100.00, 99.00), _sig("short", 100.00, 100.40)]
        )
        buy, sell = stepper.open_positions
        assert buy.entry_price == 100.50 and sell.entry_price == 100.00
        stepper.step(tick(1, 99.95, 100.45))  # the ask passes the sell's stop
        (stopped,) = stepper.closed_trades
        assert (stopped.direction, stopped.exit_price) == ("short", 100.45)
        # without its own ask the same tick's ask is 100.25: nothing happens
        other = SimulationStepper(cfg)
        other.step(tick(0, 100.00, 100.50), [_sig("short", 100.00, 100.40)])
        other.step({k: v for k, v in tick(1, 99.95, 100.45).items() if k != "ask"})
        assert other.closed_trades == []
        # classic ignores a candle's ask
        classic = SimulationStepper(self._cfg(spread=0.30, rules="classic"))
        classic.step(tick(0, 100.00, 100.50), [_sig("long", 100.00, 99.00)])
        assert classic.open_positions[0].entry_price == 100.30


# ---------------------------------------------------------------------------
# The venue's contract
# ---------------------------------------------------------------------------


class TestTheVenuesContract:
    def _cfg(self, **kw):
        base = dict(
            initial_balance=10_000,
            symbol="XAUUSD",
            exchange_type="metatrader",
            spread=0.30,
            commission_type="per_lot",
            commission=0.0,
            leverage=100,
            contract_size=100,
            volume_min=0.01,
            volume_step=0.01,
            position_sizing="fixed_amount",
            fixed_amount=40.0,
        )
        base.update(kw)
        return SimulateConfig(**base)

    def test_forty_dollars_at_a_two_dollar_stop_is_020_lots(self):
        # a buy at the ask 3899.31 (bid 3899.01), stop 3897.31
        sig = _sig("long", 3899.01, 3897.31)
        params = pm.compute_position_params(sig, self._cfg(), 10_000.0)
        margin, size, per_unit, risk, commission, _, _, fill = params
        assert fill == pytest.approx(3899.31)
        assert size == pytest.approx(0.20)
        assert per_unit == pytest.approx(20.0)  # 0.20 lots × 100
        assert risk == pytest.approx(40.0)
        assert margin == pytest.approx(0.20 * 100 * 3899.31 / 100)
        assert commission == 0.0

    def test_a_size_under_the_minimum_opens_nothing(self):
        sig = _sig("long", 3899.01, 3897.31)
        assert pm.compute_position_params(sig, self._cfg(fixed_amount=0.80), 10_000.0) is None
        stepper = _run(
            self._cfg(fixed_amount=0.80),
            _bars((3899.0, 3899.5, 3898.5, 3899.01)),
            [sig],
            finalize=False,
        )
        assert stepper.open_positions == [] and stepper.closed_trades == []

    def test_sizes_round_down_to_the_step(self):
        sig = _sig("long", 3899.01, 3897.31)  # $59 / (2.00 × 100) = 0.295 → 0.29
        params = pm.compute_position_params(sig, self._cfg(fixed_amount=59.0), 10_000.0)
        assert params[1] == pytest.approx(0.29)
        assert params[3] == pytest.approx(0.29 * 100 * 2.00)  # what 0.29 lots risk: −1R
        fixed = self._cfg(position_sizing="fixed_lot", fixed_lot=0.257)
        assert pm.compute_position_params(sig, fixed, 10_000.0)[1] == pytest.approx(0.25)

    def test_profit_is_the_move_times_the_contract_and_the_lots(self):
        candles = _bars((3899.0, 3899.5, 3898.5, 3899.01), (3899.2, 3903.5, 3899.0, 3903.0))
        sig = _sig("long", 3899.01, 3897.31, 3903.31)
        for rules in (RULES_METATRADER, RULES_CLASSIC):
            (trade,) = _run(self._cfg(rules=rules), candles, [sig]).closed_trades
            assert trade.size == pytest.approx(0.20)
            assert trade.net_pnl == pytest.approx((3903.31 - 3899.31) * 100 * 0.20)
            assert trade.pnl_r == pytest.approx(2.0)

    def test_the_margin_must_fit_the_wallet(self):
        sig = _sig("long", 3899.01, 3897.31)
        # 0.20 lots of 100 oz at 3899.31 with leverage 1: $77,986.20 of margin
        assert pm.compute_position_params(sig, self._cfg(leverage=1), 10_000.0) is None

    def test_without_the_contract_the_lot_table_as_before(self):
        sig = _sig("long", 3899.01, 3897.31)
        table = self._cfg(contract_size=None, volume_min=None, volume_step=None)
        margin, size, per_unit, risk, *_ = pm.compute_position_params(sig, table, 10_000.0)
        assert risk == 40.0 and margin == 40.0  # the simplified margin
        assert per_unit == pytest.approx(20.0)

    def test_an_exchange_ignores_them(self):
        sig = _sig("long", 100.0, 98.0)
        cfg = dict(
            spread=0.0,
            commission=0.0,
            leverage=10,
            position_sizing="fixed_amount",
            fixed_amount=40.0,
        )
        plain = pm.compute_position_params(sig, SimulateConfig(**cfg), 10_000.0)
        venue = pm.compute_position_params(
            sig, SimulateConfig(**cfg, contract_size=100, volume_min=1, volume_step=1), 10_000.0
        )
        assert venue == plain


# ---------------------------------------------------------------------------
# A program that replaces _engine.check_close
# ---------------------------------------------------------------------------


class TestReplacedCheckClose:
    def test_it_still_gets_bid_candles_and_the_library_walks(self, monkeypatch):
        seen = []
        library = pm.check_close

        def hook(pos, o, h, l, c, config, ts):  # noqa: E741 — the user's own names
            seen.append((pos.direction, o, h, l, c))
            return library(pos, o, h, l, c, config, ts)

        monkeypatch.setattr(engine_module, "check_close", hook)
        stepper = _run(
            _xau_cfg(), _nov3_candles(), [_sig("short", 3905.86, 3908.00, 3899.00, tf="1m")]
        )
        assert seen[0] == ("short", 3905.86, 3906.86, 3904.00, 3904.57)  # the bids
        (trade,) = stepper.closed_trades
        assert (trade.close_reason, trade.close_time) == (CLOSE_REASON_SL, _at("14:15"))

    def test_the_walk_reads_the_candle_the_stepper_set(self):
        """A down doji after a rise, handed on by a hook: the high first."""
        cfg = SimulateConfig(spread=0.0, commission=0.0, position_sizing="fixed_lot", fixed_lot=1.0)
        stepper = SimulationStepper(cfg)
        stepper.step(_bars((99.0, 100.2, 98.8, 100.0))[0], [_sig("long", 100.0, 95.0, 105.0)])
        (pos,) = stepper.open_positions
        pos.bar_rising, pos.bar_spread = False, 0.0
        events = pm.check_close(pos, 100.0, 106.0, 94.0, 100.0, cfg, _T0 + _HOUR)
        assert [e[1] for e in events] == [CLOSE_REASON_TP]


# ---------------------------------------------------------------------------
# run_multi, LiveSimulation and run_live's paper chart, under both rules
# ---------------------------------------------------------------------------


def _mixed_case(rules):
    df = _random_walk_df(240, seed=5)
    sigs = [_walk_signal(df, i, "long" if i % 2 else "short", 0.01, 0.02) for i in range(8, 230, 9)]
    cfg = SimulateConfig(
        symbol="btcusdt",
        spread=0.4,
        commission=0.0,
        rules=rules,
        tp_mode="signal",
        show_chart=False,
        report_mode="none",
    )
    return df, sigs, cfg


class TestTheRunnersFollowTheRules:
    @pytest.mark.parametrize("rules", [RULES_METATRADER, RULES_CLASSIC])
    def test_run_multi_equals_simulate(self, rules):
        df, sigs, cfg = _mixed_case(rules)
        single = Simulate(cfg).run(_make_result(sigs, df))
        multi = run_multi([(_TableStrategy(sigs), {"1h": df}, cfg)])
        assert len(single.closed_trades) > 5
        assert repr([asdict(t) for t in multi.closed_trades]) == repr(
            [asdict(t) for t in single.closed_trades]
        )
        assert repr(multi.balance_history) == repr(single.balance_history)

    def test_the_rules_change_the_result(self):
        df, sigs, mt_cfg = _mixed_case(RULES_METATRADER)
        classic_cfg = _mixed_case(RULES_CLASSIC)[2]
        mt = Simulate(mt_cfg).run(_make_result(sigs, df))
        classic = Simulate(classic_cfg).run(_make_result(sigs, df))
        assert _report_blob(mt) != _report_blob(classic)

    @pytest.mark.parametrize("rules", [RULES_METATRADER, RULES_CLASSIC])
    def test_step_equals_batch(self, rules):
        df, sigs, cfg = _mixed_case(rules)
        result = _make_result(sigs, df)
        _, stepped = _drive_stepper(result, cfg)
        assert _report_blob(stepped) == _report_blob(Simulate(cfg).run(result))

    @pytest.mark.parametrize("rules", [RULES_METATRADER, RULES_CLASSIC])
    def test_live_simulation_equals_the_batch(self, rules):
        df, sigs, cfg = _mixed_case(rules)
        rows = [
            {
                "timestamp": int(r.timestamp),
                "open": float(r.open),
                "high": float(r.high),
                "low": float(r.low),
                "close": float(r.close),
                "volume": float(r.volume),
            }
            for r in df.itertuples(index=False)
        ]

        class _Feed:
            def __init__(self):
                self.on_candle = None

            def fetch_last_candles(self, symbol, timeframe, count):
                return [dict(r) for r in rows[:120][-count:]]

            def stream_candles(self, symbol, timeframe, on_candle, *, closed_only=True):
                self.on_candle = on_candle
                return type("S", (), {"alive": True, "stop": lambda self, timeout=5.0: None})()

        by_ts = {}
        for s in sigs:
            by_ts.setdefault(s.timestamp, []).append(s)

        class _ByTime(_TableStrategy):
            def generate_signals(self, candle_index, data):
                ts = int(data["1h"].iloc[candle_index]["timestamp"])
                return [
                    Signal(
                        s.direction,
                        s.entry_price,
                        s.stop_loss,
                        s.take_profit,
                        ts,
                        candle_index,
                        "1h",
                    )
                    for s in by_ts.get(ts, [])
                ]

        feed = _Feed()
        live = LiveSimulation(feed, _ByTime([]), cfg, display_candles=120)
        live.seed()
        live.start()
        for row in rows[120:]:
            feed.on_candle({**row, "closed": True})
        live.stop()
        live.stepper.finalize()
        batch = Simulate(cfg).run(_make_result(sigs, df))
        assert len(batch.closed_trades) > 5
        assert [
            (t.open_time, t.close_time, t.entry_price, t.exit_price, t.close_reason)
            for t in live.stepper.closed_trades
        ] == [
            (t.open_time, t.close_time, t.entry_price, t.exit_price, t.close_reason)
            for t in batch.closed_trades
        ]


class TestRunLivesPaperChart:
    @pytest.fixture(autouse=True)
    def _no_keep_alive(self, monkeypatch):
        import AlgoTradeKit.simulate._live as live_mod

        monkeypatch.setattr(live_mod, "_register_keep_alive", lambda: None)

    @pytest.mark.parametrize(
        ("rules", "entry", "exit_price", "net"),
        [
            (RULES_METATRADER, 100.0, 95.0, 5.0),  # sold at the bid, out at the ask
            (RULES_CLASSIC, 99.5, 95.0, 4.5),  # sold at bid − spread, out at the bid
        ],
    )
    def test_a_sells_box_and_report(self, monkeypatch, rules, entry, exit_price, net):
        made = []
        real = run_live_module.LiveSimulation

        def recording(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        monkeypatch.setattr(run_live_module, "LiveSimulation", recording)
        seed = _p_flat(10)
        # sold at 100.0 (the bid), target 95.0: the ask reaches it when the bid is 94.5
        live_rows = [
            _p_candle(10, 100.0, 100.5, 99.5, 100.0),
            _p_candle(11, 99.0, 99.2, 94.7, 95.0),
            _p_candle(12, 95.0, 95.1, 94.4, 94.8),
        ]
        plan = {_p_ts(10): [{"direction": "short", "entry": 100.0, "sl": 110.0, "tp": 95.0}]}
        broker = _PaperBroker(
            seed,
            live_rows=live_rows,
            costs=TradingCosts(commission_type="percentage", commission=0.0, spread=0.5),
        )
        cfg = _paper_cfg(
            display=True,
            display_candles=6,
            display_open_browser=False,
            rules=rules,
            position_sizing="fixed_lot",
            fixed_lot=1.0,
        )
        report = run_live(strategy=_PaperPlanStrategy(plan), broker=broker, config=cfg)
        (trade,) = report.closed_trades
        assert (trade.entry_price, trade.exit_price) == (entry, exit_price)
        assert trade.close_time == _p_ts(12 if rules == RULES_METATRADER else 11)
        assert trade.net_pnl == pytest.approx(net)
        (sim,) = made
        boxes = [d for d in sim.chart._drawings if type(d).__name__ == "PositionBox"]
        assert [round(b.entry_price, 6) for b in boxes] == [entry]


# ---------------------------------------------------------------------------
# The live trader shares the rules
# ---------------------------------------------------------------------------


class TestTheLiveTrader:
    def test_a_sell_is_sized_from_the_bid(self):
        sell = _x_sig(entry=100.0, sl=105.0, direction="short")
        engine, _, _ = _x_engine(config=_x_cfg(spread=0.5))
        trade = engine.open_position(sell)
        assert trade.reference_price == 100.0  # the bid it sells at
        assert trade.pos.risk_amount == pytest.approx(100.0)  # 1 % of 10,000 at 5.00
        assert trade.pos.pnl_per_price_unit == pytest.approx(20.0)
        engine, _, _ = _x_engine(config=_x_cfg(spread=0.5, rules="classic"))
        trade = engine.open_position(sell)
        assert trade.reference_price == 99.5  # 1.3.0: the bid − the spread
        assert trade.pos.pnl_per_price_unit == pytest.approx(100.0 / 5.5)

    def test_a_sells_break_even_at_the_ask(self):
        cfg = _x_cfg(spread=0.5, risk_free_enabled=True, risk_free_at_rr=1.0)
        engine, _, _ = _x_engine(config=cfg)
        trade = engine.open_position(_x_sig(entry=100.0, sl=105.0, direction="short"))
        engine.update_stops(
            {"timestamp": _T0 + _HOUR, "open": 99.0, "high": 99.5, "low": 94.6, "close": 95.0}
        )
        assert trade.pos.stop_loss == 105.0  # the ask got to 95.1 only
        engine.update_stops(
            {"timestamp": _T0 + 2 * _HOUR, "open": 95.0, "high": 95.5, "low": 94.5, "close": 95.0}
        )
        assert trade.pos.stop_loss == 100.0  # the ask at 95.0: 1R

    def test_a_sells_trail_matches_the_simulator(self):
        cfg = _x_cfg(spread=0.5, sl_mode="trailing", trailing_sl_percent=1.0)
        engine, _, _ = _x_engine(config=cfg)
        sig = _x_sig(entry=100.0, sl=105.0, direction="short")
        trade = engine.open_position(sig)
        candles = [
            {"timestamp": sig.timestamp, "open": 100.2, "high": 100.4, "low": 99.9, "close": 100.0}
        ]
        candles += [
            {
                "timestamp": sig.timestamp + k * _HOUR,
                "open": 100.0 - k,
                "high": 100.05 - k,
                "low": 99.6 - k,
                "close": 99.7 - k,
            }
            for k in range(1, 6)
        ]
        for candle in candles[1:]:
            engine.update_stops(candle)
        stepper = SimulationStepper(engine.sim_config)
        stepper.step(candles[0], [sig])
        for candle in candles[1:]:
            stepper.step(candle)
        (pos,) = stepper.open_positions
        assert trade.pos.sl_history == pos.sl_history
        assert trade.pos.peak_price == pos.peak_price == pytest.approx(99.6 - 5 + 0.5)

    def test_a_ladders_slices_match_the_simulator(self):
        """The ladder of tests/test_trader.py's parity test, under MetaTrader's
        rules: every slice equal, but the last one's peak and excursion — the
        simulator's walk ends at the fill, the live engine has seen the candle."""
        engine, _, _ = _x_engine(config=_l_cfg())
        sig = _x_sig()  # long 100 / SL 95, levels 105 / 110 / 115
        x0 = sig.timestamp
        candles = [
            {"timestamp": x0, "open": 99.5, "high": 100.5, "low": 99.0, "close": 100.0},
            {"timestamp": x0 + _HOUR, "open": 101.0, "high": 105.5, "low": 100.8, "close": 104.0},
            {
                "timestamp": x0 + 2 * _HOUR,
                "open": 106.0,
                "high": 110.5,
                "low": 105.8,
                "close": 109.0,
            },
            {
                "timestamp": x0 + 3 * _HOUR,
                "open": 111.0,
                "high": 115.5,
                "low": 110.8,
                "close": 114.0,
            },
        ]
        stepper = SimulationStepper(engine.sim_config)
        stepper.step(candles[0], signals=[sig])
        for candle in candles[1:]:
            stepper.step(candle)
        trade = engine.open_position(sig)
        live = []
        for candle in candles[1:]:
            engine.update_stops(candle)
            level = trade.pos.last_rr_hit
            live.append(
                engine.record_ladder_fill(
                    trade,
                    _l_order_id(trade, level),
                    trade.pos.tp_level_prices[level],
                    0.0,
                    close_time=int(candle["timestamp"]),
                )
            )
        sim = list(stepper.closed_trades)
        assert [asdict(t) for t in live[:2]] == [asdict(t) for t in sim[:2]]
        assert sim[2].peak_price == 115.0 and live[2].peak_price == 115.5
        last_sim, last_live = asdict(sim[2]), asdict(live[2])
        for key in ("peak_price", "max_favourable_excursion"):
            last_sim.pop(key), last_live.pop(key)
        assert last_live == last_sim

    def test_the_venues_lots_and_margin(self):
        cfg = _x_cfg(
            symbol="XAUUSD",
            spread=0.30,
            commission_type="per_lot",
            position_sizing="fixed_amount",
            fixed_amount=40.0,
            leverage=100,
            contract_size=100,
            volume_min=0.01,
            volume_step=0.01,
        )
        engine, _, _ = _x_engine(_XMT5Broker(), config=cfg)
        trade = engine.open_position(_x_sig(entry=3899.01, sl=3897.31))
        assert trade.reference_price == pytest.approx(3899.31)
        assert trade.pos.size == pytest.approx(0.20)
        assert trade.pos.margin_amount == pytest.approx(0.20 * 100 * 3899.31 / 100)
        table = _x_cfg(
            symbol="XAUUSD",
            spread=0.30,
            commission_type="per_lot",
            position_sizing="fixed_amount",
            fixed_amount=40.0,
            leverage=100,
        )
        engine, _, _ = _x_engine(_XMT5Broker(), config=table)
        trade = engine.open_position(_x_sig(entry=3899.01, sl=3897.31))
        assert trade.pos.margin_amount == pytest.approx(40.0)  # the table's margin
