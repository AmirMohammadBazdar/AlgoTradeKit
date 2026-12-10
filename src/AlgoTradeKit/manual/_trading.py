"""
AlgoTradeKit.manual._trading
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Trading on a manual backtest's page (v1.4.0): what the page's ticket and
toolbox send, read into the engine's own types, and what the page is shown —
the positions and orders, the closed trades with their slices, the journal in
words, and the lines of every position and order on every chart.

Every number the page shows is the engine's or the library's: the ticket's
lots, risk and margin come from ``SimulationStepper.preview``, a chart's ATR
from ``indicator.ATR``.  The page never computes a lot, a risk or an
indicator itself.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from ..indicator import ATR
from ..simulate import (
    ORDER_LIMIT,
    ORDER_MARKET,
    ORDER_STOP,
    SIDE_BUY,
    SIDE_SELL,
    FromFill,
    OpenPosition,
    Order,
    OrderRefused,
    PendingOrder,
    Size,
    Target,
)
from ..simulate._position_math import money_text

#: The colours of a trade's lines: its entry, its stop, its targets.
ENTRY_COLOR = "#8b949e"
STOP_COLOR = "#ef5350"
TARGET_COLOR = "#26a69a"
#: The candles an ATR is computed over (Wilder's smoothing has forgotten its
#: start long before that).
ATR_CANDLES = 1_000
ATR_PERIOD = 14

_SIDES = (SIDE_BUY, SIDE_SELL)
_KINDS = (ORDER_MARKET, ORDER_LIMIT, ORDER_STOP)
_LINE = re.compile(r"^t([1-9][0-9]{0,8})_(entry|sl|tp([1-3]))$")
_CHANGES = (
    "price",
    "stop_loss",
    "targets",
    "stop_to_entry_after_tp1",
    "stop_to_tp1_after_tp2",
    "expiry",
)


# ---------------------------------------------------------------------------
# What the page sends
# ---------------------------------------------------------------------------


def order_from(data: Any) -> Order:
    """The ticket's order (``{side, kind, price, size: [mode, value], stop_loss,
    targets: [[price, share], …], stop_to_entry_after_tp1, stop_to_tp1_after_tp2,
    expiry}``, the journal's shape) as an ``Order``; ``OrderRefused`` in words.  A
    market order's stop or target typed in points or R comes as a distance from
    its fill, ``{"from_fill": 2.0}``, or a target's ``{"r": 2}`` (Q7.6 a)."""
    if not isinstance(data, dict):
        raise OrderRefused("No order was given.")
    side, kind = data.get("side"), data.get("kind")
    if side not in _SIDES:
        raise OrderRefused("Buy or sell?")
    if kind not in _KINDS:
        raise OrderRefused("Market, limit or stop?")
    price = None if kind == ORDER_MARKET else _price(data.get("price"), "The price")
    size = data.get("size")
    if not isinstance(size, (list, tuple)) or len(size) != 2:
        raise OrderRefused("The size: its kind and its number.")
    mode, value = size
    value = _number(value, "The size")
    if value <= 0:
        raise OrderRefused("The size must be above 0.")
    try:
        sized = Size(str(mode), value)
    except ValueError as exc:
        raise OrderRefused(str(exc)) from None
    return Order(
        side=side,
        kind=kind,
        price=price,
        size=sized,
        stop_loss=_level_or_none(data.get("stop_loss"), "The stop loss"),
        targets=targets_from(data.get("targets")),
        stop_to_entry_after_tp1=bool(data.get("stop_to_entry_after_tp1")),
        stop_to_tp1_after_tp2=bool(data.get("stop_to_tp1_after_tp2")),
        expiry=_time_or_none(data.get("expiry")) if kind != ORDER_MARKET else None,
    )


def changes_from(data: Any) -> dict[str, Any]:
    """A «Modify…»'s changes (any of ``price``, ``stop_loss``, ``targets``, the two
    rules, ``expiry``), as ``ManualSession.modify`` takes them."""
    if not isinstance(data, dict) or not data:
        raise OrderRefused("Nothing to change.")
    unknown = set(data) - set(_CHANGES)
    if unknown:
        raise OrderRefused(f"Not a change here: {', '.join(sorted(unknown))}.")
    out: dict[str, Any] = {}
    if "price" in data:
        out["price"] = _price(data["price"], "The price")
    if "stop_loss" in data:
        out["stop_loss"] = _level_or_none(data["stop_loss"], "The stop loss")
    if "targets" in data:
        out["targets"] = targets_from(data["targets"])
    for rule in ("stop_to_entry_after_tp1", "stop_to_tp1_after_tp2"):
        if rule in data:
            out[rule] = bool(data[rule])
    if "expiry" in data:
        out["expiry"] = _time_or_none(data["expiry"])
    return out


