"""
``BinanceBroker`` — unified connector for Binance spot and USD-M futures.

Maps every Binance REST / WebSocket payload onto the shared ``broker`` types so
the rest of AlgoTradeKit treats Binance exactly like any other venue.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..._errors import BrokerError, ConnectionFailed, NotSupportedError, OrderError
from ..._stream import Stream
from ..._timeutil import next_open_ms, normalize_timeframe, now_ms
from ..._types import (
    COMMISSION_TYPE_PERCENTAGE,
    MARKET_FUTURES,
    MARKET_SPOT,
    ORDER_LIMIT,
    ORDER_MARKET,
    ORDER_STOP,
    ORDER_STOP_LIMIT,
    ORDER_TAKE_PROFIT,
    POSITION_LONG,
    POSITION_SHORT,
    SIDE_BUY,
    SIDE_SELL,
    STATUS_CANCELED,
    STATUS_EXPIRED,
    STATUS_FILLED,
    STATUS_NEW,
    STATUS_PARTIALLY_FILLED,
    STATUS_REJECTED,
    TIF_FOK,
    TIF_GTC,
    TIF_IOC,
    AccountInfo,
    Balance,
    Order,
    OrderResult,
    Position,
    SymbolInfo,
    Ticker,
    TradingCosts,
)
from ...base import BaseBroker, match_symbols
from ._endpoints import INTERVAL_MAP, MAX_KLINES_PER_REQUEST, resolve_endpoints
from ._rest import BinanceREST
from ._ws import UserDataStream, stream_book_ticker, stream_kline

# ---------------------------------------------------------------------------
# Small mapping tables
# ---------------------------------------------------------------------------

_TIF_TO_BINANCE = {TIF_GTC: "GTC", TIF_IOC: "IOC", TIF_FOK: "FOK"}
_TIF_FROM_BINANCE = {v: k for k, v in _TIF_TO_BINANCE.items()}

_STATUS_MAP = {
    "NEW": STATUS_NEW,
    "PARTIALLY_FILLED": STATUS_PARTIALLY_FILLED,
    "FILLED": STATUS_FILLED,
    "CANCELED": STATUS_CANCELED,
    "PENDING_CANCEL": STATUS_CANCELED,
    "REJECTED": STATUS_REJECTED,
    "EXPIRED": STATUS_EXPIRED,
}

_TYPE_FROM_BINANCE = {
    "MARKET": ORDER_MARKET,
    "LIMIT": ORDER_LIMIT,
    "STOP_MARKET": ORDER_STOP,
    "STOP_LOSS": ORDER_STOP,
    "STOP": ORDER_STOP_LIMIT,
    "STOP_LOSS_LIMIT": ORDER_STOP_LIMIT,
    "TAKE_PROFIT_MARKET": ORDER_TAKE_PROFIT,
    "TAKE_PROFIT": ORDER_TAKE_PROFIT,
    "TAKE_PROFIT_LIMIT": ORDER_TAKE_PROFIT,
}

# Standard VIP-0 taker fee per market — the get_trading_costs() fallback when
# the account commission endpoint is unavailable (unauthenticated / rejected).
_STANDARD_TAKER_FEE = {MARKET_SPOT: 0.001, MARKET_FUTURES: 0.0005}

# exchangeInfo (every symbol's filters) is read again after this long (v1.4.0).
_EXCHANGE_INFO_TTL_S = 3600.0
_clock = time.monotonic  # tests replace it

# Spot's 1-second candles (v1.4.0): a page holds 1,000 of them.
_SECOND_PAGE_MS = 1_000 * 1_000


def _decimals(step: str) -> int:
    """How many decimals a step written by Binance has: "0.01000000" → 2."""
    exponent = Decimal(str(step)).normalize().as_tuple().exponent
    return max(-int(exponent), 0)


def _num(x: float) -> str:
    """Format a number for Binance (no scientific notation, no trailing zeros)."""
    return f"{x:.8f}".rstrip("0").rstrip(".")


class BinanceBroker(BaseBroker):
    """
    Binance connector.

    Parameters
    ----------
    market:
        ``"spot"`` or ``"futures"`` (USD-M).
    api_key / api_secret:
        Optional.  Without them only public market-data calls work; private
        (account / trading) calls raise :class:`AuthenticationError`.
    testnet:
        Point at Binance testnet endpoints instead of live.
    """

    def __init__(
        self,
        market: str = MARKET_SPOT,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        testnet: bool = False,
        recv_window: int = 5000,
    ) -> None:
        market = market.lower().strip()
        self.market = MARKET_FUTURES if market == "futures" else MARKET_SPOT
        self.testnet = testnet
        self.name = f"binance-{self.market}" + ("-testnet" if testnet else "")
        self.supports_positions = self.market == MARKET_FUTURES

        self._ep = resolve_endpoints(self.market, testnet)
        self._rest = BinanceREST(self._ep, api_key, api_secret, recv_window)
        self._authenticated = self._rest.has_credentials
        self._user_stream: UserDataStream | None = None
        # exchangeInfo, read at most once an hour: (read at, {symbol: entry})
        self._symbols: tuple[float, dict[str, dict]] | None = None
        self._symbols_lock = threading.Lock()

    # ==================================================================
    # Market data (public)
    # ==================================================================

    def _interval(self, timeframe: str) -> str:
        tf = normalize_timeframe(timeframe)
        if tf not in INTERVAL_MAP:
            raise ValueError(f"Binance does not support timeframe '{tf}'.")
        return INTERVAL_MAP[tf]

    def fetch_candles(
        self, symbol: str, timeframe: str, start_ms: int, end_ms: int
    ) -> list[dict[str, Any]]:
        tf = normalize_timeframe(timeframe)
        interval = self._interval(tf)
        symbol = symbol.upper()

        out: list[dict[str, Any]] = []
        cursor = start_ms
        while cursor <= end_ms:
            raw = self._rest.fetch_klines(
                symbol, interval, cursor, end_ms, MAX_KLINES_PER_REQUEST
            )
            if not raw:
                break
            out.extend(self._parse_kline(k) for k in raw)
            if len(raw) < MAX_KLINES_PER_REQUEST:
                break
            cursor = next_open_ms(int(raw[-1][0]), tf)
        return out

    @staticmethod
    def _parse_kline(k: list) -> dict[str, Any]:
        return {
            "timestamp":       int(k[0]),
            "open":            float(k[1]),
            "high":            float(k[2]),
            "low":             float(k[3]),
            "close":           float(k[4]),
            "volume":          float(k[5]),
            "close_time":      int(k[6]),
            "quote_volume":    float(k[7]),
            "trades":          int(k[8]),
            "taker_buy_base":  float(k[9]),
            "taker_buy_quote": float(k[10]),
        }

    def _second_candles(self, symbol: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        """
        Spot's 1-second candles over ``[start_ms, end_ms]`` (v1.4.0) — the
        finest history Binance serves, which ``data.ticks_between`` makes into
        ticks.  Private: ``1s`` is not one of the library's timeframes.  Pages
        of 1,000 seconds, each the next 1,000 seconds whatever came back.
        Futures has none.
        """
        if self.market != MARKET_SPOT:
            raise NotSupportedError(f"{self.name} has no 1-second candles.")
        symbol = symbol.upper()
        out: list[dict[str, Any]] = []
        cursor = int(start_ms) // 1000 * 1000
        while cursor <= end_ms:
            page_end = min(cursor + _SECOND_PAGE_MS - 1, int(end_ms))
            raw = self._rest.fetch_klines(symbol, "1s", cursor, page_end, 1000)
            out.extend(self._parse_kline(k) for k in raw)
            cursor = page_end + 1
        return out

    # ---- symbols (v1.4.0) ----

    def _exchange_info(self) -> dict[str, dict]:
        """Every trading symbol's ``exchangeInfo`` entry, by name, read at most
        once an hour.  Spot asks for trading symbols only (6 MB instead of 18)."""
        with self._symbols_lock:
            cached = self._symbols
            if cached is not None and _clock() - cached[0] < _EXCHANGE_INFO_TTL_S:
                return cached[1]
            if self.market == MARKET_SPOT:
                try:
                    info = self._rest.public(
                        "GET", self._ep.exchange_info, {"symbolStatus": "TRADING"}
                    )
                except OrderError:  # a venue that does not know the filter
                    info = self._rest.public("GET", self._ep.exchange_info, {})
            else:
                info = self._rest.public("GET", self._ep.exchange_info, {})
            symbols = {
                entry["symbol"]: entry
                for entry in info.get("symbols", ())
                if entry.get("status") == "TRADING"
            }
            self._symbols = (_clock(), symbols)
            return symbols

    def list_symbols(self, group: str = "*") -> list[str]:
        """Trading symbols, sorted by name, filtered by *group* in MetaTrader's
        syntax (:func:`AlgoTradeKit.broker.base.match_symbols`): ``"*USDT"``,
        ``"BTC*,ETH*"``, ``"*USDT,!*UP*"``."""
        return match_symbols(sorted(self._exchange_info()), group)

    def symbol_info(self, symbol: str) -> SymbolInfo:
        """
        *symbol*'s specification from ``exchangeInfo``: ``tick_size`` from its
        price filter, ``digits`` that step's decimals (0.01 → 2), volumes from
        its lot size in the base asset, ``contract_size`` 1, the quote asset as
        ``group`` and as the profit currency.  A symbol that does not trade here
        raises :class:`BrokerError`.
        """
        name = symbol.upper().strip()
        entry = self._exchange_info().get(name)
        if entry is None:
            raise BrokerError(f"{self.name} has no symbol '{name}'")
        filters = {f.get("filterType"): f for f in entry.get("filters", ())}
        price = filters.get("PRICE_FILTER", {})
        lot = filters.get("LOT_SIZE", {})
        tick = str(price.get("tickSize") or "0")
        base, quote = str(entry.get("baseAsset", "")), str(entry.get("quoteAsset", ""))
        return SymbolInfo(
            symbol=name,
            description=f"{base}/{quote}",
            group=quote,
            digits=_decimals(tick),
            tick_size=float(tick),
            contract_size=1.0,
            volume_min=float(lot.get("minQty") or 0.0),
            volume_step=float(lot.get("stepSize") or 0.0),
            volume_max=float(lot.get("maxQty") or 0.0),
            base_currency=base,
            profit_currency=quote,
            raw=entry,
        )

    def get_ticker(self, symbol: str) -> Ticker:
        symbol = symbol.upper()
        price = self._rest.public("GET", self._ep.ticker_price, {"symbol": symbol})
        book = self._rest.public("GET", self._ep.book_ticker, {"symbol": symbol})
        return Ticker(
            symbol=symbol,
            last=float(price["price"]),
            bid=float(book.get("bidPrice", 0.0)),
            ask=float(book.get("askPrice", 0.0)),
            timestamp=now_ms(),
            raw={"price": price, "book": book},
        )

    def server_time(self) -> int:
        return self._rest.get_server_time()

    def get_trading_costs(self, symbol: str) -> TradingCosts:
        """
        Commission (taker — entries are market orders) + spread for *symbol*.

        Commission comes from the account commission endpoint; without
        credentials — or if the venue rejects the call — it falls back to the
        standard taker fee for the market (spot 0.1 %, futures 0.05 %), noted
        in ``raw``.  Spread is estimated from one book-ticker snapshot
        (``ask − bid``, price units).  Connection failures still raise.
        """
        symbol = symbol.upper()
        book = self._rest.public("GET", self._ep.book_ticker, {"symbol": symbol})
        bid = float(book.get("bidPrice", 0.0) or 0.0)
        ask = float(book.get("askPrice", 0.0) or 0.0)
        spread = max(ask - bid, 0.0) if (bid and ask) else 0.0
        commission, commission_raw = self._taker_commission(symbol)
        return TradingCosts(
            commission_type=COMMISSION_TYPE_PERCENTAGE,
            commission=commission,
            spread=spread,
            contract_size=None,
            raw={"commission": commission_raw, "book": book},
        )

    def _taker_commission(self, symbol: str) -> tuple[float, dict[str, Any]]:
        """Account taker rate, or the standard fee when the venue cannot answer."""
        fallback = _STANDARD_TAKER_FEE[self.market]
        if not self._authenticated:
            return fallback, {"source": "standard_taker_fee", "authenticated": False}
        try:
            if self.market == MARKET_FUTURES:
                resp = self._rest.signed(
                    "GET", self._ep.commission_rate, {"symbol": symbol}
                )
                return float(resp["takerCommissionRate"]), resp
            acct = self._rest.signed("GET", self._ep.account, {})
            rates = acct.get("commissionRates") or {}
            if "taker" in rates:
                return float(rates["taker"]), {"commissionRates": rates}
            # Legacy spot account payload: basis points (10 = 0.1 %).
            return (
                float(acct.get("takerCommission", 0)) / 10_000,
                {"takerCommission": acct.get("takerCommission")},
            )
        except ConnectionFailed:
            raise
        except (BrokerError, KeyError, TypeError, ValueError) as exc:
            return fallback, {"source": "standard_taker_fee", "error": str(exc)}

    # ---- streaming ----

    def stream_candles(
        self,
        symbol: str,
        timeframe: str,
        on_candle: Callable[[dict[str, Any]], None],
        *,
        closed_only: bool = True,
    ) -> Stream:
        interval = self._interval(timeframe)

        def _handle(msg: dict[str, Any]) -> None:
            k = msg.get("k")
            if not k:
                return
            if closed_only and not k.get("x", False):
                return
            on_candle({
                "timestamp":       int(k["t"]),
                "open":            float(k["o"]),
                "high":            float(k["h"]),
                "low":             float(k["l"]),
                "close":           float(k["c"]),
                "volume":          float(k["v"]),
                "close_time":      int(k["T"]),
                "quote_volume":    float(k.get("q", 0.0)),
                "trades":          int(k.get("n", 0)),
                "taker_buy_base":  float(k.get("V", 0.0)),
                "taker_buy_quote": float(k.get("Q", 0.0)),
                "closed":          bool(k.get("x", False)),
            })

        return stream_kline(self._ep, symbol, interval, _handle)

    def stream_ticker(self, symbol: str, on_tick: Callable[[Ticker], None]) -> Stream:
        sym = symbol.upper()

        def _handle(msg: dict[str, Any]) -> None:
            bid = float(msg.get("b", 0.0))
            ask = float(msg.get("a", 0.0))
            last = (bid + ask) / 2 if (bid and ask) else (bid or ask)
            on_tick(Ticker(symbol=sym, last=last, bid=bid, ask=ask, timestamp=now_ms(), raw=msg))

        return stream_book_ticker(self._ep, symbol, _handle)

    def stream_user_data(self, on_event: Callable[[dict[str, Any]], None]) -> UserDataStream:
        """Open the private account event stream (order / balance / position updates)."""
        self._require_auth()
        self._user_stream = UserDataStream(self._rest, self._ep, on_event).start()
        return self._user_stream

    # ==================================================================
    # Account (private)
    # ==================================================================

    def get_balance(self) -> list[Balance]:
        self._require_auth()
        if self.market == MARKET_FUTURES:
            rows = self._rest.signed("GET", self._ep.balance, {})
            out = []
            for r in rows:
                total = float(r["balance"])
                avail = float(r.get("availableBalance", total))
                if total or avail:
                    out.append(Balance(asset=r["asset"], free=avail,
                                       locked=max(total - avail, 0.0), total=total))
            return out
        # spot
        acct = self._rest.signed("GET", self._ep.account, {})
        out = []
        for b in acct.get("balances", []):
            free, locked = float(b["free"]), float(b["locked"])
            if free or locked:
                out.append(Balance(asset=b["asset"], free=free, locked=locked))
        return out

    def get_account_info(self) -> AccountInfo:
        self._require_auth()
        if self.market != MARKET_FUTURES:
            return AccountInfo(balances=tuple(self.get_balance()))
        acct = self._rest.signed("GET", self._ep.account, {})
        balances = tuple(
            Balance(asset=a["asset"], free=float(a.get("availableBalance", 0.0)),
                    locked=0.0, total=float(a.get("walletBalance", 0.0)))
            for a in acct.get("assets", []) if float(a.get("walletBalance", 0.0))
        )
        return AccountInfo(
            balances=balances,
            currency="USDT",
            equity=float(acct.get("totalMarginBalance", 0.0)),
            wallet_balance=float(acct.get("totalWalletBalance", 0.0)),
            available=float(acct.get("availableBalance", 0.0)),
            margin_used=float(acct.get("totalInitialMargin", 0.0)),
            unrealized_pnl=float(acct.get("totalUnrealizedProfit", 0.0)),
            raw=acct,
        )

    # ==================================================================
    # Trading (private)
    # ==================================================================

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
        self._require_auth()
        symbol = symbol.upper()
        # Fail before touching the venue: attached SL/TP is futures-only.
        if (stop_loss is not None or take_profit is not None) and self.market != MARKET_FUTURES:
            raise NotSupportedError(
                "Attached stop_loss/take_profit is futures-only. On spot, place a "
                "separate OCO/stop order after the entry fills."
            )
        params = self._build_order_params(
            symbol, side, quantity, type, price, stop_price,
            time_in_force, reduce_only, client_order_id,
        )
        resp = self._rest.signed("POST", self._ep.order, params)
        result = self._order_result(resp, symbol, side)

        # Best-effort protective orders (futures only — spot needs an OCO order).
        if stop_loss is not None or take_profit is not None:
            protective = self._attach_sl_tp(symbol, side, quantity, stop_loss, take_profit)
            if protective:
                object.__setattr__(result, "raw", {**result.raw, "protective": protective})
        return result

    def _build_order_params(
        self, symbol, side, quantity, order_type, price, stop_price,
        tif, reduce_only, client_order_id,
    ) -> dict:
        p: dict[str, Any] = {
            "symbol": symbol,
            "side": "BUY" if side == SIDE_BUY else "SELL",
            "quantity": _num(quantity),
        }
        if order_type == ORDER_MARKET:
            p["type"] = "MARKET"
        elif order_type == ORDER_LIMIT:
            if price is None:
                raise OrderError("Limit order requires a price.")
            p.update(type="LIMIT", price=_num(price),
                     timeInForce=_TIF_TO_BINANCE.get(tif, "GTC"))
        elif order_type == ORDER_STOP:
            if stop_price is None:
                raise OrderError("Stop order requires a stop_price.")
            p["type"] = "STOP_MARKET" if self.market == MARKET_FUTURES else "STOP_LOSS"
            p["stopPrice"] = _num(stop_price)
        elif order_type == ORDER_TAKE_PROFIT:
            if stop_price is None:
                raise OrderError("Take-profit order requires a stop_price.")
            p["type"] = "TAKE_PROFIT_MARKET" if self.market == MARKET_FUTURES else "TAKE_PROFIT"
            p["stopPrice"] = _num(stop_price)
        elif order_type == ORDER_STOP_LIMIT:
            if price is None or stop_price is None:
                raise OrderError("Stop-limit order requires price and stop_price.")
            p["type"] = "STOP" if self.market == MARKET_FUTURES else "STOP_LOSS_LIMIT"
            p.update(price=_num(price), stopPrice=_num(stop_price),
                     timeInForce=_TIF_TO_BINANCE.get(tif, "GTC"))
        else:
            raise OrderError(f"Unsupported order type '{order_type}'.")

        if reduce_only and self.market == MARKET_FUTURES:
            p["reduceOnly"] = "true"
        if client_order_id:
            p["newClientOrderId"] = client_order_id
        return p

    def _attach_sl_tp(self, symbol, entry_side, quantity, stop_loss, take_profit) -> dict:
        if self.market != MARKET_FUTURES:
            raise NotSupportedError(
                "Attached stop_loss/take_profit is futures-only. On spot, place "
                "a separate OCO/stop order after the entry fills."
            )
        exit_side = "SELL" if entry_side == SIDE_BUY else "BUY"
        placed: dict[str, Any] = {}
        for label, trigger, btype in (
            ("stop_loss", stop_loss, "STOP_MARKET"),
            ("take_profit", take_profit, "TAKE_PROFIT_MARKET"),
        ):
            if trigger is None:
                continue
            try:
                resp = self._rest.signed("POST", self._ep.order, {
                    "symbol": symbol, "side": exit_side, "type": btype,
                    "stopPrice": _num(trigger), "closePosition": "true",
                    "quantity": _num(quantity), "reduceOnly": "true",
                })
                placed[label] = str(resp.get("orderId"))
            except OrderError as exc:
                placed[f"{label}_error"] = str(exc)
        return placed

    def _order_result(self, resp: dict, symbol: str, side: str) -> OrderResult:
        executed = float(resp.get("executedQty", 0.0) or 0.0)
        avg = float(resp.get("avgPrice", 0.0) or 0.0)
        if not avg:
            fills = resp.get("fills") or []
            if fills:
                qty = sum(float(f["qty"]) for f in fills)
                cost = sum(float(f["qty"]) * float(f["price"]) for f in fills)
                avg = cost / qty if qty else 0.0
            elif executed:
                avg = float(resp.get("cummulativeQuoteQty", 0.0) or 0.0) / executed
        return OrderResult(
            order_id=str(resp.get("orderId", "")),
            symbol=symbol,
            side=side,
            status=_STATUS_MAP.get(resp.get("status", "NEW"), STATUS_NEW),
            filled_quantity=executed,
            avg_fill_price=avg,
            client_order_id=resp.get("clientOrderId", ""),
            raw=resp,
        )

    def cancel_order(self, order_id: str, symbol: str) -> bool:
        self._require_auth()
        self._rest.signed("DELETE", self._ep.order,
                          {"symbol": symbol.upper(), "orderId": order_id})
        return True

    def my_trades(
        self,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        from_id: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Account trade fills for *symbol* as raw venue dicts (oldest first) —
        futures ``GET /fapi/v1/userTrades``, spot ``GET /api/v3/myTrades``.
        Each row carries ``orderId`` / ``price`` / ``qty`` / ``time`` (spot
        rows also ``orderListId`` for OCO legs).

        The live trader reads offline exit fills from it during restart
        reconciliation; the real-fills display backfills from it too.
        """
        self._require_auth()
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        if from_id is not None:
            params["fromId"] = int(from_id)
        if limit is not None:
            params["limit"] = int(limit)
        return self._rest.signed("GET", self._ep.my_trades, params)

    def create_oco_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        *,
        take_profit_price: float,
        stop_price: float,
        stop_limit_price: float | None = None,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """
        Place a **spot** OCO order list: a LIMIT_MAKER take-profit leg paired
        with a STOP_LOSS leg (STOP_LOSS_LIMIT when *stop_limit_price* is given)
        — when one leg executes the venue cancels the other.  This is how a
        spot holding gets venue-native SL/TP protection (v1.0.0);
        futures attach separate reduce-only trigger orders instead.

        ``side`` is the **exit** side (``SIDE_SELL`` protects a long).  The
        returned :class:`OrderResult`'s ``order_id`` is the ``orderListId`` —
        pass it to :meth:`cancel_order_list` to cancel both legs.
        """
        self._require_auth()
        if self.market != MARKET_SPOT:
            raise NotSupportedError(
                "OCO order lists are spot-only. On futures, attach separate "
                "stop / take-profit trigger orders instead."
            )
        symbol = symbol.upper()
        tp_leg: dict[str, str] = {"Type": "LIMIT_MAKER", "Price": _num(take_profit_price)}
        if stop_limit_price is not None:
            sl_leg = {"Type": "STOP_LOSS_LIMIT", "StopPrice": _num(stop_price),
                      "Price": _num(stop_limit_price), "TimeInForce": "GTC"}
        else:
            sl_leg = {"Type": "STOP_LOSS", "StopPrice": _num(stop_price)}
        # A SELL exit sits its TP above / SL below the market; a BUY exit the opposite.
        above, below = (tp_leg, sl_leg) if side == SIDE_SELL else (sl_leg, tp_leg)
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": "SELL" if side == SIDE_SELL else "BUY",
            "quantity": _num(quantity),
        }
        for prefix, leg in (("above", above), ("below", below)):
            for key, value in leg.items():
                params[prefix + key] = value
        if client_order_id:
            params["listClientOrderId"] = client_order_id
        resp = self._rest.signed("POST", self._ep.order_list_oco, params)
        return OrderResult(
            order_id=str(resp.get("orderListId", "")),
            symbol=symbol,
            side=side,
            status=STATUS_NEW,
            client_order_id=resp.get("listClientOrderId", ""),
            raw=resp,
        )

    def cancel_order_list(self, symbol: str, order_list_id: str) -> bool:
        """Cancel a spot OCO order list (both legs) by ``orderListId``."""
        self._require_auth()
        if self.market != MARKET_SPOT:
            raise NotSupportedError("Order lists are spot-only.")
        self._rest.signed("DELETE", self._ep.order_list,
                          {"symbol": symbol.upper(), "orderListId": order_list_id})
        return True

    def cancel_all(self, symbol: str | None = None) -> int:
        self._require_auth()
        if self.market == MARKET_FUTURES and symbol:
            self._rest.signed("DELETE", self._ep.all_open_orders, {"symbol": symbol.upper()})
            return -1  # Binance returns a status, not a count
        return super().cancel_all(symbol)

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        self._require_auth()
        params = {"symbol": symbol.upper()} if symbol else {}
        rows = self._rest.signed("GET", self._ep.open_orders, params)
        return [self._parse_order(o) for o in rows]

    def _parse_order(self, o: dict) -> Order:
        price = float(o.get("price", 0.0) or 0.0)
        stop = float(o.get("stopPrice", 0.0) or 0.0)
        return Order(
            order_id=str(o.get("orderId", "")),
            symbol=o.get("symbol", ""),
            side=SIDE_BUY if o.get("side") == "BUY" else SIDE_SELL,
            type=_TYPE_FROM_BINANCE.get(o.get("type", ""), o.get("type", "").lower()),
            quantity=float(o.get("origQty", 0.0) or 0.0),
            price=price or None,
            stop_price=stop or None,
            status=_STATUS_MAP.get(o.get("status", "NEW"), STATUS_NEW),
            filled_quantity=float(o.get("executedQty", 0.0) or 0.0),
            timestamp=int(o.get("time") or o.get("updateTime") or 0),
            client_order_id=o.get("clientOrderId", ""),
            reduce_only=bool(o.get("reduceOnly", False)),
            time_in_force=_TIF_FROM_BINANCE.get(o.get("timeInForce", "GTC"), TIF_GTC),
            raw=o,
        )

    def open_positions(self, symbol: str | None = None) -> list[Position]:
        if self.market != MARKET_FUTURES:
            return []
        self._require_auth()
        params = {"symbol": symbol.upper()} if symbol else {}
        rows = self._rest.signed("GET", self._ep.position_risk, params)
        out = []
        for r in rows:
            amt = float(r.get("positionAmt", 0.0) or 0.0)
            if amt == 0.0:
                continue
            liq = float(r.get("liquidationPrice", 0.0) or 0.0)
            out.append(Position(
                symbol=r.get("symbol", ""),
                side=POSITION_LONG if amt > 0 else POSITION_SHORT,
                quantity=abs(amt),
                entry_price=float(r.get("entryPrice", 0.0) or 0.0),
                mark_price=float(r.get("markPrice", 0.0) or 0.0),
                unrealized_pnl=float(r.get("unRealizedProfit", 0.0) or 0.0),
                leverage=float(r.get("leverage", 1.0) or 1.0),
                liquidation_price=liq or None,
                position_id=r.get("symbol", ""),
                raw=r,
            ))
        return out

    def close_position(self, symbol: str, quantity: float | None = None) -> OrderResult:
        if self.market != MARKET_FUTURES:
            raise NotSupportedError("close_position is futures-only.")
        self._require_auth()
        positions = self.open_positions(symbol)
        if not positions:
            raise OrderError(f"No open position for {symbol}.")
        pos = positions[0]
        qty = quantity if quantity is not None else pos.quantity
        exit_side = SIDE_SELL if pos.side == POSITION_LONG else SIDE_BUY
        return self.create_order(symbol, exit_side, qty,
                                 type=ORDER_MARKET, reduce_only=True)

    def set_leverage(self, symbol: str, leverage: float) -> None:
        if self.market != MARKET_FUTURES:
            raise NotSupportedError("set_leverage is futures-only.")
        self._require_auth()
        self._rest.signed("POST", self._ep.leverage,
                          {"symbol": symbol.upper(), "leverage": int(leverage)})

    # ==================================================================
    # Lifecycle
    # ==================================================================

    def close(self) -> None:
        if self._user_stream is not None:
            self._user_stream.stop()
            self._user_stream = None
        self._rest.close()


# ---------------------------------------------------------------------------
# Module-level helpers — used by data.sources.binance to delegate REST klines
# ---------------------------------------------------------------------------

def public_broker(market: str, testnet: bool = False) -> BinanceBroker:
    """A credential-free connector (market-data only)."""
    return BinanceBroker(market=market, testnet=testnet)


def fetch_candles(
    market: str, symbol: str, timeframe: str, start_ms: int, end_ms: int,
    testnet: bool = False,
) -> list[dict[str, Any]]:
    """Standalone candle fetch (the logic ``data`` now delegates to)."""
    return public_broker(market, testnet).fetch_candles(symbol, timeframe, start_ms, end_ms)


def get_server_time(market: str, testnet: bool = False) -> int:
    return public_broker(market, testnet).server_time()
