"""
AlgoTradeKit.simulate._runner
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
High-level helpers for running multiple simulations efficiently.

``run_batch``
    Run one strategy against *N* different configs in parallel.
    Returns one ``SimulateReport`` per config — the fastest way to sweep
    hyperparameters such as risk percentage, TP mode, or leverage.

``run_multi``
    Run several (strategy, data, config) pairs on a **shared wallet**.
    Useful for evaluating how a portfolio of independent strategies / symbols
    performs when they compete for the same capital.

Both functions return results in the same order as their input lists.

Parallelism
-----------
Python's GIL means threads do not provide real concurrency for CPU-bound
simulation loops.  ``ThreadPoolExecutor`` is used here because:

* Process spawning overhead outweighs gains for datasets < ~50 000 candles.
* Pickle constraints (lambdas, strategy instances) are avoided.
* Users with very large datasets can set ``max_workers=1`` to disable.

For heavy workloads (many configs × many candles), the recommendation is to
run in an environment where ``fork``-based multiprocessing works naturally
(Linux / macOS) using Python's ``multiprocessing`` module directly.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING

import pandas as pd

from ..strategy._types import StrategyMode, StrategyResult
from ._config import SimulateConfig
from ._engine import Simulate, SimulationStepper
from ._position import ClosedTrade
from ._position_math import closing_price
from ._report import SimulateReport, build_report

if TYPE_CHECKING:
    from ..strategy._base import BaseStrategy


# ---------------------------------------------------------------------------
# Public: run_batch
# ---------------------------------------------------------------------------

def run_batch(
    strategy: BaseStrategy,
    data: dict[str, pd.DataFrame] | pd.DataFrame,
    configs: list[SimulateConfig],
    max_workers: int | None = None,
) -> list[SimulateReport]:
    """
    Run one strategy against multiple configs and return one report per config.

    The strategy's ``run()`` is called **once** (expensive indicator
    computation happens only once), and the resulting ``StrategyResult`` is
    shared across all config simulations.

    Parameters
    ----------
    strategy : BaseStrategy
        Strategy instance to run.
    data : dict[str, pd.DataFrame] | pd.DataFrame
        OHLCV data (same format as ``BaseStrategy.run()``).
    configs : list[SimulateConfig]
        List of configs to test.  Each is run independently with its own
        wallet, so the results are fully comparable.
    max_workers : int | None
        Thread pool size.  ``None`` uses Python's default (min(32, cpu+4)).
        Pass ``1`` to disable threading (useful for debugging).

    Returns
    -------
    list[SimulateReport]
        One report per config, **in the same order** as *configs*.

    Example
    -------
    ::

        from AlgoTradeKit.simulate import SimulateConfig, run_batch

        configs = [
            SimulateConfig(risk_per_trade=0.5, tp_rr=1.5, tp_mode="fixed_rr"),
            SimulateConfig(risk_per_trade=1.0, tp_rr=2.0, tp_mode="fixed_rr"),
            SimulateConfig(risk_per_trade=2.0, tp_rr=3.0, tp_mode="fixed_rr"),
        ]
        reports = run_batch(strategy, data, configs)
        best = max(reports, key=lambda r: r.total_pnl)
        print(f"Best config: {best.config.config_id}  PnL: {best.total_pnl:.2f}")
    """
    if not configs:
        return []

    # Run strategy once (builds indicators + collects signals)
    strategy_result: StrategyResult = strategy.run(data, mode=StrategyMode.BACKTEST)

    if max_workers == 1:
        # Sequential — useful for debugging / profiling
        return [Simulate(cfg).run(strategy_result) for cfg in configs]

    results: list[SimulateReport | None] = [None] * len(configs)

    def _run_one(idx: int, cfg: SimulateConfig) -> tuple[int, SimulateReport]:
        return idx, Simulate(cfg).run(strategy_result)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_run_one, i, cfg): i
            for i, cfg in enumerate(configs)
        }
        for future in as_completed(futures):
            idx, report = future.result()
            results[idx] = report

    return results  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Public: run_multi
# ---------------------------------------------------------------------------

def run_multi(
    pairs: list[tuple[BaseStrategy, dict[str, pd.DataFrame] | pd.DataFrame, SimulateConfig]],
    initial_balance: float | None = None,
    max_workers: int | None = None,
) -> SimulateReport:
    """
    Simulate multiple strategy/symbol pairs on a **shared wallet**.

    All pairs contribute to and draw from the same pool of capital.
    Position-count limits in each pair's config apply per-pair; the shared
    wallet is the only cross-pair constraint (you cannot open a position
    if the wallet has insufficient funds).

    The initial balance is taken from ``pairs[0][2].initial_balance`` unless
    *initial_balance* is supplied explicitly.

    The returned ``SimulateReport`` represents the combined portfolio:
    * ``balance_history`` reflects the total equity across all open positions.
    * ``closed_trades`` contains trades from all pairs (symbol tag identifies
      the source).
    * All statistics are computed over the full combined set of trades.
    * The ``config`` on the report is from the first pair (informational).

    Parameters
    ----------
    pairs : list[tuple[BaseStrategy, data, SimulateConfig]]
        Each element is ``(strategy, data, config)``.  Strategies are run
        independently to collect signals; then all signals are merged onto a
        shared timeline for simulation.
    initial_balance : float | None
        Override the starting wallet.  Defaults to ``pairs[0][2].initial_balance``.
    max_workers : int | None
        Thread pool size for running strategies in parallel.  ``None`` = default.

    Returns
    -------
    SimulateReport
        Combined portfolio report.

    Example
    -------
    ::

        from AlgoTradeKit.simulate import SimulateConfig, run_multi

        btc_cfg  = SimulateConfig(symbol="btcusdt", risk_per_trade=1.0)
        eth_cfg  = SimulateConfig(symbol="ethusdt", risk_per_trade=0.5)

        report = run_multi([
            (trend_strategy, btc_data, btc_cfg),
            (macd_strategy,     eth_data, eth_cfg),
        ])
        print(f"Portfolio PnL: {report.total_pnl:.2f}")
    """
    if not pairs:
        raise ValueError("run_multi: pairs list is empty.")

    starting_wallet = initial_balance if initial_balance is not None \
        else pairs[0][2].initial_balance

    # ------------------------------------------------------------------
    # 1. Run all strategies in parallel to collect signals
    # ------------------------------------------------------------------
    strategy_results: list[StrategyResult | None] = [None] * len(pairs)

    def _run_strategy(idx: int, strat, data) -> tuple[int, StrategyResult]:
        return idx, strat.run(data, mode=StrategyMode.BACKTEST)

    if max_workers == 1:
        for i, (strat, data, _) in enumerate(pairs):
            strategy_results[i] = strat.run(data, mode=StrategyMode.BACKTEST)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futs = {
                executor.submit(_run_strategy, i, strat, data): i
                for i, (strat, data, cfg) in enumerate(pairs)
            }
            for future in as_completed(futs):
                idx, sr = future.result()
                strategy_results[idx] = sr

    # ------------------------------------------------------------------
    # 2. Build a merged, time-sorted signal timeline
    # ------------------------------------------------------------------
    # Each entry: (timestamp_ms, candle_idx_in_pair, signal, pair_idx)
    all_signals: list[tuple[int, int, object, int]] = []
    all_exit_signals: list[tuple[int, int, object, int]] = []

    for pair_idx, (sr, (_, _, cfg)) in enumerate(
        zip(strategy_results, pairs)
    ):
        for sig in sr.signals:       # type: ignore[union-attr]
            all_signals.append((sig.timestamp, sig.candle_index, sig, pair_idx))
        for ex in sr.exit_signals:   # type: ignore[union-attr]
            all_exit_signals.append((ex.timestamp, ex.candle_index, ex, pair_idx))

    all_signals.sort(key=lambda x: x[0])
    all_exit_signals.sort(key=lambda x: x[0])

    # ------------------------------------------------------------------
    # 3. Build per-pair primary DataFrames and find the union timestamp set
    # ------------------------------------------------------------------
    pair_dfs: list[pd.DataFrame] = []

    for _, data, cfg in pairs:
        if isinstance(data, pd.DataFrame):
            df = data
        else:
            df = data[cfg.primary_timeframe]
        pair_dfs.append(df)

    # Union of all timestamps, sorted
    all_timestamps: list[int] = sorted(
        set(ts for df in pair_dfs for ts in df["timestamp"].astype(int))
    )

    # ------------------------------------------------------------------
    # 4. Shared-wallet simulation loop over merged timeline
    #
    # One SimulationStepper per pair holds that pair's open positions and
    # per-pair bookkeeping; the wallet and the trade-id sequence are
    # rebound around every step so all pairs draw from the same pool of
    # capital.  Pairs step strictly sequentially, so this is exact.
    # Combined-portfolio equity snapshots are computed here (steppers run
    # with record_balance_history=False).
    # ------------------------------------------------------------------
    wallet = starting_wallet
    steppers: list[SimulationStepper] = [
        SimulationStepper(cfg, initial_wallet=starting_wallet, record_balance_history=False)
        for _, _, cfg in pairs
    ]
    # Aliases of each stepper's live position list (mutated in place,
    # never rebound) — used by the combined equity snapshot below.
    open_per_pair: list[list] = [st.open_positions for st in steppers]
    closed_trades: list[ClosedTrade] = []
    balance_history: list[dict] = []
    trade_id_seq = 0

    # Index entry signals by (pair_idx, candle_idx_in_pair)
    sigs_by_pair_candle: dict[tuple[int, int], list] = {}
    for ts, candle_idx, sig, pair_idx in all_signals:
        key = (pair_idx, candle_idx)
        sigs_by_pair_candle.setdefault(key, []).append(sig)

    exits_by_pair_candle: dict[tuple[int, int], list] = {}
    for ts, candle_idx, ex, pair_idx in all_exit_signals:
        key = (pair_idx, candle_idx)
        exits_by_pair_candle.setdefault(key, []).append(ex)

    # Pre-index DataFrames by timestamp for O(1) candle lookup
    pair_ts_rows: list[dict[int, dict]] = []
    for df in pair_dfs:
        ts_row: dict[int, dict] = {}
        for row in df.itertuples(index=False):
            ts_row[int(row.timestamp)] = {
                "timestamp": int(row.timestamp),
                "open":  float(row.open),
                "high":  float(row.high),
                "low":   float(row.low),
                "close": float(row.close),
            }
        pair_ts_rows.append(ts_row)

    # Build per-pair candle → candle_index lookup
    pair_candle_idx: list[dict[int, int]] = []
    for df in pair_dfs:
        ts_to_ci: dict[int, int] = {}
        for ci, row in enumerate(df.itertuples(index=False)):
            ts_to_ci[int(row.timestamp)] = ci
        pair_candle_idx.append(ts_to_ci)

    for ts in all_timestamps:
        # --- Advance each pair that has a candle at this timestamp ---
        for pair_idx, stepper in enumerate(steppers):
            candle = pair_ts_rows[pair_idx].get(ts)
            if candle is None:
                continue  # This pair has no candle at this timestamp

            ci = pair_candle_idx[pair_idx].get(ts)
            if ci is not None:
                signals = sigs_by_pair_candle.get((pair_idx, ci), [])
                exit_signals = exits_by_pair_candle.get((pair_idx, ci), [])
            else:
                signals = []
                exit_signals = []

            # Rebind the shared wallet + trade-id sequence around the step
            stepper.wallet = wallet
            stepper.trade_id_seq = trade_id_seq
            closed_trades.extend(stepper.step(candle, signals, exit_signals))
            wallet = stepper.wallet
            trade_id_seq = stepper.trade_id_seq

        # Equity snapshot (all pairs combined); a sell is valued at the ask
        # under MetaTrader's rules (v1.4.0), as each pair's stepper values it
        all_open_now = [p for pp in open_per_pair for p in pp]
        all_closed_ts = sum(p.margin_amount for p in all_open_now)
        unrealised = 0.0
        for pi, pp in enumerate(open_per_pair):
            pair_cfg = steppers[pi].config
            for p in pp:
                close = pair_ts_rows[pi].get(ts, {}).get("close")
                mark = (
                    p.entry_price
                    if close is None
                    else closing_price(p.direction, close, pair_cfg.spread, pair_cfg)
                )
                unrealised += p.unrealised_pnl(mark)
        equity = wallet + all_closed_ts + unrealised
        balance_history.append({"timestamp": ts, "wallet": wallet, "equity": equity})

    # Close remaining open positions at each pair's last candle close
    for stepper in steppers:
        stepper.wallet = wallet
        closed_trades.extend(stepper.finalize())
        wallet = stepper.wallet

    # Use first pair's config as the report config (combined portfolio)
    portfolio_config = SimulateConfig(
        initial_balance=starting_wallet,
        symbol="portfolio",
        config_id="multi_pair_portfolio",
        drawdown_threshold=pairs[0][2].drawdown_threshold,
        primary_timeframe=pairs[0][2].primary_timeframe,
    )

    return build_report(closed_trades, [], balance_history, portfolio_config)
