"""
AlgoTradeKit.manual
~~~~~~~~~~~~~~~~~~~
The manual backtest (v1.4.0): one symbol's past replayed tick by tick and traded
by hand, as on a MetaTrader account.

``ManualSession`` is a backtest's account and its folder: ``create`` makes one,
``load`` opens one, ``advance`` moves the replay, ``place`` / ``modify`` /
``close`` / ``cancel`` trade, ``go_back`` undoes what was done after a time,
``extend`` moves the end later, and ``report`` makes its ``SimulateReport``.
Every action is kept in the folder as it happens, and the account is made again
from them and the ticks when the folder is opened.

The account runs on the library's engine, ``simulate.SimulationStepper``, under
MetaTrader's rules: the orders are ``simulate.Order`` with a ``simulate.Size``
and ``simulate.Target`` values.

``manual`` uses ``broker``, ``data`` and ``simulate``; nothing in the library
imports it.
"""

from ._session import ManualSession

__all__ = ["ManualSession"]
