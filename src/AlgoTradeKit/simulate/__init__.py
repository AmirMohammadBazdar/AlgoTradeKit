"""
AlgoTradeKit.simulate
~~~~~~~~~~~~~~~~~~~~~~
Backtesting engine, position management, and reporting for AlgoTradeKit.

Quick start
-----------
Single strategy, single config::

    from AlgoTradeKit.simulate import Simulate, SimulateConfig

    config = SimulateConfig(
        initial_balance=10_000,
        symbol="btcusdt",
        leverage=10,
        risk_per_trade=1.0,
        tp_mode="multi_rr",
        tp_levels=[1.0, 2.0, 3.0],
        primary_timeframe="1h",
        # v0.7.0 visualisation options
        show_chart=True,         # open candle chart with position boxes
        report_mode="webpage",   # open interactive report in browser
    )

    strategy_result = my_strategy.run(data)
    report = Simulate(config).run(strategy_result)

    print(report)

Batch config sweep::

    from AlgoTradeKit.simulate import run_batch

    configs = [
        SimulateConfig(risk_per_trade=0.5, tp_mode="fixed_rr", tp_rr=1.5),
        SimulateConfig(risk_per_trade=1.0, tp_mode="fixed_rr", tp_rr=2.0),
        SimulateConfig(risk_per_trade=2.0, tp_mode="fixed_rr", tp_rr=3.0),
    ]
    reports = run_batch(strategy, data, configs)
    best = max(reports, key=lambda r: r.total_pnl)

Trading by hand on ticks (v1.4.0)::

    from AlgoTradeKit.simulate import Order, Size, Target, SimulationStepper

    stepper = SimulationStepper(SimulateConfig(
        initial_balance=10_000, symbol="XAUUSD", exchange_type="metatrader",
        leverage=100, contract_size=100, volume_min=0.01, volume_step=0.01,
        commission_type="per_lot", commission=0.0,
    ))
    stepper.step({"timestamp": t0, "bid": 3899.01, "ask": 3899.31})
    ticket = stepper.place(Order(
        side="buy", kind="market", size=Size("lots", 0.20), stop_loss=3897.31,
        targets=(Target(3901.31, 0.5), Target(3903.31)), stop_to_entry_after_tp1=True,
    ), at_ms=t0)
    for tick in ticks:                       # {"timestamp", "bid", "ask"}
        stepper.step(tick)

Multi-pair portfolio (shared wallet)::

    from AlgoTradeKit.simulate import run_multi

    report = run_multi([
        (btc_strategy, btc_data, SimulateConfig(symbol="btcusdt")),
        (eth_strategy, eth_data, SimulateConfig(symbol="ethusdt")),
    ])

Public API
----------
Classes
    SimulateConfig       — full simulation configuration (v0.7.0: show_chart, report_mode)
    Simulate             — single-pair backtesting engine
    SimulationStepper    — step-driven engine core: feed one closed candle at a
                           time via step(), snapshot with build_report() (v1.0.0);
                           ticks and hand orders: place / modify / close / cancel (v1.4.0)
    LiveSimulation       — live-simulation core (v1.0.0): seed from a broker,
                           step on live closed candles, rolling window, live
                           chart/report push — behind run_live and the Trader display
    SimulateReport       — complete statistical report
    ClosedTrade          — immutable record of one completed trade
    Order, Size, Target  — a hand order, its size and its targets (v1.4.0)
    FromFill             — a market order's stop or target counted from its fill:
                           a distance, or a target's R (v1.4.0)
    OpenPosition, PendingOrder — the stepper's open positions and pending orders (v1.4.0)
    OrderRefused         — an order, change or close the account refuses (v1.4.0)
    DrawdownPeriod       — one peak-to-trough drawdown event
    SessionStats         — per-Forex-session trade statistics
    WeekdayStats         — per-weekday trade statistics
    MonthStats           — per-calendar-month trade statistics

Functions
    run_batch(strategy, data, configs)  — parallel config sweep
    run_multi(pairs, initial_balance)   — shared-wallet portfolio simulation

String constants (for SimulateConfig fields)
    EXCHANGE_TYPE_*      COMMISSION_TYPE_*      SIZING_*
    TP_MODE_*            SL_MODE_*
    REPORT_MODE_*        (v0.7.0)
    EVENT_*              (v1.0.0 — LiveSimulation on_event dict types)
    RULES_METATRADER     RULES_CLASSIC   (v1.4.0 — SimulateConfig.rules)
    ORDER_*  SIDE_*  SIZE_*  (v1.4.0 — hand orders)
    STOP_TO_ENTRY  STOP_TO_PREVIOUS  (v1.4.0 — a stop's rule after a target:
                         SimulationStepper.enter, a manual backtest's what-if)
    CLOSE_REASON_HAND    CLOSE_REASON_HAND_PARTIAL   (v1.4.0 — closed by hand)
"""

