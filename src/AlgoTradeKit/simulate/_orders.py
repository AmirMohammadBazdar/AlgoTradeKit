"""
AlgoTradeKit.simulate._orders
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Hand orders (v1.4.0): what a person sends to ``SimulationStepper`` — a market,
limit or stop order with its size, its stop and up to three targets — and the
snapshots the stepper gives back of its open positions and pending orders.

The account is hedging, as MetaTrader's retail accounts are: every filled order
is a position of its own, with its own ticket (#1, #2, …), and a buy and a sell
can be open together.  The ticks carry bids and asks: a buy opens at the ask and
closes at the bid, a sell opens at the bid and closes at the ask, and every
order, stop and target fills at the price of the tick that triggers it, as
MetaTrader's tester fills them on ticks.  The maths lives in
``_position_math.py``; this module holds the types only.
"""

from __future__ import annotations

import math
import numbers
from dataclasses import dataclass

#: The order's kind (the values of ``broker``'s constants of the same names).
ORDER_MARKET = "market"  # fills at the next tick: a buy at its ask, a sell at its bid
ORDER_LIMIT = "limit"  # a buy fills once the ask is at its price or under it
ORDER_STOP = "stop"  # a buy fills once the ask is at its price or over it

#: The order's side.
SIDE_BUY = "buy"
SIDE_SELL = "sell"

#: How an order's size is given.
SIZE_LOTS = "lots"  # lots (an exchange's: the asset's own quantity)
SIZE_RISK_PERCENT = "risk_percent"  # this % of the balance lost at the stop
SIZE_RISK_MONEY = "risk_money"  # this much money lost at the stop
SIZE_VALUE = "value"  # a position worth this much: lots × contract size × price

#: A position takes at most this many targets.
MAX_TARGETS = 3

#: What a position's stop does once one of its targets is reached (v1.4.0: one rule
#: per target, ``SimulationStepper.enter``); ``None`` — it stays where it is.
STOP_TO_ENTRY = "entry"  # to the entry
STOP_TO_PREVIOUS = "previous"  # to the target before it
STOP_RULES = (None, STOP_TO_ENTRY, STOP_TO_PREVIOUS)

_KINDS = (ORDER_MARKET, ORDER_LIMIT, ORDER_STOP)
_SIDES = (SIDE_BUY, SIDE_SELL)
_SIZE_MODES = (SIZE_LOTS, SIZE_RISK_PERCENT, SIZE_RISK_MONEY, SIZE_VALUE)


class OrderRefused(ValueError):
    """An order, a change or a close the account refuses, with the reason in words:
    «0.004 lots is below the minimum 0.01», «Not enough free margin: needs
    $2,345.00, free $1,200.00»."""


def _positive(value, what: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, numbers.Real)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{what} must be a number > 0, got {value!r}.")
    return float(value)


@dataclass(frozen=True)
class Size:
    """
    An order's size (v1.4.0).

    ``mode`` is ``"lots"``, ``"risk_percent"`` (the % of the balance the stop
    loses), ``"risk_money"`` (the money the stop loses) or ``"value"`` (what the
    position is worth: lots × contract size × price); ``value`` is the number.
    Lots worked out from a risk or a value are rounded down to the venue's lot
    step; lots given as lots must be a multiple of it.
    """

    mode: str
    value: float

    def __post_init__(self) -> None:
        if self.mode not in _SIZE_MODES:
            raise ValueError(
                f"Size.mode must be one of {', '.join(repr(m) for m in _SIZE_MODES)}, "
                f"got {self.mode!r}."
            )
        object.__setattr__(self, "value", _positive(self.value, "Size.value"))


