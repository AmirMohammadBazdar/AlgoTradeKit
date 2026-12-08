"""
AlgoTradeKit.manual
~~~~~~~~~~~~~~~~~~~
The manual backtest (v1.4.0): one symbol's past replayed tick by tick and traded
by hand, as on a MetaTrader account.

``ManualBacktest`` is the small file's object: one address, a panel that lists
the venue's symbols and the saved backtests, and each open backtest's chart and
report on the same port::

    from AlgoTradeKit import ManualBacktest
    from AlgoTradeKit.broker import Broker

    ManualBacktest(Broker("metatrader", mode="bridge")).run()

``ManualSession`` is a backtest's account and its folder: ``create`` makes one,
``load`` opens one, ``advance`` moves the replay, ``place`` / ``modify`` /
``close`` / ``cancel`` trade, ``go_back`` undoes what was done after a time,
``extend`` moves the end later, and ``report`` makes its ``SimulateReport``.
Every action is kept in the folder as it happens, and the account is made again
from them and the ticks when the folder is opened.

The account runs on the library's engine, ``simulate.SimulationStepper``, under
MetaTrader's rules: the orders are ``simulate.Order`` with a ``simulate.Size``
and ``simulate.Target`` values.

``manual`` uses ``broker``, ``data``, ``simulate``, ``strategy``, ``visual`` and
``report``; nothing in the library imports it but the package's own lazy
``from AlgoTradeKit import ManualBacktest``.  ``ManualBacktest`` loads with its
first use: ``from AlgoTradeKit.manual import ManualSession`` loads no web server.
"""

from ._session import ManualSession

__all__ = ["ManualBacktest", "ManualSession"]


def __getattr__(name: str):
    # The manual backtest's server loads with its first use (v1.4.0): a script
    # that only drives a ManualSession needs no web server.
    if name == "ManualBacktest":
        from ._backtest import ManualBacktest

        return ManualBacktest
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
