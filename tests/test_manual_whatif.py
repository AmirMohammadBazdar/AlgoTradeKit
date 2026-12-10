"""
The manual backtest's what-if (v1.4.0 Part 9): the same trades under other ways of
managing them.

Every trade keeps its entry (its fill tick, side, price and lots) and its plan as
it filled — or as edited in the what-if, which never touches the backtest itself
(Q8.2 a): «As traded» stays the record (Q9.1 a).  A scenario's exits and stop
rules manage each trade through the engine (``SimulationStepper.enter``) on the
backtest's own ticks, up to the replay's time.  «Keep my hand closes» keeps the
closes by hand (Q8.1 c).  A trade is a position, all its slices together (Q9.3
a).  ``Scenario`` and ``Exit`` are public (Q9.4 a).  On the charts, a scenario's
trades are boxes instead of the trades' lines (Q9.2 a).

The numbers are the questions' (``QUESTIONS-PART-9.md``), worked out on the XAUUSD
candles of 2026-11-03 13:59–15:00 made into ticks (the fake terminal of
``test_data_ticks``; no terminal, no network): Q6.1's buy +$60.00 as traded,
+$40.00 all at TP1, +$80.00 all at TP2; Q8.2's TP2 at 3905.31 +$80.00; Q8.1's
close by hand at the end of 14:07, +$26.40.
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest
from test_data_ticks import ms
from test_manual_backtest import Socket, _open_row, _traded, _venue
from test_manual_replay import Chart, Page
from test_manual_session import _create as _session
from test_manual_session import _q61, _terminal
from test_simulate_orders import _at, _buy, _cfg, _nov3_ticks

import AlgoTradeKit.data._download as download
import AlgoTradeKit.manual._whatif as whatif_module
from AlgoTradeKit.manual import Exit, ManualBacktest, ManualSession, Scenario
from AlgoTradeKit.manual._whatif import (
    LOOK_ONLY,
    WHATIF_FILE,
    Trade,
    account,
    exits_of,
    summary,
)
from AlgoTradeKit.simulate import (
    STOP_TO_ENTRY,
    STOP_TO_PREVIOUS,
    Order,
    OrderRefused,
    SimulationStepper,
    Size,
    Target,
)
from AlgoTradeKit.simulate._position_math import scenario_level_lots

_HALF = "Half at TP1, stop to entry, rest at TP2"
_ENDS = _at("15:00") + 59_999


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05: November is over) and no pause between the
    fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


def _traded61(tmp_path, upto=_ENDS) -> ManualSession:
    """Q6.1's buy, placed at 14:07: 0.20 lots, its stop 3897.31, half at TP1 3901.31
    (the stop to the entry after it), the rest at TP2 3903.31."""
    session = _session(tmp_path)
    session.advance(_at("14:07") - 1)
    session.place(_q61())
    session.advance(upto)
    return session


def _last_of_1407() -> int:
    ticks = _nov3_ticks()
    return int(ticks.time[np.searchsorted(ticks.time, _at("14:08")) - 1])


def _nets(session) -> dict[str, float]:
    return {name: round(session.what_if(name).total_pnl, 2) for name in session.scenarios}


def _account(session, name):
    """A scenario's trades where the replay stands, as the report page's row counts
    them (its run, made as the worker makes it)."""
    inputs = session._what_if_inputs()
    scenario = session._whatif.find(name)
    run = whatif_module._Run(
        inputs,
        scenario,
        whatif_module.entries_for(inputs, scenario, session._whatif),
        whatif_module.closes_for(inputs, scenario),
    )
    whatif_module.advance([run], inputs.clock, whatif_module._Days(inputs))
    return account(run.report(), run.stepper.positions)


# ---------------------------------------------------------------------------
# The engine: a trade opened where it filled, a stop rule per target
# ---------------------------------------------------------------------------


class TestTheEngine:
    def _stepper(self, balance=10_000):
        stepper = SimulationStepper(_cfg(initial_balance=balance), initial_trade_id=1)
        stepper.currency, stepper.digits = "USD", 2
        return stepper

    def test_enter_opens_a_position_where_it_filled_whatever_the_margin(self):
        stepper = self._stepper(balance=100)  # its margin, $781.83, is far over the balance
        stepper.step({"timestamp": 1_000, "bid": 3899.01, "ask": 3899.31})
        with pytest.raises(OrderRefused, match="Not enough free margin"):
            stepper.place(_buy(), 1_000)  # an order is refused
        stepper.enter(1, "buy", 3899.31, 0.20, 1_000, stop_loss=3897.31,
                      targets=(Target(3901.31),))  # fmt: skip
        [pos] = stepper.positions
        assert (pos.ticket, pos.side, pos.price, pos.lots, pos.stop_loss) == (
            1, "buy", 3899.31, 0.20, 3897.31,
        )  # fmt: skip
        assert pos.margin == pytest.approx(0.20 * 100 * 3899.31 / 100)
        assert stepper.wallet == pytest.approx(100 - pos.margin)
        assert stepper.trade_id_seq == 2
        stepper.step({"timestamp": 2_000, "bid": 3901.31, "ask": 3901.61})
        [closed] = stepper.closed_trades
        assert (closed.close_reason, closed.exit_price, closed.net_pnl) == ("tp", 3901.31, 40.0)

    def test_enter_checks_what_it_is_given(self):
        stepper = self._stepper()
        with pytest.raises(OrderRefused, match="No tick yet"):
            stepper.enter(1, "buy", 3899.31, 0.2, 1_000)
        stepper.step({"timestamp": 1_000, "bid": 3899.01, "ask": 3899.31})
        with pytest.raises(ValueError, match="side must be 'buy' or 'sell'"):
            stepper.enter(1, "long", 3899.31, 0.2, 1_000)
        with pytest.raises(ValueError, match="stops_after"):
            stepper.enter(1, "buy", 3899.31, 0.2, 1_000, targets=(Target(3901.31),),
                          stops_after=("entry", "entry"))  # fmt: skip
        stepper.enter(1, "buy", 3899.31, 0.2, 1_000)
        with pytest.raises(ValueError, match="#1 is open already"):
            stepper.enter(1, "buy", 3899.31, 0.2, 1_000)

    def test_a_stop_rule_per_target_moves_the_stop_after_each(self):
        """After exit 2 the stop to the entry — a rule the hand orders' two switches
        do not have — and to the target before it after exit 1 does nothing (there
        is none)."""
        stepper = self._stepper()
        stepper.step({"timestamp": 1_000, "bid": 99.70, "ask": 100.00})
        stepper.enter(
            1, "buy", 100.00, 0.30, 1_000, stop_loss=98.0,
            targets=(Target(101.0, 1 / 3), Target(102.0, 1 / 3), Target(103.0)),
            stops_after=(STOP_TO_PREVIOUS, STOP_TO_ENTRY),
        )  # fmt: skip
        stepper.step({"timestamp": 2_000, "bid": 101.0, "ask": 101.30})
        assert stepper.positions[0].stop_loss == 98.0  # «previous» after TP1: none before it
        stepper.step({"timestamp": 3_000, "bid": 102.0, "ask": 102.30})
        assert stepper.positions[0].stop_loss == 100.0  # to the entry after TP2
        stepper.step({"timestamp": 4_000, "bid": 99.9, "ask": 100.20})
        assert [(t.close_reason, t.size) for t in stepper.closed_trades] == [
            ("tp_rr", 0.1),
            ("tp_rr", 0.1),
            ("rf", 0.1),
        ]

    def test_the_hand_orders_switches_keep_their_meaning(self):
        stepper = self._stepper()
        stepper.step({"timestamp": 1_000, "bid": 99.70, "ask": 100.00})
        ticket = stepper.place(
            _buy(lots=0.30, stop_loss=98.0, targets=(Target(101.0, 1 / 3), Target(102.0, 1 / 3),
                 Target(103.0)), stop_to_entry_after_tp1=True, stop_to_tp1_after_tp2=True),
            1_000,
        )  # fmt: skip
        stepper.step({"timestamp": 1_500, "bid": 99.70, "ask": 100.00})  # the fill
        stepper.step({"timestamp": 2_000, "bid": 101.0, "ask": 101.30})
        assert stepper.positions[0].stop_loss == 100.0
        stepper.step({"timestamp": 3_000, "bid": 102.0, "ask": 102.30})
        assert (ticket, stepper.positions[0].stop_loss) == (1, 101.0)

    def test_enter_never_refuses_a_target_too_small_to_split(self):
        """0.01 lots, half at the first target: it closes nothing there — its stop rule
        still moves the stop — and the last target closes the 0.01."""
        stepper = self._stepper()
        stepper.step({"timestamp": 1_000, "bid": 99.70, "ask": 100.00})
        stepper.enter(1, "buy", 100.00, 0.01, 1_000, stop_loss=98.0,
                      targets=(Target(101.0, 0.5), Target(102.0)),
                      stops_after=(STOP_TO_ENTRY,))  # fmt: skip
        stepper.step({"timestamp": 2_000, "bid": 101.0, "ask": 101.30})
        assert stepper.closed_trades == [] and stepper.positions[0].stop_loss == 100.0
        stepper.step({"timestamp": 3_000, "bid": 102.0, "ask": 102.30})
        assert [(t.close_reason, t.size, t.exit_price) for t in stepper.closed_trades] == [
            ("tp", 0.01, 102.0)
        ]

    def test_a_what_ifs_lots_are_never_refused(self):
        config = _cfg()  # lots of 0.01, at least 0.01
        assert scenario_level_lots([0.5, 1.0], 0.20, config) == [0.10, None]
        assert scenario_level_lots([1 / 3, 1 / 3, 1.0], 0.20, config) == [0.06, 0.06, None]
        assert scenario_level_lots([0.5, 1.0], 0.01, config) == [0.0, None]  # nothing at TP1
        assert scenario_level_lots([0.95, 1.0], 0.20, config) == [0.19, None]
        assert scenario_level_lots([0.98, 0.5, 1.0], 0.20, config) == [0.19, None, 0.0]
        assert scenario_level_lots([0.97, 1.0], 0.20, config) == [0.19, None]


# ---------------------------------------------------------------------------
# A scenario
# ---------------------------------------------------------------------------


class TestAScenario:
    def test_it_checks_what_it_is_given(self):
        assert Exit("TP2").at == "tp2" and Exit(3).at == 3.0
        cases = [
            (lambda: Exit("tp4"), "at must be tp1, tp2, tp3 or a number of R"),
            (lambda: Exit(25), "R must be from 0.1 to 20"),
            (lambda: Exit("tp1", 1.5), "share is a part of the lots opened"),
            (lambda: Exit("tp1", stop="tp1"), "stop is None"),
            (lambda: Scenario(" ", (Exit("tp1"),)), "Give it a name."),
            (lambda: Scenario("x" * 41, (Exit("tp1"),)), "at most 40 characters"),
            (lambda: Scenario("A", ()), "1 to 3 exits"),
            (lambda: Scenario("A", (Exit("tp1", 0.5, STOP_TO_PREVIOUS), Exit("tp2"))),
             "After exit 1 there is no exit before it"),
            (lambda: Scenario("A", (Exit("tp1", 1.0), Exit("tp2"))),
             "Exit 1 closes 100 %: exit 2 gets nothing."),
            (lambda: Scenario("A", (Exit("tp1", 0.5), Exit("tp2", 0.5), Exit("tp3"))),
             "Exits 1 and 2 close 100 %: exit 3 gets nothing."),
        ]  # fmt: skip
        for make, text in cases:
            with pytest.raises(ValueError, match=text):
                make()

    def test_the_last_exit_closes_the_rest(self):
        scenario = Scenario("A", (Exit("tp1", 0.5, STOP_TO_ENTRY), Exit("tp2", 0.3, STOP_TO_ENTRY)))
        assert scenario.exits[-1] == Exit("tp2")

    def test_its_exits_on_a_trade(self):
        trade = Trade(1, 0, "buy", 3899.31, 0.20, "market", 3897.31, (3901.31,), (1.0,),
                      (False, False))  # fmt: skip
        both = Scenario("A", (Exit("tp1", 0.5, STOP_TO_ENTRY), Exit("tp2")))
        # a trade without a TP2 uses its last target for TP2
        assert exits_of(trade, 3897.31, (3901.31,), both, 2) == (
            (Target(3901.31, 0.5), Target(3901.31)),
            (STOP_TO_ENTRY, None),
        )
        # x R from the fill, in the symbol's digits: Q8.2's 3R = 3905.31
        three = Scenario("B", (Exit(3.0),))
        assert exits_of(trade, 3897.31, (), three, 2) == ((Target(3905.31),), (None,))
        sell = Trade(2, 0, "sell", 3905.86, 0.10, "market", 3908.00, (), (), (False, False))
        assert exits_of(sell, 3908.00, (), three, 2) == ((Target(3899.44),), (None,))
        # no stop: no R; no target: no TPk; the last one kept closes the rest
        mixed = Scenario("C", (Exit(2.0, 0.5, STOP_TO_ENTRY), Exit("tp1")))
        assert exits_of(trade, None, (3901.31,), mixed, 2) == ((Target(3901.31),), (None,))
        assert exits_of(trade, None, (), mixed, 2) == ((), ())


# ---------------------------------------------------------------------------
# The what-if of a session, in Python
# ---------------------------------------------------------------------------


class TestASessionsWhatIf:
    def test_q61_under_the_four_ready_made_scenarios(self, tmp_path):
        session = _traded61(tmp_path)
        assert session.scenarios == ["As traded", "All at TP1", "All at TP2", _HALF]
        assert _nets(session) == {"As traded": 60.0, "All at TP1": 40.0, "All at TP2": 80.0,
                                  _HALF: 60.0}  # fmt: skip
        [tp1] = session.what_if("All at TP1").closed_trades
        assert (tp1.trade_id, tp1.close_reason, tp1.exit_price, tp1.size) == (1, "tp", 3901.31, 0.2)
        assert session.what_if("All at TP1").closed_trades[0].close_time == _at("14:08") + 25_401

    def test_a_scenario_that_is_a_trades_own_plan_is_the_backtest_itself(self, tmp_path):
        session = _traded61(tmp_path)
        own, half = session.report(), session.what_if(_HALF)

        def rows(report):
            return [(t.trade_id, t.close_time, t.exit_price, t.size, t.net_pnl, t.close_reason,
                     t.sl_history) for t in report.closed_trades]  # fmt: skip

        assert rows(half) == rows(own)
        assert half.balance_history == own.balance_history
        assert half.total_pnl == own.total_pnl

    def test_q81_keep_my_hand_closes(self, tmp_path):
        """Closed by hand at the end of 14:07 (the bid 3900.63): «All at TP1» closes at
        TP1 (+$40.00), or keeps the close by hand (+$26.40) with the switch on."""
        session = _session(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_last_of_1407() - 1)
        session.close(1)
        session.advance(_ENDS)
        assert round(session.report().total_pnl, 2) == 26.40
        assert round(session.what_if("All at TP1").total_pnl, 2) == 40.00
        session._whatif.set_keep("tp1", True)
        [kept] = session.what_if("All at TP1").closed_trades
        assert (kept.close_reason, kept.exit_price, round(kept.net_pnl, 2)) == (
            "hand",
            3900.63,
            26.4,
        )
        mine = Scenario("Mine", (Exit("tp2"),), keep_hand_closes=True)
        assert round(session.what_if(mine).total_pnl, 2) == 26.40

    def test_a_partial_close_by_hand_is_kept_for_the_same_lots(self, tmp_path):
        session = _session(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_last_of_1407() - 1)
        session.close(1, 0.05)  # 0.05 of 0.20 at 3900.63
        session.advance(_ENDS)
        kept = Scenario("All at TP2, kept", (Exit("tp2"),), keep_hand_closes=True)
        parts = [
            (t.close_reason, t.size, t.exit_price) for t in session.what_if(kept).closed_trades
        ]
        assert parts == [("hand_part", 0.05, 3900.63), ("tp", pytest.approx(0.15), 3903.31)]

    def test_q82_an_edited_plan_lives_in_the_what_if(self, tmp_path):
        """TP2 at 3905.31 (3R): «Half at TP1, stop to entry, rest at TP2» +$80.00, «All at
        TP2» +$120.00; «As traded» and the backtest's own report stay +$60.00 (Q9.1 a)."""
        session = _traded61(tmp_path)
        [trade] = session._what_if_trades()
        session._whatif.set_plan(trade, 3897.31, [3901.31, 3905.31], 2)
        assert _nets(session) == {"As traded": 60.0, "All at TP1": 40.0, "All at TP2": 120.0,
                                  _HALF: 80.0}  # fmt: skip
        assert round(session.report().total_pnl, 2) == 60.0
        assert session.trades[-1].exit_price == 3903.31  # the backtest's trade is untouched

    def test_an_edit_is_checked_as_a_position_is(self, tmp_path):
        session = _traded61(tmp_path)
        [trade] = session._what_if_trades()
        store = session._whatif
        for stop, targets, text in [
            (3899.50, [3901.31], "The stop loss of a buy must be below its entry 3899.31"),
            (3897.31, [3895.00], "TP1 of a buy must be above its entry 3899.31"),
            (3897.31, [3903.31, 3901.31], "TP2 must be above TP1"),
        ]:
            with pytest.raises(OrderRefused, match=text):
                store.set_plan(trade, stop, targets, 2)
        assert store.plans == {}
        store.set_plan(trade, 3897.31, [3901.31, 3903.31], 2)  # as it filled: no edit
        assert store.plans == {}

    def test_nothing_past_the_replays_time(self, tmp_path):
        """At 14:10 #1 is open in «All at TP2» — its TP2 comes at 14:13 — and counted at
        its profit then: the bid 3901.31, +$40.00."""
        session = _traded61(tmp_path, upto=_at("14:10"))
        report = session.what_if("All at TP2")
        assert report.closed_trades == []
        assert [p["trade_id"] for p in report.open_at_end] == [1]
        assert report.balance_history[-1]["timestamp"] == _at("14:10")
        assert round(report.total_pnl, 2) == 40.0
        row = summary(_account(session, "All at TP2"), 10_000)
        assert (row["trades"], row["open"], row["win_rate"], row["net"]) == (0, 1, None, 40.0)

    def test_a_trade_is_a_position_all_its_slices_together(self, tmp_path):
        """Q9.3: the 14:08 buy (ask 3900.95, its stop 3899.95) under «Half at TP1, stop to
        entry, rest at TP2»: +$10.10 at TP1, then $0.00 at the entry — one winning trade,
        +0.505R; the library's report counts two slices, one of them at $0.00."""
        session = _session(tmp_path)
        session.advance(_at("14:08") - 1)
        session.place(_buy(stop_loss=3899.95, targets=(Target(3901.95, 0.5), Target(3902.95)),
                           stop_to_entry_after_tp1=True))  # fmt: skip
        session.advance(_ENDS)
        report = session.what_if(_HALF)
        assert [(t.close_reason, round(t.net_pnl, 2)) for t in report.closed_trades] == [
            ("tp_rr", 10.10),
            ("rf", 0.0),
        ]
        assert (report.total_trades, report.win_rate) == (2, 50.0)
        row = summary(_account(session, _HALF), 10_000)
        assert (row["trades"], row["open"], row["win_rate"]) == (1, 0, 100.0)
        assert row["avg_r"] == pytest.approx(0.505)
        assert row["profit_factor"] is None and row["net"] == pytest.approx(10.10)

    def test_the_drawdowns_from_the_peak_and_from_the_start(self, tmp_path):
        """Q3.1's sell at 14:00 (the bid 3905.86, its stop 3908.00 reached by the ask, 0.10
        lots) is stopped at 14:15: its loss is the whole fall, from the start, which is
        the peak too.  Then Q6.1's buy at 14:07... wins it back: a fall from the peak
        that ends above the start."""
        session = _session(tmp_path)
        session.advance(_at("14:00") - 1)
        session.place(Order(side="sell", kind="market", size=Size("lots", 0.10),
                            stop_loss=3908.00, targets=(Target(3899.00),)))  # fmt: skip
        session.advance(_ENDS)
        [stopped] = session.trades
        assert (stopped.close_reason, stopped.close_time // 60_000) == (
            "sl",
            _at("14:15") // 60_000,
        )
        # the stop fills at the price of the tick that reaches it: the ask 3908.03
        assert (stopped.exit_price, round(stopped.net_pnl, 2)) == (3908.03, -21.70)
        loss = -stopped.net_pnl
        row = summary(account(session.report(), []), 10_000)
        assert row["net"] == pytest.approx(-loss)
        assert row["dd_start"] == pytest.approx(loss / 100)
        assert row["dd_peak"] == pytest.approx(loss / 100)
        assert (row["trades"], row["win_rate"], row["profit_factor"]) == (1, 0.0, 0.0)

    def test_a_go_back_takes_an_edit_with_it(self, tmp_path):
        session = _traded61(tmp_path)
        [trade] = session._what_if_trades()
        session._whatif.set_plan(trade, 3897.31, [3901.31, 3905.31], 2)
        session.go_back(_at("14:06"))
        session.advance(_at("14:07") + 10_000)
        session.place(_q61())  # #1 again: another trade, filled at another tick
        session.advance(_ENDS)
        [again] = session._what_if_trades()
        assert again.ticket == 1 and again.time != trade.time
        assert session._whatif.plan_of(again)[2] is False
        session.what_if(_HALF)
        session._whatif.prune(session._what_if_trades())
        assert session._whatif.plans == {}

    def test_scenarios_and_edits_are_kept_in_whatif_json(self, tmp_path):
        session = _traded61(tmp_path)
        store = session._whatif
        thirds = Scenario("Thirds", (Exit("tp1", 1 / 3, STOP_TO_ENTRY),
                                     Exit("tp2", 1 / 3, STOP_TO_PREVIOUS), Exit(3.0)))  # fmt: skip
        assert store.put(None, thirds) == "u1"
        store.set_keep("tp2", True)
        [trade] = session._what_if_trades()
        store.set_plan(trade, 3897.31, [3901.31, 3905.31], 2)
        store.set_shown("u1")
        session.save()  # where the replay stands: its end
        doc = json.loads((session.path / WHATIF_FILE).read_text())
        assert doc["scenarios"][0]["id"] == "u1" and doc["shown"] == "u1"
        assert doc["plans"] == {"1": {"time": trade.time, "stop_loss": 3897.31,
                                      "targets": [3901.31, 3905.31]}}  # fmt: skip
        again = ManualSession.load(session.path, broker=_terminal())
        assert again.scenarios == ["As traded", "All at TP1", "All at TP2", _HALF, "Thirds"]
        assert again._whatif.keep["tp2"] is True and again._whatif.shown == "u1"
        assert round(again.what_if("Thirds").total_pnl, 2) == 96.0
        assert round(again.what_if("All at TP2").total_pnl, 2) == 120.0

    def test_a_scenarios_name_is_its_own(self, tmp_path):
        session = _traded61(tmp_path)
        store = session._whatif
        store.put(None, Scenario("Mine", (Exit("tp1"),)))
        for name in ("mine", "All at TP1", "As traded"):
            with pytest.raises(ValueError, match="exists already"):
                store.put(None, Scenario(name, (Exit("tp2"),)))
        with pytest.raises(ValueError, match="No scenario «Theirs» here"):
            session.what_if("Theirs")
        with pytest.raises(TypeError, match="takes a Scenario or a scenario's name"):
            session.what_if(3)
        for k in range(7):
            store.put(None, Scenario(f"S{k}", (Exit("tp1"),)))
        with pytest.raises(ValueError, match="At most 8 scenarios of your own"):
            store.put(None, Scenario("One more", (Exit("tp1"),)))

    def test_a_trade_too_small_to_split(self, tmp_path):
        """0.01 lots, its plan given a TP2 in the what-if: «Half at TP1, stop to entry, rest
        at TP2» closes nothing at TP1 (half of 0.01 is under the minimum) but moves the
        stop to the entry there, and closes the 0.01 at TP2: +$4.00."""
        session = _session(tmp_path)
        session.advance(_at("14:07") - 1)
        session.place(_buy(lots=0.01, stop_loss=3897.31, targets=(Target(3901.31),)))
        session.advance(_ENDS)
        [trade] = session._what_if_trades()
        session._whatif.set_plan(trade, 3897.31, [3901.31, 3903.31], 2)
        [whole] = session.what_if(_HALF).closed_trades
        assert (whole.close_reason, whole.size, whole.exit_price, round(whole.net_pnl, 2)) == (
            "tp", 0.01, 3903.31, 4.0,
        )  # fmt: skip
        assert whole.final_stop_loss == 3899.31  # to the entry at TP1

    def test_as_traded_is_the_report(self, tmp_path):
        session = _traded61(tmp_path)
        assert session.what_if("As traded").total_pnl == session.report().total_pnl


