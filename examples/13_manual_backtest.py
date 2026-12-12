"""
A manual backtest's panel — Binance spot's public data, no key.

    python examples/13_manual_backtest.py                     # prints one address: open it
    python examples/13_manual_backtest.py --port 8600         # a fixed port
    python examples/13_manual_backtest.py --folder my_backtests
    python examples/13_manual_backtest.py --strategy          # a strategy on the charts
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
  and time — or, once it is open, a click on a candle of any chart: the replay goes to
  that candle's close — an earlier one goes back, once you say OK — and the replay's
  time.  Space plays or pauses, Shift+→ steps, with the pointer on a chart too;
* each chart's newest candle forms from the ticks played so far; a weekend takes no
  time; with «Pause on fills and closes» on (it is at first) the replay stops at the
  tick that fills an order or closes a position, and it always stops at the end;
* the charts, their arrangement, indicators and drawings are kept in the backtest's
  ``charts.json``, the speed and the step in its ``session.json``.

Under the charts you trade, as on MetaTrader:

* the order ticket: Buy or Sell; Market, Limit or Stop; a stop and up to three targets,
  each typed as a price, in points or (a target) in R, with the share each closes — a
  market order's points and R count from where it fills, the next tick, a pending
  order's from its own price; «after TP1: stop to entry», «after TP2: stop to TP1»; an
  expiry; the size in lots, % of the balance at risk, money at risk or position value,
  with ½ and ×2.  Before you place it, it shows the lots, the money at risk, the margin
  and each target's R — the engine's own numbers;
* «Place by lines»: a click on a chart puts the entry there, the stop one ATR(14) of
  that chart away and the target at 2R; drag them (the kind follows the side of the
  price: under a buy's ask a limit, over it a stop), Enter places, Esc takes them away;
* the toolbox — Trade, History, Journal — with each position and order, ✕, ½,
  «Close part…» and «Modify…»; every position's and order's lines on every chart, with
  their prices on the axis, which you drag to change them.  A market order or a close
  given while the replay is paused fills at once: the replay plays to the next tick.
* each chart's POSITIONS menu draws your closed trades as boxes, from the entry to the last
  exit: None (at first), Ticked — the ones ticked in the toolbox's History, where «Tick all»
  and «Untick all» sit under the list — or All.  An open position keeps its lines.

With ``--strategy`` the program has a strategy — a textbook moving-average cross that draws
a line at each crossing and erases it once price takes it out (``MovingAverageLines`` below;
not one to trade, it is here to show the walk):

* the panel's form has «Strategy on the charts», and each saved backtest a «Strategy: on» /
  «Strategy: off» button.  On, the backtest walks its strategy each time it opens, as a live
  session would — ``run()`` over the history, then each closed 15m candle — in the background:
  ACTIVITY shows how far, and so does the bar under the page's header;
* each chart's STRATEGY button shows the strategy as it stood at the replay's time, on any
  timeframe, and its ▾ menu ticks which parts: «Lines», what it draws with ``draw()`` and
  ``erase()``; «Crosses», a chart of its own (``strategy_charts``) where it marks each cross
  with a box; «Signals», arrows (point at one for its entry, stop and target) and small marks
  for its exits; «Positions», its own account's trades — sized at 1 % of the backtest's
  balance, worked out as a live session would, each box labelled «Strategy #n».  They move
  with the replay; a Go to, forward or back, puts them as they stood then;
* the charts show the strategy as far as its walk has gone, so they need not wait for it;
* the strategy is a picture: its drawings cannot be dragged or deleted, and its account is
  its own — your account, journal, report and what-if never see it.  One that raises stops
  where it raised, and the page says where.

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
from AlgoTradeKit.indicator import SMA
from AlgoTradeKit.strategy import BaseStrategy, ExitSignal, Signal


class MovingAverageLines(BaseStrategy):
    """SMA(9) over SMA(21) on 15m candles.  A cross up gets a line at its candle's low
    and is a buy, its stop on the line; a cross down gets a line at its candle's high and
    is a sell.  (A candle that closes on its line gives no signal: no room for a stop.)
    A close beyond a line erases it, with an exit signal."""

    primary_timeframe = "15m"
    fast, slow = 9, 21
    warmup_period = 22

    def prepare_indicators(self, data):
        df = data[self.primary_timeframe].copy()
        for column, length in (("_fast", self.fast), ("_slow", self.slow)):
            enough = len(df) >= length
            df[column] = SMA(df["close"], length).sma.values if enough else float("nan")
        data[self.primary_timeframe] = df
        return data

    def setup(self, data):
        self.lines = {}  # the lines still standing: key -> (side, price)
        self.crosses = None  # a chart of its own, once the program hands it one

    def attach_crosses(self, chart):
        """A chart of its own (``strategy_charts``): a box at each cross from now on."""
        self.crosses = chart

    def generate_signals(self, i, data):
        df = data[self.primary_timeframe]
        before = df["_fast"].iat[i - 1] - df["_slow"].iat[i - 1]
        now = df["_fast"].iat[i] - df["_slow"].iat[i]
        if before <= 0 < now:
            side, price = "buy", float(df["low"].iat[i])
        elif before >= 0 > now:
            side, price = "sell", float(df["high"].iat[i])
        else:
            return []
        opened, close = int(df["timestamp"].iat[i]), float(df["close"].iat[i])
        key = f"{side}:{opened}"
        self.lines[key] = (side, price)
        if self.crosses is not None:  # the cross's candle, on its own chart
            color = "#26a69a" if side == "buy" else "#ef5350"
            low, high = float(df["low"].iat[i]), float(df["high"].iat[i])
            self.crosses.add_box(
                opened // 1000, high, opened // 1000 + 900, low, color, 0.25, color, side
            )
        self.draw(
            {
                "type": "trendline",
                "time1": opened // 1000,  # a drawing's times are Unix seconds
                "price1": price,
                "time2": None,  # to the newest candle, while it stands
                "price2": price,
                "key": key,
                "color": "#26a69a" if side == "buy" else "#ef5350",
            }
        )
        if close == price:
            return []
        risk = abs(close - price)
        return [
            Signal(
                direction="long" if side == "buy" else "short",
                entry_price=close,
                stop_loss=price,
                take_profit=close + 2 * risk if side == "buy" else close - 2 * risk,
                timestamp=opened,
                candle_index=i,
                timeframe=self.primary_timeframe,
            )
        ]

    def detect_exit_signals(self, i, data):
        df = data[self.primary_timeframe]
        opened, close = int(df["timestamp"].iat[i]), float(df["close"].iat[i])
        out = []
        for key, (side, price) in list(self.lines.items()):
            if (side == "buy" and close < price) or (side == "sell" and close > price):
                del self.lines[key]
                self.erase(key)
                out.append(ExitSignal("line taken out", close, opened, i))
        return out


def main() -> None:
    parser = argparse.ArgumentParser(description="A manual backtest's panel.")
    parser.add_argument(
        "--folder",
        default=None,
        help="where backtests are kept (manual_backtests/ beside this script)",
    )
    parser.add_argument("--port", type=int, default=0, help="the panel's port (0: the first free)")
    parser.add_argument(
        "--strategy",
        action="store_true",
        help="give the backtests a strategy to show on the charts",
    )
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

    if not args.strategy:
        ManualBacktest(broker, folder=args.folder, port=args.port).run()
        return
    ManualBacktest(
        broker,
        MovingAverageLines,
        # Its own charts, by name: the first gets what draw() and erase() make
        strategy_charts={
            "Lines": lambda strategy, chart: None,
            "Crosses": lambda strategy, chart: strategy.attach_crosses(chart),
        },
        folder=args.folder,
        port=args.port,
    ).run()


if __name__ == "__main__":
    main()
