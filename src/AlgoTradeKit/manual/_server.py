"""
AlgoTradeKit.manual._server
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
The manual backtest's server (v1.4.0): the panel, and every open backtest's
charts and report, on one port::

    /                        the panel                          socket  /ws
    /s/<id>/                 a backtest's chart page (ChartPage's frame)
    /s/<id>/view?view=v1     one of its charts                  socket  /s/<id>/ws?view=v1
    /s/<id>/layout           its layout
    /s/<id>/report/          its report                         socket  /s/<id>/report/ws
                             the page's replay bar (Part 6)     socket  /s/<id>/ws?view=page

The report's socket carries the key its page was opened with (Part 9): its «What
if» section changes the backtest's scenarios and its trades' plans there.  The
report comes first on it, then the page's access, then the what-if.

The chart and report pages open ``ws`` beside their own address, so they work
here as they do at the root of their own servers.

**Every socket has an outbox of its own.**  A message for several pages is only
queued, once per socket, and one writer per socket sends them in order: a slow
phone never holds the other pages back.  A socket that falls behind — a message
waiting ``LAG_LIMIT_S``, an outbox over ``BACKLOG_BYTES``, a send hanging
``SEND_TIMEOUT_S`` — is closed (code 1013), and its page connects again and gets
the whole state.  uvicorn's own keepalive ping is off: under uvicorn 0.27
(websockets' older protocol) it is a second writer on the socket, and two
writers on a full socket fail inside websockets.  A heartbeat goes through the
outbox instead, every ``HEARTBEAT_S``; the pages ignore it.

**A page that cannot keep up gets the newest state, not a backlog** (the replay,
v1.4.0 Part 6).  While a chart's ``init`` waits in an outbox, a newer one takes its
place and the updates before it go; a chart's ``candles`` messages that wait are
merged into one (a candle, an indicator point: the newest of each time wins); the
page's ``replay`` state that waits is replaced by the newer one.  And an update
waits on the server until the page has drawn the one before: the page answers each
with ``{"type": "ack"}`` after its next frame, and the outbox sends the next one
then (or after ``ACK_WAIT_S`` without an answer).  A browser reads its socket as
fast as the network brings it, so without that a page slower than the replay
would fall further behind for as long as it played.

A page of a backtest that is not open is served, and its socket is closed at
once: the page tries again every 2 s, as every page does, and fills in when the
backtest is opened in the panel.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..report import _server as _report_server
from ..visual import server as _visual_server
from ..visual.server import _find_free_port, _marked, _may_edit

log = logging.getLogger("algotradekit.manual.server")

STATIC_DIR = Path(__file__).parent / "static"

#: A heartbeat through each outbox this often (the pages ignore it).
HEARTBEAT_S = 10.0
#: One message may take this long to leave.
SEND_TIMEOUT_S = 60.0
#: A message that waited this long in an outbox closes its socket.
LAG_LIMIT_S = 90.0
#: An outbox larger than this closes its socket.
BACKLOG_BYTES = 64 << 20
#: A close that hangs is given up after this long.
CLOSE_TIMEOUT_S = 5.0
#: An update is sent at the latest this long after the one before, answered or not.
ACK_WAIT_S = 2.0
#: The code a socket is closed with: «try again later».
CLOSE_CODE = 1013
#: Seconds uvicorn may spend closing live connections before it stops anyway.
_SHUTDOWN_GRACE = 2
#: The first port tried when none is given (charts take 8700 on, reports 8800 on).
FIRST_PORT = 8600
#: A backtest's address, ``/s/<id>/``: eight lower-case letters and digits.
ID_PATTERN = re.compile(r"^[a-z0-9]{8}$")

PANEL = ("panel",)
#: The messages an outbox keeps only the newest of while they wait; ``candles`` are
#: merged instead.
_NEWEST = {
    "init": ("init", "candles"),
    "replay": ("replay",),
    "history": ("history",),
    "journal": ("journal",),
    "markers": ("markers",),
    "strategy_switch": ("strategy_switch",),
    "strategy_parts": ("strategy_parts",),
    "positions_switch": ("positions_switch",),
    "whatif": ("whatif",),
    "whatif_progress": ("whatif_progress",),
}
_MERGED = "candles"
#: What a manual page is sent first when it connects, in this order (Part 7: the
#: ticket's symbol, the toolbox's lists; then the replay's state).
_PAGE_KEPT = ("trading", "history", "journal", "replay")
#: What a chart's page is sent after its init when it connects (Part 8: the strategy's
#: switch and markers; then its parts and the «POSITIONS» menu).
_CHART_KEPT = ("strategy_switch", "markers", "strategy_parts", "positions_switch")
#: The updates a page answers (``_ACK``) once it has drawn them.
_ANSWERED = ("candles", "replay")
_ACK = '{"type":"ack"}'
_HEARTBEAT = json.dumps({"type": "heartbeat"})
NOT_FOUND = "No backtest here — the panel at / lists them."
_NOT_FOUND_PAGE = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>AlgoTradeKit</title></head>"
    "<body style='background:#0d1117;color:#e6edf3;font-family:system-ui,sans-serif;"
    "padding:32px'><p>" + NOT_FOUND + "</p><p><a href='/' style='color:#58a6ff'>"
    "The panel</a></p></body></html>"
)


def chart_channel(bid: str, view: str) -> tuple:
    return ("chart", bid, view)


def report_channel(bid: str) -> tuple:
    return ("report", bid)


def page_channel(bid: str) -> tuple:
    """The chart page's own socket (its replay bar), beside its charts' (Part 6)."""
    return ("page", bid)


def _merge(old: dict, new: dict) -> dict:
    """Two ``candles`` messages as one: the bars and the indicator points of both,
    the newer of each time winning, in time order, and the newer one's clock."""
    bars = {bar["time"]: bar for bar in old.get("bars") or ()}
    bars.update({bar["time"]: bar for bar in new.get("bars") or ()})
    points: dict[str, dict] = {}
    for message in (old, new):
        for name, series in (message.get("points") or {}).items():
            kept = points.setdefault(name, {})
            kept.update({point["time"]: point for point in series})
    return {
        "type": _MERGED,
        "clock": new.get("clock", old.get("clock")),
        "bars": [bars[t] for t in sorted(bars)],
        "points": {name: [kept[t] for t in sorted(kept)] for name, kept in points.items()},
    }


