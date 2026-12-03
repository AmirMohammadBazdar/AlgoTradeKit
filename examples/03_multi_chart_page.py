"""
Several charts on one page, moving together  *(v1.1.0)*

    python examples/03_multi_chart_page.py [path/to/1m.csv]

Three views of the *same* 1m candles — 3m, 5m and 1h — laid out as one chart
across the top and two side by side underneath. Everything is served from one
port, so viewing this on a VPS needs a single SSH tunnel.

What to try
-----------
1. Scroll or zoom any chart. The others follow to the same **clock time**, not
   the same candle count, so the 1h view stays aligned with the 3m one.
2. Move the mouse over one chart — the crosshair appears on the others at the
   same instant.
3. `TIME` and `CROSSHAIR` in the page header turn each sync off and on.
4. Drag the divider between the rows, and the one between the two lower charts.
5. Each chart keeps its own toolbar: drawing tools, indicators, and its own
   timeframe selector. Change one chart's timeframe — only that one moves.
6. `⏵⏵ REPLAY` in the **page header** arms all three. Click a candle on any of
   them and they all jump there; one step advances every chart by one minute,
   so the 5m candle closes on its boundary while the 3m one is still forming.
7. The 1h chart starts in colours of its own, a dark blue background and no
   grid (`style=`, v1.3.0). Open Settings (the gear) on any chart: under
   «Colours», pick a background or candle colour, or turn «Grid» off, and every
   chart on the page follows. Your browser keeps the choice for the next visit;
   «Reset colours» brings back each chart's own. ☀ shows the light theme, whose
   colours are kept apart from the dark theme's.
8. Draw a box on the 5m chart (▭), click it and press Ctrl+C (⌘C). Point at the
   3m chart and press Ctrl+V: the same box lands there, at the same times and
   prices (v1.3.0). Right-click any chart away from drawings → `📋 Paste here`
   puts a copy at the click. Fibs, lines, texts and position boxes copy too.
9. `⊞ LAYOUT` in the page header: drag a chart onto another one's side to put it
   beside, above or below it, or onto its middle to swap the two; `DONE` keeps
   it in this browser, `RESET` brings the program's layout back (v1.3.0). Open
   the page on a phone held upright: the two lower charts stack, one under the
   other; turned sideways they are side by side again.
10. Point at a candle (v1.3.1). The price axis shows the price under the pointer,
    in the symbol's own decimals, and the other charts' crosshairs take the same
    price; the legend at the top reads that candle's O H L C V. Hold **Shift**: the
    crosshair snaps to the nearest of the candle's open, high, low and close. Draw a
    trend line (the line tool) with Shift held, and both its ends land on candle
    prices. `🧲` in the toolbar keeps the magnet on without Shift (a phone has none),
    on every chart of the page; your browser keeps it for the next visit. A
    horizontal line you draw shows its price on the price axis, in its colour.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _sample_data import one_minute_candles

from AlgoTradeKit.visual import Chart, ChartPage

candles = one_minute_candles(days=5)
print(f"  {len(candles)} 1m candles")


def view(title: str, timeframe: str, style: dict | None = None) -> Chart:
    chart = Chart(title=title, display_timeframe=timeframe, style=style)
    chart.set_data(candles)
    chart.add_indicator_spec({"kind": "ema", "period": 20})
    return chart


fast = view("BTC 3m", "3m")
slow = view("BTC 5m", "5m")
# The colours this chart starts in. The Settings panel changes them for whoever is
# looking, in their own browser; pictures (chart.screenshot()) keep these.
wide = view("BTC 1h", "1h", style={"background": "#101820", "grid": False})

page = ChartPage(title="BTC desk")
page.add(fast)              # row 0 — across the top
page.add(slow)              # row 1 — a new row underneath
page.add(wide, row=1)       # row 1 as well — beside `slow`

for chart in page.charts:
    print(f"  {chart.title:10} {chart.display_timeframe:>4} "
          f"→ {len(chart._bars):5} candles")
print(f"\n  One page, one port: {page.url}")
print("  Ctrl+C when you are done.")
page.show(block=True)
