"""
A manual backtest's panel — Binance spot's public data, no key.

    python examples/13_manual_backtest.py                     # prints one address: open it
    python examples/13_manual_backtest.py --port 8600         # a fixed port
    python examples/13_manual_backtest.py --folder my_backtests
    MT5_BRIDGE=127.0.0.1:18812 python examples/13_manual_backtest.py   # MetaTrader's bridge

What it shows (v1.4.0) — the whole of a manual backtest's small file is its last line:

* ``ManualBacktest(broker).run()`` prints one address, «Manual backtest: http://…/», and
  serves it until Ctrl+C;
* the address is a panel: every symbol of the venue, searchable and grouped (Binance by
  its quote asset; MetaTrader by its path, read in the background the first time); the
  saved backtests, with where each replay stands, its trades and its net result;
* «New backtest»: a symbol, a date range in the venue's clock, the history before the
  start, a balance, the leverage, the spread and commission (filled from the venue), the
  ticks — the venue's own or made from 1m candles — and a default size.  «Create» makes
  the backtest's folder, downloads its candles with the progress shown, and gives two
  links: **Chart** (its 1m chart, up to where the replay stands) and **Report**;
* Open, Extend (a later end date), Rename and Delete (it moves to ``_deleted/``) on the
  saved ones; after Ctrl+C every backtest is saved, and Open makes it again.

The Chart link is the backtest's replay — one clock, in Python, for every chart and
every browser on it:

* «＋ Chart» adds a chart of any timeframe (1m … 1w), ✕ takes one away; on a wide
  screen ⊞ LAYOUT arranges them for the backtest itself.  A chart's own timeframe menu
  switches it.  Its indicators (INDICATORS) and your drawings are kept with it;
* the bar under the page's header: ▶ / ⏸ at ×1 … ×3600 real time (×10 at first: a 1m
  candle in 6 s), ▶| one tick or one candle of any chart's timeframe, «Go to» a date
  and time — an earlier one goes back, once you say OK — and the replay's time.  Space
  plays or pauses, Shift+→ steps, with the pointer on a chart too;
* each chart's newest candle forms from the ticks played so far; a weekend takes no
  time; with «Pause on fills and closes» on (it is at first) the replay stops at the
  tick that fills an order or closes a position, and it always stops at the end;
* the charts, their arrangement, indicators and drawings are kept in the backtest's
  ``charts.json``, the speed and the step in its ``session.json``.

The backtests are kept in ``manual_backtests/`` beside this script (or ``--folder``),
with the candles they share in ``manual_backtests/_data``.  The panel is served on
127.0.0.1 only: from another machine, use an SSH tunnel.  It needs the network to
Binance's public market data, or a MetaTrader bridge (``MT5_WINE_SETUP.md``).
"""

from __future__ import annotations

import argparse
import os

from AlgoTradeKit import ManualBacktest
from AlgoTradeKit.broker import Broker, BrokerError

parser = argparse.ArgumentParser(description="A manual backtest's panel.")
parser.add_argument(
    "--folder", default=None, help="where backtests are kept (manual_backtests/ beside this script)"
)
parser.add_argument("--port", type=int, default=0, help="the panel's port (0: the first free)")
args = parser.parse_args()

bridge = os.environ.get("MT5_BRIDGE", "").strip()
try:
    if bridge:
        host, _, port = bridge.partition(":")
        broker = Broker(
            "metatrader", mode="bridge", host=host or "127.0.0.1", port=int(port or 18812)
        )
    else:
        broker = Broker("binance-spot")
except BrokerError as exc:
    raise SystemExit(f"The venue could not be reached: {exc}") from exc

ManualBacktest(broker, folder=args.folder, port=args.port).run()
