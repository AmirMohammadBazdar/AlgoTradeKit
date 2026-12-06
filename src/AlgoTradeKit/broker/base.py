"""
``BaseBroker`` — the unified interface every venue connector implements.

A strategy / the (future) ``trader`` module only ever sees this interface, so a
Binance spot account, a Binance futures account, and a MetaTrader forex account
are interchangeable.  Each connector maps its venue payloads onto the shared
types in :mod:`AlgoTradeKit.broker._types` and hides all the differences.

Method groups
-------------
* **Market data** (public, no credentials): ``fetch_candles``, ``get_ticker``,
  ``server_time``, ``clock_offset_ms``, ``get_trading_costs``,
  ``stream_candles``, ``stream_ticker``; ``list_symbols``, ``symbol_info`` and
  ``fetch_ticks`` (v1.4.0).
* **Account** (private): ``get_balance``, ``get_account_info``.
* **Trading** (private): ``create_order`` (+ ``create_market_order`` /
  ``create_limit_order``), ``cancel_order``, ``cancel_all``, ``open_orders``,
  ``open_positions``, ``close_position``, ``set_leverage``.

Optional operations raise :class:`NotSupportedError` by default; private ones
raise :class:`AuthenticationError` when no credentials were supplied.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from statistics import median
from typing import Any

import pandas as pd

from ._errors import AuthenticationError, NotSupportedError
from ._stream import Stream
from ._timeutil import TIMEFRAME_MS, normalize_timeframe, now_ms
from ._types import (
    ORDER_LIMIT,
    ORDER_MARKET,
    TIF_GTC,
    AccountInfo,
    Balance,
    Order,
    OrderResult,
    Position,
    SymbolInfo,
    Ticker,
    TradingCosts,
)

_CANDLE_COLUMNS = [
    "timestamp", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "trades", "taker_buy_base", "taker_buy_quote",
]

# clock_offset_ms(): median over this many server_time() round trips…
_CLOCK_OFFSET_SAMPLES = 5
# …cached and re-measured once the cached value is older than this.
_CLOCK_OFFSET_TTL_MS = 5 * 60_000


class BaseBroker(ABC):
    """Abstract base for all exchange / broker connectors."""

    #: Human-readable connector name, e.g. ``"binance-futures"``, ``"metatrader"``.
    name: str = "base"
    #: One of ``MARKET_SPOT`` / ``MARKET_FUTURES`` / ``MARKET_FOREX``.
    market: str = ""
    #: Whether this venue has the concept of leveraged positions.
    supports_positions: bool = False

    # Connectors set this True once credentials are validated / present.
    _authenticated: bool = False

    # clock_offset_ms() cache: (offset_ms, measured_at_local_ms).
    _clock_offset_cache: tuple[int, int] | None = None

    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------

    @property
    def is_authenticated(self) -> bool:
        """True when credentials were supplied (private calls are allowed)."""
        return self._authenticated

    def _require_auth(self) -> None:
        if not self._authenticated:
            raise AuthenticationError(
                f"{self.name}: this operation needs API credentials. "
                "Create the broker with api_key/api_secret (or MetaTrader "
                "login/password) to place orders and read account data."
            )

    # ==================================================================
    # Market data (public)
    # ==================================================================

    @abstractmethod
    def fetch_candles(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> list[dict[str, Any]]:
        """
        Fetch OHLCV candles over ``[start_ms, end_ms]`` (both inclusive, UTC ms).

        Returns candle dicts in the library-standard 11-column schema, sorted
        ascending by ``timestamp`` — the exact shape ``data.CSVHandler`` and the
        rest of the pipeline expect.
        """

    def get_candles_df(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> pd.DataFrame:
        """Convenience wrapper: :meth:`fetch_candles` as a DataFrame."""
        rows = self.fetch_candles(symbol, timeframe, start_ms, end_ms)
        df = pd.DataFrame(rows, columns=_CANDLE_COLUMNS)
        if not df.empty:
            df["timestamp"] = df["timestamp"].astype("int64")
        return df

    def fetch_last_candles(
        self, symbol: str, timeframe: str, count: int
    ) -> list[dict[str, Any]]:
        """
        The most recent *count* candles.  The newest may still be forming:
        Binance's REST and MetaTrader's bar 0 both include it, and the trader's
        scheduler counts on that row.  A live seed wants closed candles only:
        :func:`last_closed_candles`.  Generic default: derive a start time from
        ``count`` and slice; connectors with a native "last N" call (e.g.
        MetaTrader ``copy_rates_from_pos``) override this.
        """
        tf = normalize_timeframe(timeframe)
        if tf not in TIMEFRAME_MS:
            raise NotSupportedError(f"fetch_last_candles is not available for '{tf}'.")
        end = now_ms()
        start = end - (count + 2) * TIMEFRAME_MS[tf]
        return self.fetch_candles(symbol, tf, start, end)[-count:]

    @abstractmethod
    def get_ticker(self, symbol: str) -> Ticker:
        """Latest price / bid / ask for *symbol*."""

    @abstractmethod
    def server_time(self) -> int:
        """Venue server time as a UTC millisecond timestamp."""

    def clock_offset_ms(self, *, force_refresh: bool = False) -> int:
        """
        Venue clock minus local clock, in milliseconds.

        Live scheduling (exact candle-close timing) must run on the **venue**
        clock, never the local one: ``venue_now = now_ms() + clock_offset_ms()``.
        Each sample brackets one :meth:`server_time` round trip and compares the
        server stamp against the local midpoint (cancels request/response
        asymmetry); the offset is the median of ``_CLOCK_OFFSET_SAMPLES``
        samples.  The result is cached and re-measured automatically once it is
        older than ``_CLOCK_OFFSET_TTL_MS``; ``force_refresh=True`` re-measures
        immediately.
        """
        cached = self._clock_offset_cache
        if not force_refresh and cached is not None:
            offset, measured_at = cached
            if now_ms() - measured_at < _CLOCK_OFFSET_TTL_MS:
                return offset
        samples = []
        for _ in range(_CLOCK_OFFSET_SAMPLES):
            local_before = now_ms()
            server = self.server_time()
            local_after = now_ms()
            samples.append(server - (local_before + local_after) // 2)
        offset = int(median(samples))
        self._clock_offset_cache = (offset, now_ms())
        return offset

    def get_trading_costs(self, symbol: str) -> TradingCosts:
        """
        The venue's trading costs for *symbol*, in ``SimulateConfig`` terms —
        used by the ``trader`` module to auto-build the display simulation
        config with the broker's real fee and spread.

        Connectors override this with venue data (Binance: commission endpoint
        + book ticker; MetaTrader: ``symbol_info``).  This default is for venues
        that cannot answer: zero costs, with a note in ``raw``.  User-supplied
        cost overrides (``TraderConfig.spread`` / ``commission``) always win
        over whatever this reports.
        """
        return TradingCosts(
            raw={"source": "default", "note": f"{self.name} reports no trading costs."}
        )

    def list_symbols(self, group: str = "*") -> list[str]:
        """
        The venue's symbol names (v1.4.0), filtered by *group* in MetaTrader's
        own syntax: conditions separated by commas and applied in order, ``*``
        for any text, ``!`` to leave out (``"*USDT,!*UP*"``) — see
        :func:`match_symbols`.  Connectors that cannot list raise
        :class:`NotSupportedError`.
        """
        raise NotSupportedError(f"{self.name} cannot list its symbols.")

    def symbol_info(self, symbol: str) -> SymbolInfo:
        """*symbol*'s specification — digits, tick size, contract size, volumes,
        currencies (v1.4.0).  Connectors that have none raise
        :class:`NotSupportedError`."""
        raise NotSupportedError(f"{self.name} gives no symbol specification.")

    def fetch_ticks(self, symbol: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        """
        Every tick of *symbol* over ``[start_ms, end_ms]`` (both inclusive, ms as
        the venue stamps them) as ``{"time", "bid", "ask"}`` dicts, oldest first
        (v1.4.0).  Only a venue that keeps tick history has them (MetaTrader);
        the others raise ``NotImplementedError``: ticks can then be made from
        candles (``data.ticks_from_candles``).
        """
        raise NotImplementedError(f"{self.name} has no tick history: use ticks made from candles")

    def stream_candles(
        self,
        symbol: str,
        timeframe: str,
        on_candle: Callable[[dict[str, Any]], None],
        *,
        closed_only: bool = True,
    ) -> Stream:
        """
        Subscribe to real-time candles.  *on_candle* receives library-standard
        candle dicts.  With ``closed_only=True`` only finished candles fire.
        """
        raise NotSupportedError(f"{self.name} does not support candle streaming.")

    def stream_ticker(
        self,
        symbol: str,
        on_tick: Callable[[Ticker], None],
    ) -> Stream:
        """Subscribe to real-time ticker updates."""
        raise NotSupportedError(f"{self.name} does not support ticker streaming.")

    # ==================================================================
    # Account (private)
    # ==================================================================

    @abstractmethod
    def get_balance(self) -> list[Balance]:
        """Per-asset balances (requires credentials)."""

    def get_account_info(self) -> AccountInfo:
        """Account-level snapshot.  Default: wraps :meth:`get_balance`."""
        return AccountInfo(balances=tuple(self.get_balance()))

    # ==================================================================
    # Trading (private)
    # ==================================================================

    @abstractmethod
    def create_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        *,
        type: str = ORDER_MARKET,
        price: float | None = None,
        stop_price: float | None = None,
        time_in_force: str = TIF_GTC,
        reduce_only: bool = False,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """Place an order.  Returns an :class:`OrderResult`."""

    def create_market_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        **kwargs: Any,
    ) -> OrderResult:
        """Convenience: market order."""
        return self.create_order(symbol, side, quantity, type=ORDER_MARKET, **kwargs)

    def create_limit_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        **kwargs: Any,
    ) -> OrderResult:
        """Convenience: limit order."""
        return self.create_order(
            symbol, side, quantity, type=ORDER_LIMIT, price=price, **kwargs
        )

    @abstractmethod
    def cancel_order(self, order_id: str, symbol: str) -> bool:
        """Cancel one working order.  Returns True on success."""

    def cancel_all(self, symbol: str | None = None) -> int:
        """Cancel all working orders (optionally for one symbol).  Returns count."""
        cancelled = 0
        for order in self.open_orders(symbol):
            if self.cancel_order(order.order_id, order.symbol):
                cancelled += 1
        return cancelled

    @abstractmethod
    def open_orders(self, symbol: str | None = None) -> list[Order]:
        """Working (pending / not-yet-filled) orders."""

    def open_positions(self, symbol: str | None = None) -> list[Position]:
        """
        Open leveraged positions.  Spot venues have none, so the default returns
        an empty list; futures / MetaTrader connectors override this.
        """
        return []

    def close_position(
        self,
        symbol: str,
        quantity: float | None = None,
    ) -> OrderResult:
        """Close (or partially close) an open position."""
        raise NotSupportedError(f"{self.name} does not support close_position.")

    def set_leverage(self, symbol: str, leverage: float) -> None:
        """Set leverage for a symbol (futures / margin only)."""
        raise NotSupportedError(f"{self.name} does not support set_leverage.")

    # ==================================================================
    # Lifecycle
    # ==================================================================

    def close(self) -> None:
        """Release sockets / sessions.  Override in connectors that hold them."""

    def __repr__(self) -> str:
        auth = "auth" if self._authenticated else "public"
        return f"<{self.__class__.__name__} name={self.name!r} {auth}>"


# ======================================================================
# Symbol patterns — MetaTrader's syntax, for every venue (v1.4.0)
# ======================================================================


def match_symbols(names: list[str], group: str = "*") -> list[str]:
    """
    The names *group* selects, in their own order, read as MetaTrader reads
    ``symbols_get(group)``: conditions separated by commas, applied in order;
    ``*`` matches any text and is the only wildcard; a condition that starts
    with ``!`` takes out what it matches.  ``"*USDT,!*UP*"``: every name ending
    in USDT except those holding UP.  Case is ignored.
    """
    chosen: set[str] = set()
    for condition in (group or "*").split(","):
        condition = condition.strip()
        if not condition:
            continue
        leave_out = condition.startswith("!")
        mask = condition[1:] if leave_out else condition
        pattern = re.compile(".*".join(re.escape(part) for part in mask.split("*")), re.IGNORECASE)
        hits = {name for name in names if pattern.fullmatch(name)}
        chosen = chosen - hits if leave_out else chosen | hits
    return [name for name in names if name in chosen]


# ======================================================================
# Closed candles only — for a live seed
# ======================================================================

def last_closed_candles(
    broker: Any, symbol: str, timeframe: str, count: int
) -> list[dict[str, Any]]:
    """
    The most recent *count* **closed** candles, for a live seed.

    A seed that kept the forming candle would hold it as it was at the start,
    and the feed's closed copy of it would then be skipped as a repeat: the
    first candle to close after a start never reached the strategy.  So a
    forming last row is left out, and one candle more is fetched to keep
    *count*.  *broker* needs only ``fetch_last_candles``; its
    ``clock_offset_ms``, when it has one, puts the test on the venue's clock.
    """
    rows = broker.fetch_last_candles(symbol, timeframe, count)
    if rows and _is_forming(broker, rows[-1], timeframe):
        rows = broker.fetch_last_candles(symbol, timeframe, count + 1)
        rows = drop_forming_candle(broker, rows, timeframe)[-count:]
    return rows


def drop_forming_candle(
    broker: Any, rows: list[dict[str, Any]], timeframe: str
) -> list[dict[str, Any]]:
    """*rows* without its last candle while that one is still forming."""
    if rows and _is_forming(broker, rows[-1], timeframe):
        return rows[:-1]
    return rows


def _is_forming(broker: Any, candle: dict[str, Any], timeframe: str) -> bool:
    """A candle opening at ``T`` is final once the venue's clock reaches
    ``T + timeframe`` — the trader scheduler's arithmetic (D2)."""
    tf_ms = TIMEFRAME_MS.get(normalize_timeframe(timeframe))
    if tf_ms is None:
        return False
    offset = 0
    clock = getattr(broker, "clock_offset_ms", None)
    if clock is not None:
        try:
            offset = int(clock())
        except Exception:  # the local clock, when the venue's cannot be read
            offset = 0
    return int(candle["timestamp"]) + tf_ms > now_ms() + offset
