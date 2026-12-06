from ._download import candles_between
from ._ticks import TickData, ticks_between, ticks_from_candles
from .collector import Collector
from .converter import (
    Converter,
    can_convert,
    detect_timeframe,
    resample_ohlcv,
    validate_conversion,
)
from .normalizer import Normalizer
from .sources import get_source
from .sources.base import BaseSource
from .sources.binance import BinanceSource
from .storage.csv_handler import CSVHandler

__all__ = [
    "Collector",
    "Converter",
    # Pure resampling API (v1.1.0)
    "resample_ohlcv",
    "detect_timeframe",
    "validate_conversion",
    "can_convert",
    # Downloads by time, symbols' ticks (v1.4.0)
    "candles_between",
    "ticks_between",
    "ticks_from_candles",
    "TickData",
    "Normalizer",
    "get_source",
    "BaseSource",
    "BinanceSource",
    "CSVHandler",
]
