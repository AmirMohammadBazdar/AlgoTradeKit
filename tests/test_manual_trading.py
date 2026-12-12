"""
Trading on a manual backtest's page (v1.4.0 Part 7): the ticket and the toolbox
talk to the replay through the page's socket, and every chart shows the lines of
each position and order.

A real server on a free port, websocket clients, and the fake MetaTrader terminal
of ``test_data_ticks`` with the XAUUSD candles of 2026-11-03 13:59–15:00 (broker
time), made into ticks — no terminal, no network.  The answers this follows: one
position with its targets (Q6.1 a); «Place by lines» by a click, the stop one
ATR(14) of that chart away (Q7.3 a), the entry line's side naming the kind (Q7.4
b, the page's); a market order or a close given while paused fills at once, the
replay playing to the next tick (Q7.5 b).
"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest
from test_data_ticks import ms
from test_manual_backtest import _venue
from test_manual_replay import Chart, Page, _at_14, _opened
from test_simulate_orders import _at

import AlgoTradeKit.data._download as download
from AlgoTradeKit.indicator import ATR
from AlgoTradeKit.manual import ManualBacktest
from AlgoTradeKit.manual._trading import (
    chart_atr,
    journal_rows,
    line_change,
    order_from,
    reason_text,
    trade_lines,
)
from AlgoTradeKit.simulate import FromFill, OrderRefused, Target


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """This machine's clock (2026-12-05 12:00 UTC: November is over) and no pause
    between the fake terminal's calls."""
    monkeypatch.setattr(download, "_now_ms", lambda: ms(2026, 12, 5, 12))
    monkeypatch.setattr(download, "_sleep", lambda s: None)


@pytest.fixture()
def make(tmp_path):
    made = []

    def make(venue=None, **kw):
        backtest = ManualBacktest(venue or _venue(), folder=tmp_path / "manual_backtests", **kw)
        backtest.start(open_browser=False)
        made.append(backtest)
        return backtest

    yield make
    for backtest in made:
        backtest.stop()


_MIN = 60_000
_14 = _at("14:00")


def _order(**changes):
    """The ticket's order as the page sends it: Q6.3's buy limit by default."""
    return {
        "side": "buy",
        "kind": "limit",
        "price": 3899.31,
        "size": ["lots", 0.20],
        "stop_loss": 3897.31,
        "targets": [[3901.31, 1.0]],
        "stop_to_entry_after_tp1": False,
        "stop_to_tp1_after_tp2": False,
        "expiry": None,
        **changes,
    }


