"""
Downloads by time, kept on disk (v1.4.0).

A range of candles is asked for in windows of time — seven days at a time from
MetaTrader, 1,000 candles' worth from an exchange — and every window is asked
for, whatever the one before it brought back: a weekend, a holiday or a halt
inside a window no longer ends a download (``Collector`` stopped at the first
short window until 1.3.x).  MetaTrader's bridge serves every program on the
machine one call at a time, so its calls are 0.2 s apart, and the terminal's
passing refusal, «Call failed», is asked again.

With a ``cache_dir``, candles are kept a month per file::

    <cache_dir>/<venue>/<SYMBOL>/<timeframe>/<YYYY-MM>.csv

A month is fetched whole, and once it is over (this machine's clock 14 hours
past its end: every trade server's clock is within 14 hours of UTC) it is never
fetched again.  Until then it is ``<YYYY-MM>.partial.csv``, fetched again from
its last candle, which replaces a candle that was still forming.  ``<venue>`` is
the broker's name, and a MetaTrader account's trade server with it, so two
accounts' quotes never share a folder.  Times stay as the venue stamps them:
MetaTrader's in its trade server's clock, Binance's in UTC.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ..broker._errors import BrokerError
from ._utils import TIMEFRAME_MS, normalize_timeframe, now_ms

#: The library's 11 candle columns, in the order a CSV holds them.
COLUMNS = [
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "trades",
    "taker_buy_base",
    "taker_buy_quote",
]

DAY_MS = 86_400_000
HOUR_MS = 3_600_000

#: MetaTrader is asked for this much time per call.
MT5_WINDOW_MS = 7 * DAY_MS
#: An exchange is asked for this many candles' worth of time per call.
PAGE_CANDLES = 1_000
#: Pause between two MetaTrader calls: the bridge is shared, one call at a time.
MT5_PAUSE_S = 0.2
#: The terminal's passing refusal of a history request, asked again.
REFUSAL = "Call failed"
REFUSAL_RETRIES = 3
REFUSAL_WAIT_S = 5.0
#: A month (a day of ticks) is final this long after its end, by this machine's
#: clock: no trade server's clock is further than this from UTC.
FINAL_AFTER_MS = 14 * HOUR_MS

_sleep = time.sleep  # tests replace these two
_now_ms = now_ms


def is_metatrader(broker: Any) -> bool:
    """A MetaTrader connection (its bridge is shared, one call at a time)."""
    return getattr(broker, "name", "") == "metatrader"


class Pacer:
    """0.2 s between two MetaTrader calls of one download; nothing for an exchange."""

    def __init__(self, broker: Any) -> None:
        self.metatrader = is_metatrader(broker)
        self._first = True

    def __call__(self) -> None:
        if self.metatrader and not self._first:
            _sleep(MT5_PAUSE_S)
        self._first = False


def ask(fetch: Callable[..., Any], *args: Any, metatrader: bool) -> Any:
    """``fetch(*args)``; on MetaTrader a «Call failed» refusal is asked again,
    ``REFUSAL_RETRIES`` times ``REFUSAL_WAIT_S`` apart.  Anything else is raised."""
    for attempt in range(REFUSAL_RETRIES + 1):
        try:
            return fetch(*args)
        except BrokerError as exc:
            if not metatrader or attempt >= REFUSAL_RETRIES or REFUSAL not in str(exc):
                raise
            _sleep(REFUSAL_WAIT_S)
    raise AssertionError("unreachable")


def windows(broker: Any, timeframe: str, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """``[start_ms, end_ms]`` cut into the windows of time one call asks for."""
    tf_ms = TIMEFRAME_MS.get(timeframe)
    if tf_ms is None:  # months have no fixed length: the venue pages them
        return [(start_ms, end_ms)]
    step = MT5_WINDOW_MS if is_metatrader(broker) else PAGE_CANDLES * tf_ms
    out = []
    cursor = start_ms
    while cursor <= end_ms:
        out.append((cursor, min(cursor + step - 1, end_ms)))
        cursor += step
    return out


def iter_by_time(
    broker: Any,
    symbol: str,
    timeframe: str,
    start_ms: int,
    end_ms: int,
    pacer: Pacer | None = None,
) -> Iterator[tuple[list[dict[str, Any]], int]]:
    """
    Each window's candles, and the end of that window, from *start_ms* to
    *end_ms*: every window is asked for, whatever came back before it.
    *broker* needs only ``fetch_candles`` (a ``data.sources`` source works too).
    """
    metatrader = is_metatrader(broker)
    pacer = pacer or Pacer(broker)
    for w_start, w_end in windows(broker, timeframe, start_ms, end_ms):
        pacer()
        rows = ask(broker.fetch_candles, symbol, timeframe, w_start, w_end, metatrader=metatrader)
        yield [row for row in rows if w_start <= int(row["timestamp"]) <= w_end], w_end


def candles_between(
    broker: Any,
    symbol: str,
    start_ms: int,
    end_ms: int,
    timeframe: str = "1m",
    *,
    cache_dir: str | os.PathLike[str] | None = None,
) -> pd.DataFrame:
    """
    Every candle of *symbol* opening from *start_ms* to *end_ms* (both included,
    ms as the venue stamps them), downloaded by time (v1.4.0).

    Returns a DataFrame in the library's 11 columns, sorted, one row per
    candle.  *broker* is a ``Broker`` (any object with ``fetch_candles``).  With
    *cache_dir*, whole months are kept on disk and a finished month is never
    fetched again (this module's docstring); monthly candles (``"1M"``) are not
    cached — the folders ``1m`` and ``1M`` are one folder on Windows and macOS.
    """
    return paced_candles(broker, symbol, start_ms, end_ms, timeframe, cache_dir, Pacer(broker))


def paced_candles(
    broker: Any,
    symbol: str,
    start_ms: int,
    end_ms: int,
    timeframe: str,
    cache_dir: str | os.PathLike[str] | None,
    pacer: Pacer,
) -> pd.DataFrame:
    """:func:`candles_between` with the caller's pacer: its MetaTrader calls and
    the caller's own stay 0.2 s apart (``ticks_between`` asks for ticks next)."""
    tf = normalize_timeframe(timeframe)
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms < start_ms:
        raise ValueError(f"candles_between: end_ms ({end_ms}) is before start_ms ({start_ms}).")
    if cache_dir is None:
        rows = [
            row
            for chunk, _ in iter_by_time(broker, symbol, tf, start_ms, end_ms, pacer)
            for row in chunk
        ]
        return _frame(pd.DataFrame(rows, columns=COLUMNS), start_ms, end_ms)
    if tf not in TIMEFRAME_MS:
        raise ValueError(
            "candles_between keeps no cache of monthly candles ('1M'): the folders 1m and "
            "1M would be one folder on Windows and macOS. Ask without cache_dir."
        )
    folder = Path(cache_dir) / venue_folder(broker) / symbol_folder(broker, symbol) / tf
    months = [
        _month_candles(broker, symbol, tf, folder, label, m_start, m_end, pacer)
        for label, m_start, m_end in month_spans(start_ms, end_ms)
    ]
    return _frame(_concat(months), start_ms, end_ms)


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def safe_name(text: str) -> str:
    """*text* as a folder name on every system."""
    return _UNSAFE.sub("_", text).strip(" .") or "_"


def venue_folder(broker: Any) -> str:
    """The broker's name — ``binance-spot``, ``binance-futures`` — and for
    MetaTrader the account's trade server too: ``metatrader-Alpari-MT5-Demo``
    (``metatrader`` alone when the terminal has no account)."""
    name = str(getattr(broker, "name", "") or type(broker).__name__)
    server = str(getattr(broker, "trade_server", "") or "") if name == "metatrader" else ""
    return safe_name(f"{name}-{server}" if server else name)


def symbol_folder(broker: Any, symbol: str) -> str:
    """MetaTrader's names keep their case (``EURUSDm``); an exchange's are upper case."""
    return safe_name(symbol if is_metatrader(broker) else symbol.upper().strip())


# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------


def month_start(ms: int) -> int:
    """The first millisecond of the month *ms* falls in (the stamps' own clock)."""
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return int(datetime(dt.year, dt.month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def next_month_start(ms: int) -> int:
    dt = datetime.fromtimestamp(month_start(ms) / 1000, tz=timezone.utc)
    year, month = (dt.year + 1, 1) if dt.month == 12 else (dt.year, dt.month + 1)
    return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def month_spans(start_ms: int, end_ms: int) -> list[tuple[str, int, int]]:
    """``("YYYY-MM", first ms, last ms)`` of every month the range touches."""
    spans = []
    cursor = month_start(start_ms)
    while cursor <= end_ms:
        following = next_month_start(cursor)
        label = datetime.fromtimestamp(cursor / 1000, tz=timezone.utc).strftime("%Y-%m")
        spans.append((label, cursor, following - 1))
        cursor = following
    return spans


def is_final(last_ms: int) -> bool:
    """A month (or a day) whose last millisecond is *last_ms* can change no more."""
    return _now_ms() >= last_ms + 1 + FINAL_AFTER_MS


def _month_candles(
    broker: Any,
    symbol: str,
    timeframe: str,
    folder: Path,
    label: str,
    m_start: int,
    m_end: int,
    pacer: Pacer,
) -> pd.DataFrame:
    final_path = folder / f"{label}.csv"
    partial_path = folder / f"{label}.partial.csv"
    if final_path.exists():
        return read_candles(final_path)
    kept = read_candles(partial_path) if partial_path.exists() else None
    fetch_from = m_start if kept is None or kept.empty else int(kept["timestamp"].iloc[-1])
    # Nothing is asked past this machine's clock and 14 hours: no venue stamps later
    fetch_to = min(m_end, _now_ms() + FINAL_AFTER_MS)
    rows = []
    if fetch_from <= fetch_to:
        rows = [
            row
            for chunk, _ in iter_by_time(broker, symbol, timeframe, fetch_from, fetch_to, pacer)
            for row in chunk
        ]
    merged = _frame(_concat([kept, pd.DataFrame(rows, columns=COLUMNS)]), m_start, m_end)
    if is_final(m_end):
        write_atomic(final_path, merged)
        if partial_path.exists():
            partial_path.unlink()
    else:
        write_atomic(partial_path, merged)
    return merged


# ---------------------------------------------------------------------------
# Frames and files
# ---------------------------------------------------------------------------


def _frame(df: pd.DataFrame, start_ms: int, end_ms: int) -> pd.DataFrame:
    """The library's columns, ``timestamp`` int64, sorted, one row per candle (the
    last copy kept: a refetched candle replaces a forming one), cut to the range."""
    df = df.reindex(columns=COLUMNS)
    if df.empty:
        return df.astype({"timestamp": "int64"}).reset_index(drop=True)
    df = df.astype({"timestamp": "int64"})
    df = df.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
    df = df[(df["timestamp"] >= start_ms) & (df["timestamp"] <= end_ms)]
    return df.reset_index(drop=True)


def _concat(frames: list[pd.DataFrame | None]) -> pd.DataFrame:
    """The frames one after the other (empty ones left out)."""
    full = [df for df in frames if df is not None and not df.empty]
    if not full:
        return pd.DataFrame(columns=COLUMNS)
    return full[0] if len(full) == 1 else pd.concat(full, ignore_index=True)


def read_candles(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype={"timestamp": "int64"}).reindex(columns=COLUMNS)


def write_atomic(path: Path, df: pd.DataFrame) -> None:
    """Write *df* beside *path*, then rename it into place: a killed program never
    leaves half a file under the real name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)