# ---------------------------------------------------------------------------
# The report page and the charts, through the server
# ---------------------------------------------------------------------------


@pytest.fixture()
def folder(tmp_path):
    return tmp_path / "manual_backtests"


@pytest.fixture()
def make(folder):
    made = []

    def make(venue=None, **kw):
        backtest = ManualBacktest(venue or _venue(), folder=folder, **kw)
        backtest.start(open_browser=False)
        made.append(backtest)
        return backtest

    yield make
    for backtest in made:
        backtest.stop()


def _opened61(make, folder, key=None):
    """Q6.1's backtest, made by a script and opened in the panel: its id and panel."""
    _traded(folder)
    backtest = make(key=key)
    panel = Socket(backtest, key=key)
    panel.send(type="open", name="XAUUSD 2026-11-03")
    return backtest, _open_row(panel, "XAUUSD 2026-11-03")["id"], panel


def _done(message):
    return not message["working"] and all(s["state"] == "done" for s in message["scenarios"])


class Report(Socket):
    """The report page's socket."""

    def __init__(self, backtest, bid, key=None):
        super().__init__(backtest, f"/s/{bid}/report/ws", key=key)

    def answer(self, request_id, **message):
        """Send a request; its answer (``done`` or ``refused``, with its id)."""
        self.send(id=request_id, **message)
        end = time.monotonic() + 30.0
        while time.monotonic() < end:
            try:
                got = json.loads(self.ws.recv(timeout=max(0.05, end - time.monotonic())))
            except TimeoutError:
                continue
            self.seen.append(got)
            if got["type"] in ("done", "refused") and got.get("id") == request_id:
                return got
        raise AssertionError(f"no answer to {request_id}; seen {[m['type'] for m in self.seen]}")