def _journal(session):
    lines = (session.path / "journal.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def _actions(session):
    return [r for r in _journal(session) if "action" in r]


_ANSWERS = ("done", "refused", "preview", "atr")


def _ask(page, request_id, **message):
    """Send a request from the page; its own answer (``done``, ``refused``,
    ``preview`` or ``atr``, carrying the request's id)."""
    page.send(id=request_id, **message)
    while True:
        answer = page.read(15.0)
        assert answer is not None, f"no answer to {request_id}: {[m['type'] for m in page.seen]}"
        if answer["type"] in _ANSWERS and answer.get("id") == request_id:
            return answer


def _latest(socket_, kind, test=lambda m: True, timeout=15.0):
    """The newest *kind* message *socket_* has had that passes *test*: what is
    waiting is read first (an earlier wait may have read the one looked for)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        while socket_.read(0.3) is not None:
            pass
        found = [m for m in socket_.seen if m["type"] == kind and test(m)]
        if found:
            return found[-1]
    raise AssertionError(f"no {kind!r}; seen {[m['type'] for m in socket_.seen]}")


# ---------------------------------------------------------------------------
# What the page is told
# ---------------------------------------------------------------------------


class TestThePage:
    def test_a_page_is_told_the_symbol_its_lists_and_the_account_on_connecting(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        fresh = Page(backtest, bid)
        trading = fresh.until("trading")
        assert {k: trading[k] for k in ("symbol", "digits", "point", "contract")} == {
            "symbol": "XAUUSD",
            "digits": 2,
            "point": 0.01,
            "contract": 100.0,
        }
        assert (trading["volume_min"], trading["volume_step"]) == (0.01, 0.01)
        assert trading["default_size"] == ["lots", 0.01]
        types = [m["type"] for m in fresh.seen]
        assert types == ["access", "trading"]
        assert fresh.until("history")["trades"] == []
        assert fresh.until("journal")["lines"] == []
        state = fresh.until("replay")
        assert state["account"] == {
            "balance": 10_000.0,
            "equity": 10_000.0,
            "margin": 0.0,
            "free_margin": 10_000.0,
        }
        assert state["positions"] == [] and state["orders"] == []
        assert state["quote"]["ask"] == pytest.approx(state["quote"]["bid"] + 0.30)
        for socket_ in (fresh, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# The ticket
# ---------------------------------------------------------------------------


class TestTheTicket:
    def test_a_preview_is_the_engines_numbers_and_places_nothing(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        order = _order(size=["risk_percent", 1.0], targets=[[3901.31, 0.5], [3903.31, 1.0]])
        preview = _ask(page, 1, type="preview", order=order)
        assert preview["lots"] == pytest.approx(0.5)  # $100 at risk over 2.00 × 100
        assert preview["risk"] == pytest.approx(100.0)
        assert preview["margin"] == pytest.approx(0.5 * 100 * 3899.31 / 100)
        assert preview["target_r"] == pytest.approx([1.0, 2.0])
        assert preview["target_lots"][0] == pytest.approx(0.25)
        assert preview["target_lots"][1] is None  # the last target closes what is left
        assert preview["balance"] == pytest.approx(10_000.0)
        ask = session.quote[1]
        over = _order(price=round(ask + 1, 2), targets=[[round(ask + 5, 2), 1.0]])
        refused = _ask(page, 2, type="preview", order=over)
        assert refused["refused"] == f"A buy limit must be below the ask {ask:.2f}"
        assert session.orders == [] and _actions(session) == []
        for socket_ in (page, panel):
            socket_.close()

    def test_a_limit_a_stop_and_a_market_order_by_the_ticket(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        clock = session.clock
        done = _ask(page, 1, type="place", order=_order())
        assert done == {"type": "done", "action": "place", "ticket": 1, "id": 1}
        ask = session.quote[1]
        stop = _order(kind="stop", price=round(ask + 2.0, 2), stop_loss=round(ask - 1.0, 2),
                      targets=[[round(ask + 6.0, 2), 1.0]])  # fmt: skip
        assert _ask(page, 2, type="place", order=stop)["ticket"] == 2
        assert [o.kind for o in session.orders] == ["limit", "stop"]
        assert session.clock == clock  # a pending order moves nothing
        # A market order while paused fills at once: the replay plays to the next tick
        market = _order(kind="market", price=None, size=["lots", 0.10], stop_loss=3890.00,
                        targets=[[3920.00, 1.0]])  # fmt: skip
        assert _ask(page, 3, type="place", order=market)["ticket"] == 3
        state = page.state(lambda m: any(p["ticket"] == 3 for p in m["positions"]))
        assert session.clock > clock
        position = next(p for p in state["positions"] if p["ticket"] == 3)
        assert (position["side"], position["kind"], position["lots"]) == ("buy", "market", 0.1)
        assert state["playing"] is False
        assert state["status"] == f"Paused: #3 buy market filled at {position['price']:.2f}"
        places = [a for a in _actions(session) if a["action"] == "place"]
        assert [(a["ticket"], a["order"]["kind"], a["lots"]) for a in places] == [
            (1, "limit", 0.2),
            (2, "stop", 0.2),
            (3, "market", 0.1),
        ]
        for socket_ in (page, panel):
            socket_.close()

    def test_a_market_orders_points_and_r_count_from_its_fill(self, make):
        """Q7.6 (a): the ticket sends a market order's stop and targets typed in points or
        R as distances from its fill; the position has them from the tick that filled
        it, and the journal says them as given."""
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        market = _order(
            kind="market",
            price=None,
            stop_loss={"from_fill": 2.0},
            targets=[[{"r": 2}, 0.5], [{"from_fill": 6.0}, 1.0]],
        )
        assert _ask(page, 1, type="place", order=market)["ticket"] == 1
        state = page.state(lambda m: any(p["ticket"] == 1 for p in m["positions"]))
        position = next(p for p in state["positions"] if p["ticket"] == 1)
        price = position["price"]
        assert position["stop_loss"] == round(price - 2.0, 2)
        assert position["targets"] == [[round(price + 4.0, 2), 0.5], [round(price + 6.0, 2), 1.0]]
        assert position["r"] == pytest.approx(position["profit"] / 40.0)
        [place] = [a for a in _actions(session) if a["action"] == "place"]
        assert place["order"]["stop_loss"] == {"from_fill": 2.0}
        assert place["order"]["targets"] == [[{"r": 2.0}, 0.5], [{"from_fill": 6.0}, 1.0]]
        texts = [r["text"] for r in journal_rows(_journal(session), 2, "USD")]
        assert (
            "#1 buy market 0.2 · S/L 2.00 from the fill · TP1 2R (50 %) · TP2 6.00 from the fill"
        ) in texts
        for socket_ in (page, panel):
            socket_.close()

    def test_a_refusal_comes_back_in_the_engines_words_and_names_the_request(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        ask = session.quote[1]
        over = _order(price=round(ask + 1, 2), targets=[[round(ask + 5, 2), 1.0]])
        refused = _ask(page, 7, type="place", order=over)
        assert refused == {
            "type": "refused",
            "text": f"A buy limit must be below the ask {ask:.2f}",
            "id": 7,
        }
        bad = _ask(page, 8, type="place", order=_order(size=["lots", 0.015]))
        assert bad["text"] == "0.015 lots is not a multiple of the lot step 0.01"
        nonsense = _ask(page, 9, type="place", order=_order(side="up"))
        assert nonsense["text"] == "Buy or sell?"
        assert session.orders == []
        for socket_ in (page, panel):
            socket_.close()

    def test_a_page_without_the_key_cannot_trade(self, make):
        backtest, bid, panel, page = _opened(make, key="k")
        looker = Page(backtest, bid)
        looker.until("access")
        refused = _ask(looker, 1, type="place", order=_order())
        assert refused["text"] == "This page only looks: open it with its key."
        assert backtest._open[bid].session.orders == []
        for socket_ in (looker, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# The toolbox's row actions
# ---------------------------------------------------------------------------


class TestTheToolbox:
    def test_modify_half_part_close_and_cancel_reach_the_stepper_and_the_journal(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        market = _order(kind="market", price=None, size=["lots", 0.40], stop_loss=3890.00,
                        targets=[[3920.00, 1.0]])  # fmt: skip
        _ask(page, 1, type="place", order=market)
        page.state(lambda m: m["positions"])
        _ask(page, 2, type="place", order=_order(price=3895.00, stop_loss=3893.00,
                                                 targets=[[3899.00, 1.0]]))  # fmt: skip
        changes = {"stop_loss": 3892.50, "targets": [[3915.00, 0.5], [3925.00, 1.0]],
                   "stop_to_entry_after_tp1": True}  # fmt: skip
        assert _ask(page, 3, type="modify", ticket=1, changes=changes)["action"] == "modify"
        position = session.positions[0]
        assert position.stop_loss == 3892.50
        assert position.targets == (Target(3915.00, 0.5), Target(3925.00, 1.0))
        assert position.stop_to_entry_after_tp1 is True
        _ask(page, 4, type="modify", ticket=2, changes={"price": 3894.00})
        assert session.orders[0].price == 3894.00
        # ½: half of what is open, at the next tick
        _ask(page, 5, type="close", ticket=1, lots=0.20)
        page.state(lambda m: m["positions"] and m["positions"][0]["lots"] == 0.2)
        assert session.positions[0].lots == pytest.approx(0.20)
        _ask(page, 6, type="close", ticket=1, lots=0.05)  # «Close part…»
        page.state(lambda m: m["positions"] and m["positions"][0]["lots"] == 0.15)
        _ask(page, 7, type="close", ticket=1)  # ✕
        page.state(lambda m: not m["positions"])
        _ask(page, 8, type="cancel", ticket=2)
        page.state(lambda m: not m["orders"])
        assert [(a["action"], a["ticket"]) for a in _actions(session)] == [
            ("place", 1),
            ("place", 2),
            ("modify", 1),
            ("modify", 2),
            ("close_part", 1),
            ("close_part", 1),
            ("close", 1),
            ("cancel", 2),
        ]
        history = _latest(page, "history", lambda m: m["trades"])["trades"]
        assert [(t["ticket"], t["lots"]) for t in history] == [(1, pytest.approx(0.40))]
        assert [s["reason"] for s in history[0]["slices"]] == ["hand_part", "hand_part", "hand"]
        journal = _latest(
            page, "journal", lambda m: any("cancelled" in r["text"] for r in m["lines"])
        )["lines"]
        assert journal[0]["text"] == "#2 cancelled"
        assert journal[-1]["text"] == "#1 buy market 0.4 · S/L 3890.00 · TP1 3920.00"
        assert "#1 modified: S/L 3892.50, TP 3915.00, 3925.00, after TP1: stop to entry on" in [
            r["text"] for r in journal
        ]
        for socket_ in (page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# The lines of positions and orders, on every chart
# ---------------------------------------------------------------------------


def _drawn(chart_socket, did):
    """The drawing *did* as the chart's page has it now (the init's, then each update)."""
    found = None
    for message in chart_socket.seen:
        if message["type"] == "init":
            found = next((d for d in message.get("drawings") or () if d["id"] == did), None)
        elif message["type"] in ("add_drawing", "update_drawing"):
            if message["drawing"]["id"] == did:
                found = message["drawing"]
        elif message["type"] == "remove_drawing" and message["id"] == did:
            found = None
    return found


class TestTheLines:
    def test_every_chart_shows_each_order_and_position_and_a_drag_modifies_it(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        page.send(type="add_chart", timeframe="15m")
        page.until("layout_changed")
        session = backtest._open[bid].session
        one, fifteen = (Chart(backtest, f"/s/{bid}/ws?view={v}") for v in ("v1", "v2"))
        one.until("init")
        fifteen.until("init")
        _ask(page, 1, type="place", order=_order(targets=[[3901.31, 0.5], [3903.31, 1.0]]))
        for chart in (one, fifteen):
            chart.until("add_drawing", lambda m: m["drawing"]["id"] == "t1_tp2")
            entry = _drawn(chart, "t1_entry")
            assert (entry["price"], entry["lineStyle"], entry["label"]) == (
                3899.31,
                2,
                "#1 buy limit 0.2",
            )
            assert entry["editable"] == ["price"] and entry["deletable"] is False
            assert _drawn(chart, "t1_sl")["price"] == 3897.31
            assert _drawn(chart, "t1_tp1")["label"] == "#1 TP1 50 %"
        # The stop dragged on the 15m chart: the order changes, every chart follows
        sl = dict(_drawn(fifteen, "t1_sl"), price=3896.80)
        fifteen.send(type="drawing_updated", drawing=sl)
        one.until("update_drawing", lambda m: m["drawing"]["id"] == "t1_sl")
        assert _drawn(one, "t1_sl")["price"] == 3896.80
        assert session.orders[0].stop_loss == 3896.80
        assert _actions(session)[-1]["changes"] == {"stop_loss": 3896.8}
        # A drag the engine refuses goes back, and the chart says why
        wrong = dict(_drawn(one, "t1_tp1"), price=3895.00)  # a buy's target under its price
        one.send(type="drawing_updated", drawing=wrong)
        refused = one.until("edit_refused")
        assert refused == {
            "type": "edit_refused",
            "id": "t1_tp1",
            "message": "TP1 of a buy must be above its price 3899.31",
        }
        assert _drawn(one, "t1_tp1")["price"] == 3901.31
        assert session.orders[0].targets[0].price == 3901.31
        for socket_ in (one, fifteen, page, panel):
            socket_.close()

    def test_the_lines_follow_the_fill_a_target_reached_and_the_close(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        session = backtest._open[bid].session
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        chart.until("init")
        _ask(page, 1, type="place", order=_order(targets=[[3901.31, 0.5], [3903.31, 1.0]]))
        chart.until("add_drawing", lambda m: m["drawing"]["id"] == "t1_tp2")
        page.send(type="speed", speed=300)
        page.state(lambda m: m["speed"] == 300)
        page.send(type="play")
        page.state(lambda m: m["status"].startswith("Paused: #1 buy limit filled"), timeout=30)
        entry = chart.until("update_drawing", lambda m: m["drawing"]["id"] == "t1_entry")
        assert entry["drawing"]["label"] == "#1 buy 0.2" and entry["drawing"]["lineStyle"] == 0
        assert entry["drawing"]["editable"] is False  # an open position's entry stays
        page.send(type="play")
        page.state(lambda m: m["status"].startswith("Paused: #1 closed 0.10"), timeout=30)
        chart.until("remove_drawing", lambda m: m["id"] == "t1_tp1")
        assert _drawn(chart, "t1_tp2") is not None
        _ask(page, 2, type="close", ticket=1)
        page.state(lambda m: not m["positions"], timeout=30)
        _latest(chart, "remove_drawing")
        assert [_drawn(chart, did) for did in ("t1_entry", "t1_sl", "t1_tp2")] == [None] * 3
        assert session.positions == []
        for socket_ in (chart, page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# By lines: a chart's ATR
# ---------------------------------------------------------------------------


class TestByLines:
    def test_each_charts_atr_is_the_librarys_on_its_completed_candles(self, make):
        backtest, bid, panel, page = _opened(make)
        page.send(type="goto", to=_at("14:40"))
        page.state(lambda m: m["clock"] == _at("14:40") - 1)
        page.send(type="add_chart", timeframe="15m")
        page.until("layout_changed")
        answer = _ask(page, 1, type="atr")
        feed = backtest._open[bid].replay.feeds["v1"]
        done = feed._hist
        assert len(done) == 41  # 13:59 to 14:39
        frame = pd.DataFrame(done)
        expected = ATR(frame["high"], frame["low"], frame["close"], 14).atr.iloc[-1]
        assert answer["atr"]["v1"] == pytest.approx(expected)
        assert answer["atr"]["v2"] is None  # three 15m candles completed: no ATR(14) yet
        assert answer["clock"] == _at("14:40") - 1
        for socket_ in (page, panel):
            socket_.close()


# ---------------------------------------------------------------------------
# The helpers, alone
# ---------------------------------------------------------------------------


class TestTheHelpers:
    def test_an_order_from_the_page_is_checked_before_the_engine_sees_it(self):
        order = order_from(_order(kind="stop", price=3905.0, expiry=_at("15:00")))
        assert (order.kind, order.price, order.expiry) == ("stop", 3905.0, _at("15:00"))
        assert order_from(_order(kind="market", price=3905.0, expiry=1)).price is None
        for bad, text in (
            (None, "No order was given."),
            (_order(kind="iceberg"), "Market, limit or stop?"),
            (_order(price=float("nan")), "The price: give a number."),
            (_order(size=["lots", -1]), "The size must be above 0."),
            (_order(size="0.2"), "The size: its kind and its number."),
            (_order(targets=[[3901.0, 1.5]]), "A target's share is above 0 % and at most 100 %."),
        ):
            with pytest.raises(OrderRefused) as caught:
                order_from(bad)
            assert str(caught.value) == text

    def test_a_market_orders_distances_from_its_fill_are_read_as_such(self):
        market = dict(kind="market", price=None)
        order = order_from(
            _order(**market, stop_loss={"from_fill": 2}, targets=[[{"r": 2}, 0.5], [3910.0, 1.0]])
        )
        assert order.stop_loss == FromFill(2.0)
        assert order.targets == (Target(FromFill(r=2.0), 0.5), Target(3910.0, 1.0))
        for bad, text in (
            (_order(**market, stop_loss={"from_fill": 0}), "The stop loss must be above 0."),
            (
                _order(**market, stop_loss={"points": 200}),
                "The stop loss: a price, a distance from the fill, or an R.",
            ),
            (_order(**market, targets=[[{"r": "2"}, 1.0]]), "A target: give a number."),
        ):
            with pytest.raises(OrderRefused) as caught:
                order_from(bad)
            assert str(caught.value) == text
        with pytest.raises(ValueError, match="^Only a market order's stop and targets count"):
            order_from(_order(stop_loss={"from_fill": 2.0}))  # a buy limit: from its price

    def test_a_dragged_target_of_a_position_keeps_the_ones_reached_out(self):
        position = type(
            "P",
            (),
            {
                "ticket": 4,
                "targets": (Target(10.0, 0.5), Target(12.0, 0.25), Target(14.0)),
                "targets_hit": 1,
            },
        )()
        assert line_change("t4_tp2", 12.5, [position], []) == (
            4,
            {"targets": (Target(12.5, 0.25), Target(14.0))},
        )
        assert line_change("t4_sl", 9.0, [position], []) == (4, {"stop_loss": 9.0})
        with pytest.raises(OrderRefused, match="its price cannot change"):
            line_change("t4_entry", 11.0, [position], [])
        with pytest.raises(OrderRefused, match="no longer open"):
            line_change("t5_sl", 9.0, [position], [])

    def test_no_atr_before_fifteen_completed_candles(self):
        bars = [{"high": 2.0, "low": 1.0, "close": 1.5}] * 14
        assert chart_atr(bars) is None
        assert chart_atr(bars + bars[:1]) == pytest.approx(1.0)

    def test_the_lines_of_a_pending_order_and_of_a_position(self):
        fields = {"ticket": 2, "side": "sell", "kind": "stop", "lots": 0.3, "price": 5.0,
                  "stop_loss": 6.0, "targets": (Target(4.0),)}  # fmt: skip
        order = type("O", (), fields)()
        lines = trade_lines([], [order], 2)
        assert sorted(lines) == ["t2_entry", "t2_sl", "t2_tp1"]
        assert lines["t2_entry"]["label"] == "#2 sell stop 0.3"
        assert lines["t2_tp1"]["label"] == "#2 TP1"

    def test_a_targets_close_is_named_by_its_number_and_a_go_back_undoes_the_count(self):
        assert [reason_text(*a) for a in (("tp_rr", 1), ("tp", 2), ("tp", 1), ("sl", 1))] == [
            "tp1",
            "tp2",
            "tp",
            "sl",
        ]

        def check(at, price, reason, balance):
            return {"check": {"ticket": 1, "at": at, "lots": 0.1, "price": price,
                              "reason": reason, "balance": balance}}  # fmt: skip

        records = [
            check(_at("14:08"), 3901.31, "tp_rr", 10_020.0),
            {"action": "back", "at": _at("14:09"), "to": _at("14:05") - 1},
            check(_at("14:08"), 3901.31, "tp_rr", 10_020.0),
            check(_at("14:13"), 3903.31, "tp", 10_060.0),
        ]
        assert [r["text"] for r in journal_rows(records, 2, "USD")] == [
            "#1 closed 0.1 at 3903.31 (tp2) · balance $10,060.00",
            "#1 closed 0.1 at 3901.31 (tp1) · balance $10,020.00",
            "Went back to 2026-11-03 14:05:00",
            "#1 closed 0.1 at 3901.31 (tp1) · balance $10,020.00",
        ]


# ---------------------------------------------------------------------------
# v1.4.0: your closed trades on the charts — each chart's «POSITIONS» menu and the
# History tab's ticks (QUESTIONS-POSITIONS: QP.1 b and the decided list)
# ---------------------------------------------------------------------------


def _program(chart_socket):
    """Every drawing the chart's page has now, by id (the init's, then each change)."""
    shown: dict[str, dict] = {}
    for message in chart_socket.seen:
        if message["type"] == "init":
            shown = {d["id"]: d for d in message.get("drawings") or ()}
        elif message["type"] in ("add_drawing", "update_drawing"):
            shown[message["drawing"]["id"]] = message["drawing"]
        elif message["type"] == "remove_drawing":
            shown.pop(message["id"], None)
    return shown


def _boxes(chart_socket):
    """The tickets whose closed trade the chart draws («hist:<ticket>:<n>»)."""
    while chart_socket.read(0.5) is not None:
        pass
    return sorted({int(i.split(":")[1]) for i in _program(chart_socket) if i.startswith("hist:")})


def _traded(page):
    """Three market buys from 14:00: #1 and #2 closed by hand, #3 left open."""
    asked = 0
    for ticket in (1, 2, 3):
        market = _order(kind="market", price=None, size=["lots", 0.10], stop_loss=3890.00,
                        targets=[[3920.00, 1.0]])  # fmt: skip
        asked += 1
        assert _ask(page, asked, type="place", order=market)["ticket"] == ticket
        page.state(lambda m, t=ticket: any(p["ticket"] == t for p in m["positions"]))
        if ticket < 3:
            asked += 1
            _ask(page, asked, type="close", ticket=ticket)
            page.state(lambda m, t=ticket: all(p["ticket"] != t for p in m["positions"]))


