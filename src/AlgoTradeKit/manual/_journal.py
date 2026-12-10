"""
AlgoTradeKit.manual._journal
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
A manual backtest's folder (v1.4.0): ``session.json`` — its settings and where
the replay stands — and ``journal.jsonl``, one line per action.

Every write survives a program that is killed:

* a journal line is written whole and flushed as its action happens;
* ``session.json`` is written beside its name (``session.json.tmp``) and renamed
  into place — at most every 2 s, and when the session is saved — so a killed
  program loses at most 2 s of where the replay stood, never an action; a
  ``.tmp`` it left behind is never read.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..simulate import FromFill

SESSION_FILE = "session.json"
JOURNAL_FILE = "journal.jsonl"
#: ``session.json`` is written at most this often (and when the session is saved).
SAVE_EVERY_S = 2.0
#: The folder's layout; a later layout raises its number.
FORMAT = 1


def level_json(value: Any) -> Any:
    """A stop or a target as the journal keeps it: its price (or ``None``), or —
    a market order's, counted from its fill — ``{"from_fill": distance}`` or a
    target's ``{"r": r}``."""
    if isinstance(value, FromFill):
        return {"from_fill": value.distance} if value.distance is not None else {"r": value.r}
    return value


def level_of(value: Any) -> Any:
    """What ``level_json`` wrote, read back: a price stays a price, ``None`` stays
    ``None``."""
    if isinstance(value, dict):
        if set(value) == {"from_fill"}:
            return FromFill(float(value["from_fill"]))
        if set(value) == {"r"}:
            return FromFill(r=float(value["r"]))
        raise ValueError(f"Not a stop or a target: {value!r}")
    return value


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write *data* beside *path*, then rename it into place."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, sort_keys=True)
        handle.flush()
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def append_line(path: Path, record: dict[str, Any]) -> None:
    """Append one journal line and flush it."""
    line = json.dumps(record, separators=(",", ":"), sort_keys=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()


def read_lines(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """
    The journal's lines, and the text of a last line that does not read (a write
    cut short by a killed program), which is left out.  Any other unreadable line
    is an error: the journal is the backtest.
    """
    if not path.exists():
        return [], None
    with open(path, encoding="utf-8") as handle:
        raw = handle.read().split("\n")
    if raw and raw[-1] == "":
        raw.pop()
    records: list[dict[str, Any]] = []
    for number, text in enumerate(raw, start=1):
        try:
            records.append(json.loads(text))
        except json.JSONDecodeError:
            if number == len(raw):
                return records, text
            raise ValueError(f"{path}: line {number} is not a journal line: {text[:80]!r}")
    return records, None


class Saver:
    """Calls *save* at most every ``SAVE_EVERY_S`` seconds after a change, on a
    timer thread of its own; ``now()`` saves at once."""

    def __init__(self, save: Callable[[], None]) -> None:
        self._save = save
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def soon(self) -> None:
        with self._lock:
            if self._timer is None:
                self._timer = threading.Timer(SAVE_EVERY_S, self._fire)
                self._timer.daemon = True
                self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
        self._save()

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
