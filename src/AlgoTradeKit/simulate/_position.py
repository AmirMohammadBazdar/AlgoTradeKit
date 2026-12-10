"""
AlgoTradeKit.simulate._position
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Position types used internally by the simulation engine.

_InternalPosition
    Mutable object that tracks an open position through the simulation loop.
    Holds all live state: current SL, trailing peak, multi-RR progress, etc.
    Not exposed in the public API.

ClosedTrade
    Immutable, JSON-serialisable record of a completed trade.  This is what
    ends up in ``SimulateReport.closed_trades`` and is consumed by the report
    module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ._orders import STOP_TO_ENTRY, STOP_TO_PREVIOUS

if TYPE_CHECKING:
    from ._config import SimulateConfig

# ---------------------------------------------------------------------------
# Close reason constants
# ---------------------------------------------------------------------------

CLOSE_REASON_SL = "sl"              # Stop-loss hit
CLOSE_REASON_TP = "tp"              # Take-profit hit (final level)
CLOSE_REASON_TP_PARTIAL = "tp_rr"  # Intermediate TP level hit (multi-RR)
CLOSE_REASON_RF = "rf"              # Risk-free / break-even SL hit
CLOSE_REASON_FC = "force_close"     # Force-closed by ExitSignal
CLOSE_REASON_EOD = "end_of_data"    # Position open at last candle — closed at market
CLOSE_REASON_HAND = "hand"  # Closed by hand: nothing left open (v1.4.0)
CLOSE_REASON_HAND_PARTIAL = "hand_part"  # Closed by hand in part: the rest still open (v1.4.0)


# ---------------------------------------------------------------------------
# _HandPlan  (mutable, private) — a hand position's own plan (v1.4.0)
# ---------------------------------------------------------------------------


class _HandPlan:
    """
    What a position opened by a hand order (``SimulationStepper.place``, v1.4.0)
    carries of its own, where a strategy's position follows the config.

    Attributes
    ----------
    kind : str
        The order that opened it: ``"market"``, ``"limit"`` or ``"stop"``.
    targets : tuple[Target, ...]
        Every target as it stands, the reached ones first (``pos.last_rr_hit``
        counts them); ``pos.tp_level_prices`` holds their prices.
    level_lots : list[float | None]
        The lots each target closes, worked out from its share of
        ``lots_opened`` when the order was placed; ``None`` for the last: the rest.
        (A what-if's position, ``SimulationStepper.enter``: 0 for a target that
        closes nothing, ``None`` for one that closes the rest.)
    stop_to_entry_after_tp1, stop_to_tp1_after_tp2 : bool
        The position's stop rules.
    stops_after : tuple[str | None, ...] | None
        One stop rule per target (v1.4.0, a what-if's position:
        ``SimulationStepper.enter``): what the stop does once that target is
        reached — ``"entry"``, ``"previous"`` (to the target before it) or
        ``None`` (it stays).  ``None`` — the two switches above say it.
    lots_opened : float
        The lots filled.
    contract : float
        Units of the asset in one lot.
    exit_fee_rate : float | None
        A percentage commission's rate, charged again on each exit's value (the
        entry's is charged at the fill); ``None`` — the commission is all charged
        at the fill.
    comment : str
        The order's comment.
    """

    __slots__ = (
        "kind",
        "targets",
        "level_lots",
        "stop_to_entry_after_tp1",
        "stop_to_tp1_after_tp2",
        "lots_opened",
        "contract",
        "exit_fee_rate",
        "comment",
        "stops_after",
    )

    def __init__(
        self,
        kind: str,
        targets: tuple,
        level_lots: list,
        stop_to_entry_after_tp1: bool,
        stop_to_tp1_after_tp2: bool,
        lots_opened: float,
        contract: float,
        exit_fee_rate: float | None,
        comment: str,
        stops_after: tuple | None = None,
    ) -> None:
        self.kind = kind
        self.targets = targets
        self.level_lots = level_lots
        self.stop_to_entry_after_tp1 = stop_to_entry_after_tp1
        self.stop_to_tp1_after_tp2 = stop_to_tp1_after_tp2
        self.lots_opened = lots_opened
        self.contract = contract
        self.exit_fee_rate = exit_fee_rate
        self.comment = comment
        self.stops_after = stops_after

    def stop_after(self, level: int) -> str | None:
        """What the stop does once target *level* is reached (0 for TP1):
        ``"entry"``, ``"previous"`` (to the target before it) or ``None`` (it
        stays).  Without ``stops_after``: to the entry after TP1 when
        ``stop_to_entry_after_tp1``, to TP1 after TP2 when ``stop_to_tp1_after_tp2``."""
        if self.stops_after is not None:
            return self.stops_after[level] if level < len(self.stops_after) else None
        if level == 0 and self.stop_to_entry_after_tp1:
            return STOP_TO_ENTRY
        if level == 1 and self.stop_to_tp1_after_tp2:
            return STOP_TO_PREVIOUS
        return None


# ---------------------------------------------------------------------------
# _InternalPosition  (mutable, private)
# ---------------------------------------------------------------------------

class _InternalPosition:
    """
    Live state of an open position inside the simulation engine.

    This is an internal class; users see only ``ClosedTrade`` in the report.

    Parameters
    ----------
    trade_id : int
        Sequential trade identifier assigned by the engine.
    symbol : str
        Instrument, e.g. ``"btcusdt"`` or ``"eurusd"``.
    direction : str
        ``"long"`` or ``"short"``.
    entry_price : float
        Actual fill price: the signal's price plus the spread for a buy (the
        ask); for a sell the signal's price under MetaTrader's rules (the bid),
        minus the spread under ``rules="classic"``.
    raw_entry_price : float
        Signal's ``entry_price`` before spread is applied.
    stop_loss : float
        Current stop-loss price (may trail or move on TP hit).
    initial_stop_loss : float
        Original SL price at entry — never changes.
    take_profit : float | None
        Current TP target.  ``None`` in ``"multi_rr"`` mode (uses ``next_tp``).
    margin_amount : float
        Capital locked as margin (deducted from wallet on open).
    risk_amount : float
        Dollar amount that would be lost if initial SL is hit.
    size : float
        Position size: base-asset units for exchange, lots for MT5.
        Shrinks over time if partial closes occur (multi-RR with
        ``tp_level_close_fractions``); see ``original_size``.
    original_size : float
        ``size`` at the moment the position was opened — never changes.
        Used to translate ``tp_level_close_fractions`` (fractions of the
        *original* size) into absolute amounts at each partial close.
    open_time : int
        Candle open-time in UTC ms.
    open_commission : float
        Commission charged at entry.
    sl_distance : float
        ``|entry_price - initial_stop_loss|`` — used in PnL and sizing calcs.
    pnl_per_price_unit : float
        ``risk_amount / sl_distance`` — scales price move to dollar PnL.
    peak_price : float
        Most favourable price seen since entry (for trailing SL and posbox).
        Under MetaTrader's rules a sell's prices are asks: its peak is the
        lowest ask.
    next_tp : float | None
        In ``"multi_rr"`` mode: the next TP level price to watch for.
    last_rr_hit : int
        How many TP levels have been hit so far (starts at 0).
    signal_metadata : dict
        Original signal metadata forwarded to the closed-trade record.
    signal_candle_index : int
        ``Signal.candle_index`` — used for report visual linking.
    sl_history : list
        Ordered list of SL-state snapshots, each as a dict::

            {"time": int, "sl": float, "next_tp": float | None}

        Populated at position open and whenever the SL moves (multi-RR TP
        hit or trailing update).  Consumed by the visual module to draw
        dynamic SL/TP line segments on the candle chart.  A candle adds at
        most one trailing record, holding where the trail ended in it.
    bar_rising : bool | None
        The candle being walked (v1.4.0, MetaTrader's rules): whether it goes
        to its low first.  ``SimulationStepper`` sets it before each
        ``check_close``, so a program that replaces ``_engine.check_close``
        and hands a position on to the library's ``check_close`` walks the
        candle the same way.  ``None`` — read from the candle itself (a
        candle with ``close == open`` then counts as rising).
    bar_spread : float | None
        That candle's spread (v1.4.0), set the same way: ``ask − close`` of a
        candle that carries an ``ask``, else the config's.  ``None`` — the
        config's ``spread``.
    hand : _HandPlan | None
        A position opened by a hand order (v1.4.0): its own targets, their lots,
        its stop rules and its commission; ``None`` for a strategy's position,
        which follows the config.  A hand position may have no stop
        (``stop_loss`` ``None``).
    """

    __slots__ = (
        "trade_id", "symbol", "direction",
        "entry_price", "raw_entry_price",
        "stop_loss", "initial_stop_loss",
        "take_profit",
        "margin_amount", "risk_amount", "size", "original_size",
        "open_time", "open_commission",
        "sl_distance", "pnl_per_price_unit",
        "peak_price",
        "next_tp", "last_rr_hit",
        "signal_metadata", "signal_candle_index",
        "tp_level_prices",          # list[float] — cached TP price levels (multi_rr)
        "risk_free_triggered",      # bool — break-even already activated?
        "_max_favourable",          # float — best unrealised PnL seen
        "_max_adverse",             # float — worst unrealised PnL seen (abs)
        "sl_history",               # list[dict] — SL-state change log (v0.7.4)
        "bar_rising",  # bool | None — the walked candle's way (v1.4.0)
        "bar_spread",  # float | None — the walked candle's spread (v1.4.0)
        "hand",  # _HandPlan | None — a hand position's own plan (v1.4.0)
    )

    def __init__(
        self,
        trade_id: int,
        symbol: str,
        direction: str,
        entry_price: float,
        raw_entry_price: float,
        stop_loss: float,
        take_profit: float | None,
        margin_amount: float,
        risk_amount: float,
        size: float,
        open_time: int,
        open_commission: float,
        signal_metadata: dict[str, Any],
        signal_candle_index: int,
        tp_level_prices: list[float],
    ) -> None:
        self.trade_id = trade_id
        self.symbol = symbol
        self.direction = direction
        self.entry_price = entry_price
        self.raw_entry_price = raw_entry_price
        self.stop_loss = stop_loss
        self.initial_stop_loss = stop_loss
        self.take_profit = take_profit
        self.margin_amount = margin_amount
        self.risk_amount = risk_amount
        self.size = size
        self.original_size = size
        self.open_time = open_time
        self.open_commission = open_commission
        self.sl_distance = abs(entry_price - stop_loss)
        self.pnl_per_price_unit = risk_amount / self.sl_distance if self.sl_distance > 0 else 0.0
        self.peak_price = entry_price
        self.next_tp: float | None = tp_level_prices[0] if tp_level_prices else None
        self.last_rr_hit: int = 0
        self.signal_metadata = signal_metadata
        self.signal_candle_index = signal_candle_index
        self.tp_level_prices: list[float] = tp_level_prices
        self.risk_free_triggered: bool = False
        self._max_favourable: float = 0.0
        self._max_adverse: float = 0.0
        # SL history — initialised with the entry state (v0.7.4)
        self.sl_history: list = []
        # The candle being walked under MetaTrader's rules (v1.4.0)
        self.bar_rising: bool | None = None
        self.bar_spread: float | None = None
        # A hand position's own plan (v1.4.0); None — the config's
        self.hand: _HandPlan | None = None

    # ------------------------------------------------------------------
    # PnL helpers
    # ------------------------------------------------------------------

    def unrealised_pnl(self, price: float) -> float:
        """Unrealised PnL in account currency at *price*."""
        direction_factor = 1.0 if self.direction == "long" else -1.0
        return direction_factor * (price - self.entry_price) * self.pnl_per_price_unit

    def current_value(self, price: float) -> float:
        """Current value of the position: margin + unrealised PnL."""
        return self.margin_amount + self.unrealised_pnl(price)

    def update_excursion(self, price: float) -> None:
        """Track maximum favourable / adverse excursion in $ terms."""
        pnl = self.unrealised_pnl(price)
        if pnl > self._max_favourable:
            self._max_favourable = pnl
        if pnl < 0 and abs(pnl) > self._max_adverse:
            self._max_adverse = abs(pnl)

    def update_trailing_peak(self, price: float) -> None:
        """Update trailing peak for trailing SL mode."""
        if self.direction == "long" and price > self.peak_price:
            self.peak_price = price
        elif self.direction == "short" and price < self.peak_price:
            self.peak_price = price

    # ------------------------------------------------------------------
    # Repr
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return (
            f"<_InternalPosition #{self.trade_id} {self.direction.upper()} "
            f"{self.symbol.upper()} entry={self.entry_price} sl={self.stop_loss}>"
        )


# ---------------------------------------------------------------------------
# ClosedTrade  (immutable, public)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClosedTrade:
    """
    Immutable record of a completed trade.  Every closed trade in
    ``SimulateReport.closed_trades`` is one of these.

    Attributes
    ----------
    trade_id : int
        Sequential trade identifier.
    symbol : str
        Instrument.
    direction : str
        ``"long"`` or ``"short"``.
    open_time : int
        Entry candle open-time in UTC ms.
    close_time : int
        Exit candle open-time in UTC ms.
    entry_price : float
        Fill price at entry: a buy's ask; a sell's bid under MetaTrader's rules
        (v1.4.0), its signal price minus the spread under ``rules="classic"``.
    exit_price : float
        Fill price at exit: a buy's bid; a sell's ask under MetaTrader's rules.
    initial_stop_loss : float
        SL price at time of entry (``None`` for a hand position opened without
        a stop, v1.4.0).
    final_stop_loss : float
        SL price when the trade was closed (may have moved for trailing/RF;
        ``None`` for a hand position without a stop).
    take_profit : float | None
        TP target at time of entry (may be ``None``); a hand position's first
        target.
    size : float
        Size realised by **this** close event: base-asset units (exchange)
        or lots (MT5).  Equal to the position's full size unless this is a
        partial close (see ``close_reason`` /
        ``SimulateConfig.tp_level_close_fractions``), in which case it is
        the fraction of the original size closed at this specific level —
        several ``ClosedTrade`` rows can share one ``trade_id`` when a
        position is scaled out of in pieces.
    margin_amount : float
        Capital that was locked as margin for **this** slice.
    risk_amount : float
        Dollar amount that was at risk for **this** slice (based on initial SL).
    gross_pnl : float
        PnL before commission.
    commission : float
        Commission charged for **this** slice (entry + exit, pre-allocated
        at entry — see ``SimulateConfig.commission``).
    net_pnl : float
        ``gross_pnl - commission``.
    pnl_r : float
        PnL expressed in R-multiples (net_pnl / risk_amount).
    close_reason : str
        One of: ``"sl"``, ``"tp"``, ``"tp_rr"``, ``"rf"``,
        ``"force_close"``, ``"end_of_data"``, and for a close by hand
        (v1.4.0) ``"hand"`` and ``"hand_part"``.  ``"tp_rr"`` marks a partial
        realisation at an intermediate multi-RR level (the position is
        still open afterwards with reduced size); ``"tp"`` always means
        nothing remains open after this event.  ``"hand_part"`` and ``"hand"``
        are the same for a close by hand.
    rr_levels_hit : int
        Number of multi-RR TP levels hit before close (0 for non-multi-RR).
    max_favourable_excursion : float
        Best unrealised PnL (in $) seen during the trade.
    max_adverse_excursion : float
        Worst unrealised loss (in $, positive value) seen during the trade.
    leverage : float
        Leverage that was active for this trade.
    spread_paid : float
        Effective spread cost in account currency.
    signal_metadata : dict
        Original Signal metadata.
    signal_candle_index : int
        Signal candle position in the primary TF DataFrame.
    sl_history : tuple
        Ordered snapshot of SL-state changes for this position, as a tuple
        of dicts ``{"time": int_ms, "sl": float, "next_tp": float | None}``.
        Populated by the engine whenever the SL moves (multi-RR TP hit or
        trailing SL advance).  The LAST ClosedTrade in a partial-close group
        contains the most complete history.  Consumed by the visual module.
        Empty tuple for positions that never moved their SL.  (v0.7.4)
    final_next_tp : float | None
        The next TP price target that was active at the moment this trade
        closed.  For a position that closed by SL after hitting TP1 and TP2
        (with TP3 as the next target), this is the TP3 price.  ``None``
        when all TP levels were consumed (position closed at the final TP)
        or when no TP was configured.  Used by the visual module to display
        the correct TP boundary in the position box.  (v0.7.4)
    peak_price : float
        The most favourable price reached during the lifetime of the
        position.  For a long, this is the highest high seen while the
        position was open; for a short, the lowest low (the lowest ask under
        MetaTrader's rules, v1.4.0).  Used by the
        visual module as the top of the position box when ``sl_mode`` is
        ``"trailing"`` (the peak marks where the trailing SL last moved
        to its highest / tightest level).  (v0.7.4)
    """

    trade_id: int
    symbol: str
    direction: str

    open_time: int          # UTC ms
    close_time: int         # UTC ms

    entry_price: float
    exit_price: float
    initial_stop_loss: float
    final_stop_loss: float
    take_profit: float | None

    size: float             # base-asset units or lots
    margin_amount: float
    risk_amount: float

    gross_pnl: float
    commission: float
    net_pnl: float
    pnl_r: float            # net_pnl / risk_amount

    close_reason: str
    rr_levels_hit: int      # multi-RR TP levels reached

    max_favourable_excursion: float
    max_adverse_excursion: float

    leverage: float
    spread_paid: float

    signal_metadata: dict[str, Any] = field(default_factory=dict)
    signal_candle_index: int = 0

    # v0.7.4 — SL trajectory and closing-moment TP info
    sl_history: tuple = field(default_factory=tuple)
    final_next_tp: float | None = None
    peak_price: float = 0.0

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    @property
    def is_win(self) -> bool:
        """True if the trade was profitable (net_pnl > 0)."""
        return self.net_pnl > 0

    @property
    def is_loss(self) -> bool:
        """True if the trade resulted in a net loss."""
        return self.net_pnl < 0

    @property
    def duration_ms(self) -> int:
        """Trade duration in milliseconds."""
        return self.close_time - self.open_time

    @property
    def is_sl(self) -> bool:
        return self.close_reason == CLOSE_REASON_SL

    @property
    def is_tp(self) -> bool:
        return self.close_reason in (CLOSE_REASON_TP, CLOSE_REASON_TP_PARTIAL)

    @property
    def is_force_close(self) -> bool:
        return self.close_reason == CLOSE_REASON_FC

    @property
    def is_risk_free(self) -> bool:
        return self.close_reason == CLOSE_REASON_RF

    @property
    def is_end_of_data(self) -> bool:
        return self.close_reason == CLOSE_REASON_EOD

    def __repr__(self) -> str:
        sign = "+" if self.net_pnl >= 0 else ""
        return (
            f"<ClosedTrade #{self.trade_id} {self.direction.upper()} "
            f"{self.symbol.upper()} "
            f"net={sign}{self.net_pnl:.2f} reason={self.close_reason}>"
        )