class TestTheReportPage:
    def test_the_report_comes_first_then_the_access_then_the_what_if(self, make, folder):
        backtest, bid, panel = _opened61(make, folder)
        report = Report(backtest, bid)
        assert json.loads(report.ws.recv(timeout=15))["type"] == "report_data"
        assert report.until("access") == {"type": "access", "edit": True}
        message = report.until("whatif", _done, timeout=60)
        rows = {s["id"]: s for s in message["scenarios"]}
        assert list(rows) == ["traded", "tp1", "tp2", "half"]
        assert {sid: round(row["net"], 2) for sid, row in rows.items()} == {
            "traded": 60.0, "tp1": 40.0, "tp2": 80.0, "half": 60.0,
        }  # fmt: skip
        assert (rows["traded"]["trades"], rows["traded"]["win_rate"], rows["traded"]["avg_r"]) == (
            1, 100.0, 1.5,
        )  # fmt: skip
        assert rows["traded"]["keep"] is None and rows["tp1"]["keep"] is False
        assert rows["traded"]["curve"][0] == [_at("13:59"), 10_000.0]
        [trade] = message["trades"]
        assert (trade["ticket"], trade["stop_loss"], trade["targets"], trade["edited"]) == (
            1, 3897.31, [3901.31, 3903.31], False,
        )  # fmt: skip
        assert {sid: cell["r"] for sid, cell in trade["cells"].items()} == {
            "traded": 1.5, "tp1": 1.0, "tp2": 2.0, "half": 1.5,
        }  # fmt: skip
        report.close()
        panel.close()

    def test_an_edit_on_the_page_changes_the_scenarios_never_the_backtest(self, make, folder):
        backtest, bid, panel = _opened61(make, folder)
        report = Report(backtest, bid)
        report.until("whatif", _done, timeout=60)
        answer = report.answer(7, type="whatif_plan", ticket=1, stop_loss=3897.31,
                               targets=[3901.31, 3905.31])  # fmt: skip
        assert answer == {"type": "done", "about": "whatif_plan", "id": 7}
        message = report.until("whatif", lambda m: _done(m) and m["trades"][0]["edited"], 60)
        nets = {s["id"]: round(s["net"], 2) for s in message["scenarios"]}
        assert nets == {"traded": 60.0, "tp1": 40.0, "tp2": 120.0, "half": 80.0}
        refused = report.answer(8, type="whatif_plan", ticket=1, stop_loss=3897.31,
                                targets=[3895.0])  # fmt: skip
        assert refused["text"] == "TP1 of a buy must be above its entry 3899.31"
        report.answer(9, type="whatif_reset", ticket=1)
        message = report.until("whatif", lambda m: _done(m) and not m["trades"][0]["edited"], 60)
        assert round(message["scenarios"][2]["net"], 2) == 80.0
        report.close()
        panel.close()

    def test_a_scenario_of_ones_own(self, make, folder):
        backtest, bid, panel = _opened61(make, folder)
        report = Report(backtest, bid)
        report.until("whatif", _done, timeout=60)
        thirds = {"name": "Thirds", "exits": [["tp1", 0.3333, "entry"], ["tp2", 0.3333,
                  "previous"], [3.0, 1, None]], "keep": False}  # fmt: skip
        assert report.answer(1, type="whatif_scenario", scenario=thirds)["type"] == "done"
        message = report.until("whatif", lambda m: _done(m) and len(m["scenarios"]) == 5, 60)
        own = message["scenarios"][-1]
        # a third at TP1 (+$12.00), a third at TP2 3903.31 (+$24.00), the rest at 3R 3905.31
        assert (own["id"], own["name"], own["ready"], round(own["net"], 2)) == (
            "u1", "Thirds", False, 84.0,
        )  # fmt: skip
        again = report.answer(2, type="whatif_scenario", scenario=dict(thirds, name="All at TP1"))
        assert again["text"] == "A scenario named «All at TP1» exists already."
        assert report.answer(3, type="whatif_keep", scenario_id="tp1", on=True)["type"] == "done"
        assert report.answer(4, type="whatif_delete", scenario_id="tp1")["text"] == (
            "Only a scenario of your own can be deleted."
        )
        assert report.answer(5, type="whatif_delete", scenario_id="u1")["type"] == "done"
        message = report.until("whatif", lambda m: _done(m) and len(m["scenarios"]) == 4, 60)
        assert message["scenarios"][1]["keep"] is True
        report.close()
        panel.close()

    def test_without_the_key_the_what_if_only_looks(self, make, folder):
        backtest, bid, panel = _opened61(make, folder, key="k1")
        looker = Report(backtest, bid)
        assert looker.until("access") == {"type": "access", "edit": False}
        looker.until("whatif", _done, timeout=60)
        refused = looker.answer(1, type="whatif_plan", ticket=1, stop_loss=3897.31,
                                targets=[3901.31, 3905.31])  # fmt: skip
        assert refused["text"] == LOOK_ONLY
        keyed = Report(backtest, bid, key="k1")
        assert keyed.until("access") == {"type": "access", "edit": True}
        assert keyed.answer(2, type="whatif_keep", scenario_id="tp2", on=True)["type"] == "done"
        for socket_ in (looker, keyed, panel):
            socket_.close()

    def test_the_what_if_works_only_while_it_is_wanted(self, make, folder, monkeypatch):
        """No report page and no scenario on the charts: asked after a pause, the
        worker works nothing out; a report page opens: the three scenarios are."""
        runs, asked = [], threading.Event()
        original_advance, original_compute = (
            whatif_module.advance,
            whatif_module.WhatIfWorker._compute,
        )

        def advance(given, *args, **kw):
            runs.append(len(given))
            return original_advance(given, *args, **kw)

        def compute(self):
            original_compute(self)
            asked.set()

        monkeypatch.setattr(whatif_module, "advance", advance)
        monkeypatch.setattr(whatif_module.WhatIfWorker, "_compute", compute)
        backtest, bid, panel = _opened61(make, folder)
        page = Page(backtest, bid)
        page.until("access")
        page.send(type="goto", to=_at("14:30"), confirm=True)  # back: the report follows
        assert asked.wait(30)
        assert runs == []
        report = Report(backtest, bid)
        report.until("whatif", _done, timeout=60)
        assert runs == [3]
        for socket_ in (page, report, panel):
            socket_.close()


