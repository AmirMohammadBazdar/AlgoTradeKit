"""
The manual backtest's session (v1.4.0): ``AlgoTradeKit.manual.ManualSession``.

A session replays one symbol's ticks through ``SimulationStepper`` and is traded
by hand; its folder keeps ``session.json`` (the settings, where the replay
stands) and ``journal.jsonl`` (a line per action, and a check line per close).
Opening the folder makes the account again from the actions and the ticks.

The venue is the fake MetaTrader terminal of ``test_data_ticks`` (no terminal,
no network) with the XAUUSD candles of 2026-11-03 13:59–15:00 and their tick
counts, made into ticks along MetaTrader's path.
"""

from __future__ import annotations

import json
import time

import pytest
from test_data_ticks import FakeTerminal, candle, ms
from test_simulate_orders import _NOV3, _T0, _at, _buy

import AlgoTradeKit.data._download as download
from AlgoTradeKit.broker import BrokerError
from AlgoTradeKit.manual import ManualSession
from AlgoTradeKit.simulate import (
    CLOSE_REASON_HAND_PARTIAL,
    CLOSE_REASON_TP,
    CLOSE_REASON_TP_PARTIAL,
    FromFill,
    Order,
    OrderRefused,
    Size,
    Target,
)

_END = _at("15:00") + 59_999
NAME = "XAUUSD 2026-11-03"


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05: November is over) and no pause between the
    fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


def _terminal(rows=_NOV3, **kw) -> FakeTerminal:
    candles = [
        candle(_T0 + i * 60_000, o, h, lo, c, n) for i, (_, o, h, lo, c, n) in enumerate(rows)
    ]
    return FakeTerminal(candles, **kw)


def _create(tmp_path, terminal=None, *, end_ms=_END, **kw) -> ManualSession:
    terminal = terminal or _terminal()
    settings = dict(
        venue=terminal,
        symbol="XAUUSD",
        start_ms=_at("13:59"),
        end_ms=end_ms,
        balance=10_000,
        spread=0.30,
        commission=0.0,
        leverage=100,
        ticks="candles",
        symbol_info=terminal.symbol_info("XAUUSD"),
    )
    settings.update(kw)
    return ManualSession.create(tmp_path / "manual_backtests" / NAME, **settings)


def _q61() -> Order:
    """QUESTIONS.md Q6.1: 0.20 lots, stop 3897.31, half at TP1 3901.31 with the stop
    to the entry after it, the rest at TP2 3903.31."""
    return _buy(
        stop_loss=3897.31,
        targets=(Target(3901.31, 0.5), Target(3903.31)),
        stop_to_entry_after_tp1=True,
    )