def targets_from(data: Any) -> tuple[Target, ...]:
    if data is None:
        return ()
    if not isinstance(data, (list, tuple)):
        raise OrderRefused("The targets: a list of prices and shares.")
    out = []
    for item in data:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise OrderRefused("A target: its price and its share.")
        share = _number(item[1], "A target's share")
        if not 0 < share <= 1:
            raise OrderRefused("A target's share is above 0 % and at most 100 %.")
        out.append(Target(_level(item[0], "A target"), share))
    return tuple(out)


def ticket_of(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise OrderRefused("Which ticket?")
    return value


def lots_or_none(value: Any) -> float | None:
    if value is None:
        return None
    lots = _number(value, "The lots")
    if lots <= 0:
        raise OrderRefused("The lots must be above 0.")
    return lots


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise OrderRefused(f"{what}: give a number.")
    return float(value)


def _price(value: Any, what: str) -> float:
    price = _number(value, what)
    if price <= 0:
        raise OrderRefused(f"{what} must be above 0.")
    return price


def _level(value: Any, what: str) -> float | FromFill:
    """A price, or — a market order's — a distance from its fill
    (``{"from_fill": 2.0}``) or a target's R (``{"r": 2}``)."""
    if isinstance(value, dict):
        key = next(iter(value)) if len(value) == 1 else None
        if key not in ("from_fill", "r"):
            raise OrderRefused(f"{what}: a price, a distance from the fill, or an R.")
        number = _number(value[key], what)
        if number <= 0:
            raise OrderRefused(f"{what} must be above 0.")
        return FromFill(number) if key == "from_fill" else FromFill(r=number)
    return _price(value, what)


def _level_or_none(value: Any, what: str) -> float | FromFill | None:
    return None if value is None else _level(value, what)


def _time_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(_number(value, "The expiry"))


# ---------------------------------------------------------------------------
# What the page is shown
# ---------------------------------------------------------------------------


def position_row(p: OpenPosition) -> dict[str, Any]:
    """A row of the toolbox's Trade tab: an open position as it stands now."""
    return {
        "ticket": p.ticket,
        "time": p.time,
        "side": p.side,
        "kind": p.kind,
        "lots": p.lots,
        "lots_opened": p.lots_opened,
        "price": p.price,
        "stop_loss": p.stop_loss,
        "targets": [[t.price, t.share] for t in p.targets],
        "targets_hit": p.targets_hit,
        "rules": [p.stop_to_entry_after_tp1, p.stop_to_tp1_after_tp2],
        "price_now": p.price_now,
        "profit": p.profit,
        "r": p.profit_r,
    }


def order_row(o: PendingOrder, quote: tuple[float, float] | None) -> dict[str, Any]:
    """A row of the Trade tab: a pending order, and what it would fill at now (the
    ask for a buy, the bid for a sell)."""
    price_now = None
    if quote is not None:
        price_now = quote[1] if o.side == SIDE_BUY else quote[0]
    return {
        "ticket": o.ticket,
        "time": o.time,
        "side": o.side,
        "kind": o.kind,
        "lots": o.lots,
        "price": o.price,
        "stop_loss": o.stop_loss,
        "targets": [[t.price, t.share] for t in o.targets],
        "rules": [o.stop_to_entry_after_tp1, o.stop_to_tp1_after_tp2],
        "expiry": o.expiry,
        "price_now": price_now,
    }


def reason_text(reason: str, level: int | None) -> str:
    """A close's reason in the page's words: a target of a position that has more
    than one by its number («tp1», «tp2»), anything else as the engine says it
    («tp», «sl», «rf», «hand», «hand_part» …)."""
    if reason == "tp_rr" or (reason == "tp" and level is not None and level > 1):
        return f"tp{level}" if level else "tp"
    return reason


def history_rows(trades: list) -> list[dict[str, Any]]:
    """The History tab: one row per trade, newest close first, with its slices
    (a partial close is a slice sharing its trade's ticket)."""
    by_ticket: dict[int, list] = {}
    for trade in trades:
        by_ticket.setdefault(trade.trade_id, []).append(trade)
    rows = []
    for ticket, slices in by_ticket.items():
        first, last = slices[0], slices[-1]
        net = sum(s.net_pnl for s in slices)
        risk = sum(s.risk_amount for s in slices)
        rows.append(
            {
                "ticket": ticket,
                "side": "buy" if first.direction == "long" else "sell",
                "open": first.open_time,
                "close": last.close_time,
                "lots": sum(s.size for s in slices),
                "entry": first.entry_price,
                "profit": net,
                "r": net / risk if risk > 0 else None,
                "commission": sum(s.commission for s in slices),
                "slices": [
                    {
                        "time": s.close_time,
                        "lots": s.size,
                        "price": s.exit_price,
                        "reason": reason_text(s.close_reason, s.rr_levels_hit),
                        "profit": s.net_pnl,
                    }
                    for s in slices
                ],
            }
        )
    rows.sort(key=lambda r: (r["close"], r["ticket"]), reverse=True)
    return rows


def journal_rows(records: list[dict], digits: int, currency: str | None) -> list[dict]:
    """The Journal tab: every action and every close of the backtest's journal,
    newest first, each ``{"at": replay ms, "text": …}``."""
    rows = []
    reached: dict[int, list[int]] = {}  # a ticket's target closes so far (their times)
    for record in records:
        if "action" in record:
            text = _action_text(record, digits)
            at = record.get("at")
            if record.get("action") == "back" and record.get("to") is not None:
                for times in reached.values():  # what went back never happened
                    times[:] = [t for t in times if t <= record["to"]]
        elif "check" in record:
            check = record["check"]
            reason = check["reason"]
            if reason in ("tp", "tp_rr"):
                times = reached.setdefault(int(check["ticket"]), [])
                times.append(int(check["at"]))
                reason = reason_text(
                    reason, len(times) if reason == "tp_rr" or len(times) > 1 else 1
                )
            text = (
                f"#{check['ticket']} closed {_lots(check['lots'])} at "
                f"{_px(check['price'], digits)} ({reason}) · balance "
                f"{money_text(check['balance'], currency)}"
            )
            at = check.get("at")
        else:
            continue
        if text is not None:
            rows.append({"at": at, "text": text})
    rows.reverse()
    return rows


def _action_text(record: dict, digits: int) -> str | None:
    action, ticket = record.get("action"), record.get("ticket")
    if action == "place":
        order = record.get("order") or {}
        kind = order.get("kind")
        text = f"#{ticket} {order.get('side')} {kind} {_lots(record.get('lots'))}"
        if kind != ORDER_MARKET and order.get("price") is not None:
            text += f" at {_px(order['price'], digits)}"
        return text + _plan_text(order, digits)
    if action == "modify":
        changes = record.get("changes") or {}
        parts = []
        if "price" in changes:
            parts.append(f"price {_px(changes['price'], digits)}")
        if "stop_loss" in changes:
            stop = changes["stop_loss"]
            parts.append("no S/L" if stop is None else f"S/L {_level_text(stop, digits)}")
        if "targets" in changes:
            targets = changes["targets"] or []
            parts.append(
                "no target"
                if not targets
                else "TP " + ", ".join(_level_text(price, digits) for price, _share in targets)
            )
        if "expiry" in changes:
            parts.append("no expiry" if changes["expiry"] is None else "a new expiry")
        for rule, words in (
            ("stop_to_entry_after_tp1", "after TP1: stop to entry"),
            ("stop_to_tp1_after_tp2", "after TP2: stop to TP1"),
        ):
            if rule in changes:
                parts.append(f"{words} {'on' if changes[rule] else 'off'}")
        return f"#{ticket} modified: " + (", ".join(parts) or "nothing")
    if action == "close":  # asked for: the check line after it says where it closed
        return f"#{ticket} close by hand"
    if action == "close_part":
        return f"#{ticket} close {_lots(record.get('lots'))} by hand"
    if action == "cancel":
        return f"#{ticket} cancelled"
    if action == "back":
        to = record.get("to")
        return "Went back" if to is None else f"Went back to {_stamp(int(to) + 1)}"
    return None


def _plan_text(order: dict, digits: int) -> str:
    text = ""
    if order.get("stop_loss") is not None:
        text += f" · S/L {_level_text(order['stop_loss'], digits)}"
    targets = order.get("targets") or []
    for k, (price, share) in enumerate(targets, 1):
        text += f" · TP{k} {_level_text(price, digits)}"
        if len(targets) > 1 and k < len(targets):
            text += f" ({share * 100:g} %)"
    return text


def _stamp(value: int) -> str:
    """A stamp in the venue's clock (its candles' own), as the replay's bar starts."""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _px(value: Any, digits: int) -> str:
    return f"{float(value):.{digits}f}"


def _level_text(value: Any, digits: int) -> str:
    """A stop or a target as the journal keeps it, in words: its price, «2.00 from
    the fill», or «2R» (Q7.6 a)."""
    if isinstance(value, dict) and "from_fill" in value:
        return f"{_px(value['from_fill'], digits)} from the fill"
    if isinstance(value, dict) and "r" in value:
        return f"{float(value['r']):g}R"
    return _px(value, digits)


def _lots(value: Any) -> str:
    return f"{float(value):g}"


# ---------------------------------------------------------------------------
# The lines of positions and orders, on every chart
# ---------------------------------------------------------------------------


def trade_lines(
    positions: list[OpenPosition], orders: list[PendingOrder], digits: int
) -> dict[str, dict]:
    """Every position's and order's lines, as a chart's program lines: an entry
    (grey; dashed for a pending order, whose line moves its price), a stop (red)
    and the targets not reached yet (green); a stop and a target drag (a page
    with the key), and their prices show on the axis.  ``{id: drawing}``."""
    out: dict[str, dict] = {}
    for p in positions:
        t = p.ticket
        out[f"t{t}_entry"] = _line(
            f"t{t}_entry", p.price, ENTRY_COLOR, f"#{t} {p.side} {_lots(p.lots)}", False, 0
        )
        if p.stop_loss is not None:
            out[f"t{t}_sl"] = _line(f"t{t}_sl", p.stop_loss, STOP_COLOR, f"#{t} S/L", True, 0)
        _target_lines(out, t, p.targets, p.targets_hit)
    for o in orders:
        t = o.ticket
        if o.price is not None:
            label = f"#{t} {o.side} {o.kind} {_lots(o.lots)}"
            out[f"t{t}_entry"] = _line(f"t{t}_entry", o.price, ENTRY_COLOR, label, True, 2)
        if o.stop_loss is not None:
            out[f"t{t}_sl"] = _line(f"t{t}_sl", o.stop_loss, STOP_COLOR, f"#{t} S/L", True, 0)
        _target_lines(out, t, o.targets, 0)
    return out


def _target_lines(out: dict, ticket: int, targets: tuple, hit: int) -> None:
    last = len(targets)
    for k, target in enumerate(targets, 1):
        if k <= hit:
            continue
        label = f"#{ticket} TP{k}"
        if last > 1 and k < last:
            label += f" {target.share * 100:g} %"
        out[f"t{ticket}_tp{k}"] = _line(
            f"t{ticket}_tp{k}", target.price, TARGET_COLOR, label, True, 0
        )


def _line(lid: str, price: float, color: str, label: str, editable: bool, style: int) -> dict:
    return {
        "type": "hline",
        "id": lid,
        "price": float(price),
        "color": color,
        "lineWidth": 1,
        "lineStyle": style,
        "label": label,
        "labelAlign": "left",
        "locked": False,
        "source": "server",
        "editable": ["price"] if editable else False,
        "deletable": False,
    }


def is_trade_line(drawing_id: Any) -> bool:
    return isinstance(drawing_id, str) and _LINE.match(drawing_id) is not None


def line_change(
    drawing_id: str,
    price: float,
    positions: list[OpenPosition],
    orders: list[PendingOrder],
) -> tuple[int, dict[str, Any]]:
    """The change a line dragged to *price* asks for: ``(ticket, changes)`` for
    ``ManualSession.modify``.  An open position's targets are the ones it has not
    reached (as ``modify`` takes them), each keeping its share."""
    match = _LINE.match(drawing_id)
    if match is None:
        raise OrderRefused(f"{drawing_id} is not a trade's line.")
    ticket, which = int(match.group(1)), match.group(2)
    order = next((o for o in orders if o.ticket == ticket), None)
    position = next((p for p in positions if p.ticket == ticket), None)
    if order is None and position is None:
        raise OrderRefused(f"#{ticket} is no longer open.")
    if which == "entry":
        if order is None:
            raise OrderRefused(f"#{ticket} is a position: its price cannot change")
        return ticket, {"price": price}
    if which == "sl":
        return ticket, {"stop_loss": price}
    k = int(which[2:]) - 1
    if order is not None:
        targets = list(order.targets)
    else:
        targets = list(position.targets[position.targets_hit :])
        k -= position.targets_hit
    if not 0 <= k < len(targets):
        raise OrderRefused(f"#{ticket} has no such target now.")
    targets[k] = Target(price, targets[k].share)
    return ticket, {"targets": tuple(targets)}


# ---------------------------------------------------------------------------
# A chart's ATR, for «Place by lines»
# ---------------------------------------------------------------------------


def chart_atr(completed: list[dict], period: int = ATR_PERIOD) -> float | None:
    """ATR(*period*) — Wilder's, the library's ``ATR`` — of a chart's completed
    candles (``{"high", "low", "close", …}``), or ``None`` with fewer than
    *period* + 1 of them."""
    bars = completed[-ATR_CANDLES:]
    if len(bars) < period + 1:
        return None
    high = pd.Series([b["high"] for b in bars], dtype=float)
    low = pd.Series([b["low"] for b in bars], dtype=float)
    close = pd.Series([b["close"] for b in bars], dtype=float)
    value = ATR(high, low, close, period).atr.iloc[-1]
    return float(value) if math.isfinite(value) else None