class TestTheCharts:
    def test_a_scenario_shown_takes_the_place_of_the_trades_lines(self, make, folder):
        """Q9.2 a: «All at TP1» on the charts — #1 a box from 14:07 to its exit at TP1,
        a picture (locked, never deleted) — while the trades' lines go; «off» brings
        them back."""
        session = _session(folder.parent)  # «XAUUSD 2026-11-03», #1 open at 14:07:30
        session.advance(_at("14:07") - 1)
        session.place(_q61())
        session.advance(_at("14:07") + 30_000)
        session.save()
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        bid = _open_row(panel, "XAUUSD 2026-11-03")["id"]
        page = Page(backtest, bid)
        page.until("access")
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        init = chart.until("init")
        assert "t1_entry" in {d["id"] for d in init["drawings"]}
        state = page.state(lambda m: m.get("whatif") is not None)
        assert state["whatif"] == {
            "options": [["traded", "As traded"], ["tp1", "All at TP1"], ["tp2", "All at TP2"],
                        ["half", _HALF]],
            "shown": None,
        }  # fmt: skip
        page.send(type="whatif_show", scenario="tp2")
        box = chart.until("add_drawing", lambda m: m["drawing"]["type"] == "position_box", 60)
        drawing = box["drawing"]
        assert (drawing["open_time"], drawing["close_time"], drawing["entry_price"]) == (
            _at("14:07") // 1000, None, 3899.31,
        )  # fmt: skip
        assert (drawing["locked"], drawing["editable"], drawing["deletable"]) == (
            True,
            False,
            False,
        )
        gone = {chart.until("remove_drawing")["id"] for _ in range(4)}
        assert gone == {"t1_entry", "t1_sl", "t1_tp1", "t1_tp2"}
        assert page.state(lambda m: (m.get("whatif") or {}).get("shown") == "tp2")
        page.send(type="whatif_show", scenario=None)
        assert chart.until("remove_drawing", lambda m: m["id"] == drawing["id"], 60)
        back = chart.until("add_drawing", lambda m: m["drawing"]["id"] == "t1_entry", 60)
        assert back["drawing"]["price"] == 3899.31
        doc = json.loads((folder / "XAUUSD 2026-11-03" / WHATIF_FILE).read_text())
        assert doc["shown"] is None
        for socket_ in (chart, page, panel):
            socket_.close()

    def test_a_scenario_shown_is_there_at_the_next_opening(self, make, folder):
        """Kept in whatif.json: the charts show «All at TP1» again — #1 a box from 14:07
        to 14:08:25, +$40.00 — whether the chart connects before it is drawn or after."""
        session = _traded(folder)
        session._whatif.set_shown("tp1")
        backtest = make()
        panel = Socket(backtest)
        panel.send(type="open", name="XAUUSD 2026-11-03")
        bid = _open_row(panel, "XAUUSD 2026-11-03")["id"]
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        box = _box(chart)
        assert (box["close_time"], round(box["net_pnl"], 2)) == (
            (_at("14:08") + 25_401) // 1000, 40.0,
        )  # fmt: skip
        page = Page(backtest, bid)
        assert page.state(lambda m: (m.get("whatif") or {}).get("shown") == "tp1")
        for socket_ in (chart, page, panel):
            socket_.close()


def _box(chart, timeout=60.0):
    """The first position box a chart is sent: in an init's drawings, or added later."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        message = chart.read(max(0.05, end - time.monotonic()))
        if message is None:
            continue
        if message["type"] == "init":
            boxes = [d for d in message.get("drawings") or () if d["type"] == "position_box"]
            if boxes:
                return boxes[0]
        elif message["type"] == "add_drawing" and message["drawing"]["type"] == "position_box":
            return message["drawing"]
    raise AssertionError(f"no position box; seen {[m['type'] for m in chart.seen]}")