def _journal(session) -> list[dict]:
    text = (session.path / "journal.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines()]


def _state(session) -> tuple:
    report = session.report()
    return (
        session.clock,
        session.trades,
        session.positions,
        session.orders,
        round(session.balance, 9),
        round(session.equity, 9),
        report.total_pnl,
        report.balance_history,
    )


# ---------------------------------------------------------------------------
# Trading through a session
# ---------------------------------------------------------------------------


class TestASession:
    def test_q61_one_trade_in_two_slices(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        assert session.place(_q61()) == 1
        session.advance(_at("14:15") - 1)
        first, second = session.trades
        assert (first.close_reason, first.exit_price, first.net_pnl) == (
            CLOSE_REASON_TP_PARTIAL,
            3901.31,
            pytest.approx(20.0),
        )
        assert (second.close_reason, second.exit_price, second.net_pnl) == (
            CLOSE_REASON_TP,
            3903.31,
            pytest.approx(40.0),
        )
        report = session.report()
        assert report.total_pnl == pytest.approx(60.0)
        assert sum(t.net_pnl for t in report.closed_trades) / sum(
            t.risk_amount for t in report.closed_trades
        ) == pytest.approx(1.5)

    def test_q32_going_back_to_14_30_removes_the_14_45_buy_and_keeps_1(self, tmp_path):
        """QUESTIONS.md Q3.2: at 15:00 #1 has closed (+$60) and a buy of 0.10 at 14:45
        (ask 3915.12) stands at +$173.90 (bid 3932.51); back to 14:30, #1 stays."""
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:45") - 1)
        assert session.place(_buy(lots=0.10)) == 2
        session.advance(_at("15:00") - 1)
        [buy] = session.positions
        assert (buy.ticket, buy.price, buy.price_now) == (2, 3915.12, 3932.51)
        assert buy.profit == pytest.approx(173.90)
        assert session.go_back(_at("14:30")) == {"to": _at("14:30"), "actions": 1, "positions": 1}
        assert session.clock == _at("14:30")
        assert session.positions == [] and session.orders == []
        assert [(t.trade_id, t.close_reason) for t in session.trades] == [
            (1, CLOSE_REASON_TP_PARTIAL),
            (1, CLOSE_REASON_TP),
        ]
        assert _journal(session)[-1]["action"] == "back"
        # the next order takes the ticket the removed one had
        session.advance(_at("14:31"))
        assert session.place(_buy(lots=0.10)) == 2
        reopened = ManualSession.load(session.path)
        assert _state(reopened) == _state(session)

    def test_q76_a_market_orders_stop_and_targets_count_from_its_fill(self, tmp_path):
        """QUESTIONS-PART-7.md Q7.6 (a): a market buy placed with its stop 2.00 from the
        fill, TP1 at 2R and TP2 6.00 from it has them from the tick that fills it; the
        journal keeps them as given, the account made again is the same, and the what-if
        has the plan as it filled."""
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        targets = (Target(FromFill(r=2), 0.5), Target(FromFill(6.0)))
        assert session.place(_buy(stop_loss=FromFill(2.0), targets=targets)) == 1
        session.advance(_at("14:07"))  # the next tick: it fills there
        [pos] = session.positions
        price = pos.price
        assert pos.stop_loss == round(price - 2.0, 2)
        assert [t.price for t in pos.targets] == [round(price + 4.0, 2), round(price + 6.0, 2)]
        assert pos.risk == pytest.approx(40.0)
        [place] = [r for r in _journal(session) if r.get("action") == "place"]
        assert place["order"]["stop_loss"] == {"from_fill": 2.0}
        assert place["order"]["targets"] == [[{"r": 2.0}, 0.5], [{"from_fill": 6.0}, 1.0]]
        session.save()
        assert _state(ManualSession.load(session.path)) == _state(session)
        [trade] = session._what_if_trades()
        assert (trade.price, trade.stop_loss, trade.targets) == (
            price,
            pos.stop_loss,
            tuple(t.price for t in pos.targets),
        )

    def test_going_back_is_to_an_earlier_time(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:10"))
        with pytest.raises(ValueError, match="is not before the replay's time"):
            session.go_back(_at("14:10"))

    def test_a_close_by_hand_at_the_next_tick(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_buy())
        session.advance(_at("14:09") + 30_000)
        bid = session.positions[0].price_now
        session.close(1, 0.10)
        [half] = session.advance(_at("14:10"))
        assert (half.close_reason, half.size) == (CLOSE_REASON_HAND_PARTIAL, 0.10)
        assert abs(half.exit_price - bid) < 0.5  # the tick after the one the close came at
        assert [line["action"] for line in _journal(session) if "action" in line] == [
            "place",
            "close_part",
        ]

    def test_no_price_before_the_first_tick_and_no_order_at_the_end(self, tmp_path):
        session = _create(tmp_path)
        with pytest.raises(OrderRefused, match="No price yet"):
            session.place(_buy())
        session.advance(_END)
        with pytest.raises(OrderRefused, match="The replay is at its end"):
            session.place(_buy())

    def test_refusals_leave_no_line(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:00"))  # the 14:00 open: ask 3906.16
        with pytest.raises(OrderRefused, match="0.004 lots is below the minimum 0.01"):
            session.place(
                Order(side="buy", kind="market", size=Size("risk_money", 0.8), stop_loss=3904.16)
            )
        assert _journal(session) == []

    def test_the_venues_ticks(self, tmp_path):
        """ticks="venue": MetaTrader's own; the ask is the bid + the spread, or with
        venue_ask the tick's own."""
        hour = _at("14:00")
        ticks = [
            {"time": hour + 1_000, "bid": 3905.86, "ask": 3905.96},
            {"time": hour + 2_000, "bid": 3905.90, "ask": 3906.00},
        ]
        for venue_ask, fill in ((False, 3906.20), (True, 3906.00)):
            terminal = _terminal(ticks=ticks)
            folder = tmp_path / str(venue_ask)
            session = _create(folder, terminal, ticks="venue", venue_ask=venue_ask)
            session.advance(hour + 1_500)
            session.place(_buy(lots=0.10))
            session.advance(hour + 2_500)
            assert session.positions[0].price == fill
            assert terminal.asked("ticks")  # the venue was asked for its ticks


# ---------------------------------------------------------------------------
# The folder
# ---------------------------------------------------------------------------


class TestTheFolder:
    def test_its_files(self, tmp_path):
        session = _create(tmp_path)
        folder = tmp_path / "manual_backtests" / NAME
        assert sorted(p.name for p in folder.iterdir()) == ["journal.jsonl", "session.json"]
        settings = json.loads((folder / "session.json").read_text())
        assert settings["symbol"] == "XAUUSD" and settings["venue"] == "metatrader"
        assert settings["trade_server"] == "Alpari-MT5-Demo"
        assert settings["commission_type"] == "per_lot" and settings["currency"] == "USD"
        assert settings["cache_dir"] == "../_data"
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:15"))
        lines = _journal(session)
        assert [line.get("action", "check") for line in lines] == ["place", "check", "check"]
        assert lines[0]["at"] == _at("14:07") - 1 and lines[0]["lots"] == 0.20
        assert lines[1]["check"]["price"] == 3901.31 and lines[2]["check"]["ticket"] == 1
        assert (tmp_path / "manual_backtests" / "_data" / "metatrader-Alpari-MT5-Demo").is_dir()

    def test_a_folder_holds_one_backtest(self, tmp_path):
        _create(tmp_path)
        with pytest.raises(FileExistsError, match="is not empty"):
            _create(tmp_path)

    def test_what_create_refuses(self, tmp_path):
        with pytest.raises(ValueError, match="is not after the start"):
            _create(tmp_path, end_ms=_at("13:59"))
        with pytest.raises(ValueError, match="ticks must be 'venue' or 'candles'"):
            _create(tmp_path, ticks="real")
        with pytest.raises(ValueError, match="balance must be more than 0"):
            _create(tmp_path, balance=0)

    def test_made_again_from_its_folder_it_is_the_same(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:20"))
        limit = session.place(_buy(kind="limit", price=3908.10, lots=0.10, stop_loss=3905.00))
        stop = session.place(_buy(kind="stop", price=3930.00, lots=0.10))
        session.advance(_at("14:22"))
        session.modify(limit, stop_loss=3906.00)
        session.cancel(stop)
        session.advance(_at("14:40"))
        session.close(limit, 0.05)
        session.advance(_at("14:50"))
        session.save()
        reopened = ManualSession.load(session.path, broker=_terminal())
        assert reopened.mismatches == []
        assert _state(reopened) == _state(session)
        assert len(session.trades) == 3 and len(session.positions) == 1
        # and from the disk cache alone
        assert _state(ManualSession.load(session.path)) == _state(session)

    def test_a_killed_session_reopens_with_every_action(self, tmp_path):
        session = _create(tmp_path)
        written = (session.path / "session.json").read_text()  # never written again
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:45") - 1)
        session.place(_buy(lots=0.10))
        session._saver.cancel()
        (session.path / "session.json").write_text(written)
        (session.path / "session.json.tmp").write_text("{ half a file")
        reopened = ManualSession.load(session.path)
        assert reopened.clock == _at("14:45") - 1  # the last action's time
        assert [o.ticket for o in reopened.orders] == [2]
        assert [t.exit_price for t in reopened.trades] == [3901.31, 3903.31]

    def test_a_killed_session_reopens_where_its_last_close_was(self, tmp_path):
        session = _create(tmp_path)
        written = (session.path / "session.json").read_text()
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:20"))  # TP1 at 14:08, TP2 at 14:13: two check lines
        session._saver.cancel()
        (session.path / "session.json").write_text(written)
        reopened = ManualSession.load(session.path)
        assert reopened.clock == session.trades[-1].close_time
        assert [t.exit_price for t in reopened.trades] == [3901.31, 3903.31]

    def test_a_session_killed_after_going_back_reopens_there(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:45") - 1)
        session.place(_buy(lots=0.10))
        session.advance(_at("15:00"))
        session.save()
        written = (session.path / "session.json").read_text()  # at 15:00
        session.go_back(_at("14:30"))
        (session.path / "session.json").write_text(written)
        reopened = ManualSession.load(session.path)
        assert reopened.clock == _at("14:30")
        assert reopened.positions == [] and reopened.orders == []

    def test_a_journal_line_cut_short_is_left_out_and_named(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.save()
        with open(session.path / "journal.jsonl", "a") as handle:
            handle.write('{"action":"place","at":17937')
        reopened = ManualSession.load(session.path)
        assert reopened.mismatches[0].startswith("the journal's last line was cut short")
        assert [o.ticket for o in reopened.orders] == [1]

    def test_session_json_follows_within_two_seconds(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:30"))
        path = session.path / "session.json"
        deadline = time.monotonic() + 30
        while json.loads(path.read_text())["clock_ms"] != _at("14:30"):
            assert time.monotonic() < deadline, "session.json was not written"
            time.sleep(0.05)

    def test_extend(self, tmp_path):
        session = _create(tmp_path, end_ms=_at("14:30"))
        session.advance(_at("14:50"))
        assert session.clock == _at("14:30")
        with pytest.raises(ValueError, match="the end can only move later"):
            session.extend(_at("14:20"))
        session.extend(_END)
        session.advance(_at("14:50"))
        assert session.clock == _at("14:50")
        session.save()
        reopened = ManualSession.load(session.path)
        assert (reopened.end_ms, reopened.start_ms, reopened.clock) == (
            _END,
            _at("13:59"),
            _at("14:50"),
        )


# ---------------------------------------------------------------------------
# What opening the folder finds
# ---------------------------------------------------------------------------


class TestChecks:
    def test_a_trade_whose_ticks_changed_says_so(self, tmp_path, capsys):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:20"))
        session.save()
        # The broker's 14:13 candle now stops under TP2: the 14:14 candle opens past it
        month = tmp_path / "manual_backtests/_data/metatrader-Alpari-MT5-Demo/XAUUSD/1m/2026-11.csv"
        lines = month.read_text().splitlines()
        row = [i for i, line in enumerate(lines) if line.startswith(str(_at("14:13")))][0]
        cells = lines[row].split(",")
        cells[2], cells[4] = "3903.00", "3903.00"  # high, close
        lines[row] = ",".join(cells)
        month.write_text("\n".join(lines) + "\n")
        reopened = ManualSession.load(session.path)
        assert reopened.mismatches == ["trade #1 now closes at 3904.80, was 3903.31"]
        assert "trade #1 now closes at 3904.80, was 3903.31" in capsys.readouterr().out
        # said once: the next opening compares with what the ticks make now
        assert ManualSession.load(session.path).mismatches == []

    def test_an_action_refused_now_is_named(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:00"))
        session.save()
        with open(session.path / "journal.jsonl", "a") as handle:
            line = {"action": "close", "at": _at("14:00"), "ticket": 9, "wall": 0}
            handle.write(json.dumps(line) + "\n")
        reopened = ManualSession.load(session.path)
        assert reopened.mismatches == [
            "closing #9 at 2026-11-03 14:00:00 is refused now: "
            "#9 is not an open order or position of this account"
        ]

    def test_without_its_broker_a_month_not_in_the_cache_is_named(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:30"))
        session.save()
        month = tmp_path / "manual_backtests/_data/metatrader-Alpari-MT5-Demo/XAUUSD/1m/2026-11.csv"
        month.unlink()
        with pytest.raises(BrokerError, match="not in the cache.*ManualSession.load"):
            ManualSession.load(session.path)
        assert ManualSession.load(session.path, broker=_terminal()).clock == _at("14:30")


class TestTheReport:
    def test_the_balance_after_each_trade_and_once_an_hour(self, tmp_path):
        session = _create(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_END)
        history = session.report().balance_history
        times = [h["timestamp"] for h in history]
        assert times[0] == _at("13:59") and times[-1] == _END
        assert _at("14:00") in times and _at("15:00") in times
        closes = [t.close_time for t in session.trades]
        # after TP1: $20 made and the other half $20 up; after TP2: $60, nothing open
        assert [h["equity"] for h in history if h["timestamp"] in closes] == [
            pytest.approx(10_040.0),
            pytest.approx(10_060.0),
        ]
        assert session.report().final_balance == pytest.approx(10_060.0)


class TestTheModule:
    def test_it_exports_the_session(self):
        import AlgoTradeKit.manual as manual

        assert manual.__all__ == ["Exit", "ManualBacktest", "ManualSession", "Scenario"]

    def test_nothing_imports_manual_and_manual_imports_no_trader_or_notify(self):
        """``manual`` is a top-level user of the library, as ``trader`` is: it imports
        any sibling but ``trader`` and ``notify``, and nothing imports it."""
        import ast
        from pathlib import Path

        import AlgoTradeKit

        root = Path(AlgoTradeKit.__file__).parent
        for path in root.rglob("*.py"):
            inside = path.relative_to(root).parts[0] == "manual"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            # The package's own lazy re-export, inside its __getattr__, as run_live's of
            # trader is: `from AlgoTradeKit import ManualBacktest` (v1.4.0 Part 5)
            lazy = set()
            if path == root / "__init__.py":
                lazy = {
                    id(node)
                    for function in ast.walk(tree)
                    if isinstance(function, ast.FunctionDef) and function.name == "__getattr__"
                    for node in ast.walk(function)
                }
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [alias.name for alias in node.names]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                parts = {part for name in names for part in name.split(".")}
                if inside:
                    assert not parts & {"trader", "notify"}, f"{path} imports {names}"
                elif id(node) in lazy and names == ["manual", "ManualBacktest"]:
                    continue
                else:
                    assert "manual" not in parts, f"{path} imports {names}"
