"""
A venue's symbols, candles and ticks — Binance spot's, public, no key.

    python examples/11_symbols_and_ticks.py
    python examples/11_symbols_and_ticks.py --cache market_data   # keep them on disk

What it shows (v1.4.0):

* the venue's trading symbols that end in USDT (``broker.list_symbols("*USDT")``,
  MetaTrader's own pattern syntax on every venue), and BTCUSDT's specification
  (``broker.symbol_info``): its decimals, its tick, its lot steps, its currencies;
* the last full hour of BTCUSDT's 1m candles, downloaded by time
  (``data.candles_between``): every window of time is asked for, so a weekend or a
  halt never ends a download early;
* that hour's ticks from Binance's 1-second candles, each made into its path, with
  a spread for the ask (``data.ticks_between``);
* one minute made into ticks from its 1m candle alone (``data.ticks_from_candles``),
  along MetaTrader's path: a candle that closed up goes to its low first, one that
  closed down to its high first, as the backtest engine walks it.

With ``--cache DIR`` the 1m candles are kept a month per file and the venue's ticks a
day per file under ``DIR``; a second run reads them from there and asks Binance only
for what it has not got (a day's ticks are kept once the day is over).  MetaTrader
works the same through its bridge, ``Broker("metatrader")``: its ticks are the
terminal's own bids and asks.  It needs the network to Binance's public market data.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone

from AlgoTradeKit.broker import Broker, BrokerError
from AlgoTradeKit.data import candles_between, ticks_between, ticks_from_candles

HOUR = 3_600_000


def stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def num(x: float) -> str:
    return f"{x:.8f}".rstrip("0").rstrip(".")


parser = argparse.ArgumentParser(description="Binance spot's symbols, candles and ticks.")
parser.add_argument("--cache", default=None, help="a folder to keep the candles and ticks in")
args = parser.parse_args()

broker = Broker("binance-spot")

# ── The venue's symbols ───────────────────────────────────────────────
try:
    usdt = broker.list_symbols("*USDT")
except BrokerError as exc:
    raise SystemExit(f"Binance's public API could not be reached: {exc}") from exc
print(f"{len(usdt)} trading symbols end in USDT: {', '.join(usdt[:6])}, …")

info = broker.symbol_info("BTCUSDT")
print(f"BTCUSDT ({info.description}): {info.digits} decimals, a tick of {num(info.tick_size)}, "
      f"lots of {num(info.volume_step)} {info.base_currency} ({num(info.volume_min)} … "
      f"{num(info.volume_max)}), profit counted in {info.profit_currency}")

# ── The last full hour, by time ───────────────────────────────────────
end = int(time.time() * 1000) // HOUR * HOUR - 1
start = end + 1 - HOUR
candles = candles_between(broker, "BTCUSDT", start, end, cache_dir=args.cache)
print(f"\n{stamp(start)[:16]} – {stamp(end + 1)[11:16]} UTC: {len(candles)} 1m candles, "
      f"{int(candles['trades'].sum()):,} trades")

ticks = ticks_between(broker, "BTCUSDT", start, end, spread=0.02, cache_dir=args.cache)
made = f" (made from 1m candles: {', '.join(ticks.made_days)})" if ticks.made_days else ""
print(f"{len(ticks):,} ticks from its 1-second candles{made}, the ask 0.02 above the bid:")
for i in (0, len(ticks) - 1):
    print(f"  {stamp(int(ticks.time[i]))}  bid {ticks.bid[i]:.2f}  ask {ticks.ask[i]:.2f}")

# ── One minute made into ticks from its 1m candle alone ───────────────
minute = candles.iloc[:1]
row = minute.iloc[0]
path = ticks_from_candles(minute, digits=info.digits, max_points=60)
way = ("closed up: open → low → high → close" if row["close"] >= row["open"]
       else "closed down: open → high → low → close")
print(f"\nThe {stamp(int(row['timestamp']))[11:16]} candle alone — O {row['open']:.2f} "
      f"H {row['high']:.2f} L {row['low']:.2f} C {row['close']:.2f}, "
      f"{int(row['trades']):,} trades — {way}:")
print(f"  {len(path)} made ticks (its trades, at most 60 a minute on Binance), "
      f"one every {60 / len(path):.1f} s")
print("  " + "  ".join(f"{price:.2f}" for price in path.bid[:6]) + "  …  "
      + "  ".join(f"{price:.2f}" for price in path.bid[-3:]))