def _replayed(init: dict) -> dict:
    """A manual backtest chart's ``init``: its candles as they are now (a copy, for
    the replay goes on folding them), and the page told the clock is the server's."""
    return {**init, "bars": list(init.get("bars") or ()), "serverReplay": True}


def _json(message: dict) -> str:
    """*message* as strict JSON, the only JSON a page's ``JSON.parse`` reads: a
    number that is not finite (NaN, ±inf) goes as null.  Python writes one as
    ``NaN`` or ``Infinity``, and the page then drops the whole message: a report
    stays on «Loading report data…»."""
    try:
        return json.dumps(message, allow_nan=False)
    except ValueError:
        return json.dumps(_finite(message), allow_nan=False)


def _finite(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# One socket's outbox
# ---------------------------------------------------------------------------


class Peer:
    """A browser socket's outbox: :meth:`put` never waits; one writer sends the
    messages in order.  Everything here runs on the server's loop."""

    def __init__(self, websocket: Any, where: str) -> None:
        self.ws = websocket
        self.where = where
        # [born, text, kind, message]: kind and message only where a newer one may
        # take its place (_NEWEST, _MERGED)
        self.queue: collections.deque[list] = collections.deque()
        self.size = 0
        self.dead = False
        self._flight: list | None = None  # what the writer is sending now
        self._unanswered = 0.0  # when the last update went, while its answer has not come
        self._wake = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._writer = loop.create_task(self._write())
        self._beat = loop.create_task(self._heartbeat())

    def put(self, text: str, kind: str | None = None, message: dict | None = None) -> None:
        """Queue *text*.  A *kind* of ``_NEWEST`` takes the place of the waiting
        messages it makes old; a ``candles`` *message* is merged into the one
        waiting last, when that one is one too."""
        if self.dead:
            return
        if kind in _NEWEST:
            self._drop(_NEWEST[kind])
        elif kind == _MERGED and message is not None:
            last = self.queue[-1] if self.queue else None
            if last is not None and last is not self._flight and last[2] == _MERGED:
                merged = _merge(last[3], message)
                text = _json(merged)
                self.size += len(text) - len(last[1])
                last[1], last[3] = text, merged
                self._wake.set()
                return
        self.queue.append([time.monotonic(), text, kind, message])
        self.size += len(text)
        if self.size > BACKLOG_BYTES:
            self.kill(f"{len(self.queue)} messages ({self.size / 1e6:.1f} MB) waiting")
            return
        self._wake.set()

    def ack(self) -> None:
        """The page has drawn the last update: the next one may go."""
        self._unanswered = 0.0
        self._wake.set()

    def _drop(self, kinds: tuple[str, ...]) -> None:
        """The waiting messages of *kinds* go (never the one being sent)."""
        kept: collections.deque[list] = collections.deque()
        for item in self.queue:
            if item[2] in kinds and item is not self._flight:
                self.size -= len(item[1])
            else:
                kept.append(item)
        self.queue = kept

    async def _write(self) -> None:
        try:
            while not self.dead:
                if not self.queue:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                item = self.queue[0]
                now = time.monotonic()
                waited = now - item[0]
                if waited > LAG_LIMIT_S:
                    self.kill(f"a message waited {waited:.0f} s")
                    return
                if item[2] in _ANSWERED and self._unanswered:
                    left = self._unanswered + ACK_WAIT_S - now
                    if left > 0:  # the page is still on the last one: this one waits (and merges)
                        self._wake.clear()
                        try:
                            await asyncio.wait_for(self._wake.wait(), left)
                        except asyncio.TimeoutError:
                            pass
                        continue
                self._flight = item
                try:
                    await asyncio.wait_for(self.ws.send_text(item[1]), SEND_TIMEOUT_S)
                except asyncio.TimeoutError:
                    self.kill(f"a send hung {SEND_TIMEOUT_S:g} s")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.kill(f"a send failed ({type(exc).__name__})")
                    return
                finally:
                    self._flight = None
                if item[2] in _ANSWERED:
                    self._unanswered = time.monotonic()
                if self.queue and self.queue[0] is item:
                    self.queue.popleft()
                    self.size -= len(item[1])
        except asyncio.CancelledError:
            pass

    async def _heartbeat(self) -> None:
        try:
            while not self.dead:
                await asyncio.sleep(HEARTBEAT_S)
                self.put(_HEARTBEAT)
        except asyncio.CancelledError:
            pass

    def kill(self, why: str) -> None:
        """Close the socket: its page connects again and gets the whole state."""
        if self.dead:
            return
        self.dead = True
        self.queue.clear()
        self.size = 0
        self._beat.cancel()
        log.info("%s: socket closed — %s", self.where, why)
        asyncio.get_running_loop().create_task(self._close())

    async def _close(self) -> None:
        try:
            await asyncio.wait_for(self.ws.close(code=CLOSE_CODE), CLOSE_TIMEOUT_S)
        except (Exception, asyncio.CancelledError):
            pass

    def stop(self) -> None:
        """The socket is gone: end its tasks."""
        self.dead = True
        self.queue.clear()
        self.size = 0
        for task in (self._writer, self._beat):
            if not task.done():
                task.cancel()


# ---------------------------------------------------------------------------
# A chart under a backtest's address
# ---------------------------------------------------------------------------


class ChartView:
    """
    Stands in for a chart's own server while the chart is shown under a
    backtest's address, as ``ChartPage``'s view proxy does: a chart talks to its
    server through ``send``, ``on_message`` and ``_last_init``, so every chart
    method works unchanged.
    """

    def __init__(self, server: ManualServer, bid: str, view_id: str) -> None:
        self._server = server
        self._bid = bid
        self._view_id = view_id
        self._channel = chart_channel(bid, view_id)
        self.on_message = None
        self.clock = None

    @property
    def _last_init(self) -> dict | None:
        return self.__dict__.get("_view_init")

    @_last_init.setter
    def _last_init(self, message: dict | None) -> None:
        # A chart refreshes this copy after every change (Chart._refresh_init_cache):
        # it is what a page that connects is sent.
        if message is not None:
            message = _replayed(message)
        self.__dict__["_view_init"] = message
        if message is not None:
            self._server.keep(self._channel, "init", message)

    def send(self, message: dict) -> None:
        if message.get("type") == "init":
            message = _replayed(message)
            self.__dict__["_view_init"] = message
        self._server.send(self._channel, message)

    def start(self, open_browser: bool = True) -> None:  # pragma: no cover
        """Nothing: the manual backtest owns the server."""

    def stop(self) -> None:  # pragma: no cover
        """Nothing: the manual backtest owns the server."""

    @property
    def display_host(self) -> str:
        return self._server.display_host

    @property
    def port(self) -> int:
        return self._server.port

    @property
    def url(self) -> str:
        return f"{self._server.url}/s/{self._bid}/view?view={self._view_id}"


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


class ManualServer:
    """
    The manual backtest's one port.  *owner* (``ManualBacktest``) answers what the
    pages ask: the panel's first messages and its requests, whether a backtest
    exists and is open, a chart's handler and its clock, a backtest's layout.
    """

    def __init__(self, owner: Any, *, host: str = "127.0.0.1", port: int = 0) -> None:
        self._owner = owner
        self.host = host
        self.port = port or _find_free_port(start=FIRST_PORT, host=host)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._uvicorn: uvicorn.Server | None = None
        self._lock = threading.Lock()
        # channel → its sockets' outboxes; touched on the loop only
        self._peers: dict[tuple, set[Peer]] = {}
        # channel → what a socket that connects is sent first: init / navigate / report
        self._kept: dict[tuple, dict[str, dict]] = {}
        self._app = self._build_app()

    # ── the routes ────────────────────────────────────────────────────────

    def _build_app(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None)
        owner = self._owner

        @app.get("/", response_class=HTMLResponse)
        async def panel():
            return HTMLResponse((STATIC_DIR / "panel.html").read_text(encoding="utf-8"))

        @app.get("/s/{bid}")
        async def charts_no_slash(bid: str, request: Request):
            return _slash(request, f"/s/{bid}/")

        @app.get("/s/{bid}/", response_class=HTMLResponse)
        async def charts(bid: str):
            if not owner._known(bid):
                return HTMLResponse(_NOT_FOUND_PAGE, status_code=404)
            page = _visual_server.STATIC_DIR / "page.html"
            return HTMLResponse(page.read_text(encoding="utf-8"))

        @app.get("/s/{bid}/view", response_class=HTMLResponse)
        async def chart(bid: str):
            if not owner._known(bid):
                return HTMLResponse(_NOT_FOUND_PAGE, status_code=404)
            page = _visual_server.STATIC_DIR / "index.html"
            return HTMLResponse(page.read_text(encoding="utf-8"))

        @app.get("/s/{bid}/layout")
        async def layout(bid: str):
            payload = owner._layout(bid)
            if payload is None:
                return JSONResponse({"error": NOT_FOUND}, status_code=404)
            return JSONResponse(payload)

        @app.get("/s/{bid}/report")
        async def report_no_slash(bid: str, request: Request):
            return _slash(request, f"/s/{bid}/report/")

        @app.get("/s/{bid}/report/", response_class=HTMLResponse)
        async def report(bid: str):
            if not owner._known(bid):
                return HTMLResponse(_NOT_FOUND_PAGE, status_code=404)
            page = _report_server.STATIC_DIR / "report.html"
            return HTMLResponse(page.read_text(encoding="utf-8"))

        @app.websocket("/ws")
        async def panel_socket(websocket: WebSocket):
            editor = _may_edit(owner.key, websocket.query_params.get("key"))
            await websocket.accept()
            peer = Peer(websocket, f"panel ← {_client(websocket)}")

            def reply(message: dict) -> None:
                self._call(peer.put, _json(message))

            for message in owner._panel_first(editor):
                peer.put(_json(message))
            self._join(PANEL, peer)
            try:
                while True:
                    raw = await websocket.receive_text()
                    try:
                        owner._panel_message(_marked(raw, editor), reply)
                    except Exception:
                        pass
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                self._leave(PANEL, peer)

        @app.websocket("/s/{bid}/ws")
        async def chart_socket(websocket: WebSocket, bid: str):
            view = websocket.query_params.get("view") or "v1"
            await websocket.accept()
            if view == "page":
                await page_socket(websocket, bid)
                return
            target = owner._chart_target(bid, view)
            if target is None:  # not open: the page tries again in 2 s
                await websocket.close(code=CLOSE_CODE)
                return
            handler, clock = target
            editor = _may_edit(owner.key, websocket.query_params.get("key"))
            channel = chart_channel(bid, view)
            peer = Peer(websocket, f"{bid} {view} ← {_client(websocket)}")
            with self._lock:
                kept = dict(self._kept.get(channel, {}))
            for name in ("init", "navigate", *_CHART_KEPT):
                if name in kept:
                    peer.put(_json(kept[name]))
            peer.put(_json({"type": "access", "edit": editor}))
            fresh = _fresh(clock)
            if fresh is not None:
                peer.put(_json(fresh))
            self._join(channel, peer)
            try:
                while True:
                    raw = await websocket.receive_text()
                    if raw == _ACK:
                        peer.ack()
                        continue
                    try:
                        handler(_marked(raw, editor))
                    except Exception:
                        pass
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                self._leave(channel, peer)

        async def page_socket(websocket: WebSocket, bid: str) -> None:
            """The chart page's replay bar: the replay's state, and its requests."""
            handler = owner._page_handler(bid)
            if handler is None:  # not open: the page tries again in 2 s
                await websocket.close(code=CLOSE_CODE)
                return
            editor = _may_edit(owner.key, websocket.query_params.get("key"))
            channel = page_channel(bid)
            peer = Peer(websocket, f"{bid} page ← {_client(websocket)}")

            def reply(message: dict) -> None:
                self._call(peer.put, _json(message))

            with self._lock:
                kept = dict(self._kept.get(channel, {}))
            peer.put(_json({"type": "access", "edit": editor}))
            for name in _PAGE_KEPT:  # the symbol, the lists, then the replay's state
                if name in kept:
                    peer.put(_json(kept[name]), name)
            self._join(channel, peer)
            try:
                while True:
                    raw = await websocket.receive_text()
                    if raw == _ACK:
                        peer.ack()
                        continue
                    try:
                        handler(_marked(raw, editor), reply)
                    except Exception:
                        pass
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                self._leave(channel, peer)

        @app.websocket("/s/{bid}/report/ws")
        async def report_socket(websocket: WebSocket, bid: str):
            await websocket.accept()
            if not owner._is_open(bid):
                await websocket.close(code=CLOSE_CODE)
                return
            editor = _may_edit(owner.key, websocket.query_params.get("key"))
            channel = report_channel(bid)
            peer = Peer(websocket, f"{bid} report ← {_client(websocket)}")

            def reply(message: dict) -> None:
                self._call(peer.put, _json(message))

            with self._lock:
                kept = dict(self._kept.get(channel, {}))
            if "report" in kept:  # the report first: a page reads it first
                peer.put(_json(kept["report"]))
            peer.put(_json({"type": "access", "edit": editor}))
            if "whatif" in kept:
                peer.put(_json(kept["whatif"]), "whatif")
            self._join(channel, peer)
            owner._report_opened(bid)  # the what-if works while a report page is open
            try:
                while True:
                    raw = await websocket.receive_text()
                    try:
                        owner._report_message(bid, _marked(raw, editor), reply)
                    except Exception:
                        pass
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                self._leave(channel, peer)

        return app

    # ── sockets ───────────────────────────────────────────────────────────

    def _join(self, channel: tuple, peer: Peer) -> None:
        self._peers.setdefault(channel, set()).add(peer)

    def has_pages(self, channel: tuple) -> bool:
        """Whether a page is connected on *channel* (read from any thread)."""
        return bool(self._peers.get(channel))

    def _leave(self, channel: tuple, peer: Peer) -> None:
        peers = self._peers.get(channel)
        if peers is not None:
            peers.discard(peer)
            if not peers:
                del self._peers[channel]
        peer.stop()

    def _fanout(
        self, channel: tuple, text: str, kind: str | None = None, message: dict | None = None
    ) -> None:
        for peer in list(self._peers.get(channel, ())):
            peer.put(text, kind, message)

    def _call(self, fn: Callable[..., Any], *args: Any) -> None:
        """Run *fn(\\*args)* on the loop, from any thread; nothing once it has stopped."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # the loop closed between the check and the call
            pass

    # ── sending (any thread) ──────────────────────────────────────────────

    def send(self, channel: tuple, message: dict) -> None:
        """Send *message* to every page on *channel*; an ``init``, a
        ``navigate_to_candle``, a ``report_data``, the what-if, the replay's state
        and the trading page's ``trading``, ``history`` and ``journal`` are kept
        for the pages that connect later."""
        kind = message.get("type")
        if kind == "init":
            self.keep(channel, "init", message)
        elif kind == "navigate_to_candle":
            self.keep(channel, "navigate", message)
        elif kind == "report_data":
            self.keep(channel, "report", message)
        elif kind == "whatif":
            self.keep(channel, "whatif", message)
        elif kind in _PAGE_KEPT or kind in _CHART_KEPT:
            self.keep(channel, kind, message)
        late = kind if kind in _NEWEST or kind == _MERGED else None
        self._call(
            self._fanout, channel, _json(message), late, message if late == _MERGED else None
        )

    def keep(self, channel: tuple, name: str, message: dict) -> None:
        """What a page that connects to *channel* is sent first (an init clears a
        kept navigate, as the chart servers do)."""
        with self._lock:
            kept = self._kept.setdefault(channel, {})
            kept[name] = message
            if name == "init":
                kept.pop("navigate", None)

    def close_backtest(self, bid: str) -> None:
        """A backtest closed (deleted): forget what its pages are sent, and close
        their sockets — they try again, and find it gone."""
        with self._lock:
            for channel in [c for c in self._kept if len(c) > 1 and c[1] == bid]:
                del self._kept[channel]
        self._call(self._kill_backtest, bid)

    def close_view(self, bid: str, view: str) -> None:
        """A chart taken off a backtest's page: forget what its pages are sent, and
        close their sockets."""
        channel = chart_channel(bid, view)
        with self._lock:
            self._kept.pop(channel, None)
        self._call(self._kill_channel, channel)

    def _kill_channel(self, channel: tuple) -> None:
        for peer in list(self._peers.get(channel, ())):
            peer.kill("the chart was removed")

    def _kill_backtest(self, bid: str) -> None:
        for channel, peers in list(self._peers.items()):
            if len(channel) > 1 and channel[1] == bid:
                for peer in list(peers):
                    peer.kill("the backtest was closed")

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Serve, on a daemon thread of its own."""
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            config = uvicorn.Config(
                self._app,
                host=self.host,
                port=self.port,
                loop="asyncio",
                log_level="warning",
                timeout_graceful_shutdown=_SHUTDOWN_GRACE,
                # One writer per socket (the module's docstring): no keepalive ping
                ws_ping_interval=None,
                ws_ping_timeout=None,
            )
            server = uvicorn.Server(config)
            self._uvicorn = server
            original = server.startup

            async def startup(sockets=None):
                await original(sockets)
                ready.set()

            server.startup = startup
            try:
                loop.run_until_complete(server.serve())
            finally:
                try:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                finally:
                    loop.close()

        self._thread = threading.Thread(target=run, name="manual-backtest-server", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not ready.wait(timeout=0.1):
            # uvicorn ends its thread when it cannot bind (the port is taken)
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError(
                    f"The manual backtest's server did not start on {self.host}:{self.port} "
                    "(is the port in use?)."
                )
        log.info("manual backtest server → %s (bound to %s)", self.url, self.host)

    def __del__(self) -> None:
        # A server made and never started still holds its port's reservation
        try:
            _visual_server._reserved_ports.discard(self.port)
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    def stop(self) -> None:
        _visual_server._reserved_ports.discard(self.port)
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._loop = None
        self._uvicorn = None

    @property
    def display_host(self) -> str:
        """A bind-to-all address is not a destination: the loopback is shown."""
        return "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host

    @property
    def url(self) -> str:
        return f"http://{self.display_host}:{self.port}"


def _slash(request: Request, path: str) -> RedirectResponse:
    """The same address with its trailing slash: the page's own relative addresses
    (``layout``, ``view?…``, ``ws``) need it."""
    query = request.url.query
    return RedirectResponse(path + (f"?{query}" if query else ""), status_code=307)


def _client(websocket: Any) -> str:
    client = getattr(websocket, "client", None)
    return f"{client.host}:{client.port}" if client else "?"


def _fresh(clock: Callable[[], dict | None] | None) -> dict | None:
    """A chart's clock message now, made for this socket (a kept copy would be stale)."""
    if clock is None:
        return None
    try:
        return clock()
    except Exception:
        return None
