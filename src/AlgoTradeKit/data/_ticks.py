"""
Ticks (v1.4.0): the venue's own — MetaTrader's bids and asks, Binance spot's
1-second candles — or made from 1m candles along MetaTrader's path, and kept on
disk a day at a time.

**The made path** is the one MetaTrader's tester walks and the engine walks
(``simulate``, MetaTrader's rules): a candle that closed up goes open → low →
high → close, one that closed down open → high → low → close, and a candle
that closed where it opened goes the other way from the candle before it (the
first such candle rises).  The open, both extremes and the close are always
among its points, so a stop at the high fills on made ticks as it does on the
candle; the points between them are shared among the three legs by length,
evenly spaced in price, and every point is evenly spaced in time over the
candle.

**The day cache**, ``<cache_dir>/<venue>/<SYMBOL>/ticks/<YYYY-MM-DD>.npz``:
``time`` (int64 ms), ``bid`` and ``ask`` as whole points (int64, a point being
``10**-digits``), ``digits``, and ``kind`` — ``venue`` (MetaTrader's ticks),
``seconds`` (Binance's 1-second candles made into paths; no ask) or ``none``
(a day the venue has no tick for: made from candles, and never asked again).
Ticks made from candles are not kept: they are made again in milliseconds.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..broker._errors import BrokerError
from . import _download
from ._download import (
    DAY_MS,
    FINAL_AFTER_MS,
    HOUR_MS,
    Pacer,
    ask,
    is_final,
    is_metatrader,
    month_start,
    paced_candles,
    symbol_folder,
    venue_folder,
)

SOURCE_VENUE = "venue"
SOURCE_CANDLES = "candles"

#: A candle is made into at least this many points (its open, extremes, close).
MIN_POINTS = 4
#: Binance's ``trades`` counts trades, often thousands a minute: at most this many.
EXCHANGE_MAX_POINTS = 60
#: A 1-second candle's path: its four points this far into its second.
_SECOND_OFFSETS_MS = (0, 250, 500, 750)

_KIND_VENUE, _KIND_SECONDS, _KIND_NONE = "venue", "seconds", "none"


@dataclass(frozen=True, eq=False)
class TickData:
    """
    Ticks of one symbol (v1.4.0): ``time`` in ms as the venue stamps them
    (int64), ``bid`` and ``ask`` (float64), oldest first; read-only arrays.
    ``made_days`` names the days (``"YYYY-MM-DD"``, the venue's clock) whose
    ticks were made from 1m candles rather than given by the venue.
    """

    time: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    made_days: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        arrays = {
            "time": np.array(self.time, dtype=np.int64),
            "bid": np.array(self.bid, dtype=np.float64),
            "ask": np.array(self.ask, dtype=np.float64),
        }
        if len({arr.shape for arr in arrays.values()}) != 1 or arrays["time"].ndim != 1:
            raise ValueError("TickData: time, bid and ask must be one-dimensional, one length.")
        for name, arr in arrays.items():
            arr.setflags(write=False)
            object.__setattr__(self, name, arr)
        object.__setattr__(self, "made_days", tuple(str(day) for day in self.made_days))

    def __len__(self) -> int:
        return int(self.time.shape[0])

    def __repr__(self) -> str:
        made = f", made_days={list(self.made_days)}" if self.made_days else ""
        return f"<TickData {len(self)} ticks{made}>"


# ---------------------------------------------------------------------------
# The made path
# ---------------------------------------------------------------------------


def ticks_from_candles(
    candles: Any,
    spread: float = 0.0,
    digits: int | None = None,
    *,
    max_points: int | None = None,
) -> TickData:
    """
    Ticks made from *candles* (v1.4.0) along MetaTrader's path: an up candle
    open → low → high → close, a down candle open → high → low → close, a candle
    closed where it opened the other way from the one before it (the first
    rises).

    Each candle gives as many points as its tick count (``trades``: MetaTrader's
    ``tick_volume``), at least 4, at most *max_points* when given (Binance's
    ``trades`` counts trades: ``data.ticks_between`` passes 60), evenly in time
    over the candle (its ``close_time``, else a minute); the open, both
    extremes and the close are among them, and the rest share the three legs
    by length.  Prices are rounded to *digits* when given; the ask is the bid
    plus *spread*.  *candles*: a DataFrame or mappings with ``timestamp``,
    ``open``, ``high``, ``low``, ``close`` (and ``trades``, ``close_time``).
    Every day of the candles is in ``made_days``.
    """
    if max_points is not None and int(max_points) < MIN_POINTS:
        raise ValueError(f"max_points must be at least {MIN_POINTS}, got {max_points}.")
    if spread < 0:
        raise ValueError(f"spread must be 0 or more, got {spread}.")
    frame = candles if isinstance(candles, pd.DataFrame) else pd.DataFrame(list(candles))
    if frame.empty:
        return TickData(np.empty(0, np.int64), np.empty(0), np.empty(0))
    frame = frame.sort_values("timestamp")
    return _made(frame, None, spread, digits, max_points)


def _made(
    frame: pd.DataFrame,
    rising: np.ndarray | None,
    spread: float,
    digits: int | None,
    max_points: int | None,
) -> TickData:
    """:func:`ticks_from_candles` on sorted candles, with their ways when the caller
    knows the candle before them (``ticks_between``: the day before's last)."""
    start = frame["timestamp"].to_numpy(np.int64)
    o, h, lo, c = (frame[col].to_numpy(np.float64) for col in ("open", "high", "low", "close"))
    trades = (
        frame["trades"].fillna(0).to_numpy(np.float64)
        if "trades" in frame
        else np.zeros(len(frame))
    )
    n = np.maximum(trades.astype(np.int64), MIN_POINTS)
    if max_points is not None:
        n = np.minimum(n, int(max_points))
    if "close_time" in frame and frame["close_time"].notna().all():
        span = frame["close_time"].to_numpy(np.int64) - start + 1
    else:
        span = np.full(len(frame), 60_000, dtype=np.int64)
    if rising is None:
        rising = candle_ways(o, c)
    first = np.where(rising, lo, h)
    second = np.where(rising, h, lo)
    time_, bid = _walk(start, span, n, o, first, second, c)
    bid = _round(bid, digits)
    return TickData(time_, bid, _round(bid + float(spread), digits), _days(start))


def candle_ways(opens: np.ndarray, closes: np.ndarray) -> np.ndarray:
    """Whether each candle is walked rising: closed up → yes, closed down → no;
    closed where it opened → the other way from the candle before it, the first
    of a series rising (the engine's rule, ``SimulationStepper.step``)."""
    opens, closes = np.asarray(opens, np.float64), np.asarray(closes, np.float64)
    known = closes != opens
    idx = np.arange(len(opens))
    last_known = np.maximum.accumulate(np.where(known, idx, -1))  # -1: none before
    anchor = np.maximum(last_known, 0)
    before = (last_known >= 0) & (closes[anchor] > opens[anchor])
    flips = (idx - last_known) % 2 == 1  # each such candle turns the way round
    return np.where(known, closes > opens, before ^ flips)


def _walk(start, span, n, v0, v1, v2, v3):
    """Every candle's *n* points along v0 → v1 → v2 → v3: (times, prices)."""
    legs = np.stack([np.abs(v1 - v0), np.abs(v2 - v1), np.abs(v3 - v2)], axis=1)
    total = legs.sum(axis=1)
    inner = n - MIN_POINTS  # points between the four vertices
    with np.errstate(invalid="ignore", divide="ignore"):
        share = np.where(total[:, None] > 0, inner[:, None] * legs / total[:, None], 0.0)
    share[total == 0, 0] = inner[total == 0]  # a flat candle: every point at its price
    base = np.floor(share).astype(np.int64)
    left = inner - base.sum(axis=1)  # largest remainders take the rest
    order = np.argsort(-(share - base), axis=1, kind="stable")
    rows = np.arange(len(n))
    for rank in range(3):
        base[rows, order[:, rank]] += left > rank
    pos1 = 1 + base[:, 0]
    pos2 = pos1 + 1 + base[:, 1]
    pos3 = pos2 + 1 + base[:, 2]  # == n - 1

    def rep(arr: np.ndarray) -> np.ndarray:
        return np.repeat(arr, n)  # one value per point of its candle

    k = np.arange(int(n.sum()), dtype=np.int64) - rep(np.cumsum(n) - n)
    p1, p2, p3 = rep(pos1), rep(pos2), rep(pos3)
    a, b, c, d = rep(v0), rep(v1), rep(v2), rep(v3)
    price = np.where(
        k <= p1,
        a + (b - a) * (k / p1),
        np.where(
            k <= p2, b + (c - b) * ((k - p1) / (p2 - p1)), c + (d - c) * ((k - p2) / (p3 - p2))
        ),
    )
    price = np.where(k == 0, a, price)  # the vertices exactly, not computed
    price = np.where(k == p1, b, price)
    price = np.where(k == p2, c, price)
    price = np.where(k == p3, d, price)
    times = rep(start) + (k * rep(span)) // rep(n)
    return times, price


def _round(prices: np.ndarray, digits: int | None) -> np.ndarray:
    return prices if digits is None else np.round(prices, int(digits))


def _days(times: np.ndarray) -> tuple[str, ...]:
    days = np.unique(np.asarray(times, np.int64) // DAY_MS)
    return tuple(_day_label(int(day) * DAY_MS) for day in days)


def _day_label(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def second_paths(seconds: Any) -> tuple[np.ndarray, np.ndarray]:
    """1-second candles made into ticks: each its path — the open, its extremes
    in MetaTrader's order, the close — at 0, 250, 500 and 750 ms into its second,
    a price equal to the one before it in that second left out."""
    frame = seconds if isinstance(seconds, pd.DataFrame) else pd.DataFrame(list(seconds))
    if frame.empty:
        return np.empty(0, np.int64), np.empty(0)
    frame = frame.sort_values("timestamp")
    start = frame["timestamp"].to_numpy(np.int64)
    o, h, lo, c = (frame[col].to_numpy(np.float64) for col in ("open", "high", "low", "close"))
    rising = candle_ways(o, c)
    path = np.stack([o, np.where(rising, lo, h), np.where(rising, h, lo), c], axis=1)
    keep = np.ones(path.shape, dtype=bool)
    keep[:, 1:] = path[:, 1:] != path[:, :-1]
    times = start[:, None] + np.array(_SECOND_OFFSETS_MS, dtype=np.int64)[None, :]
    return times[keep], path[keep]


# ---------------------------------------------------------------------------
# Ticks for a range: the venue's, or made
# ---------------------------------------------------------------------------


def ticks_between(
    broker: Any,
    symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    source: str = SOURCE_VENUE,
    spread: float = 0.0,
    venue_ask: bool = False,
    cache_dir: str | os.PathLike[str] | None = None,
) -> TickData:
    """
    Every tick of *symbol* from *start_ms* to *end_ms* (both included, ms as
    the venue stamps them), a day at a time (v1.4.0).

    ``source="venue"``: MetaTrader's ticks (``fetch_ticks``, an hour per call,
    only hours that have a 1m candle); Binance spot's 1-second candles, each
    made into its path; any other venue, and any day the venue has no tick for,
    made from 1m candles (:func:`ticks_from_candles`) and named in
    ``made_days``.  ``source="candles"``: every day made from 1m candles.

    The ask is the bid plus *spread*, unless *venue_ask* and the venue gave one
    (MetaTrader's ticks).  With *cache_dir*, the 1m candles are kept a month per
    file and the venue's ticks a day per file (``.npz``); a day is kept once it
    is over, and fetched whole then.  A day that is not kept is asked only for
    the hours the range touches.

    MetaTrader's terminal downloads the tick history it lacks, from the
    requested day up to what it holds, inside one call (12 months of XAUUSD:
    almost two minutes).  So before its first new day it is asked for one second
    of each month, from this one back: no call makes it fetch more than a month.
    """
    if source not in (SOURCE_VENUE, SOURCE_CANDLES):
        raise ValueError(f"ticks_between: source must be 'venue' or 'candles', got {source!r}.")
    if spread < 0:
        raise ValueError(f"spread must be 0 or more, got {spread}.")
    start_ms, end_ms = int(start_ms), int(end_ms)
    first_day = start_ms // DAY_MS * DAY_MS
    last_day = end_ms // DAY_MS * DAY_MS
    pacer = Pacer(broker)
    # Whole days of candles, never past this machine's clock and 14 hours
    candles_to = max(min(last_day + DAY_MS - 1, _download._now_ms() + FINAL_AFTER_MS), end_ms)
    candles = paced_candles(broker, symbol, first_day, candles_to, "1m", cache_dir, pacer)
    digits = _digits(broker, symbol, candles)
    kind = _venue_kind(broker) if source == SOURCE_VENUE else None
    cap = EXCHANGE_MAX_POINTS if str(getattr(broker, "name", "")).startswith("binance") else None
    folder = None
    if cache_dir is not None:
        folder = Path(cache_dir) / venue_folder(broker) / symbol_folder(broker, symbol) / "ticks"
    stamps = candles["timestamp"].to_numpy(np.int64) if not candles.empty else np.empty(0)
    ways = (
        candle_ways(candles["open"].to_numpy(np.float64), candles["close"].to_numpy(np.float64))
        if not candles.empty
        else np.empty(0, bool)
    )
    warmed = False
    times, bids, asks, made = [], [], [], []
    for day in range(first_day, last_day + 1, DAY_MS):
        in_day = (stamps >= day) & (stamps < day + DAY_MS)
        if not in_day.any():
            continue  # a weekend: nothing traded
        day_candles = candles[in_day]
        stored = None
        if kind is not None:
            stored = _load_day(folder, day) if folder is not None else None
            if stored is None:
                # A day that is kept is fetched whole; any other day only where the
                # range is: one hour of today costs one hour's calls.
                keep_day = folder is not None and is_final(day + DAY_MS - 1)
                hours = _hours(day_candles, None if keep_day else (start_ms, end_ms))
                if hours.size == 0:
                    continue  # the range has no candle in this day
                if kind == _KIND_VENUE and not warmed:
                    _warm_terminal(broker, symbol, day, pacer)
                    warmed = True
                stored = _fetch_day(broker, symbol, kind, hours, digits, pacer)
                if keep_day:
                    _save_day(folder, day, stored)
        if stored is None or stored["kind"] == _KIND_NONE:
            ticks = _made(day_candles, ways[in_day], spread, digits, cap)
            if ((ticks.time >= start_ms) & (ticks.time <= end_ms)).any():
                made.append(_day_label(day))
            times.append(ticks.time)
            bids.append(ticks.bid)
            asks.append(ticks.ask)
            continue
        scale = 10.0 ** stored["digits"]
        bid = stored["bid"] / scale
        if venue_ask and stored["kind"] == _KIND_VENUE:
            ask_ = stored["ask"] / scale
        else:
            ask_ = _round(bid + float(spread), digits)
        times.append(stored["time"])
        bids.append(bid)
        asks.append(ask_)
    if not times:
        return TickData(np.empty(0, np.int64), np.empty(0), np.empty(0))
    time_ = np.concatenate(times)
    keep = (time_ >= start_ms) & (time_ <= end_ms)
    return TickData(
        time_[keep], np.concatenate(bids)[keep], np.concatenate(asks)[keep], tuple(made)
    )


def _venue_kind(broker: Any) -> str | None:
    """What the venue keeps: MetaTrader its ticks, Binance spot 1-second candles;
    any other venue nothing (made from candles)."""
    if is_metatrader(broker):
        return _KIND_VENUE
    if getattr(broker, "market", "") == "spot" and hasattr(broker, "_second_candles"):
        return _KIND_SECONDS
    return None


def _digits(broker: Any, symbol: str, candles: pd.DataFrame) -> int:
    """The symbol's digits from the venue, else the most decimals among its closes."""
    try:
        return int(broker.symbol_info(symbol).digits)
    except (BrokerError, AttributeError, NotImplementedError):
        pass
    best = 0
    for close in candles["close"].tail(1_000) if not candles.empty else ():
        text = f"{round(float(close), 10):.10f}".rstrip("0")
        best = max(best, len(text.split(".")[1]) if "." in text else 0)
    return min(best, 8)


def _warm_terminal(broker: Any, symbol: str, first_day: int, pacer: Pacer) -> None:
    """One second of ticks from each month, this one back to *first_day*'s: the
    terminal then fetches at most one month of missing history per call."""
    month = month_start(_download._now_ms())
    target = month_start(first_day)
    while month >= target:
        pacer()
        ask(broker.fetch_ticks, symbol, month, month + 999, metatrader=True)
        month = month_start(month - 1)


def _hours(day_candles: pd.DataFrame, span: tuple[int, int] | None) -> np.ndarray:
    """The hours of a day that have a 1m candle, within *span* when given."""
    hours = np.unique(day_candles["timestamp"].to_numpy(np.int64) // HOUR_MS * HOUR_MS)
    if span is not None:
        hours = hours[(hours + HOUR_MS > span[0]) & (hours <= span[1])]
    return hours


def _fetch_day(
    broker: Any, symbol: str, kind: str, hours: np.ndarray, digits: int, pacer: Pacer
) -> dict[str, Any]:
    """A day's *hours* from the venue, as stored."""
    scale = 10.0**digits
    if kind == _KIND_VENUE:
        rows: list[dict[str, Any]] = []
        for hour in hours:
            pacer()
            rows.extend(
                ask(broker.fetch_ticks, symbol, int(hour), int(hour) + HOUR_MS - 1, metatrader=True)
            )
        rows = [row for row in rows if row["bid"] > 0]
        if not rows:
            return _empty_day(digits)
        bid = np.array([row["bid"] for row in rows], np.float64)
        ask_ = np.array([row["ask"] if row["ask"] > 0 else row["bid"] for row in rows], np.float64)
        return {
            "kind": _KIND_VENUE,
            "digits": digits,
            "time": np.array([row["time"] for row in rows], np.int64),
            "bid": np.rint(bid * scale).astype(np.int64),
            "ask": np.rint(ask_ * scale).astype(np.int64),
        }
    seconds: list[dict[str, Any]] = []
    for hour in hours:
        seconds.extend(broker._second_candles(symbol, int(hour), int(hour) + HOUR_MS - 1))
    if not seconds:
        return _empty_day(digits)
    time_, price = second_paths(seconds)
    return {
        "kind": _KIND_SECONDS,
        "digits": digits,
        "time": time_,
        "bid": np.rint(price * scale).astype(np.int64),
        "ask": np.empty(0, np.int64),
    }


def _empty_day(digits: int) -> dict[str, Any]:
    return {
        "kind": _KIND_NONE,
        "digits": digits,
        "time": np.empty(0, np.int64),
        "bid": np.empty(0, np.int64),
        "ask": np.empty(0, np.int64),
    }


def _day_path(folder: Path, day: int) -> Path:
    return folder / f"{_day_label(day)}.npz"


def _load_day(folder: Path, day: int) -> dict[str, Any] | None:
    path = _day_path(folder, day)
    if not path.exists():
        return None
    with np.load(path, allow_pickle=False) as data:
        return {
            "kind": str(data["kind"]),
            "digits": int(data["digits"]),
            "time": data["time"].astype(np.int64),
            "bid": data["bid"].astype(np.int64),
            "ask": data["ask"].astype(np.int64),
        }


def _save_day(folder: Path, day: int, stored: dict[str, Any]) -> None:
    """Write beside the real name, then rename into place."""
    folder.mkdir(parents=True, exist_ok=True)
    path = _day_path(folder, day)
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez_compressed(
        tmp,
        kind=np.array(stored["kind"]),
        digits=np.array(stored["digits"], np.int64),
        time=stored["time"],
        bid=stored["bid"],
        ask=stored["ask"],
    )
    os.replace(tmp, path)