class TestYourClosedTrades:
    def test_a_charts_menu_draws_none_the_ticked_or_all_of_them(self, make):
        backtest, bid, panel, page = _opened(make)
        _at_14(page)
        _traded(page)
        replay = backtest._open[bid].replay
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")
        assert chart.until("positions_switch") == {"type": "positions_switch", "mode": "none"}
        assert _boxes(chart) == []  # none at first: today's look

        chart.send(type="positions", mode="all")
        chart.until("positions_switch", lambda m: m["mode"] == "all")
        assert _boxes(chart) == [1, 2]  # #3 is open: its lines, not a box
        drawn = _program(chart)
        box = drawn["hist:1:0"]
        assert (box["type"], box["direction"], box["editable"], box["deletable"]) == (
            "position_box", "long", False, False,
        )  # fmt: skip
        assert {"t3_entry", "t3_sl", "t3_tp1"} <= set(drawn)
        # A picture: a page's delete or rename puts it back
        chart.send(type="drawing_deleted", id="hist:1:0")
        assert (
            chart.until("add_drawing", lambda m: m["drawing"]["id"] == "hist:1:0")["drawing"] == box
        )
        chart.send(type="drawing_updated", drawing=dict(box, label="mine"))
        back = chart.until("update_drawing", lambda m: m["drawing"]["id"] == "hist:1:0")
        assert back["drawing"]["label"] == box["label"]

        # Ticked in History: the page's ticks, kept for the backtest
        page.send(type="tick", tickets=[2], on=True)
        assert _latest(page, "history", lambda m: m.get("ticked") == [2])["trades"]
        assert replay._doc["ticked"] == [2]
        chart.send(type="positions", mode="ticked")
        chart.until("positions_switch", lambda m: m["mode"] == "ticked")
        assert _boxes(chart) == [2]
        page.send(type="tick", tickets=[1, 2], on=True)
        _latest(page, "history", lambda m: m.get("ticked") == [1, 2])
        assert _boxes(chart) == [1, 2]
        page.send(type="tick", tickets=[1], on=False)
        _latest(page, "history", lambda m: m.get("ticked") == [2])
        assert _boxes(chart) == [2]

        # While the charts show a what-if scenario, its boxes stand in for these
        replay.post("whatif", {"id": "u1", "markers": [], "open": []})
        page.state(lambda m: True)
        assert _boxes(chart) == []
        replay.post("whatif", None)
        page.state(lambda m: True)
        assert _boxes(chart) == [2]

        # A chart that connects later has them in its init
        late = Chart(backtest, f"/s/{bid}/ws?view=v1")
        late.until("init")
        assert _boxes(late) == [2]

        # A go-back before #2 closed: its box and its tick go
        closed = _latest(page, "history", lambda m: len(m["trades"]) == 2)["trades"]
        second = next(t for t in closed if t["ticket"] == 2)
        page.send(type="goto", to=second["close"], confirm=True)
        page.state(lambda m: m["clock"] == second["close"] - 1)
        assert _latest(page, "history", lambda m: m.get("ticked") == [])["ticked"] == []
        assert _boxes(chart) == []
        for socket_ in (late, chart, page, panel):
            socket_.close()
        backtest.stop()
        kept = json.loads((replay.session.path / "charts.json").read_text())
        assert (kept["charts"]["v1"]["positions"], kept["ticked"]) == ("ticked", [])

    def test_a_page_without_the_key_only_looks(self, make):
        backtest, bid, panel, page = _opened(make, key="secret")
        _at_14(page)
        looker = Page(backtest, bid)  # no key
        looker.until("access")
        looker.send(type="tick", tickets=[1], on=True)
        assert looker.until("refused")["text"] == "This page only looks: open it with its key."
        chart = Chart(backtest, f"/s/{bid}/ws?view=v1")  # no key
        chart.until("positions_switch")
        chart.send(type="positions", mode="all")
        time.sleep(1.0)
        assert backtest._open[bid].replay.feeds["v1"].positions == "none"
        assert backtest._open[bid].replay.ticked == set()
        for socket_ in (chart, looker, page, panel):
            socket_.close()
