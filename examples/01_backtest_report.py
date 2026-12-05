"""
Backtest a strategy and look at the result — chart + report.

    python examples/01_backtest_report.py [path/to/1m.csv]

Opens two browser tabs: the candle chart with every trade drawn on it, and the
report page with the stats and the balance curve.

v1.1.0 note — on the report's balance chart, **click** a trade dot. The details
box pins open, so its "Open on Candle Chart" button can actually be pressed;
before 1.1.0 the box followed the pointer and closed before you reached it.
Click anywhere outside, or press Esc, to close it.

v1.4.0 note — the backtest fills and closes trades as MetaTrader does: a buy at
the ask and out at the bid, a sell at the bid and out at the ask, each candle
walked open → low → high → close (or the high first when it closed down).
``SimulateConfig(rules="classic")`` gives 1.3.0's results. The script runs the
same signals both ways and prints a line for each; the tabs show MetaTrader's.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _sample_data import one_minute_candles

from AlgoTradeKit.data import resample_ohlcv
from AlgoTradeKit.simulate import Simulate, SimulateConfig
from AlgoTradeKit.strategy import MACDCrossoverStrategy

# ── Data ──────────────────────────────────────────────────────────────
# A plain MACD crossover on 15m candles. Nothing clever — the point is to
# exercise the library, not to make money.
minutes = one_minute_candles(days=14)
candles = resample_ohlcv(minutes, "15m")
print(f"  {len(minutes)} 1m candles → {len(candles)} 15m candles")

# ── Strategy ──────────────────────────────────────────────────────────
strategy = MACDCrossoverStrategy(timeframe="15m")
result = strategy.run({"15m": candles})
print(f"  {len(result.signals)} signals")

# ── Simulation ────────────────────────────────────────────────────────
settings = dict(
    initial_balance=10_000,
    symbol="BTCUSDT",
    primary_timeframe="15m",  # must match the strategy's
    leverage=10,
    spread=2.0,  # the chart's prices are bids; the ask is 2.0 above them
    position_sizing="risk_percent",
    risk_per_trade=1.0,
    tp_mode="fixed_rr",
    tp_rr=2.0,
)

# 1.3.0's rules, for comparison: no tabs
classic = Simulate(SimulateConfig(**settings, rules="classic")).run(result)

# MetaTrader's rules, the default (rules="metatrader")
config = SimulateConfig(
    **settings,
    show_chart=True,          # candle chart with the trades drawn on it
    report_mode="webpage",    # report page, linked to that chart
    chart_indicators=[        # computed in Python, shown in the chart's legend
        {"kind": "ema", "period": 50},
        {"kind": "macd"},
    ],
)

report = Simulate(config).run(result)

for name, run in (("metatrader", report), ("classic", classic)):
    print(
        f"\n  {name:<10} {run.total_trades} trades · "
        f"win rate {run.win_rate:.1f}% · "
        f"net {run.total_pnl:+.2f} ({run.total_pnl_percent:+.2f}%)"
    )
print("\n  Two tabs should be open. Ctrl+C when you are done looking.")