@dataclass(frozen=True)
class FromFill:
    """
    A market order's stop or target counted from where it fills (v1.4.0): it
    becomes a price on the tick that fills the order, so the position has the
    distance asked for whatever that tick's price is.  ``distance`` is in price
    units (200 points of XAUUSD, whose point is 0.01, are ``2.0``): a buy's stop
    that far under its fill and its targets over it, a sell's the other way.  A
    target may give ``r`` instead: that many times its stop's distance from the
    fill.  Before the fill — the checks, the lots, a preview, the pending order —
    it counts from the price the order would fill at now.
    """

    distance: float | None = None
    r: float | None = None

    def __post_init__(self) -> None:
        if (self.distance is None) == (self.r is None):
            raise ValueError("FromFill takes a distance or an r: one of them.")
        if self.distance is not None:
            object.__setattr__(self, "distance", _positive(self.distance, "FromFill.distance"))
        else:
            object.__setattr__(self, "r", _positive(self.r, "FromFill.r"))


@dataclass(frozen=True)
class Target:
    """
    One of a position's targets (v1.4.0): its price, and the share of the
    position's lots — as it opened — that it closes, from 0 to 1.  The last
    target closes whatever is left, whatever its share.  A market order's target
    may be a ``FromFill`` instead of a price: it becomes one when the order fills.
    """

    price: float | FromFill
    share: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.price, FromFill):
            object.__setattr__(self, "price", _positive(self.price, "Target.price"))
        share = _positive(self.share, "Target.share")
        if share > 1.0:
            raise ValueError(f"Target.share must be at most 1, got {self.share!r}.")
        object.__setattr__(self, "share", share)


@dataclass(frozen=True, kw_only=True)
class Order:
    """
    A hand order (v1.4.0), for ``SimulationStepper.place``.

    Attributes
    ----------
    side : str
        ``"buy"`` or ``"sell"``.
    kind : str
        ``ORDER_MARKET`` (fills at the next tick), ``ORDER_LIMIT`` (a buy fills
        once the ask is at ``price`` or under it, a sell once the bid is at it or
        over it) or ``ORDER_STOP`` (a buy once the ask is at ``price`` or over it,
        a sell once the bid is at it or under it).  Each fills at the price of the
        tick that triggers it: a buy at its ask, a sell at its bid.
    price : float | None
        The limit or stop price; ``None`` for a market order.
    size : Size
        Lots, a risk or a value.
    stop_loss : float | FromFill | None
        The stop: a buy's is reached by the bid, a sell's by the ask.  It fills at
        the price of the tick that reaches it (a gap fills worse).  A market
        order's may be a ``FromFill`` distance: a price once it fills.
    targets : tuple[Target, ...]
        Up to three, in order away from the price: each closes its share, the
        last closes what is left.  A target fills at the price of the tick that
        reaches it: its own price, or better.  A market order's may be
        ``FromFill`` distances or R (R needs a stop).
    stop_to_entry_after_tp1, stop_to_tp1_after_tp2 : bool
        After TP1, move the stop to the entry; after TP2, to TP1.  A stop already
        further on is not moved back.
    expiry : int | None
        A pending order is cancelled at this time (ms, the venue's clock).
    comment : str
        Free text, kept with the order and its position.

    The stop and the targets attach to the position when the order fills.
    """

    side: str
    kind: str
    price: float | None = None
    size: Size
    stop_loss: float | FromFill | None = None
    targets: tuple[Target, ...] = ()
    stop_to_entry_after_tp1: bool = False
    stop_to_tp1_after_tp2: bool = False
    expiry: int | None = None
    comment: str = ""

    def __post_init__(self) -> None:
        if self.side not in _SIDES:
            raise ValueError(f"Order.side must be 'buy' or 'sell', got {self.side!r}.")
        if self.kind not in _KINDS:
            raise ValueError(f"Order.kind must be 'market', 'limit' or 'stop', got {self.kind!r}.")
        if self.kind == ORDER_MARKET:
            if self.price is not None:
                raise ValueError("A market order takes no price: it fills at the next tick.")
            if self.expiry is not None:
                raise ValueError("A market order has no expiry: it fills at the next tick.")
        else:
            object.__setattr__(self, "price", _positive(self.price, "Order.price"))
        if not isinstance(self.size, Size):
            raise ValueError(f"Order.size must be a Size, got {self.size!r}.")
        if isinstance(self.stop_loss, FromFill):
            if self.stop_loss.r is not None:
                raise ValueError("A stop counts from the fill by a distance, not in R.")
        elif self.stop_loss is not None:
            object.__setattr__(self, "stop_loss", _positive(self.stop_loss, "Order.stop_loss"))
        targets = tuple(self.targets)
        if len(targets) > MAX_TARGETS:
            raise ValueError(f"An order takes at most {MAX_TARGETS} targets, got {len(targets)}.")
        for target in targets:
            if not isinstance(target, Target):
                raise ValueError(f"Order.targets must hold Target values, got {target!r}.")
        object.__setattr__(self, "targets", targets)
        counted = [t.price for t in targets if isinstance(t.price, FromFill)]
        if self.kind != ORDER_MARKET and (counted or isinstance(self.stop_loss, FromFill)):
            raise ValueError(
                "Only a market order's stop and targets count from its fill: a limit or a "
                "stop order's are prices, counted from its own price."
            )
        if self.stop_loss is None and any(c.r is not None for c in counted):
            raise ValueError("A target in R needs a stop loss.")
        if self.expiry is not None:
            if isinstance(self.expiry, bool) or not isinstance(self.expiry, numbers.Integral):
                raise ValueError(f"Order.expiry must be a time in ms, got {self.expiry!r}.")
            object.__setattr__(self, "expiry", int(self.expiry))
        if not isinstance(self.comment, str):
            raise ValueError(f"Order.comment must be text, got {self.comment!r}.")
        object.__setattr__(self, "stop_to_entry_after_tp1", bool(self.stop_to_entry_after_tp1))
        object.__setattr__(self, "stop_to_tp1_after_tp2", bool(self.stop_to_tp1_after_tp2))