from ._config import (
    COMMISSION_TYPE_FIXED,
    COMMISSION_TYPE_PER_LOT,
    COMMISSION_TYPE_PERCENTAGE,
    EXCHANGE_TYPE_EXCHANGE,
    EXCHANGE_TYPE_METATRADER,
    REPORT_MODE_BOTH,
    REPORT_MODE_NONE,
    REPORT_MODE_SAVE,
    REPORT_MODE_WEBPAGE,
    RULES_CLASSIC,
    RULES_METATRADER,
    SIZING_FIXED_AMOUNT,
    SIZING_FIXED_LOT,
    SIZING_RISK_PERCENT,
    SL_MODE_SIGNAL,
    SL_MODE_TRAILING,
    TP_MODE_FIXED_RR,
    TP_MODE_MULTI_RR,
    TP_MODE_NONE,
    TP_MODE_SIGNAL,
    SimulateConfig,
)
from ._engine import Simulate, SimulationStepper
from ._live import (
    EVENT_CLOSE,
    EVENT_EXIT_SIGNAL,
    EVENT_OPEN,
    EVENT_SIGNAL,
    EVENT_SL_MOVE,
    EVENT_TP_LEVEL,
    LiveSimulation,
)
from ._orders import (
    ORDER_LIMIT,
    ORDER_MARKET,
    ORDER_STOP,
    SIDE_BUY,
    SIDE_SELL,
    SIZE_LOTS,
    SIZE_RISK_MONEY,
    SIZE_RISK_PERCENT,
    SIZE_VALUE,
    STOP_TO_ENTRY,
    STOP_TO_PREVIOUS,
    FromFill,
    OpenPosition,
    Order,
    OrderRefused,
    PendingOrder,
    Size,
    Target,
)
from ._position import (
    CLOSE_REASON_EOD,
    CLOSE_REASON_FC,
    CLOSE_REASON_HAND,
    CLOSE_REASON_HAND_PARTIAL,
    CLOSE_REASON_RF,
    CLOSE_REASON_SL,
    CLOSE_REASON_TP,
    CLOSE_REASON_TP_PARTIAL,
    ClosedTrade,
)
from ._report import (
    DrawdownPeriod,
    MonthStats,
    SessionStats,
    SimulateReport,
    WeekdayStats,
    build_report,
)
from ._runner import run_batch, run_multi

__all__ = [
    # Config
    "SimulateConfig",
    "EXCHANGE_TYPE_EXCHANGE",
    "EXCHANGE_TYPE_METATRADER",
    "COMMISSION_TYPE_PERCENTAGE",
    "COMMISSION_TYPE_PER_LOT",
    "COMMISSION_TYPE_FIXED",
    "SIZING_RISK_PERCENT",
    "SIZING_FIXED_AMOUNT",
    "SIZING_FIXED_LOT",
    "TP_MODE_SIGNAL",
    "TP_MODE_FIXED_RR",
    "TP_MODE_MULTI_RR",
    "TP_MODE_NONE",
    "SL_MODE_SIGNAL",
    "SL_MODE_TRAILING",
    # v0.7.0 report mode constants
    "REPORT_MODE_NONE",
    "REPORT_MODE_WEBPAGE",
    "REPORT_MODE_SAVE",
    "REPORT_MODE_BOTH",
    # v1.4.0 rules
    "RULES_METATRADER",
    "RULES_CLASSIC",
    # Engine
    "Simulate",
    "SimulationStepper",
    # Live simulation (v1.0.0)
    "LiveSimulation",
    "EVENT_SIGNAL",
    "EVENT_EXIT_SIGNAL",
    "EVENT_OPEN",
    "EVENT_SL_MOVE",
    "EVENT_TP_LEVEL",
    "EVENT_CLOSE",
    # Position records
    "ClosedTrade",
    "CLOSE_REASON_SL",
    "CLOSE_REASON_TP",
    "CLOSE_REASON_TP_PARTIAL",
    "CLOSE_REASON_RF",
    "CLOSE_REASON_FC",
    "CLOSE_REASON_EOD",
    "CLOSE_REASON_HAND",
    "CLOSE_REASON_HAND_PARTIAL",
    # Hand orders (v1.4.0)
    "Order",
    "Size",
    "Target",
    "FromFill",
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
    "STOP_TO_ENTRY",
    "STOP_TO_PREVIOUS",
    # Report
    "SimulateReport",
    "DrawdownPeriod",
    "SessionStats",
    "WeekdayStats",
    "MonthStats",
    "build_report",
    # Runners
    "run_batch",
    "run_multi",
]
