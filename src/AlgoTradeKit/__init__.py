"""AlgoTradeKit — Algorithmic Trading Toolkit"""

__version__ = "1.3.1"
__author__ = "Amir Mohammad Bazdar"

__all__ = ["run_live", "ManualBacktest"]


def __getattr__(name: str):
    # Lazy top-level re-export (v1.0.0): keeps ``import AlgoTradeKit``
    # lightweight — the trader/simulate stack loads only when actually used.
    if name == "run_live":
        from .trader import run_live

        return run_live
    # v1.4.0, the same way: the manual backtest's small file
    if name == "ManualBacktest":
        from .manual import ManualBacktest

        return ManualBacktest
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
