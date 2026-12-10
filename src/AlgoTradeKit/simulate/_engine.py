"""
AlgoTradeKit.simulate._engine
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
``Simulate`` — the backtesting engine that replays a ``StrategyResult``
candle-by-candle and produces a ``SimulateReport`` — and
``SimulationStepper`` (v1.0.0), the step-driven core that ``Simulate``,
``run_multi`` and the live simulation all drive one closed candle at a time.

Design contract
---------------
* The engine is **pure**: it never mutates the ``StrategyResult`` or the
  underlying DataFrames.
* All time values are UTC milliseconds (matching ``AlgoTradeKit.data``).
* PnL is computed with a single unified formula that works for both
  exchange and MetaTrader instruments::

      pnl = direction_factor × (exit_price − entry_price) × pnl_per_price_unit

  where ``pnl_per_price_unit = risk_amount / sl_distance`` for risk-based
  sizing, or ``size × pip_value / pip_size`` for fixed-lot MT5 sizing.
* All position maths (sizing, SL/TP prices, close detection, PnL
  accounting, trailing / risk-free / multi-RR transitions) live in
  ``_position_math.py`` — shared with the live trader so backtest and
  live behave identically by construction (v1.0.0).

Position life-cycle per candle (in order)
------------------------------------------
1. Update trailing-SL peak prices.
2. Activate risk-free (break-even) SL when profit threshold is reached.
3. Check SL / TP close triggers for all open positions.
4. Force-close positions on ``ExitSignal`` (when configured).
5. Open new positions from entry ``Signal``s at this candle.
6. Record equity snapshot to ``balance_history``.

Under MetaTrader's rules (``SimulateConfig.rules``, v1.4.0, the default) steps
1–2 happen inside step 3, at each point of the candle's path
(``_position_math.check_close``); a sell is valued, force-closed and closed
at the end of data at the ask.  ``rules="classic"`` runs the steps above as
1.3.0 did, to the cent.

Hand orders (v1.4.0): ``SimulationStepper`` is also an account traded by hand.
``place`` takes market, limit and stop orders (``_orders.Order``), ``modify``,
``close`` and ``cancel`` change them, and ``step`` takes ticks —
``{"timestamp", "bid", "ask"}`` — as well as candles.  Per tick, in order:
pending orders past their expiry go; closes asked for by hand fill; the stops
and targets of what was open are checked (``check_close``, a path of one
point); the orders the tick triggers fill.  Everything fills at the tick's own
price, a buy at the ask and a sell at the bid.
"""

from __future__ import annotations

from ..strategy._types import StrategyResult
from ._config import (
    REPORT_MODE_BOTH,
    REPORT_MODE_NONE,
    REPORT_MODE_SAVE,
    REPORT_MODE_WEBPAGE,
    TP_MODE_MULTI_RR,
    SimulateConfig,
)
from ._orders import (
    MAX_TARGETS,
    ORDER_MARKET,
    SIDE_BUY,
    SIDE_SELL,
    STOP_RULES,
    FromFill,
    OpenPosition,
    Order,
    OrderRefused,
    PendingOrder,
    Target,
)
from ._position import (
    CLOSE_REASON_EOD,
    CLOSE_REASON_FC,
    CLOSE_REASON_HAND,
    CLOSE_REASON_HAND_PARTIAL,
    ClosedTrade,
    _HandPlan,
    _InternalPosition,
)
from ._position_math import (
    SIZE_EPSILON,
    apply_partial_close,
    can_open_position,
    check_close,
    check_order_price,
    check_risk_free,
    check_stop_and_targets,
    check_volume,
    closing_price,
    compute_position_params,
    hand_commission,
    hand_contract,
    hand_exit_fee,
    hand_level_lots,
    hand_lots,
    hand_margin,
    is_classic,
    lots_text,
    make_closed_trade,
    money_text,
    order_fill_price,
    plan_from,
    price_text,
    scenario_level_lots,
)
from ._report import SimulateReport, build_report

# ---------------------------------------------------------------------------
# Keep-alive: prevent the process from exiting while browser tabs are open
# ---------------------------------------------------------------------------

_keep_alive_registered = False   # register only once per process


def _register_keep_alive() -> None:
    """
    Register a one-time ``atexit`` handler that keeps the Python process
    alive (blocking on ``while True: sleep(1)``) until the user presses
    Ctrl+C.

    **Why this is necessary**

    Both ``ChartServer`` and ``ReportServer`` run in *daemon* threads.
    Python's process exits as soon as the main thread finishes, and daemon
    threads are killed at that point — before the browser has had any
    meaningful time to connect, receive data, or let the user interact.
    This caused the chart/report to show "disconnected" immediately after
    the script finished.

    **Why atexit (not blocking inside Simulate.run)**

    Blocking inside ``Simulate.run()`` would prevent the caller from doing
    anything after the simulation — printing stats, saving CSV history, or
    running a second backtest.  An ``atexit`` handler runs *after* all user
    code has finished but *before* Python kills daemon threads, so:

    1. ``Simulate.run()`` returns immediately → caller code runs normally.
    2. When the caller's script finishes, Python queues shutdown.
    3. The atexit handler fires → the daemon server threads are still alive.
    4. The handler blocks → servers stay up, browser tabs remain interactive.
    5. User presses Ctrl+C → handler unblocks → Python kills daemon threads.

    The handler is registered at most once per process invocation, so
    multiple ``Simulate.run()`` calls (e.g., a parameter sweep) register
    only a single blocking handler.
    """
    global _keep_alive_registered
    if _keep_alive_registered:
        return
    _keep_alive_registered = True

    import atexit
    import time as _t

    def _block() -> None:
        print(
            "\n  \033[90m[AlgoTradeKit] Browser UI open — "
            "press Ctrl+C to exit\033[0m",
            flush=True,
        )
        try:
            while True:
                _t.sleep(1)
        except KeyboardInterrupt:
            print("\n  \033[90m[AlgoTradeKit] Shutting down…\033[0m", flush=True)

    atexit.register(_block)


# ---------------------------------------------------------------------------
# Hand orders (v1.4.0) — the stepper's book of pending orders
# ---------------------------------------------------------------------------

#: ``SimulationStepper.modify``'s «leave it as it is».
_KEEP = object()


class _PendingRecord:
    """A placed order that has not filled: the order's fields as they stand now,
    its lots (worked out when it was placed) and the lots of each target."""

    __slots__ = (
        "ticket",
        "time",
        "side",
        "kind",
        "price",
        "lots",
        "stop_loss",
        "targets",
        "level_lots",
        "stop_to_entry_after_tp1",
        "stop_to_tp1_after_tp2",
        "expiry",
        "comment",
        "contract",
    )

    def __init__(
        self, ticket: int, time: int, order: Order, lots: float, level_lots: list, contract: float
    ) -> None:
        self.ticket = ticket
        self.time = time
        self.side = order.side
        self.kind = order.kind
        self.price = order.price
        self.lots = lots
        self.stop_loss = order.stop_loss
        self.targets = order.targets
        self.level_lots = level_lots
        self.stop_to_entry_after_tp1 = order.stop_to_entry_after_tp1
        self.stop_to_tp1_after_tp2 = order.stop_to_tp1_after_tp2
        self.expiry = order.expiry
        self.comment = order.comment
        self.contract = contract

    def snapshot(
        self, quote: tuple[float, float] | None = None, digits: int | None = None
    ) -> PendingOrder:
        """The order as it stands; a market order's stop and targets counted from
        its fill (``FromFill``) where they would be at *quote*, the last tick's
        ``(bid, ask)``."""
        stop, targets = self.stop_loss, self.targets
        counted = isinstance(stop, FromFill) or any(isinstance(t.price, FromFill) for t in targets)
        if counted and quote is not None:
            buy = self.side == SIDE_BUY
            try:
                stop, targets = plan_from(buy, quote[1] if buy else quote[0], stop, targets, digits)
            except OrderRefused:
                pass  # a price under 0 at this tick: shown as given
        return PendingOrder(
            ticket=self.ticket,
            time=self.time,
            side=self.side,
            kind=self.kind,
            price=self.price,
            lots=self.lots,
            stop_loss=stop,
            targets=targets,
            stop_to_entry_after_tp1=self.stop_to_entry_after_tp1,
            stop_to_tp1_after_tp2=self.stop_to_tp1_after_tp2,
            expiry=self.expiry,
            comment=self.comment,
        )


