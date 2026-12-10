"""
A manual backtest, traded by a script — Binance spot's public candles, no key.

    python examples/12_manual_session.py
    python examples/12_manual_session.py --folder my_backtests   # where it is kept

What it shows (v1.4.0):

* ``ManualSession.create``: a backtest of BTCUSDT over yesterday's 10:00–13:00 UTC,
  its ticks made from the 1m candles along MetaTrader's path (``ticks="candles"``),
  10,000 USDT at a leverage of 1 and Binance's fee of 0.1 % of each fill;
* trading it as the replay moves (``advance``): a market buy with a stop, two
  targets — half at the first, the stop to the entry after it — and a buy limit
  under the market; then half of the first position closed by hand.  Every order
  fills at the price of the tick that triggers it: a buy at the ask, a sell at the
  bid;
* the trades — a partial close is a slice of its position, with its ticket — and
  the report's numbers (``session.report()``, a ``SimulateReport``);
* the folder it keeps, ``session.json`` and ``journal.jsonl`` (one line per
  action), opened again with ``ManualSession.load``: the account is made again from
  the actions and the ticks, and comes out the same;
* the what-if (``session.what_if``): the same trades — each its entry and its plan
  as it filled — under the four ready-made scenarios side by side, and under one of
  its own (``Scenario`` and ``Exit``): a third at TP1, a third at TP2, the rest at
  3R.  The backtest itself («As traded») never changes.

The 1m candles are kept a month per file in ``<folder>/_data`` and shared by every
backtest there.  Each run makes a new backtest folder.  MetaTrader works the same
through its bridge, ``Broker("metatrader")``, where ``ticks="venue"`` replays the
terminal's own ticks.  It needs the network to Binance's public market data.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone
from pathlib import Path

from AlgoTradeKit.broker import Broker, BrokerError
from AlgoTradeKit.manual import Exit, ManualSession, Scenario
from AlgoTradeKit.simulate import Order, Size, Target

MIN = 60_000
HOUR = 60 * MIN
DAY = 24 * HOUR


def stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%H:%M:%S")


def floor_lots(lots: float, step: float) -> float:
    return round(int(lots / step + 1e-9) * step, 8)


seen: set[int] = set()


def play(to_ms: int) -> None:
    """Move the replay to *to_ms*; print the fills and closes on the way, in order."""
    lines = []
    for t in session.advance(to_ms):
        kind = t.signal_metadata.get("order")
        if t.trade_id not in seen and kind != "market":  # filled and closed on the way
            lines.append((t.open_time, f"#{t.trade_id} the {kind} filled at {t.entry_price:,.2f}"))
        seen.add(t.trade_id)
        lines.append((t.close_time, f"#{t.trade_id} closed {t.size:g} BTC at "
                      f"{t.exit_price:,.2f} ({t.close_reason}), {t.net_pnl:+,.2f} USDT"))
    for pos in session.positions:
        if pos.ticket not in seen and pos.kind != "market":
            lines.append((pos.time, f"#{pos.ticket} the {pos.kind} filled at {pos.price:,.2f}"))
        seen.add(pos.ticket)
    for when, text in sorted(lines):
        print(f"    {stamp(when)}  {text}")


parser = argparse.ArgumentParser(description="A manual backtest traded by a script.")
parser.add_argument("--folder", default="manual_backtests", help="where backtests are kept")
args = parser.parse_args()

broker = Broker("binance-spot")
try:
    info = broker.symbol_info("BTCUSDT")
except BrokerError as exc:
    raise SystemExit(f"Binance's public API could not be reached: {exc}") from exc

# ── A new backtest: yesterday 10:00–13:00 UTC ─────────────────────────
today = int(time.time() * 1000) // DAY * DAY
start, end = today - DAY + 10 * HOUR, today - DAY + 13 * HOUR - 1
day = datetime.fromtimestamp(start / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
folder = Path(args.folder) / f"BTCUSDT {day} 10-13 UTC"
copy = 2
while folder.exists():
    folder = Path(args.folder) / f"BTCUSDT {day} 10-13 UTC ({copy})"
    copy += 1

session = ManualSession.create(
    folder, venue=broker, symbol="BTCUSDT", start_ms=start, end_ms=end,
    balance=10_000, spread=0.01, commission=0.001, leverage=1,
    ticks="candles", symbol_info=info,
)
print(f"Backtest «{folder.name}» in {folder.parent}/: {day} 10:00–13:00 UTC, 10,000 USDT")

# ── 10:05 — a market buy worth 3,000 USDT, its plan with it ──────────
session.advance(start + 5 * MIN)
_bid, ask = session.quote
stop, tp1, tp2 = round(ask * 0.99, 2), round(ask * 1.005, 2), round(ask * 1.01, 2)
buy = session.place(Order(
    side="buy", kind="market", size=Size("value", 3_000), stop_loss=stop,
    targets=(Target(tp1, 0.5), Target(tp2)), stop_to_entry_after_tp1=True,
))
session.advance(start + 5 * MIN + 15_000)  # its fill: the next tick (made ticks: ≤ 15 s apart)
filled = next(p for p in session.positions if p.ticket == buy)
seen.add(buy)
print(f"\n{stamp(filled.time)}  #{buy} bought {filled.lots:g} BTC at {filled.price:,.2f} "
      f"(the ask): stop {stop:,.2f} · TP1 {tp1:,.2f} for half · TP2 {tp2:,.2f} · after TP1 "
      "the stop to the entry")

# ── a buy limit worth 2,000 USDT, 0.2 % under the market, its plan with it ──
limit_price = round(filled.price * 0.998, 2)
limit = session.place(Order(
    side="buy", kind="limit", price=limit_price, size=Size("value", 2_000),
    stop_loss=round(limit_price * 0.99, 2), targets=(Target(round(limit_price * 1.01, 2)),),
))
print(f"{stamp(session.clock)}  #{limit} buy limit at {limit_price:,.2f}, "
      f"{session.orders[-1].lots:g} BTC: stop 1 % under it, target 1 % over it")

# ── a little later, #1's stop moved by hand (what you did: «As traded» keeps it) ──
play(start + 10 * MIN)
if any(p.ticket == buy for p in session.positions):
    session.modify(buy, stop_loss=round(stop + (filled.price - stop) / 2, 2))
    print(f"{stamp(session.clock)}  #{buy}: the stop moved by hand to half its distance")

# ── 10:35 — half of an open position closed by hand ──────────────────
play(start + 35 * MIN)
opened = {p.ticket: p for p in session.positions}
pos = opened.get(limit) or opened.get(buy)
half = floor_lots(pos.lots / 2, info.volume_step) if pos is not None else 0.0
if pos is not None and half >= info.volume_min and pos.lots - half >= info.volume_min:
    session.close(pos.ticket, half)
    print(f"{stamp(session.clock)}  #{pos.ticket}: close {half:g} of its {pos.lots:g} BTC by hand "
          "(at the next tick)")
else:
    print(f"{stamp(session.clock)}  nothing is open to close by hand")

# ── to the end ────────────────────────────────────────────────────────
play(end)
for order in session.orders:
    print(f"    #{order.ticket} the {order.kind} at {order.price:,.2f} never filled")
for pos in session.positions:
    print(f"    #{pos.ticket} still open: {pos.lots:g} BTC, {pos.profit:+,.2f} USDT at "
          f"{pos.price_now:,.2f}")

report = session.report()
print(f"\nThe report: {report.total_trades} closes (slices), win rate {report.win_rate:.1f}%, "
      f"net {report.total_pnl:+,.2f} USDT, commission {report.total_commission:,.2f} USDT; "
      f"balance {session.balance:,.2f}, equity {session.equity:,.2f}")
session.save()

# ── The folder, opened again ──────────────────────────────────────────
lines = (folder / "journal.jsonl").read_text().splitlines()
actions = sum(1 for line in lines if '"action"' in line)
print(f"\n{folder}: session.json and journal.jsonl ({actions} actions, "
      f"{len(lines) - actions} check lines)")
again = ManualSession.load(folder, broker=broker)
same = [(t.trade_id, t.exit_price, t.size) for t in again.trades] == [
    (t.trade_id, t.exit_price, t.size) for t in session.trades
]
print(f"Opened again: {len(again.trades)} closes, balance {again.balance:,.2f} — "
      f"{'the same account' if same else 'a different account!'}")

# ── What if: the same trades, managed other ways ──────────────────────
# Each trade keeps its entry and its plan as it filled; the scenario manages its
# exits, on the backtest's own ticks.  «As traded» is the backtest itself.
thirds = Scenario("Thirds", (
    Exit("tp1", 1 / 3, stop="entry"),     # a third at TP1, then the stop to the entry
    Exit("tp2", 1 / 3, stop="previous"),  # a third at TP2, then the stop to TP1
    Exit(3.0),                            # the rest at 3R
))
print("\nWhat if — the same entries, other exits:")
print(f"    {'scenario':42s} {'net (USDT)':>12s}  trades  open")
for scenario in [*again.scenarios, thirds]:
    report = again.what_if(scenario)
    name = getattr(scenario, "name", scenario)
    still = {p["trade_id"] for p in report.open_at_end}
    closed = {t.trade_id for t in report.closed_trades} - still
    print(f"    {name:42s} {report.total_pnl:+12,.2f}  {len(closed):6d}  {len(still):4d}")
print(f"The backtest's own report is still {again.report().total_pnl:+,.2f} USDT.")