@dataclass(frozen=True)
class PendingOrder:
    """
    A placed order that has not filled yet (v1.4.0), as ``SimulationStepper.orders``
    gives it: its ``ticket`` (the filled position keeps it), the ``time`` it was
    placed, its lots, and the order's fields as they stand now.  ``price`` is
    ``None`` for a market order waiting for its tick.
    """

    ticket: int
    time: int
    side: str
    kind: str
    price: float | None
    lots: float
    stop_loss: float | None
    targets: tuple[Target, ...]
    stop_to_entry_after_tp1: bool
    stop_to_tp1_after_tp2: bool
    expiry: int | None
    comment: str


@dataclass(frozen=True)
class OpenPosition:
    """
    An open position (v1.4.0), as ``SimulationStepper.positions`` gives it at the
    last tick.

    ``ticket`` is its order's; ``time`` and ``price`` its fill (a buy's ask, a
    sell's bid); ``kind`` the order that opened it (``"signal"`` for a strategy's);
    ``lots`` what is open now and ``lots_opened`` what was filled.  ``targets`` are
    all of them as they stand, the first ``targets_hit`` of them reached.
    ``price_now`` is what it would close at now (a buy's bid, a sell's ask),
    ``profit`` the money it makes there, ``risk`` the money the stop it opened
    with loses on the lots open now (0 without a stop) and ``profit_r`` profit ÷
    risk (``None`` without a stop).  ``margin`` and ``commission`` are the open
    lots' share of what the fill locked and charged.
    """

    ticket: int
    time: int
    side: str
    kind: str
    lots: float
    lots_opened: float
    price: float
    stop_loss: float | None
    targets: tuple[Target, ...]
    targets_hit: int
    stop_to_entry_after_tp1: bool
    stop_to_tp1_after_tp2: bool
    price_now: float | None
    profit: float
    risk: float
    profit_r: float | None
    margin: float
    commission: float
    comment: str