def _price_or_none(value, what: str) -> float | None:
    """A stop the person gives: a number > 0, or ``None`` for none."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise OrderRefused(f"{what} must be a price > 0, or None, got {value!r}.")
    return float(value)


# ---------------------------------------------------------------------------
# Step-driven core (v1.0.0)
# ---------------------------------------------------------------------------

class SimulationStepper:
    """
    Candle-by-candle simulation engine — the step-driven core.

    Holds all running simulation state (wallet, open positions, closed
    trades, equity history) and advances it one closed candle at a time.
    Everything else is a driver of this class:

    * ``Simulate.run()`` / ``Simulate._simulate_loop`` feed it a full
      recorded DataFrame — the batch backtest.
    * ``run_multi`` drives one stepper per pair, rebinding ``wallet`` /
      ``trade_id_seq`` around each step so all pairs share one wallet.
    * The live simulation (v1.0.0) feeds it closed candles from a
      real-time stream and takes ``build_report()`` snapshots between steps.
    * A manual backtest (v1.4.0) feeds it ticks and trades it by hand:
      ``place``, ``modify``, ``close``, ``cancel`` (MetaTrader's rules only).

    Parameters
    ----------
    config : SimulateConfig
        Full simulation configuration (costs, sizing, TP/SL mode, etc.).
    initial_wallet : float | None
        Starting wallet.  ``None`` (default) uses ``config.initial_balance``.
    initial_trade_id : int
        First trade id to assign (sequential from there).
    record_balance_history : bool
        When True (default) every ``step()`` appends one
        ``{"timestamp", "wallet", "equity"}`` snapshot to
        ``balance_history``.  ``run_multi`` passes False and computes its
        own combined-portfolio snapshots instead.

    Attributes
    ----------
    wallet : float
        Free capital right now (margin of open positions excluded).
    trade_id_seq : int
        Next trade id to assign.
    open_positions : list[_InternalPosition]
        Live positions, in open order.  Mutated in place, never rebound.
    closed_trades : list[ClosedTrade]
        Every close event so far, in event order (partial closes included).
    balance_history : list[dict]
        One equity snapshot per stepped candle (see
        ``record_balance_history``).
    currency : str | None
        The account's currency, for the money in a refusal's text (v1.4.0):
        ``None`` or ``"USD"`` write ``$2,345.00``, any other ``2,345.00 USDT``.
    digits : int | None
        The symbol's digits, for the prices in a refusal's text (v1.4.0):
        ``3900.30``; ``None`` writes them as given (``3900.3``).
    order_events : list[dict]
        What happened to hand orders on their own (v1.4.0), in order:
        ``{"ticket", "time", "event", "price", "lots", "reason"}`` with
        ``event`` ``"filled"`` (at ``price``: the tick's ask for a buy, its bid
        for a sell), ``"expired"`` or ``"cancelled"`` (by hand, or at its fill:
        not enough free margin, in ``reason``).

    Usage
    -----
    ::

        stepper = SimulationStepper(config)
        for candle, signals, exit_signals in feed:   # closed candles only
            closed_now = stepper.step(candle, signals, exit_signals)
        stepper.finalize()                # close leftovers at last close
        report = stepper.build_report()   # also fine mid-run (snapshot)

    Purity: the stepper never mutates the candle mapping, the signals, or
    any DataFrame — state lives only on the stepper and its positions.
    """

    def __init__(
        self,
        config: SimulateConfig,
        initial_wallet: float | None = None,
        initial_trade_id: int = 0,
        *,
        record_balance_history: bool = True,
    ) -> None:
        self.config = config
        self.wallet: float = (
            initial_wallet if initial_wallet is not None else config.initial_balance
        )
        self.trade_id_seq: int = initial_trade_id
        self.open_positions: list[_InternalPosition] = []
        self.closed_trades: list[ClosedTrade] = []
        self.balance_history: list[dict] = []
        self.record_balance_history = record_balance_history
        self._symbol = config.symbol
        self._last_ts: int | None = None
        self._last_close: float | None = None
        self._last_spread: float = config.spread
        # MetaTrader's rules (v1.4.0): the way the last candle was walked, for a
        # candle with close == open after it (a first one counts as rising)
        self._prev_rising = False
        self._finalized = False
        # Hand orders (v1.4.0): the pending orders, the closes asked for since
        # the last tick, and that tick
        self.currency: str | None = None
        self.digits: int | None = None
        self.order_events: list[dict] = []
        self._orders: dict[int, _PendingRecord] = {}
        self._closing: list[tuple[int, float | None]] = []
        self._last_bid: float | None = None
        self._last_ask: float | None = None

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def finalized(self) -> bool:
        """True once ``finalize()`` has run — no further steps accepted."""
        return self._finalized

    # ------------------------------------------------------------------
    # Step — one closed candle
    # ------------------------------------------------------------------

    def step(self, candle, signals=(), exit_signals=()) -> list[ClosedTrade]:
        """
        Advance the simulation by exactly one closed candle.

        Parameters
        ----------
        candle : Mapping
            One closed candle with at least ``timestamp`` (UTC ms),
            ``open``, ``high``, ``low``, ``close`` keys — the
            library-standard candle dict works as-is (extra keys such as
            ``volume`` are ignored).  Its prices are bids.  Under
            MetaTrader's rules (v1.4.0) it may carry ``ask``: this step's
            spread is then ``ask − close``; a tick is a candle whose four
            prices are equal.  Never mutated.

            Or a tick (v1.4.0): ``{"timestamp", "bid", "ask"}`` (``ask``
            optional: the bid plus the config's spread) — what hand orders fill
            on.  A tick carries no signals.
        signals : Sequence[Signal]
            Entry signals generated **on this candle**, in strategy order.
        exit_signals : Sequence[ExitSignal]
            Exit signals for this candle (used only when
            ``config.force_close_on_exit_signal`` is set).

        Returns
        -------
        list[ClosedTrade]
            Trades closed during this step, in event order — partial
            multi-RR closes included.  Empty list when nothing closed.
        """
        if self._finalized:
            raise RuntimeError("SimulationStepper: step() called after finalize().")
        if "open" not in candle:
            return self._step_tick(candle, signals, exit_signals)
        if self._orders or self._closing:
            raise RuntimeError(
                "SimulationStepper: hand orders and closes fill on ticks: "
                "step({'timestamp', 'bid', 'ask'})."
            )

        config = self.config
        open_positions = self.open_positions
        closed_trades = self.closed_trades
        wallet = self.wallet
        trade_id_seq = self.trade_id_seq
        symbol = self._symbol
        closed_before = len(closed_trades)

        ts       = int(candle["timestamp"])
        c_open   = float(candle["open"])
        c_high   = float(candle["high"])
        c_low    = float(candle["low"])
        c_close  = float(candle["close"])

        classic = is_classic(config)
        spread = config.spread
        rising = True
        if classic:
            # -------------------------------------------------------
            # A. Update trailing peak + excursion tracking
            #    Trailing SL is applied later inside check_close, AFTER
            #    the gap-open check, so a freshly-advanced SL cannot
            #    falsely trigger a "gap" close on the same candle.
            #    (Under MetaTrader's rules the walk does A and B at
            #    each point of the candle's path, inside check_close.)
            # -------------------------------------------------------
            for pos in open_positions:
                pos.update_trailing_peak(c_high if pos.direction == "long" else c_low)
                pos.update_excursion(c_close)

            # -------------------------------------------------------
            # B. Activate risk-free SL (if enabled & not multi-RR)
            # -------------------------------------------------------
            if config.risk_free_enabled and config.tp_mode != TP_MODE_MULTI_RR:
                for pos in open_positions:
                    check_risk_free(pos, c_high, c_low, config)
        else:
            # MetaTrader's rules (v1.4.0): this step's spread, and the way the
            # candle is walked — a candle with close == open goes the other way
            # from the one before it
            ask = candle.get("ask") if hasattr(candle, "get") else None
            if ask is not None:
                spread = float(ask) - c_close
            if c_close != c_open:
                rising = c_close > c_open
            else:
                rising = not self._prev_rising
            self._prev_rising = rising

        # -------------------------------------------------------
        # C. Check SL / TP close for all open positions
        #    (may yield zero, one, or several partial+final events).
        #    check_close always gets the bid candle: a program that
        #    replaces _engine.check_close keeps its inputs.
        # -------------------------------------------------------
        newly_closed: list[_InternalPosition] = []
        for pos in open_positions:
            if not classic:
                pos.bar_rising = rising
                pos.bar_spread = spread
            events = check_close(pos, c_open, c_high, c_low, c_close, config, ts)
            for exit_price, reason, closed_size in events:
                ct = make_closed_trade(pos, exit_price, reason, ts, config, closed_size)
                wallet += ct.margin_amount + ct.gross_pnl
                if pos.hand is not None:  # v1.4.0: a percentage's exit side
                    wallet -= hand_exit_fee(pos, exit_price, closed_size)
                closed_trades.append(ct)
                apply_partial_close(pos, closed_size)
            if pos.size <= SIZE_EPSILON:
                newly_closed.append(pos)

        for pos in newly_closed:
            open_positions.remove(pos)

        if not classic:
            # The candle's extremes for what stays open: the walk has seen them
            # already; a position a replaced check_close kept is tracked too.
            for pos in open_positions:
                pos.update_excursion(closing_price(pos.direction, c_low, spread, config))
                pos.update_excursion(closing_price(pos.direction, c_high, spread, config))

        # -------------------------------------------------------
        # D. Force-close on ExitSignal (a sell at the ask under
        #    MetaTrader's rules: the exit price is a bid)
        # -------------------------------------------------------
        if config.force_close_on_exit_signal and open_positions:
            exit_sigs = exit_signals
            if exit_sigs:
                exit_price = (
                    exit_sigs[0].exit_price
                    if exit_sigs[0].exit_price is not None
                    else c_close
                )
                for pos in open_positions[:]:
                    price = closing_price(pos.direction, exit_price, spread, config)
                    ct = make_closed_trade(pos, price, CLOSE_REASON_FC, ts, config)
                    wallet += pos.margin_amount + ct.gross_pnl
                    if pos.hand is not None:  # v1.4.0: a percentage's exit side
                        wallet -= hand_exit_fee(pos, price)
                    closed_trades.append(ct)
                open_positions.clear()

        # -------------------------------------------------------
        # E. Open new positions from entry signals at this candle
        # -------------------------------------------------------
        for sig in signals:
            if not can_open_position(sig, open_positions, config):
                continue

            params = compute_position_params(
                sig, config, wallet, spread=None if classic else spread
            )
            if params is None:
                continue

            (margin_amount, size, pnl_pu, risk_amount,
             commission, spread_paid, tp_prices, fill_price) = params

            # Deduct margin and commission from wallet
            wallet -= margin_amount + commission

            # Store first TP as the display-level take_profit
            display_tp = tp_prices[0] if tp_prices else None

            pos = _InternalPosition(
                trade_id=trade_id_seq,
                symbol=symbol or sig.metadata.get("symbol", ""),
                direction=sig.direction,
                entry_price=fill_price,
                raw_entry_price=sig.entry_price,
                stop_loss=sig.stop_loss,
                take_profit=display_tp,
                margin_amount=margin_amount,
                risk_amount=risk_amount,
                size=size,
                open_time=ts,
                open_commission=commission,
                signal_metadata=dict(sig.metadata),
                signal_candle_index=sig.candle_index,
                tp_level_prices=tp_prices,
            )
            # Initialise SL history with the entry state (v0.7.4)
            pos.sl_history.append({
                "time": ts,
                "sl": sig.stop_loss,
                "next_tp": tp_prices[0] if tp_prices else None,
            })
            open_positions.append(pos)
            trade_id_seq += 1

        # -------------------------------------------------------
        # F. Record equity snapshot
        # -------------------------------------------------------
        if self.record_balance_history:
            unrealised = sum(
                p.unrealised_pnl(closing_price(p.direction, c_close, spread, config))
                for p in open_positions
            )
            equity = (
                wallet
                + sum(p.margin_amount for p in open_positions)
                + unrealised
            )
            self.balance_history.append({
                "timestamp": ts,
                "wallet": wallet,
                "equity": equity,
            })

        self.wallet = wallet
        self.trade_id_seq = trade_id_seq
        self._last_ts = ts
        self._last_close = c_close
        self._last_spread = spread

        return closed_trades[closed_before:]

    # ------------------------------------------------------------------
    # Finalize — end of data
    # ------------------------------------------------------------------

    def finalize(self) -> list[ClosedTrade]:
        """
        Close every remaining open position at the last stepped candle's
        close price (``CLOSE_REASON_EOD``) and freeze the stepper — a sell at
        the ask under MetaTrader's rules (v1.4.0).

        Idempotent: a second call does nothing and returns ``[]``.  A
        stepper that never stepped finalizes to ``[]`` as well.  After
        finalizing, ``step()`` raises ``RuntimeError``.

        Returns
        -------
        list[ClosedTrade]
            The end-of-data close records, in position-open order.
        """
        if self._finalized:
            return []
        self._finalized = True

        if self._last_ts is None:
            return []

        wallet = self.wallet
        closed_before = len(self.closed_trades)

        for pos in self.open_positions:
            exit_price = closing_price(
                pos.direction, self._last_close, self._last_spread, self.config
            )
            ct = make_closed_trade(pos, exit_price, CLOSE_REASON_EOD, self._last_ts, self.config)
            wallet += pos.margin_amount + ct.gross_pnl
            if pos.hand is not None:  # v1.4.0: a percentage's exit side
                wallet -= hand_exit_fee(pos, exit_price)
            self.closed_trades.append(ct)

        self.open_positions.clear()
        self._orders.clear()  # pending hand orders end with the data (v1.4.0)
        self._closing.clear()
        self.wallet = wallet
        return self.closed_trades[closed_before:]

    # ------------------------------------------------------------------
    # Report snapshot
    # ------------------------------------------------------------------

    def build_report(self) -> SimulateReport:
        """
        Build a full ``SimulateReport`` from the current state.

        Callable at any moment — mid-run it is a live snapshot (open
        positions appear in ``report.open_at_end``); after ``finalize()``
        it is the final batch-identical report.  The report receives
        shallow copies of the state lists, so later steps never mutate an
        already-taken snapshot.
        """
        return build_report(
            list(self.closed_trades),
            list(self.open_positions),
            list(self.balance_history),
            self.config,
        )

    # ------------------------------------------------------------------
    # Hand orders (v1.4.0)
    # ------------------------------------------------------------------

    def place(self, order: Order, at_ms: int) -> int:
        """
        Place a hand order at *at_ms* (ms, the venue's clock) and return its
        ticket: #1, #2, … from ``trade_id_seq``, kept by the position it fills.

        The order is checked against the last tick, as MetaTrader checks it: a
        buy limit under the ask, a buy stop over it (a sell's against the bid);
        a market buy's stop under the bid and its targets over it (a pending
        order's against its own price); targets in order.  Its lots come from
        its ``Size`` (``_position_math.hand_lots``), each target's from its
        share; the margin it needs, with its commission, must fit the free
        margin.  It fills at a later tick: a market order at the next one.
        Anything else raises ``OrderRefused`` with the reason in words.

        A market order's stop and targets given as ``FromFill`` become prices on
        the tick that fills it, counted from its fill; until then they are checked
        (and its lots worked out) from the price it would fill at now.
        """
        entry, lots, level_lots, contract, _, _ = self._checked_order(order, at_ms, "place")
        ticket = self.trade_id_seq
        self.trade_id_seq += 1
        self._orders[ticket] = _PendingRecord(ticket, int(at_ms), order, lots, level_lots, contract)
        return ticket

    def preview(self, order: Order, at_ms: int) -> dict:
        """
        What ``place`` would make of *order* at *at_ms*, without placing it
        (v1.4.0: an order ticket shows it before you place).  A dict of
        ``entry`` (a market order's: the last tick's ask for a buy, bid for a
        sell), ``lots``, ``target_lots`` (each target's), ``margin`` and
        ``commission`` (what its fill would lock and charge there), ``risk`` (the
        money its stop loses on those lots; 0 without a stop) and ``target_r``
        (each target's distance from the entry in R; ``None`` without a stop).
        A market order's ``FromFill`` stop and targets count from that entry: the
        money at risk and the R are the position's, wherever it fills.  The same
        checks as ``place``, which raise ``OrderRefused``.
        """
        entry, lots, level_lots, contract, stop, targets = self._checked_order(
            order, at_ms, "preview"
        )
        margin = hand_margin(lots, entry, contract, self.config)
        commission, _ = hand_commission(lots, entry, contract, self.config)
        distance = abs(entry - stop) if stop is not None else 0.0
        return {
            "entry": entry,
            "lots": lots,
            "target_lots": list(level_lots),
            "margin": margin,
            "commission": commission,
            "risk": lots * contract * distance,
            "target_r": [
                abs(t.price - entry) / distance if distance > 0 else None for t in targets
            ],
        }

    def _checked_order(
        self, order: Order, at_ms: int, name: str
    ) -> tuple[float, float, tuple[float, ...], float, float | None, tuple[Target, ...]]:
        """``place``'s checks: the entry, the lots, each target's lots, the
        contract size, and the stop and targets as prices (a market order's
        ``FromFill`` counted from the entry) of *order* at *at_ms*, or
        ``OrderRefused``."""
        if not isinstance(order, Order):
            raise TypeError(f"{name}() takes an Order, got {order!r}.")
        self._hand_ready(at_ms)
        config = self.config
        bid, ask = self._last_bid, self._last_ask
        buy = order.side == SIDE_BUY
        contract = hand_contract(config)
        if order.kind == ORDER_MARKET:
            entry = ask if buy else bid
            stop, targets = plan_from(buy, entry, order.stop_loss, order.targets, self.digits)
            check_stop_and_targets(buy, stop, targets, *self._now_where(buy))
        else:
            check_order_price(order.side, order.kind, order.price, bid, ask, self.digits)
            entry = order.price
            stop, targets = order.stop_loss, order.targets
            where = f"its price {price_text(entry, self.digits)}"
            check_stop_and_targets(buy, stop, targets, entry, where)
            self._check_expiry(order.expiry, at_ms)
        lots = hand_lots(order.size, entry, stop, self.balance, config)
        level_lots = hand_level_lots(targets, lots, config)
        self._check_margin(lots, entry, contract)
        return entry, lots, level_lots, contract, stop, targets

    @property
    def last_quote(self) -> tuple[float, float] | None:
        """The last tick's ``(bid, ask)``, or ``None`` before the first (v1.4.0)."""
        if self._last_bid is None or self._last_ask is None:
            return None
        return self._last_bid, self._last_ask

    def modify(
        self,
        ticket: int,
        *,
        price=_KEEP,
        stop_loss=_KEEP,
        targets=_KEEP,
        stop_to_entry_after_tp1=_KEEP,
        stop_to_tp1_after_tp2=_KEEP,
        expiry=_KEEP,
        at_ms: int | None = None,
    ) -> None:
        """
        Change a pending order — its price, stop, targets, rules, expiry — or an
        open position — its stop (``None`` takes it away), the targets it has not
        reached yet, its rules.  What is not given stays.  The same checks as
        ``place``: a position's against the price it would close at now (a buy's
        bid, a sell's ask).  A position's change is recorded in its
        ``sl_history`` at *at_ms* (default: the last tick's time).  A strategy's
        position changes its stop only.
        """
        at = self._hand_ready(at_ms)
        config = self.config
        bid, ask = self._last_bid, self._last_ask
        record = self._orders.get(ticket)
        if record is not None:
            buy = record.side == SIDE_BUY
            new_price = record.price if price is _KEEP else price
            if record.kind == ORDER_MARKET:
                if new_price is not None:
                    raise OrderRefused(f"#{ticket} is a market order: it has no price to change")
            else:
                new_price = _price_or_none(new_price, "The price")
                if new_price is None:
                    raise OrderRefused(f"#{ticket} is a {record.kind} order: it needs its price")
                check_order_price(record.side, record.kind, new_price, bid, ask, self.digits)
            market = record.kind == ORDER_MARKET
            if stop_loss is _KEEP:
                new_stop = record.stop_loss
            elif market and isinstance(stop_loss, FromFill):
                if stop_loss.r is not None:
                    raise OrderRefused("A stop counts from the fill by a distance, not in R")
                new_stop = stop_loss
            else:
                new_stop = _price_or_none(stop_loss, "The stop loss")
            new_targets = (
                record.targets if targets is _KEEP else self._targets(targets, from_fill=market)
            )
            if market:
                stop_now, targets_now = plan_from(
                    buy, ask if buy else bid, new_stop, new_targets, self.digits
                )
                check_stop_and_targets(buy, stop_now, targets_now, *self._now_where(buy))
            else:
                where = f"its price {price_text(new_price, self.digits)}"
                check_stop_and_targets(buy, new_stop, new_targets, new_price, where)
            new_expiry = record.expiry if expiry is _KEEP else expiry
            if new_expiry is not None:
                if record.kind == ORDER_MARKET:
                    raise OrderRefused(f"#{ticket} is a market order: it has no expiry")
                new_expiry = int(new_expiry)
                self._check_expiry(new_expiry, at)
            level_lots = hand_level_lots(new_targets, record.lots, config)
            record.price = new_price
            record.stop_loss = new_stop
            record.targets = new_targets
            record.level_lots = level_lots
            record.expiry = new_expiry
            if stop_to_entry_after_tp1 is not _KEEP:
                record.stop_to_entry_after_tp1 = bool(stop_to_entry_after_tp1)
            if stop_to_tp1_after_tp2 is not _KEEP:
                record.stop_to_tp1_after_tp2 = bool(stop_to_tp1_after_tp2)
            return

        pos = self._open_position(ticket)
        if price is not _KEEP:
            raise OrderRefused(f"#{ticket} is a position: its price cannot change")
        if expiry is not _KEEP:
            raise OrderRefused(f"#{ticket} is a position: it has no expiry")
        hand = pos.hand
        if hand is None and (
            targets is not _KEEP
            or stop_to_entry_after_tp1 is not _KEEP
            or stop_to_tp1_after_tp2 is not _KEEP
        ):
            raise OrderRefused(f"#{ticket} is a strategy's position: only its stop can change")
        buy = pos.direction == "long"
        hit = pos.last_rr_hit
        if stop_loss is _KEEP:
            new_stop = pos.stop_loss
        elif isinstance(stop_loss, FromFill):
            raise OrderRefused(f"#{ticket} is a position: its stop is a price, it has filled")
        else:
            new_stop = _price_or_none(stop_loss, "The stop loss")
        if hand is not None:
            ahead = hand.targets[hit:] if targets is _KEEP else self._targets(targets)
            if hit + len(ahead) > MAX_TARGETS:
                raise OrderRefused(
                    f"A position takes at most {MAX_TARGETS} targets: {hit} reached already"
                )
        else:
            ahead = ()
        check_stop_and_targets(buy, new_stop, ahead, *self._now_where(buy), first=hit + 1)
        if hand is not None:
            if targets is not _KEEP:
                level_lots = hand_level_lots(
                    ahead, hand.lots_opened, config, first=hit + 1, open_lots=pos.size
                )
                hand.targets = hand.targets[:hit] + ahead
                hand.level_lots = hand.level_lots[:hit] + level_lots
                pos.tp_level_prices = [t.price for t in hand.targets]
                pos.next_tp = ahead[0].price if ahead else None
                pos.take_profit = hand.targets[0].price if hand.targets else None
            if stop_to_entry_after_tp1 is not _KEEP:
                hand.stop_to_entry_after_tp1 = bool(stop_to_entry_after_tp1)
            if stop_to_tp1_after_tp2 is not _KEEP:
                hand.stop_to_tp1_after_tp2 = bool(stop_to_tp1_after_tp2)
        moved = new_stop != pos.stop_loss or targets is not _KEEP
        pos.stop_loss = new_stop
        if moved:
            pos.sl_history.append({"time": at, "sl": pos.stop_loss, "next_tp": pos.next_tp})

    def close(self, ticket: int, lots: float | None = None) -> None:
        """
        Close an open position, all of it (*lots* ``None``) or part: at the next
        tick, as a market order closes — a buy at the bid, a sell at the ask.
        A part is at least ``volume_min``, a multiple of ``volume_step``, and
        leaves nothing or at least ``volume_min`` open.  The close is a
        ``ClosedTrade`` with the position's ``trade_id``: ``"hand"`` when nothing
        is left, ``"hand_part"`` otherwise.
        """
        self._hand_ready(None)
        pos = self._open_position(ticket)
        config = self.config
        queued = [part for t, part in self._closing if t == ticket]
        if any(part is None for part in queued):
            raise OrderRefused(f"#{ticket} is closing already")
        available = round(pos.size - sum(queued), 10)
        if lots is None:
            self._closing.append((ticket, None))
            return
        lots = float(lots)
        check_volume(lots, config)
        step = config.volume_step
        if lots > available + 1e-9:
            raise OrderRefused(
                f"{lots_text(lots, step)} lots is more than the {lots_text(available, step)} "
                f"lots #{ticket} has open"
            )
        left = round(available - lots, 10)
        vmin = config.volume_min
        if left > SIZE_EPSILON and vmin is not None and left < vmin * (1.0 - 1e-9):
            raise OrderRefused(
                f"Closing {lots_text(lots, step)} of {lots_text(available, step)} lots would "
                f"leave {lots_text(left, step)}, below the minimum {lots_text(vmin, step)}"
            )
        self._closing.append((ticket, None if left <= SIZE_EPSILON else lots))

    def cancel(self, ticket: int) -> None:
        """Cancel a pending order (a position is closed, not cancelled)."""
        self._hand_ready(None)
        record = self._orders.pop(ticket, None)
        if record is None:
            self._open_position(ticket)  # unknown → refused; a position → below
            raise OrderRefused(f"#{ticket} is a position: close it")
        self._event(ticket, self._last_ts, "cancelled", record.price, record.lots, "by hand")

    def enter(
        self,
        ticket: int,
        side: str,
        price: float,
        lots: float,
        at_ms: int,
        *,
        stop_loss: float | None = None,
        targets: tuple[Target, ...] = (),
        stops_after: tuple[str | None, ...] = (),
        kind: str = ORDER_MARKET,
        comment: str = "",
    ) -> None:
        """
        Open a position as a fill that is known already (v1.4.0: a manual
        backtest's what-if opens each trade where it filled, and manages it
        another way).

        *ticket*, *side*, *price* and *lots* are the fill's, *at_ms* its tick: the
        last one stepped.  Nothing is checked and the margin never refuses it — the
        entry happened; its margin and commission are a fill's (``hand_margin``,
        ``hand_commission``).  Each of *targets* closes its share of *lots*
        (``scenario_level_lots``: rounded down to the lot step, nothing under the
        minimum, all of it where less than the minimum would be left), the last one
        what is left.  *stops_after* says what the stop does once each target is
        reached: ``"entry"``, ``"previous"`` (to the target before it) or ``None``
        (it stays).  The stop and the targets are walked from the next tick.
        """
        at = self._hand_ready(at_ms)
        if side not in (SIDE_BUY, SIDE_SELL):
            raise ValueError(f"enter(): side must be 'buy' or 'sell', got {side!r}.")
        if ticket in self._orders or any(p.trade_id == ticket for p in self.open_positions):
            raise ValueError(f"enter(): #{ticket} is open already.")
        price, lots = float(price), float(lots)
        if not price > 0 or not lots > 0:
            raise ValueError(f"enter(): a fill of {lots!r} lots at {price!r}.")
        targets = self._targets(targets)
        rules = tuple(stops_after)
        if len(rules) > len(targets) or any(rule not in STOP_RULES for rule in rules):
            raise ValueError(
                f"enter(): stops_after holds one of {STOP_RULES} per target, got {rules!r}."
            )
        rules += (None,) * (len(targets) - len(rules))
        config = self.config
        contract = hand_contract(config)
        margin = hand_margin(lots, price, contract, config)
        commission, exit_rate = hand_commission(lots, price, contract, config)
        level_lots = scenario_level_lots([t.share for t in targets], lots, config)
        stop = _price_or_none(stop_loss, "The stop loss")
        pos = self._hand_position(
            ticket, side, kind, price, at, lots, contract, stop, targets, level_lots,
            (False, False, rules), exit_rate, comment, margin, commission,
        )  # fmt: skip
        self.open_positions.append(pos)
        self.wallet -= margin + commission
        self.trade_id_seq = max(self.trade_id_seq, ticket + 1)

    @property
    def orders(self) -> list[PendingOrder]:
        """The pending hand orders, by ticket."""
        return [
            self._orders[t].snapshot(self.last_quote, self.digits) for t in sorted(self._orders)
        ]

    @property
    def positions(self) -> list[OpenPosition]:
        """The open positions at the last tick (or candle), in the order they opened."""
        return [self._position_snapshot(pos) for pos in self.open_positions]

    @property
    def margin(self) -> float:
        """The margin the open positions lock."""
        return sum(pos.margin_amount for pos in self.open_positions)

    @property
    def balance(self) -> float:
        """The balance, as MetaTrader shows it: the money of every closed trade and
        every commission charged, without the open positions' profit."""
        return self.wallet + self.margin

    @property
    def equity(self) -> float:
        """The balance plus the open positions' profit at the last tick: a buy at
        the bid, a sell at the ask."""
        return self.balance + self._unrealised()

    @property
    def free_margin(self) -> float:
        """The equity less the margin: what a new order's margin must fit in."""
        return self.wallet + self._unrealised()

    # -- the tick ------------------------------------------------------

    def _step_tick(self, tick, signals, exit_signals) -> list[ClosedTrade]:
        """``step`` for a tick ``{"timestamp", "bid", "ask"}`` (v1.4.0)."""
        if signals or exit_signals:
            raise ValueError(
                "SimulationStepper: a tick carries no signals: a strategy's signals come "
                "with its candles."
            )
        config = self.config
        ts = int(tick["timestamp"])
        bid = float(tick["bid"])
        ask = tick.get("ask") if hasattr(tick, "get") else None
        ask = bid + config.spread if ask is None else float(ask)
        if is_classic(config):
            # 1.3.0's rules know candles only: a tick is a candle of one price
            return self.step({"timestamp": ts, "open": bid, "high": bid, "low": bid, "close": bid})

        spread = ask - bid
        open_positions = self.open_positions
        closed_trades = self.closed_trades
        closed_before = len(closed_trades)
        wallet = self.wallet

        # 1. Pending orders past their expiry
        for ticket in sorted(self._orders):
            record = self._orders[ticket]
            if record.expiry is not None and ts >= record.expiry:
                del self._orders[ticket]
                self._event(ticket, ts, "expired", record.price, record.lots)

        # 2. Closes asked for by hand since the last tick: at this tick's price
        for ticket, lots in self._closing:
            pos = next((p for p in open_positions if p.trade_id == ticket), None)
            if pos is None:
                continue  # a stop or a target came first
            price = closing_price(pos.direction, bid, spread, config)
            whole = lots is None or lots >= pos.size - SIZE_EPSILON
            reason = CLOSE_REASON_HAND if whole else CLOSE_REASON_HAND_PARTIAL
            size = pos.size if whole else lots
            ct = make_closed_trade(pos, price, reason, ts, config, size)
            wallet += ct.margin_amount + ct.gross_pnl - hand_exit_fee(pos, price, size)
            closed_trades.append(ct)
            apply_partial_close(pos, size)
            if pos.hand is not None:
                pos.size = round(pos.size, 10)
            if pos.size <= SIZE_EPSILON:
                open_positions.remove(pos)
        self._closing.clear()

        # 3. The stops and targets of what was open before this tick: a path of
        #    one point, through _engine.check_close (a program's hook sees bids)
        newly_closed: list[_InternalPosition] = []
        for pos in open_positions:
            pos.bar_rising = True
            pos.bar_spread = spread
            events = check_close(pos, bid, bid, bid, bid, config, ts)
            for exit_price, reason, closed_size in events:
                ct = make_closed_trade(pos, exit_price, reason, ts, config, closed_size)
                wallet += ct.margin_amount + ct.gross_pnl
                if pos.hand is not None:
                    wallet -= hand_exit_fee(pos, exit_price, closed_size)
                closed_trades.append(ct)
                apply_partial_close(pos, closed_size)
                if pos.hand is not None:
                    pos.size = round(pos.size, 10)
            if pos.size <= SIZE_EPSILON:
                newly_closed.append(pos)
        for pos in newly_closed:
            open_positions.remove(pos)
        for pos in open_positions:
            pos.update_excursion(closing_price(pos.direction, bid, spread, config))

        # 4. The orders this tick triggers fill at its price
        for ticket in sorted(self._orders):
            record = self._orders[ticket]
            fill = order_fill_price(record.side, record.kind, record.price, bid, ask)
            if fill is not None:
                del self._orders[ticket]
                wallet = self._fill(record, fill, ts, wallet, bid, spread)

        # 5. Equity snapshot
        if self.record_balance_history:
            unrealised = sum(
                p.unrealised_pnl(closing_price(p.direction, bid, spread, config))
                for p in open_positions
            )
            equity = wallet + sum(p.margin_amount for p in open_positions) + unrealised
            self.balance_history.append({"timestamp": ts, "wallet": wallet, "equity": equity})

        self.wallet = wallet
        self._last_ts = ts
        self._last_close = bid
        self._last_spread = spread
        self._last_bid = bid
        self._last_ask = ask
        return closed_trades[closed_before:]

    def _fill(
        self, record: _PendingRecord, fill: float, ts: int, wallet: float, bid: float, spread: float
    ) -> float:
        """Open the position *record* fills at *fill*; cancel it when its margin
        no longer fits the free margin.  A market order's ``FromFill`` stop and
        targets become prices here, counted from *fill*.  Returns the wallet."""
        config = self.config
        lots, contract = record.lots, record.contract
        try:
            stop, targets = plan_from(
                record.side == SIDE_BUY, fill, record.stop_loss, record.targets, self.digits
            )
        except OrderRefused as refused:  # a price under 0 at this fill
            self._event(record.ticket, ts, "cancelled", fill, lots, str(refused))
            return wallet
        margin = hand_margin(lots, fill, contract, config)
        commission, exit_rate = hand_commission(lots, fill, contract, config)
        free = wallet + sum(
            p.unrealised_pnl(closing_price(p.direction, bid, spread, config))
            for p in self.open_positions
        )
        if margin + commission > free + 1e-9:
            reason = self._margin_text(margin + commission, free)
            self._event(record.ticket, ts, "cancelled", fill, lots, reason)
            return wallet
        pos = self._hand_position(
            record.ticket,
            record.side,
            record.kind,
            fill,
            ts,
            lots,
            contract,
            stop,
            targets,
            list(record.level_lots),
            (record.stop_to_entry_after_tp1, record.stop_to_tp1_after_tp2, None),
            exit_rate,
            record.comment,
            margin,
            commission,
        )
        self.open_positions.append(pos)
        self._event(record.ticket, ts, "filled", fill, lots)
        return wallet - margin - commission

    def _hand_position(
        self,
        ticket: int,
        side: str,
        kind: str,
        fill: float,
        ts: int,
        lots: float,
        contract: float,
        stop: float | None,
        targets: tuple[Target, ...],
        level_lots: list,
        rules: tuple,
        exit_rate: float | None,
        comment: str,
        margin: float,
        commission: float,
    ) -> _InternalPosition:
        """A hand position filled at *fill* on the tick *ts* (an order's fill, or a
        what-if's entry).  *rules* is ``(stop_to_entry_after_tp1,
        stop_to_tp1_after_tp2, stops_after)``."""
        risk = lots * contract * abs(fill - stop) if stop is not None else 0.0
        metadata = {"order": kind}
        if comment:
            metadata["comment"] = comment
        pos = _InternalPosition(
            trade_id=ticket,
            symbol=self._symbol,
            direction="long" if side == SIDE_BUY else "short",
            entry_price=fill,
            raw_entry_price=fill,
            stop_loss=stop if stop is not None else fill,
            take_profit=targets[0].price if targets else None,
            margin_amount=margin,
            risk_amount=risk,
            size=lots,
            open_time=ts,
            open_commission=commission,
            signal_metadata=metadata,
            signal_candle_index=0,
            tp_level_prices=[t.price for t in targets],
        )
        if stop is None:
            pos.stop_loss = None
            pos.initial_stop_loss = None
            pos.sl_distance = 0.0
        pos.pnl_per_price_unit = lots * contract
        to_entry, to_tp1, stops_after = rules
        pos.hand = _HandPlan(
            kind,
            targets,
            level_lots,
            to_entry,
            to_tp1,
            lots,
            contract,
            exit_rate,
            comment,
            stops_after,
        )
        pos.sl_history.append({"time": ts, "sl": stop, "next_tp": pos.next_tp})
        return pos

    # -- helpers -------------------------------------------------------

    def _event(
        self, ticket: int, time: int, event: str, price: float | None, lots: float, reason: str = ""
    ) -> None:
        """One entry of ``order_events``."""
        self.order_events.append(
            {
                "ticket": ticket,
                "time": time,
                "event": event,
                "price": price,
                "lots": lots,
                "reason": reason,
            }
        )

    def _hand_ready(self, at_ms: int | None) -> int:
        """Refuse a hand action the stepper cannot take; the action's time."""
        if self._finalized:
            raise RuntimeError("SimulationStepper: finalized: it takes no more orders.")
        if is_classic(self.config):
            raise OrderRefused(
                "Hand orders follow MetaTrader's rules: SimulateConfig(rules='metatrader')."
            )
        if self._last_bid is None:
            raise OrderRefused(
                "No tick yet: hand orders fill on ticks, step({'timestamp', 'bid', 'ask'}) first."
            )
        if at_ms is None:
            return int(self._last_ts)
        if int(at_ms) < self._last_ts:
            raise ValueError(
                f"SimulationStepper: at_ms {int(at_ms)} is before the last tick ({self._last_ts})."
            )
        return int(at_ms)

    def _now_where(self, buy: bool) -> tuple[float, str]:
        """Where a position closes now — a buy at the bid, a sell at the ask — and
        its name in a refusal."""
        if buy:
            return self._last_bid, f"the bid {price_text(self._last_bid, self.digits)}"
        return self._last_ask, f"the ask {price_text(self._last_ask, self.digits)}"

    def _check_expiry(self, expiry: int | None, at_ms: int) -> None:
        if expiry is not None and expiry <= int(at_ms):
            raise OrderRefused("The expiry must be later than the time the order is placed")

    def _check_margin(self, lots: float, price: float, contract: float) -> None:
        margin = hand_margin(lots, price, contract, self.config)
        commission, _ = hand_commission(lots, price, contract, self.config)
        free = self.free_margin
        if margin + commission > free + 1e-9:
            raise OrderRefused(self._margin_text(margin + commission, free))

    def _margin_text(self, needs: float, free: float) -> str:
        return (
            f"Not enough free margin: needs {money_text(needs, self.currency)}, "
            f"free {money_text(free, self.currency)}"
        )

    @staticmethod
    def _targets(targets, *, from_fill: bool = False) -> tuple[Target, ...]:
        """Targets given by hand; ``FromFill`` ones only where *from_fill* (a market
        order's, before it fills)."""
        out = tuple(targets or ())
        if len(out) > MAX_TARGETS:
            raise OrderRefused(f"A position takes at most {MAX_TARGETS} targets")
        for target in out:
            if not isinstance(target, Target):
                raise OrderRefused(f"Targets must be Target values, got {target!r}")
            if not from_fill and isinstance(target.price, FromFill):
                raise OrderRefused(
                    "Only a market order's targets count from its fill: give this one a price"
                )
        return out

    def _open_position(self, ticket: int) -> _InternalPosition:
        for pos in self.open_positions:
            if pos.trade_id == ticket:
                return pos
        if ticket in self._orders:
            raise OrderRefused(f"#{ticket} is a pending order: cancel it")
        raise OrderRefused(f"#{ticket} is not an open order or position of this account")

    def _unrealised(self) -> float:
        if self._last_close is None:
            return 0.0
        return sum(
            p.unrealised_pnl(
                closing_price(p.direction, self._last_close, self._last_spread, self.config)
            )
            for p in self.open_positions
        )

    def _position_snapshot(self, pos: _InternalPosition) -> OpenPosition:
        hand = pos.hand
        if self._last_close is None:
            price_now, profit = None, 0.0
        else:
            price_now = closing_price(
                pos.direction, self._last_close, self._last_spread, self.config
            )
            profit = pos.unrealised_pnl(price_now)
        risk = pos.risk_amount
        if hand is not None:
            targets = hand.targets
        else:
            targets = tuple(Target(price) for price in pos.tp_level_prices)
        return OpenPosition(
            ticket=pos.trade_id,
            time=pos.open_time,
            side="buy" if pos.direction == "long" else "sell",
            kind=hand.kind if hand is not None else "signal",
            lots=round(pos.size, 10),
            lots_opened=hand.lots_opened if hand is not None else pos.original_size,
            price=pos.entry_price,
            stop_loss=pos.stop_loss,
            targets=targets,
            targets_hit=pos.last_rr_hit,
            stop_to_entry_after_tp1=hand.stop_to_entry_after_tp1 if hand is not None else False,
            stop_to_tp1_after_tp2=hand.stop_to_tp1_after_tp2 if hand is not None else False,
            price_now=price_now,
            profit=profit,
            risk=risk,
            profit_r=profit / risk if risk > 0 else None,
            margin=pos.margin_amount,
            commission=pos.open_commission,
            comment=hand.comment if hand is not None else "",
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

class Simulate:
    """
    Backtesting engine for a single strategy/config pair.

    Parameters
    ----------
    config : SimulateConfig
        Full simulation configuration (costs, sizing, TP/SL mode, etc.).

    Usage
    -----
    ::

        config = SimulateConfig(
            initial_balance=10_000,
            leverage=10,
            risk_per_trade=1.0,
            tp_mode="multi_rr",
            tp_levels=[1.0, 2.0, 3.0],
        )
        strategy = MyStrategy()
        result   = strategy.run(data)        # StrategyResult

        sim    = Simulate(config)
        report = sim.run(result)             # SimulateReport

    Or build from a config dict::

        cfg = {"initial_balance": 10_000, "tp_mode": "fixed_rr", "tp_rr": 2.0}
        report = Simulate(SimulateConfig(**cfg)).run(result)
    """

    def __init__(self, config: SimulateConfig) -> None:
        self.config = config

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def run(self, strategy_result: StrategyResult) -> SimulateReport:
        """
        Replay *strategy_result* candle-by-candle and produce a report.

        Parameters
        ----------
        strategy_result : StrategyResult
            Output of ``BaseStrategy.run(data, mode=StrategyMode.BACKTEST)``.
            Must contain the primary timeframe specified in
            ``self.config.primary_timeframe``.

        Returns
        -------
        SimulateReport
            Fully computed report (no further processing required).

        Raises
        ------
        ValueError
            When ``primary_timeframe`` is not found in ``strategy_result.data``.
        """
        config = self.config
        tf = config.primary_timeframe

        if tf not in strategy_result.data:
            available = sorted(strategy_result.data.keys())
            raise ValueError(
                f"Simulate: primary_timeframe '{tf}' not found in "
                f"strategy_result.data. Available: {available}"
            )

        primary_df = strategy_result.data[tf]

        if primary_df.empty:
            raise ValueError(
                f"Simulate: data['{tf}'] is empty — nothing to simulate."
            )

        # Validate required OHLCV columns
        _required = {"timestamp", "open", "high", "low", "close"}
        missing = _required - set(primary_df.columns)
        if missing:
            raise ValueError(
                f"Simulate: data['{tf}'] is missing columns: {sorted(missing)}"
            )

        # Index signals by candle position for O(1) lookup
        signals_by_idx: dict[int, list] = {}
        for sig in strategy_result.signals:
            signals_by_idx.setdefault(sig.candle_index, []).append(sig)

        exits_by_idx: dict[int, list] = {}
        for ex in strategy_result.exit_signals:
            exits_by_idx.setdefault(ex.candle_index, []).append(ex)

        report = self._simulate_loop(
            primary_df, signals_by_idx, exits_by_idx, config
        )

        # ------------------------------------------------------------------
        # Post-simulation rendering (v0.7.0)
        # Runs only when the caller has enabled show_chart / report_mode.
        # ------------------------------------------------------------------
        self._render_post_simulation(report, strategy_result)

        return report

    # ------------------------------------------------------------------
    # Post-simulation visualisation
    # ------------------------------------------------------------------

    def _render_post_simulation(
        self,
        report: SimulateReport,
        strategy_result: StrategyResult,
    ) -> None:
        """
        Open the candle chart and/or the report page after a simulation run.

        Called automatically by ``run()`` when the config has
        ``show_chart=True`` or ``report_mode != "none"``.

        v0.7.4 fix
        ----------
        Both servers (chart and report) run in daemon threads.  Daemon threads
        are killed the moment the Python process's main thread exits, which
        previously caused the browser tabs to show "disconnected" immediately
        after the user's script finished (e.g. after printing stats and saving
        history).

        The fix: register an ``atexit`` handler that blocks with
        ``while True: sleep(1)`` after all user code has run.  ``atexit``
        handlers execute *before* daemon threads are killed, so the servers
        stay up until the user presses Ctrl+C.
        """
        config = self.config
        tf = config.primary_timeframe

        chart = None
        chart_server = None
        report_server = None
        has_browser_ui = False

        # ---- 1. Build candle chart with positions ----
        if config.show_chart:
            chart, chart_server = self._build_simulation_chart(
                strategy_result, report, tf
            )
            has_browser_ui = True

        # ---- 2. Report page ----
        if config.report_mode != REPORT_MODE_NONE:
            report_server = self._render_report(
                report, strategy_result, chart, chart_server
            )
            # report_server is None for save-only mode (no browser tab)
            if report_server is not None:
                has_browser_ui = True

        # ---- 3. Keep process alive while browser tabs are open ----
        if has_browser_ui:
            _register_keep_alive()

    def _build_simulation_chart(
        self,
        strategy_result: StrategyResult,
        report: SimulateReport,
        tf: str,
    ):
        """
        Build and show an interactive candle chart with position boxes and
        strategy drawings.  Returns (Chart, ChartServer) tuple.
        """
        import time as _time

        from ..visual import Chart
        from ..visual.indicator_renderer import (
            add_simulation_positions,
            add_strategy_drawings,
        )

        primary_df = strategy_result.data[tf]

        chart = Chart(
            title=f"{self.config.symbol or ''} — Simulation Chart ({tf})",
        )
        chart.set_data(primary_df)

        # Pre-load caller-requested indicators (SimulateConfig.chart_indicators).
        # All maths run in the backend here, before the chart is shown; the
        # series appear automatically and stay editable from the chart toolbar.
        for spec in getattr(self.config, "chart_indicators", None) or []:
            try:
                chart.add_indicator_spec(dict(spec))
            except Exception as exc:  # a bad spec must never abort the chart
                import warnings
                warnings.warn(f"chart_indicators: skipped {spec!r} ({exc})")

        # Add strategy-defined drawings (support/resistance, signal zones, etc.)
        if strategy_result.drawings:
            add_strategy_drawings(chart, strategy_result)

        # Add position boxes (and dynamic SL/TP lines for multi_rr / trailing)
        add_simulation_positions(chart, report, opacity=0.15, config=self.config)

        # Show chart (non-blocking so report can open simultaneously)
        chart.show(block=False)

        # Give server a moment to start
        _time.sleep(0.4)

        return chart, chart._server

    def _render_report(
        self,
        report: SimulateReport,
        strategy_result: StrategyResult,
        chart,
        chart_server,
    ):
        """Build and display/save the report page.

        Returns
        -------
        ReportServer | None
            The running server when a browser tab is opened
            (``report_mode`` is ``"webpage"`` or ``"both"``);
            ``None`` for save-only mode (no browser UI to keep alive).
        """
        import time as _time

        from ..report._builder import build_report_payload
        from ..report._display import save_report_html
        from ..report._server import ReportServer

        config = self.config

        payload = build_report_payload(report)

        # Patch payload with chart connection info
        if chart is not None and chart_server is not None:
            payload["has_chart"] = True
            payload["chart_port"] = getattr(chart_server, "port", None)

        open_browser = config.report_mode in (REPORT_MODE_WEBPAGE, REPORT_MODE_BOTH)
        save_file    = config.report_mode in (REPORT_MODE_SAVE, REPORT_MODE_BOTH)

        # Callback: when user clicks a trade in the report, navigate the chart
        def _on_open_chart(trade_id: int) -> None:
            if chart is None:
                return
            marker = next(
                (m for m in report.trade_markers if m["trade_id"] == trade_id), None
            )
            if marker:
                chart.navigate_to_candle(marker["open_time"])

        report_server = None
        if open_browser:
            report_server = ReportServer(
                title=f"AlgoTradeKit Report — {config.config_id}",
                on_open_chart=_on_open_chart if chart else None,
            )
            report_server.start(open_browser=True)
            _time.sleep(0.3)
            report_server.set_report_data(payload)

        if save_file:
            out_path = save_report_html(report, path=config.report_save_path)
            print(f"[AlgoTradeKit] Report saved → {out_path}")

        return report_server

    # ------------------------------------------------------------------
    # Core loop — batch driver of the step-driven engine (v1.0.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _simulate_loop(
        primary_df,
        signals_by_idx: dict[int, list],
        exits_by_idx: dict[int, list],
        config: SimulateConfig,
        initial_wallet: float | None = None,
        initial_trade_id: int = 0,
    ) -> SimulateReport:
        """
        Batch candle-by-candle simulation over a recorded DataFrame.

        Thin driver of ``SimulationStepper``: feeds every row (with the
        signals indexed at that candle position) through ``step()``, closes
        leftovers via ``finalize()``, and returns ``build_report()`` — so
        batch and step-driven results are identical by construction.
        """
        stepper = SimulationStepper(
            config,
            initial_wallet=initial_wallet,
            initial_trade_id=initial_trade_id,
        )

        for candle_idx, row in enumerate(primary_df.itertuples(index=False)):
            stepper.step(
                {
                    "timestamp": row.timestamp,
                    "open": row.open,
                    "high": row.high,
                    "low": row.low,
                    "close": row.close,
                },
                signals_by_idx.get(candle_idx, ()),
                exits_by_idx.get(candle_idx, ()),
            )

        stepper.finalize()
        return stepper.build_report()
