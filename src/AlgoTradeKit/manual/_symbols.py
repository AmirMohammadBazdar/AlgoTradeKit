"""
AlgoTradeKit.manual._symbols
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
The venue's symbols for the panel's search (v1.4.0), each with its group:
MetaTrader's path without the symbol's own name («Metals\\Spot Metals»), an
exchange's quote asset («USDT»).

An exchange gives every symbol's specification in one request, so its groups
are there at once.  MetaTrader's list holds names only, and a symbol's path comes
with its specification, one call per symbol.  So the paths are read in the
background — the names the panel's search shows first, then the rest — 0.2 s
apart (the bridge serves every program on the machine one call at a time), and
never while a backtest downloads.  They are kept per trade server in
``<cache>/<venue>/symbols.json``: a later run asks for the list (one call) and
reads only the names it has not read; ↻ in the panel reads them all again.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..broker import BrokerError, NotSupportedError
from ..data._download import Pacer, ask, is_metatrader, venue_folder
from ._journal import read_json, write_json

#: Updates go to the panel at most this often while the paths are read.
UPDATE_EVERY_S = 1.0
#: The kept file is written at most this often while they are read.
SAVE_EVERY_S = 5.0
#: The search's names read first: at most this many at a time.
PREFERRED_MAX = 200
_FILE = "symbols.json"


def group_of(name: str, path: str) -> str:
    """MetaTrader's path without the symbol's own name:
    ``Metals\\Spot Metals\\XAUUSD`` → ``Metals\\Spot Metals``."""
    parts = [part for part in str(path or "").split("\\") if part]
    if parts and parts[-1] == name:
        parts.pop()
    return "\\".join(parts)


class SymbolBook:
    """
    The venue's symbols and their groups, read on a thread of its own.

    *on_change* gets each message for the panel: ``symbols`` (all of them) and
    ``symbols_update`` (what was read since).  *idle* is set while no backtest
    downloads: MetaTrader's paths are read only then.
    """

    def __init__(
        self,
        broker: Any,
        cache_dir: Path,
        *,
        on_change: Callable[[dict], None],
        idle: threading.Event,
    ) -> None:
        self._broker = broker
        self._metatrader = is_metatrader(broker)
        self._file = Path(cache_dir) / venue_folder(broker) / _FILE if self._metatrader else None
        self._on_change = on_change
        self._idle = idle
        self._lock = threading.Lock()
        self._names: list[str] = []
        self._known: dict[str, tuple[str, str]] = {}  # name → (description, group)
        self._redo: set[str] = set()  # ↻: names to read again
        self._wanted: list[str] = []
        self._fresh: list[str] = []
        self._error: str | None = None
        self._done = False
        self._stop = threading.Event()
        self._again = threading.Event()
        self._thread: threading.Thread | None = None

    # ── from the panel ────────────────────────────────────────────────────

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="manual-symbols", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._again.set()

    def prefer(self, names: list[str]) -> None:
        """Read these first (the names the panel's search shows)."""
        with self._lock:
            listed = set(self._names)
            self._wanted = [
                n for n in names if isinstance(n, str) and n in listed and self._pending(n)
            ][:PREFERRED_MAX]

    def refresh(self) -> None:
        """↻: the list, and every path, again."""
        with self._lock:
            self._done = False
        self._again.set()

    def snapshot(self) -> dict:
        """Every symbol: ``[name, description, group]``; the group is ``None``
        until MetaTrader's path is read."""
        with self._lock:
            return {
                "type": "symbols",
                "symbols": [self._row(name) for name in self._names],
                "groups": "path" if self._metatrader else "quote",
                "read": self._count(),
                "total": len(self._names),
                "done": self._done,
                "error": self._error,
            }

    # ── the reading ───────────────────────────────────────────────────────

    def _run(self) -> None:
        again = False
        while not self._stop.is_set():
            try:
                self._list(again)
                if self._metatrader:
                    self._read_paths()
                else:
                    self._read_exchange()
            except Exception as exc:  # the venue did not answer: say so, keep what is read
                with self._lock:
                    self._error = f"The symbols could not be read: {exc}. ↻ tries again."
                self._emit(self.snapshot())
            self._again.wait()
            self._again.clear()
            again = True

    def _list(self, again: bool) -> None:
        try:
            if self._metatrader:
                names = ask(self._broker.list_symbols, "*", metatrader=True)
            else:
                names = self._broker.list_symbols("*")
        except NotSupportedError:
            with self._lock:
                self._names, self._done = [], True
                self._error = (
                    f"{getattr(self._broker, 'name', 'This venue')} lists no symbols: "
                    "type the symbol's name."
                )
            self._emit(self.snapshot())
            return
        names = sorted({str(n) for n in names}, key=lambda n: (n.casefold(), n))
        kept = self._load() if self._metatrader and not again else None
        with self._lock:
            self._names = names
            self._error = None
            if kept is not None:
                self._known = {n: kept[n] for n in names if n in kept}
            self._redo = set(names) if again and self._metatrader else set()
            self._wanted = []
            self._fresh = []
            self._done = False  # until the groups are read (an exchange's: at once)
        self._emit(self.snapshot())

    def _read_paths(self) -> None:
        pacer = Pacer(self._broker)
        told = saved = time.monotonic()
        while not self._stop.is_set():
            with self._lock:
                if not any(self._pending(n) for n in self._names):
                    break
            pacer()
            while not self._idle.wait(timeout=0.5):  # never beside a download
                if self._stop.is_set():
                    return
            # Chosen only now: a search made meanwhile is read first
            with self._lock:
                name = self._next()
            if name is None:
                break
            try:
                info = ask(self._broker.symbol_info, name, metatrader=True)
            except BrokerError as exc:
                with self._lock:
                    self._error = f"Reading the symbols stopped at {name}: {exc}. ↻ tries again."
                break
            with self._lock:
                self._known[name] = (str(info.description or ""), group_of(name, info.group))
                self._redo.discard(name)
                self._fresh.append(name)
            now = time.monotonic()
            if now - told >= UPDATE_EVERY_S:
                self._update()
                told = now
            if now - saved >= SAVE_EVERY_S:
                self._save()
                saved = now
        with self._lock:
            self._done = not any(self._pending(n) for n in self._names)
        self._save()
        self._update()

    def _read_exchange(self) -> None:
        """An exchange's specifications come in one request: every group at once."""
        known = {}
        for name in list(self._names):
            try:
                info = self._broker.symbol_info(name)
            except (BrokerError, AttributeError, NotImplementedError):
                continue
            known[name] = (str(info.description or ""), str(info.group or ""))
        with self._lock:
            self._known = known
            self._done = True
        self._emit(self.snapshot())

    def _pending(self, name: str) -> bool:
        return name not in self._known or name in self._redo

    def _next(self) -> str | None:
        while self._wanted:
            name = self._wanted.pop(0)
            if self._pending(name):
                return name
        return next((n for n in self._names if self._pending(n)), None)

    def _count(self) -> int:
        return sum(1 for n in self._names if n in self._known)

    def _row(self, name: str) -> list:
        known = self._known.get(name)
        return [name, known[0], known[1]] if known else [name, "", None]

    def _update(self) -> None:
        with self._lock:
            rows = [self._row(n) for n in self._fresh]
            self._fresh = []
            message = {
                "type": "symbols_update",
                "symbols": rows,
                "read": self._count(),
                "total": len(self._names),
                "done": self._done,
                "error": self._error,
            }
        self._emit(message)

    def _emit(self, message: dict) -> None:
        try:
            self._on_change(message)
        except Exception:
            pass

    # ── the kept file (MetaTrader) ────────────────────────────────────────

    def _load(self) -> dict[str, tuple[str, str]]:
        try:
            data = read_json(self._file)
            return {str(n): (str(v[0]), str(v[1])) for n, v in data["symbols"].items()}
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return {}

    def _save(self) -> None:
        with self._lock:
            data = {"format": 1, "symbols": {n: list(v) for n, v in self._known.items()}}
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            write_json(self._file, data)
        except OSError:  # a read-only disk: the next run reads them again
            pass
