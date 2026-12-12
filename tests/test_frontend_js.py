"""
Behavioural tests for the shipped browser front-ends, run in a real JS engine.

The other front-end tests assert that certain strings exist in ``report.html`` /
``index.html``.  That catches a deleted handler but not a broken one: the v1.0.2
trade popup contained every string you would grep for and still could not be
clicked, because two hover handlers hid it before the pointer arrived.

Here the page's script block is executed by ``node`` against a small DOM stub,
so the assertions are about what the code *does*.  Skipped when node is absent
(it ships on the GitHub Actions runners, so CI does run these).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

NODE = shutil.which("node") or shutil.which("nodejs")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

ROOT = Path(__file__).resolve().parents[1]
REPORT_HTML = ROOT / "src" / "AlgoTradeKit" / "report" / "static" / "report.html"
CHART_HTML  = ROOT / "src" / "AlgoTradeKit" / "visual" / "static" / "index.html"
PAGE_HTML   = ROOT / "src" / "AlgoTradeKit" / "visual" / "static" / "page.html"


# ---------------------------------------------------------------------------
# DOM stub + loader
# ---------------------------------------------------------------------------
# Auto-vivifying elements: any getElementById returns a stub that records the
# style/textContent/class changes the page makes.  Document-level listeners are
# captured so a test can fire a synthetic event at a chosen target.

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const html = fs.readFileSync(PAGE, 'utf8');
const blocks = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const src = blocks[blocks.length - 1];      // the app script (CDN ones have src=)

const allElements = [];

function mkEl(id) {
  const cls = new Set();
  let className = '', text = '', inner = '', elementId = id;
  const el = {
    value: '', tagName: String(id || '').toUpperCase(),
    style: new Proxy({}, {get: (t, k) => t[k] ?? '', set: (t, k, v) => (t[k] = v, true)}),
    classList: {
      add: c => cls.add(c), remove: c => cls.delete(c),
      contains: c => cls.has(c), toggle: (c, on) => on ? cls.add(c) : cls.delete(c),
    },
    _cls: cls,
    contains(node) { return node === this || this.children.includes(node); },
    addEventListener() {}, removeEventListener() {},
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c) { this.children.push(c); return c; },
    removeChild(c) { return c; },
    remove() {},
    children: [],
    previousElementSibling: null, nextElementSibling: null,
    querySelectorAll: () => [], querySelector: () => null,
    dataset: {}, firstChild: null, lastChild: null,
    getBoundingClientRect: () => ({left: 0, top: 0, width: 800, height: 400}),
    getContext: () => autoStub('ctx2d'),
    clientWidth: 800, clientHeight: 400,
  };
  // className must stay in step with classList — the page sets both ways
  Object.defineProperty(el, 'className', {
    get: () => className,
    set(v) {
      className = String(v);
      cls.clear();
      className.split(/\s+/).filter(Boolean).forEach(c => cls.add(c));
    },
  });
  // textContent reads through to appended children, as a real node does
  Object.defineProperty(el, 'textContent', {
    get: () => text + el.children.map(c => c.textContent).join(''),
    set(v) { text = String(v); el.children.length = 0; },
  });
  // Assigning innerHTML replaces the children, which is how pages clear a list
  // Giving a created element an id makes it findable, as attaching it would
  Object.defineProperty(el, 'id', {
    get: () => elementId,
    set(v) { elementId = String(v); els[elementId] = el; },
  });
  Object.defineProperty(el, 'innerHTML', {
    get: () => inner,
    set(v) { inner = String(v); el.children.length = 0; },
  });
  if (el.tagName === 'IFRAME') {
    el.contentWindow = {
      _posted: [],
      postMessage(m) { this._posted.push(m); },
    };
  }
  allElements.push(el);
  return el;
}

// Walk everything ever created plus the tree under `page`, so a selector can
// find elements the page built after load.
function matches(el, sel) {
  if (sel.startsWith('.')) return el._cls.has(sel.slice(1));
  return el.tagName === sel.toUpperCase();
}
function queryAll(sel) {
  return allElements.filter(el => matches(el, sel));
}

// Any property access returns a callable stub, so a charting library's whole
// surface can be exercised without modelling it.
function autoStub(name, overrides = {}) {
  const cache = new Map();
  const base = function () { return autoStub(name + '()'); };
  return new Proxy(base, {
    get(t, k) {
      if (k in overrides) return overrides[k];
      if (k === 'toString' || k === Symbol.toPrimitive) return () => name;
      if (typeof k === 'symbol') return undefined;
      if (['clientWidth','clientHeight','width','height'].includes(k)) return 800;
      if (k === 'setData' || k === 'update') {
        if (!cache.has(k)) {
          const fn = (...a) => { fn._calls.push(a[0]); fn._last = a[0]; };
          fn._calls = [];
          cache.set(k, fn);
        }
        return cache.get(k);
      }
      if (!cache.has(k)) cache.set(k, autoStub(name + '.' + String(k)));
      return cache.get(k);
    },
    set(t, k, v) { overrides[k] = v; return true; },
    apply() { return autoStub(name + '()'); },
    has() { return true; },
  });
}

const els = {}, docListeners = {};

// Only ids the page actually declares can be found, exactly as in a browser.
// An auto-vivifying stub answers every lookup with an element, which hides the
// one mistake this harness most needs to catch: code dereferencing an element
// that is not there. Elements the page creates register themselves below.
const KNOWN_IDS = new Set(
  [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1])
);

const document = {
  getElementById(id) {
    if (els[id]) return els[id];
    if (!KNOWN_IDS.has(id)) return null;
    return (els[id] = mkEl(id));
  },
  querySelectorAll: sel => queryAll(sel),
  querySelector: sel => queryAll(sel)[0] || null,
  addEventListener(type, fn) { (docListeners[type] ??= []).push(fn); },
  body: mkEl('body'), documentElement: mkEl('html'), createElement: mkEl,
  title: '',
};

const ctx = {
  document, console, JSON, Math, Date, Intl, Object, Array, String, Number, Boolean,
  window: {
    // Same registry as document: a window listener really does see events
    // that bubble up from the document, and tests fire one kind of event.
    addEventListener(type, fn) { (docListeners[type] ??= []).push(fn); },
    removeEventListener() {},
    open: u => { ctx.__opened = u; },
    innerWidth: 1200, innerHeight: 900,
    matchMedia: () => ({matches: false, addEventListener() {}}),
  },
  location: {host: 'vps.example:9100', hostname: 'vps.example', protocol: 'http:',
             search: '', href: 'http://vps.example:9100/'},
  URLSearchParams, URL, TextEncoder, TextDecoder,
  CSS: {escape: v => String(v).replace(/[^\w-]/g, '_')},
  WebSocket: function () { return {readyState: 0, send() {}, close() {}}; },
  Chart: Object.assign(
    function () {
      return {data: {datasets: []}, options: {scales: {x: {}}}, update() {}, destroy() {}};
    },
    {register: () => {}, defaults: {font: {}, plugins: {}}, Tooltip: {positioners: {}}},
  ),
  setTimeout, clearTimeout, setInterval, clearInterval, Promise,
  requestAnimationFrame: cb => setTimeout(cb, 0), navigator: {}, alert: () => {},
};
ctx.window.location = ctx.location;
ctx.globalThis = ctx;
// A chart stub that records its subscriptions, so a test can fire a range or
// crosshair notification the way the real library does: on a later frame,
// after the call that caused it has returned.
const chartStubs = [];
// The page builds a chart at load and another when init arrives; the live one
// is always the most recent.
const mainChartStub = () => chartStubs[chartStubs.length - 1];
function makeChartStub() {
  const cbs = {range: [], logical: [], cross: []};
  const state = {range: null};
  const timeScale = autoStub('timeScale', {
    subscribeVisibleTimeRangeChange: cb => cbs.range.push(cb),
    subscribeVisibleLogicalRangeChange: cb => cbs.logical.push(cb),
    setVisibleRange: r => { state.range = r; },
    getVisibleRange: () => state.range,
    setVisibleLogicalRange: r => { state.logical = r; },
    getVisibleLogicalRange: () => state.logical,
    // As lightweight-charts does: a coordinate for a time the scale has, and
    // null for anything between candles.
    timeToCoordinate: t => {
      const i = (state.barTimes || []).indexOf(t);
      return i === -1 ? null : i * 10;
    },
  });
  const chart = autoStub('chart', {
    timeScale: () => timeScale,
    subscribeCrosshairMove: cb => cbs.cross.push(cb),
    _cbs: cbs,
    _state: state,
  });
  chartStubs.push(chart);
  return chart;
}
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: () => makeChartStub()});
ctx.ResizeObserver = function () { return {observe() {}, disconnect() {}}; };
ctx.devicePixelRatio = 1;
ctx.__sent = [];
EXTRA_GLOBALS
vm.createContext(ctx);

let topLevelError = null;
try { vm.runInContext(src, ctx, {filename: 'page.js'}); }
catch (e) { topLevelError = e.message; }

// `let`/`const` at script top level live in the realm's global lexical scope,
// which is not visible on the context object -- reach them by evaluating.
const ev = code => vm.runInContext(code, ctx);
const fire = (type, target, extra = {}) =>
  (docListeners[type] || []).forEach(fn => fn({target, ...extra}));
const out = {topLevelError};
"""


def _run(page: Path, body: str, extra_globals: str = "") -> dict:
    """Execute *body* after loading *page*'s script; return its ``out`` object."""
    script = (
        _HARNESS.replace("PAGE", json.dumps(str(page)))
        .replace("EXTRA_GLOBALS", extra_globals)
        # An async wrapper lets a body await the page's own promises (the
        # shell fetches its layout); a synchronous body is unaffected.
        # process.exit: the page schedules real timers (its WebSocket retry),
        # and node will not exit on its own while any of them is pending.
        + "(async () => {\n" + body
        + "\nconsole.log(JSON.stringify(out));\nprocess.exit(0);\n})();\n"
    )
    script = script + "\n"
    proc = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# report.html — the equity-chart trade popup (v1.1.0 fix)
# ---------------------------------------------------------------------------

_TRADE = """
const trade = {uid: 11, trade_id: 7, symbol: 'BTCUSDT', direction: 'long',
               entry_price: 1, exit_price: 2, stop_loss: 0.5, take_profit: 3,
               net_pnl: 10, pnl_r: 1.5, close_reason: 'tp',
               open_time: 1700000000000, close_time: 1700003600000};
ctx.__t = trade;
const tip = document.getElementById('trade-tooltip');
"""


@pytest.fixture(scope="module")
def popup_result() -> dict:
    """Drive the whole popup lifecycle once; each test asserts one rule."""
    return _run(REPORT_HTML, _TRADE + """
ev('pinTooltip(__t, {clientX: 100, clientY: 100})');
out.pinnedId       = ev('pinnedTradeId');
out.displayOnPin   = tip.style.display;
out.hasPinnedClass = tip._cls.has('pinned');

// hover machinery must not touch a pinned box
ev('hideTooltip()');
out.displayAfterHide = tip.style.display;
ev('externalTooltip({chart: {canvas: document.getElementById("equity-chart")},'
   + ' tooltip: {opacity: 0, dataPoints: []}})');
out.displayAfterHoverOut = tip.style.display;
fire('mousemove', document.getElementById('elsewhere'));
out.displayAfterMouseMove = tip.style.display;

// the button the whole bug was about
ev('reportData = {has_chart: true, chart_port: 8712,'
   + ' trade_markers: [{uid: 11, trade_id: 7}]}');
ev('openChart()');
out.openedUrl        = ctx.__opened;
out.pinnedAfterOpen  = ev('pinnedTradeId');

// closing rules
ev('pinTooltip(__t, {clientX: 10, clientY: 10})');
fire('mousedown', tip);
out.pinnedAfterInsideClick = ev('pinnedTradeId');
fire('mousedown', document.getElementById('main'));
out.pinnedAfterOutsideClick = ev('pinnedTradeId');
out.displayAfterOutsideClick = tip.style.display;
out.classAfterOutsideClick = tip._cls.has('pinned');

ev('pinTooltip(__t, {clientX: 10, clientY: 10})');
fire('keydown', document.body, {key: 'Escape'});
out.pinnedAfterEscape = ev('pinnedTradeId');

// unpinned hover preview must still behave like a tooltip
ev('showTooltipForTrade(__t, {clientX: 10, clientY: 10})');
out.previewShown = tip.style.display;
fire('mousemove', document.getElementById('elsewhere'));
out.previewHidden = tip.style.display;
""")


class TestTradePopupBehaviour:
    def test_page_script_runs_clean(self, popup_result):
        assert popup_result["topLevelError"] is None

    def test_click_pins_the_box(self, popup_result):
        assert popup_result["pinnedId"] == 11
        assert popup_result["displayOnPin"] == "block"
        assert popup_result["hasPinnedClass"] is True

    def test_hover_events_cannot_close_a_pinned_box(self, popup_result):
        # the actual v1.0.2 bug: the box died before the pointer reached it
        assert popup_result["displayAfterHide"] == "block"
        assert popup_result["displayAfterHoverOut"] == "block"
        assert popup_result["displayAfterMouseMove"] == "block"

    def test_open_chart_button_reaches_the_right_chart(self, popup_result):
        assert popup_result["openedUrl"] == "http://vps.example:8712/"
        assert popup_result["pinnedAfterOpen"] is None

    def test_only_an_outside_click_or_escape_closes_it(self, popup_result):
        assert popup_result["pinnedAfterInsideClick"] == 11
        assert popup_result["pinnedAfterOutsideClick"] is None
        assert popup_result["displayAfterOutsideClick"] == "none"
        assert popup_result["classAfterOutsideClick"] is False
        assert popup_result["pinnedAfterEscape"] is None

    def test_unpinned_hover_preview_is_unchanged(self, popup_result):
        assert popup_result["previewShown"] == "block"
        assert popup_result["previewHidden"] == "none"


# ---------------------------------------------------------------------------
# index.html — the timeframe selector (v1.1.0)
# ---------------------------------------------------------------------------

_INIT_5M = """
const init = {
  type: 'init', title: 'BTC', theme: 'dark', chartType: 'candlestick',
  volumeInMain: true, candleCountLimit: null,
  sourceTimeframe: '1m', displayTimeframe: '5m',
  timeframes: ['1m', '3m', '5m', '15m', '1h'],
  bars: [{time: 1700000000, open: 1, high: 2, low: 0.5, close: 1.5, volume: 10}],
  indicators: [], drawings: [],
};
ctx.__init = init;
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
ev('handleMsg(globalThis.__init)');
const menu = document.getElementById('tf-menu');
const btn  = document.getElementById('tf-btn');
"""


@pytest.fixture(scope="module")
def timeframe_result() -> dict:
    return _run(CHART_HTML, _INIT_5M + """
out.wrapShown   = document.getElementById('tf-wrap').style.display;
out.buttonLabel = btn.textContent;
out.optionCount = menu.children.length;
out.optionText  = menu.children.map(c => c.textContent);
out.activeOne   = menu.children.filter(c => c._cls.has('on')).map(c => c.textContent);

// picking a higher timeframe asks the server for it
menu.children.find(c => c.textContent.startsWith('15m')).onclick();
out.sent        = ctx.__sent.slice();
out.menuClosed  = !menu._cls.has('open');
out.busyWhilePending = btn._cls.has('busy');

// the server answers with a fresh init at the new timeframe
ctx.__init2 = Object.assign({}, ctx.__init, {displayTimeframe: '15m'});
ev('handleMsg(globalThis.__init2)');
out.labelAfter  = document.getElementById('tf-btn').textContent;
out.busyAfter   = document.getElementById('tf-btn')._cls.has('busy');

// picking the source sends null, which is how "show it unchanged" is spelled
ctx.__sent.length = 0;
document.getElementById('tf-menu').children.find(c => c.textContent.startsWith('1m')).onclick();
out.sentForSource = ctx.__sent.slice();

// a refusal from the server clears the pending state instead of sticking
ev("handleMsg({type: 'timeframe_error', message: 'nope'})");
out.busyAfterError = document.getElementById('tf-btn')._cls.has('busy');
""")


class TestTimeframeSelector:
    def test_page_script_runs_clean(self, timeframe_result):
        assert timeframe_result["topLevelError"] is None

    def test_selector_is_populated_from_the_server(self, timeframe_result):
        assert timeframe_result["wrapShown"] != "none"
        assert timeframe_result["optionCount"] == 5
        assert [t.split("source")[0] for t in timeframe_result["optionText"]] == [
            "1m", "3m", "5m", "15m", "1h"
        ]

    def test_current_timeframe_is_marked_and_labelled(self, timeframe_result):
        assert timeframe_result["buttonLabel"] == "5m"
        assert timeframe_result["activeOne"] == ["5m"]

    def test_source_timeframe_is_tagged(self, timeframe_result):
        assert "source" in timeframe_result["optionText"][0]

    def test_choosing_one_asks_the_server(self, timeframe_result):
        assert timeframe_result["sent"] == [{"type": "set_timeframe", "tf": "15m"}]
        assert timeframe_result["menuClosed"] is True
        assert timeframe_result["busyWhilePending"] is True

    def test_new_init_settles_the_button(self, timeframe_result):
        assert timeframe_result["labelAfter"] == "15m"
        assert timeframe_result["busyAfter"] is False

    def test_selecting_the_source_sends_null(self, timeframe_result):
        assert timeframe_result["sentForSource"] == [{"type": "set_timeframe", "tf": None}]

    def test_a_refused_switch_is_not_left_pending(self, timeframe_result):
        assert timeframe_result["busyAfterError"] is False


def test_selector_is_hidden_when_there_is_nothing_to_switch_to():
    """A chart whose timeframe could not be detected must not show the button."""
    result = _run(CHART_HTML, """
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
ctx.__init = {type: 'init', title: 'x', bars: [], indicators: [], drawings: [],
              sourceTimeframe: null, displayTimeframe: null, timeframes: []};
ev('handleMsg(globalThis.__init)');
out.wrapShown = document.getElementById('tf-wrap').style.display;
""")
    assert result["topLevelError"] is None
    assert result["wrapShown"] == "none"


# ---------------------------------------------------------------------------
# page.html — the ChartPage shell (v1.1.0)
# ---------------------------------------------------------------------------

_LAYOUT = """
ctx.fetch = () => Promise.resolve({json: () => Promise.resolve({
  title: 'BTC desk', theme: 'dark',
  sync: {time: true, crosshair: true},
  rows: [['v1'], ['v2', 'v3']],
  views: [{id: 'v1', title: 'BTC 3m'}, {id: 'v2', title: 'BTC 5m'},
          {id: 'v3', title: 'ETH 5m'}],
})});
"""

_SETTLE = """
await new Promise(r => setTimeout(r, 20));      // let loadLayout() finish
const iframes = queryAll('iframe');
iframes.forEach(f => f.onload && f.onload());   // frames announce themselves
const win = id => iframes.find(f => f.src.includes('view=' + id)).contentWindow;
const fromFrame = (id, msg) => (docListeners.message || [])
  .forEach(fn => fn({source: win(id), data: Object.assign({view: id}, msg)}));
const clearAll = () => iframes.forEach(f => f.contentWindow._posted.length = 0);
"""


@pytest.fixture(scope="module")
def shell_result() -> dict:
    return _run(PAGE_HTML, _SETTLE + """
out.rowCount    = queryAll('.row').length;
out.cellCount   = queryAll('.cell').length;
out.frameCount  = iframes.length;
out.frameSrc    = iframes.map(f => f.src);
out.rowDividers = queryAll('.rdiv').length;
out.colDividers = queryAll('.cdiv').length;
out.title       = document.getElementById('page-title').textContent;

// the first chart starts active
out.activeCells = queryAll('.cell').filter(c => c._cls.has('active')).map(c => c.id);

// pointing at a chart makes it the active one
fromFrame('v3', {t: 'focus'});
out.activeAfterFocus = queryAll('.cell').filter(c => c._cls.has('active')).map(c => c.id);

// a range from the active chart reaches the others and does not come back
clearAll();
fromFrame('v3', {t: 'range', from: 100, to: 200});
out.v1FromActive = win('v1')._posted.slice();
out.v2FromActive = win('v2')._posted.slice();
out.v3FromActive = win('v3')._posted.slice();

// ...and one from a chart nobody is pointing at is ignored, however far its
// value has drifted: that is the rounding chase that made the charts shake
clearAll();
fromFrame('v1', {t: 'range', from: 137, to: 242});
out.v2FromIdle = win('v2')._posted.slice();

fromFrame('v1', {t: 'focus'});
fromFrame('v1', {t: 'range', from: 900, to: 1000});
out.v1Posted = win('v1')._posted.slice();
out.v2Posted = win('v2')._posted.slice();
out.v3Posted = win('v3')._posted.slice();

// crosshair relays the same way
win('v2')._posted.length = 0;
fromFrame('v1', {t: 'crosshair', time: 1700000000, price: 42});
out.v2Crosshair = win('v2')._posted.slice();

// turning a sync off stops the relay
ev('toggleSync("time")');
win('v2')._posted.length = 0;
fromFrame('v1', {t: 'range', from: 1, to: 2});
out.v2AfterTimeOff = win('v2')._posted.slice();
out.timeBtnOff = !document.getElementById('sync-time')._cls.has('on');

// a message whose source is not the frame it claims to be is ignored
ev('toggleSync("time")');
win('v2')._posted.length = 0;
(docListeners.message || []).forEach(fn =>
  fn({source: {}, data: {view: 'v1', t: 'range', from: 9, to: 9}}));
out.v2AfterForged = win('v2')._posted.slice();
""", extra_globals=_LAYOUT)


class TestChartPageShell:
    def test_shell_script_runs_clean(self, shell_result):
        assert shell_result["topLevelError"] is None

    def test_rows_and_cells_match_the_layout(self, shell_result):
        assert shell_result["rowCount"]  == 2       # [[v1], [v2, v3]]
        assert shell_result["cellCount"] == 3
        assert shell_result["frameCount"] == 3
        assert shell_result["title"] == "BTC desk"

    def test_each_frame_loads_its_own_view(self, shell_result):
        srcs = shell_result["frameSrc"]
        assert all(s.startswith("view?view=") for s in srcs)
        assert [s.split("view=")[1].split("&")[0] for s in srcs] == ["v1", "v2", "v3"]
        assert all("chrome=compact" in s for s in srcs)

    def test_dividers_exist_on_both_axes(self, shell_result):
        assert shell_result["rowDividers"] == 1     # between the two rows
        assert shell_result["colDividers"] == 1     # between v2 and v3

    def test_first_chart_starts_active(self, shell_result):
        assert shell_result["activeCells"] == ["cell-v1"]

    def test_focus_follows_the_clicked_chart(self, shell_result):
        assert shell_result["activeAfterFocus"] == ["cell-v3"]

    def test_a_range_reaches_the_others_but_not_the_sender(self, shell_result):
        relayed = {"t": "range", "from": 100, "to": 200}
        assert shell_result["v3FromActive"] == []          # never echoed back
        assert shell_result["v1FromActive"] == [relayed]
        assert shell_result["v2FromActive"] == [relayed]
        # and the same once the pointer moves to another chart
        assert shell_result["v1Posted"] == []
        assert shell_result["v2Posted"] == [{"t": "range", "from": 900, "to": 1000}]

    def test_only_the_chart_being_used_moves_the_others(self, shell_result):
        """Each chart snaps a range to its own bars, so if every chart could
        answer back they would chase each other's rounding and shake."""
        assert shell_result["v2FromIdle"] == []

    def test_crosshair_relays_time_and_price(self, shell_result):
        assert shell_result["v2Crosshair"] == [
            {"t": "crosshair", "time": 1700000000, "price": 42}
        ]

    def test_turning_a_sync_off_stops_the_relay(self, shell_result):
        assert shell_result["v2AfterTimeOff"] == []
        assert shell_result["timeBtnOff"] is True

    def test_a_forged_message_is_ignored(self, shell_result):
        """The view id must belong to the window that sent it — otherwise any
        page embedding this one could drive the charts."""
        assert shell_result["v2AfterForged"] == []


# ---------------------------------------------------------------------------
# index.html — the frame side of the page bridge (v1.1.0)
# ---------------------------------------------------------------------------

_EMBED = """
ctx.location.search = '?view=v2&chrome=compact&title=BTC%205m';
ctx.__toParent = [];
ctx.window.parent = {postMessage: m => ctx.__toParent.push(m)};
"""

_EMBED_BODY = """
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
ctx.__init = {type: 'init', title: 'BTC 5m', bars: [
    {time: 1700000000, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1}],
  indicators: [], drawings: [], sourceTimeframe: '1m', displayTimeframe: '5m',
  timeframes: ['1m', '5m']};
ev('handleMsg(globalThis.__init)');

out.embedded  = ev('embedded');
out.viewId    = ev('viewId');
out.compact   = document.body._cls.has('compact');
out.wsUrl     = ev('String(ws && ws.url || "")');

// a click anywhere tells the shell this chart is the active one
(docListeners.mousedown || []).forEach(fn => fn({target: document.body}));
out.focusSent = ctx.__toParent.filter(m => m.t === 'focus');

// the shell can steer our range and crosshair
ctx.__toParent.length = 0;
(docListeners.message || []).forEach(fn =>
  fn({source: ctx.window.parent, data: {t: 'range', from: 10, to: 20}}));
out.echoedRange = ctx.__toParent.filter(m => m.t === 'range');

// a message from anywhere else is ignored
out.appliedForeign = null;
(docListeners.message || []).forEach(fn =>
  fn({source: {}, data: {t: 'range', from: 1, to: 2}}));
out.afterForeign = ctx.__toParent.filter(m => m.t === 'range');

// a layout change from the server is passed up to the shell
ev("handleMsg({type: 'layout_changed'})");
out.layoutRelayed = ctx.__toParent.filter(m => m.t === 'layout-changed').length;
"""


@pytest.fixture(scope="module")
def embed_result() -> dict:
    return _run(CHART_HTML, _EMBED_BODY, extra_globals=_EMBED)


class TestChartFrameBridge:
    def test_frame_script_runs_clean(self, embed_result):
        assert embed_result["topLevelError"] is None

    def test_it_knows_it_is_embedded(self, embed_result):
        assert embed_result["embedded"] is True
        assert embed_result["viewId"] == "v2"

    def test_compact_chrome_is_applied(self, embed_result):
        assert embed_result["compact"] is True

    def test_click_reports_focus_to_the_shell(self, embed_result):
        assert embed_result["focusSent"] == [{"view": "v2", "t": "focus"}]

    def test_a_relayed_range_is_not_echoed_back(self, embed_result):
        """Without the applyingSync guard the frames would ping-pong for ever."""
        assert embed_result["echoedRange"] == []

    def test_only_the_shell_may_steer_the_chart(self, embed_result):
        assert embed_result["afterForeign"] == []

    def test_layout_changes_are_passed_up(self, embed_result):
        assert embed_result["layoutRelayed"] == 1


def test_a_standalone_chart_is_not_embedded():
    """With no ?view= the page must behave exactly as it always has."""
    result = _run(CHART_HTML, """
out.embedded = ev('embedded');
out.viewId   = ev('viewId');
out.compact  = document.body._cls.has('compact');
""")
    assert result["topLevelError"] is None
    assert result["embedded"] is False
    assert result["viewId"] is None
    assert result["compact"] is False


# ---------------------------------------------------------------------------
# index.html — bar replay (v1.1.0)
# ---------------------------------------------------------------------------
# 1m source candles displayed at 5m, so a cursor inside a bucket has something
# finer to build the forming candle from.

_REPLAY_SETUP = """
const MIN = 60, T0 = 1700000000 - (1700000000 % 300);
const src = [];
for (let i = 0; i < 60; i++) {
  src.push({time: T0 + i * MIN, open: 100 + i, high: 110 + i,
            low: 90 + i, close: 105 + i, volume: 10});
}
// the 5m candles the server would have sent
const bars = [];
for (let b = 0; b < 12; b++) {
  const slice = src.slice(b * 5, b * 5 + 5);
  bars.push({time: slice[0].time, open: slice[0].open,
             high: Math.max(...slice.map(x => x.high)),
             low: Math.min(...slice.map(x => x.low)),
             close: slice[4].close, volume: 50});
}
ctx.__src = src; ctx.__bars = bars; ctx.__T0 = T0;

ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
ctx.__init = {type: 'init', title: 'BTC', bars: bars, drawings: [],
  sourceTimeframe: '1m', displayTimeframe: '5m', timeframes: ['1m', '5m'],
  indicators: [{name: 'EMA', data: bars.map(b => ({time: b.time, value: b.close})),
                color: '#fff', overlay: true, pane: 0, lineWidth: 1,
                seriesType: 'line', group: 'EMA'}]};
ev('handleMsg(globalThis.__init)');

// what the series was told to show, most recent call wins
const shown = () => {
  const calls = ev('mainSeries').setData._calls || [];
  return calls.length ? calls[calls.length - 1] : null;
};
"""


@pytest.fixture(scope="module")
def replay_result() -> dict:
    return _run(CHART_HTML, _REPLAY_SETUP + """
// arming asks the server for the source candles
ev('replayToggle()');
out.armRequest = ctx.__sent.filter(m => m.type === 'replay_arm');
out.picking    = document.body._cls.has('rp-picking');

ev('handleMsg({type: "replay_data", sourceTimeframe: "1m", stepSeconds: 60,'
   + ' sourceBars: globalThis.__src})');
out.stepSec = ev('replay.stepSec');

// pick the 4th candle (index 3) as the start
ev('replayPick(globalThis.__bars[3].time)');
out.active     = ev('replay.active');
out.barVisible = ev('document.getElementById("rp-bar")._cls.has("open")');
out.cursor     = ev('replay.cursor');
out.shownBars  = ev('replay.shownBars');

// the cursor sits on a boundary, so nothing is forming yet
out.formingAtBoundary = ev('buildForming(4, replay.cursor, 300)');

// one 1m step into the next 5m candle
ev('replayStep(1)');
out.cursorAfterStep = ev('replay.cursor');
out.forming1 = ev('buildForming(4, replay.cursor, 300)');
ev('replayStep(1)');
out.forming2 = ev('buildForming(4, replay.cursor, 300)');

// five 1m steps close that candle
ev('replayStep(1); replayStep(1); replayStep(1)');
out.shownAfterClose = ev('replay.shownBars');
out.cursorClosed    = ev('replay.cursor');

// indicators never run past the last CLOSED candle
out.indCut = ev('(() => {const m = Object.values(indMeta)[0];'
              + ' const d = m.series.setData._last || [];'
              + ' return d.length ? d[d.length - 1].time : null;})()');
out.lastClosedOpen = ev('allBars[replay.shownBars - 1].time');

// stepping back
ev('replayStep(-1)');
out.cursorBack = ev('replay.cursor');

// play / pause flips the button and the flag
ev('replayPlayPause()');
out.playing    = ev('replay.playing');
out.playLabel  = document.getElementById('rp-play').textContent;
ev('replayPlayPause()');
out.pausedFlag = ev('replay.playing');

// the cursor cannot run past the data
ev('replaySeek(globalThis.__T0 + 999999)');
out.clamped = ev('replay.cursor === replayBounds().last');

// leaving replay puts everything back
ev('replayExit()');
out.exited      = ev('replay.active');
out.barHidden   = !ev('document.getElementById("rp-bar")._cls.has("open")');
out.restoredLen = ev('(mainSeries.setData._last || []).length');
""")


class TestBarReplay:
    def test_page_script_runs_clean(self, replay_result):
        assert replay_result["topLevelError"] is None

    def test_arming_asks_the_server_for_source_candles(self, replay_result):
        assert replay_result["armRequest"] == [{"type": "replay_arm"}]
        assert replay_result["picking"] is True
        assert replay_result["stepSec"] == 60

    def test_picking_a_bar_starts_the_replay_there(self, replay_result):
        assert replay_result["active"] is True
        assert replay_result["barVisible"] is True
        # the picked candle is complete, so four candles are shown
        assert replay_result["shownBars"] == 4

    def test_nothing_is_forming_exactly_on_a_boundary(self, replay_result):
        assert replay_result["formingAtBoundary"] is None

    def test_the_forming_candle_grows_a_minute_at_a_time(self, replay_result):
        """The whole point of stepping by the source timeframe: a 5m candle is
        watched being built out of its 1m candles."""
        one, two = replay_result["forming1"], replay_result["forming2"]
        assert one["volume"] == 10 and two["volume"] == 20
        assert two["high"] >= one["high"]
        assert one["open"] == two["open"]           # the bucket's open is fixed

    def test_a_candle_closes_on_its_boundary(self, replay_result):
        assert replay_result["shownAfterClose"] == 5

    def test_indicators_stop_at_the_last_closed_candle(self, replay_result):
        assert replay_result["indCut"] == replay_result["lastClosedOpen"]

    def test_stepping_back_moves_the_cursor_back(self, replay_result):
        assert replay_result["cursorBack"] == replay_result["cursorClosed"] - 60

    def test_play_and_pause(self, replay_result):
        assert replay_result["playing"] is True
        assert replay_result["playLabel"] == "⏸"
        assert replay_result["pausedFlag"] is False

    def test_the_cursor_is_clamped_to_the_data(self, replay_result):
        assert replay_result["clamped"] is True

    def test_leaving_restores_every_candle(self, replay_result):
        assert replay_result["exited"] is False
        assert replay_result["barHidden"] is True
        assert replay_result["restoredLen"] == 12


def test_replay_hides_drawings_that_have_not_happened_yet():
    """A trade that opens after the cursor must not be on the chart, and one
    still open must not show the label that says how it ends."""
    result = _run(CHART_HTML, _REPLAY_SETUP + """
const t = ctx.__bars.map(b => b.time);
ctx.__d = [
  {id: 'past',   type: 'position_box', open_time: t[1], close_time: t[2], label: 'TP +2R'},
  {id: 'open',   type: 'position_box', open_time: t[2], close_time: t[9], label: 'SL -1R'},
  {id: 'future', type: 'position_box', open_time: t[8], close_time: t[9], label: 'TP +3R'},
  {id: 'line',   type: 'hline',        price: 100},
];
ev('globalThis.__d.forEach(d => { drawings[d.id] = d; })');

ev('replayToggle()');
ev('handleMsg({type: "replay_data", stepSeconds: 60, sourceBars: globalThis.__src})');
ev('replayPick(globalThis.__bars[4].time)');

out.visible = ev('replayVisibleDrawings().map(d => d.id)');
out.clipped = ev('(() => {const d = replayVisibleDrawings().find(x => x.id === "open");'
              + ' return {close: d.close_time, label: d.label};})()');
out.cursor  = ev('replay.cursor');
out.stored  = ev('drawings.open.close_time');    // the original is untouched

ev('replayExit()');
out.afterExit = ev('replayVisibleDrawings().map(d => d.id)');
""")
    assert result["topLevelError"] is None
    assert result["visible"] == ["past", "open", "line"]      # 'future' withheld
    assert result["clipped"]["close"] == result["cursor"]     # stops at the cursor
    assert result["clipped"]["label"] == ""                   # outcome not leaked
    assert result["stored"] != result["cursor"]               # only the copy is clipped
    assert sorted(result["afterExit"]) == ["future", "line", "open", "past"]


def test_an_embedded_chart_hides_its_own_replay_controls():
    """In a page the shell owns the cursor; a second set of controls in each
    frame would let the charts drift apart."""
    result = _run(CHART_HTML, """
out.btn = document.getElementById('rp-btn').style.display;
out.sep = document.getElementById('rp-sep').style.display;
""", extra_globals="ctx.location.search = '?view=v1&chrome=compact';"
                   "ctx.window.parent = {postMessage: () => {}};")
    assert result["btn"] == "none"
    assert result["sep"] == "none"


# ---------------------------------------------------------------------------
# page.html — replay across every chart at once (v1.1.0)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def page_replay_result() -> dict:
    return _run(PAGE_HTML, _SETTLE + """
const posted = id => win(id)._posted.slice();
const clear  = () => ['v1','v2','v3'].forEach(id => win(id)._posted.length = 0);

// arming reaches every frame and asks each what it can replay
ev('replayToggle()');
out.armBroadcast = posted('v2');
out.noteShown    = document.getElementById('rp-note')._cls.has('show');

// the frames answer: v1 is 1m under a 3m display, v2 and v3 are 1m under 5m
fromFrame('v1', {t: 'replay-info', first: 1000, last: 9000, step: 60,  tf: 180});
fromFrame('v2', {t: 'replay-info', first: 1200, last: 8000, step: 60,  tf: 300});
fromFrame('v3', {t: 'replay-info', first:  900, last: 9500, step: 300, tf: 300});
out.step  = ev('replay.step');
out.first = ev('replay.first');
out.last  = ev('replay.last');

// clicking a candle on one chart starts the replay everywhere
clear();
fromFrame('v2', {t: 'replay-pick', time: 3000});
out.active      = ev('replay.active');
out.pickedTo1   = posted('v1');
out.pickedTo3   = posted('v3');
out.controlsOpen = document.getElementById('rp-controls')._cls.has('open');

// one step moves the shared cursor by the finest step on the page
clear();
ev('replayStep(1)');
out.cursorAfterStep = ev('replay.cursor');
out.stepTo1 = posted('v1');
out.stepTo3 = posted('v3');

// the cursor stays inside the span every chart has data for
ev('replaySeek(99999)');
out.clampedHigh = ev('replay.cursor');
ev('replaySeek(0)');
out.clampedLow  = ev('replay.cursor');

// play / pause
ev('replayPlayPause()');
out.playing   = ev('replay.playing');
out.playLabel = document.getElementById('rp-play').textContent;
ev('replayPlayPause()');
out.paused    = ev('replay.playing');

// leaving tells every frame to restore itself
clear();
ev('replayExit()');
out.exitTo1  = posted('v1');
out.exitTo2  = posted('v2');
out.inactive = ev('replay.active');
""", extra_globals=_LAYOUT)


class TestPageWideReplay:
    def test_shell_script_runs_clean(self, page_replay_result):
        assert page_replay_result["topLevelError"] is None

    def test_arming_reaches_every_chart(self, page_replay_result):
        assert {m["t"] for m in page_replay_result["armBroadcast"]} == {
            "replay-arm", "replay-info"
        }
        assert page_replay_result["noteShown"] is True

    def test_the_page_steps_as_finely_as_its_finest_chart(self, page_replay_result):
        assert page_replay_result["step"] == 60          # min(60, 60, 300)

    def test_the_range_is_what_every_chart_can_cover(self, page_replay_result):
        assert page_replay_result["first"] == 1200       # max of the firsts
        assert page_replay_result["last"]  == 8000       # min of the lasts

    def test_picking_on_one_chart_starts_them_all(self, page_replay_result):
        assert page_replay_result["active"] is True
        assert page_replay_result["controlsOpen"] is True
        assert page_replay_result["pickedTo1"] == [{"t": "replay-cursor", "time": 3000}]
        assert page_replay_result["pickedTo3"] == [{"t": "replay-cursor", "time": 3000}]

    def test_one_step_moves_every_chart_to_the_same_instant(self, page_replay_result):
        """Not 'one candle each' — a 3m and a 5m chart would drift apart."""
        assert page_replay_result["cursorAfterStep"] == 3060
        assert page_replay_result["stepTo1"] == [{"t": "replay-cursor", "time": 3060}]
        assert page_replay_result["stepTo3"] == [{"t": "replay-cursor", "time": 3060}]

    def test_the_cursor_is_clamped_to_the_shared_span(self, page_replay_result):
        assert page_replay_result["clampedHigh"] == 8000
        assert page_replay_result["clampedLow"]  == 1200

    def test_play_and_pause(self, page_replay_result):
        assert page_replay_result["playing"] is True
        assert page_replay_result["playLabel"] == "⏸"
        assert page_replay_result["paused"] is False

    def test_leaving_restores_every_chart(self, page_replay_result):
        assert page_replay_result["exitTo1"] == [{"t": "replay-exit"}]
        assert page_replay_result["exitTo2"] == [{"t": "replay-exit"}]
        assert page_replay_result["inactive"] is False


def test_a_timeframe_switch_during_replay_keeps_the_cursor():
    """A switch arrives as a fresh init; without re-cutting it, the chart would
    silently show the whole history again while still 'in' replay."""
    result = _run(CHART_HTML, _REPLAY_SETUP + """
ev('replayToggle()');
ev('handleMsg({type: "replay_data", stepSeconds: 60, sourceBars: globalThis.__src})');
ev('replayPick(globalThis.__bars[3].time)');
const cursor = ev('replay.cursor');

// the server answers a timeframe switch with a whole new init
ctx.__init2 = Object.assign({}, ctx.__init, {displayTimeframe: '15m'});
ev('handleMsg(globalThis.__init2)');

out.stillActive = ev('replay.active');
out.cursorKept  = ev('replay.cursor') === cursor;
out.shownCount  = ev('(mainSeries.setData._last || []).length');
out.totalBars   = ev('allBars.length');
""")
    assert result["topLevelError"] is None
    assert result["stillActive"] is True
    assert result["cursorKept"] is True
    assert result["shownCount"] < result["totalBars"]      # still cut at the cursor


def test_live_candles_do_not_draw_past_the_replay_cursor():
    """A chart can be replaying and still be fed by a live feed. Those candles
    belong to a time ahead of the cursor, so they must not be drawn."""
    result = _run(CHART_HTML, _REPLAY_SETUP + """
ev('replayToggle()');
ev('handleMsg({type: "replay_data", stepSeconds: 60, sourceBars: globalThis.__src})');
ev('replayPick(globalThis.__bars[3].time)');
const drawnAtPick = ev('(mainSeries.setData._last || []).length');
const barsAtPick  = ev('allBars.length');

// two live candles arrive mid-replay
const next = ctx.__bars[ctx.__bars.length - 1].time;
ev(`streamBar({time: ${next + 300}, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1})`);
ev(`streamBar({time: ${next + 600}, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1})`);

out.drawnUnchanged = ev('(mainSeries.setData._last || []).length') === drawnAtPick;
out.updatesDuring  = ev('mainSeries.update._calls.length');
out.recorded       = ev('allBars.length') - barsAtPick;

// leaving replay shows everything, including what arrived meanwhile
ev('replayExit()');
out.afterExit = ev('(mainSeries.setData._last || []).length');
out.total     = ev('allBars.length');
""")
    assert result["topLevelError"] is None
    assert result["drawnUnchanged"] is True      # the view did not move
    assert result["updatesDuring"] == 0          # nothing drawn ahead of the cursor
    assert result["recorded"] == 2               # but both were kept
    assert result["afterExit"] == result["total"]


# ---------------------------------------------------------------------------
# The sync echo — charts must not relay a range back and forth for ever
# ---------------------------------------------------------------------------

_EMBED_SYNC = """
ctx.location.search = '?view=v2&chrome=compact';
ctx.__toParent = [];
ctx.window.parent = {postMessage: m => ctx.__toParent.push(m)};
"""


def test_a_relayed_range_is_not_reported_back_when_the_chart_notices_it():
    """The chart library reports a range change on a *later* frame, so a flag
    set and cleared around the call that caused it is already off by then. That
    is what made two heavy charts wedge a tab: each kept relaying the other's
    range straight back."""
    result = _run(CHART_HTML, """
ev('handleMsg({type: "init", title: "x", bars: [{time: 1700000000, open: 1,'
   + ' high: 2, low: 0.5, close: 1.5, volume: 1}], indicators: [], drawings: []})');
const chart = mainChartStub();
const fireRange = r => chart._cbs.range.forEach(cb => cb(r));
const fireCross = p => chart._cbs.cross.forEach(cb => cb(p));

// nobody is pointing at this chart, so it never drives the others
ctx.__toParent.length = 0;
fireRange({from: 10, to: 20});
out.idleMove = ctx.__toParent.filter(m => m.t === 'range');

// the pointer arrives — now this chart is the one being used
(docListeners.mouseover || []).forEach(fn => fn({}));
out.focusSent = ctx.__toParent.filter(m => m.t === 'focus').length;

// the shell tells us where to look; the chart snaps that to its own bars and
// reports something slightly different a frame later. That must stay quiet.
ev('applyPageRange(100, 200)');
ctx.__toParent.length = 0;
fireRange({from: 100.4, to: 200.6});        // ← snapped, and late
out.echoed = ctx.__toParent.filter(m => m.t === 'range');

// a real scroll by this user still reports
ev('syncMuteUntil = 0');
fireRange({from: 300, to: 400});
out.realMove = ctx.__toParent.filter(m => m.t === 'range');

// and it goes quiet again once the pointer leaves
(docListeners.mouseout || []).forEach(fn => fn({relatedTarget: null}));
ctx.__toParent.length = 0;
fireRange({from: 700, to: 800});
out.afterPointerLeft = ctx.__toParent.filter(m => m.t === 'range');

// same rule for the crosshair
ctx.__toParent.length = 0;
ev('applyPageCrosshair(1700000000, 42)');
fireCross({time: 1700000000, seriesData: new Map()});
out.crossEchoed = ctx.__toParent.filter(m => m.t === 'crosshair');
fireCross({time: 1700000600, seriesData: new Map()});
out.crossReal = ctx.__toParent.filter(m => m.t === 'crosshair');
""", extra_globals=_EMBED_SYNC)
    assert result["topLevelError"] is None
    assert result["idleMove"] == []                     # not the chart in use
    assert result["focusSent"] >= 1
    assert result["echoed"] == []                       # the loop is broken
    assert len(result["realMove"]) == 1
    assert result["realMove"][0]["from"] == 300
    assert result["afterPointerLeft"] == []
    assert result["crossEchoed"] == []
    assert len(result["crossReal"]) == 1


def test_the_shell_drops_a_range_it_just_relayed():
    """Second line of defence: even if a frame does echo, the shell must not
    pass the same range round again."""
    result = _run(PAGE_HTML, _SETTLE + """
const posted = id => win(id)._posted.slice();
fromFrame('v1', {t: 'focus'});
fromFrame('v1', {t: 'range', from: 100, to: 200});
out.firstRelay = posted('v2');

// v1 is still the chart in use, and sends the identical range again
win('v2')._posted.length = 0;
fromFrame('v1', {t: 'range', from: 100, to: 200});
out.repeatRelay = posted('v2');

// a genuinely different range still goes round
win('v2')._posted.length = 0;
fromFrame('v1', {t: 'range', from: 500, to: 600});
out.newRelay = posted('v2');
""", extra_globals=_LAYOUT)
    assert result["topLevelError"] is None
    assert result["firstRelay"] == [{"t": "range", "from": 100, "to": 200}]
    assert result["repeatRelay"] == []                  # not passed round again
    assert result["newRelay"] == [{"t": "range", "from": 500, "to": 600}]


# ---------------------------------------------------------------------------
# "Open on Candle Chart" — the whole page goes to the trade, and stays there
# ---------------------------------------------------------------------------

def test_navigating_to_a_trade_takes_the_page_with_it():
    """The report links one chart. On a page the others should follow, and
    nothing should drag the view back afterwards."""
    result = _run(CHART_HTML, """
const bars = [];
for (let i = 0; i < 400; i++) {
  bars.push({time: 1700000000 + i * 300, open: 1, high: 2, low: 0.5,
             close: 1.5, volume: 1});
}
ctx.__bars = bars;
ev('handleMsg({type: "init", title: "x", bars: globalThis.__bars,'
   + ' indicators: [], drawings: []})');
const chart = mainChartStub();

// the server replays the navigate the report asked for
ctx.__toParent.length = 0;
ev('handleMsg({type: "navigate_to_candle", timestamp: ' + bars[100].time + '})');
out.announced = ctx.__toParent.filter(m => m.t === 'navigate');
out.jumped = chart._state.logical || null;

// a jump must not be mistaken for a user scroll and broadcast as a range
(docListeners.mouseover || []).forEach(fn => fn({}));
ctx.__toParent.length = 0;
ev('scrollToTime(' + bars[200].time + ')');
chart._cbs.range.forEach(cb => cb({from: 1, to: 2}));   // the snap, a frame later
out.rangeAfterJump = ctx.__toParent.filter(m => m.t === 'range');

// and the other charts are told, without answering back
ctx.__toParent.length = 0;
(docListeners.message || []).forEach(fn => fn({source: ctx.window.parent,
  data: {t: 'navigate', time: bars[300].time}}));
out.relayedBack = ctx.__toParent.filter(m => m.t === 'navigate');
""", extra_globals=_EMBED_SYNC)
    assert result["topLevelError"] is None
    assert len(result["announced"]) == 1              # the page is told
    # candle 100 centred: 50 either side
    assert result["jumped"] == {"from": 50, "to": 150}
    assert result["rangeAfterJump"] == []             # not read as a user scroll
    assert result["relayedBack"] == []                # a relayed jump is silent


def test_the_shell_passes_a_trade_jump_to_every_other_chart():
    result = _run(PAGE_HTML, _SETTLE + """
clearAll();
fromFrame('v1', {t: 'navigate', time: 1700001234});
out.v2 = win('v2')._posted.slice();
out.v3 = win('v3')._posted.slice();
out.v1 = win('v1')._posted.slice();
""", extra_globals=_LAYOUT)
    assert result["topLevelError"] is None
    assert result["v2"] == [{"t": "navigate", "time": 1700001234}]
    assert result["v3"] == [{"t": "navigate", "time": 1700001234}]
    assert result["v1"] == []


def test_the_timeframe_menu_is_placed_clear_of_the_toolbar():
    """#tbar scrolls horizontally, and an overflow other than visible on one
    axis clips the other too — an absolutely positioned dropdown inside it is
    cut off at the toolbar's height. It must be positioned against the
    viewport instead, under the button."""
    result = _run(CHART_HTML, """
ev('handleMsg({type: "init", title: "x", bars: [], indicators: [], drawings: [],'
   + ' sourceTimeframe: "1m", displayTimeframe: "5m",'
   + ' timeframes: ["1m", "3m", "5m", "15m", "1h"]})');
const menu = document.getElementById('tf-menu');
const btn  = document.getElementById('tf-btn');
btn.getBoundingClientRect = () => ({left: 120, bottom: 30, top: 4, width: 40, height: 26});

ev('toggleTfMenu()');
out.open   = menu._cls.has('open');
out.left   = menu.style.left;
out.top    = menu.style.top;
out.count  = menu.children.length;

ev('toggleTfMenu()');
out.closed = !menu._cls.has('open');
""")
    assert result["topLevelError"] is None
    assert result["open"] is True
    assert result["left"] == "120px"           # under the button
    assert result["top"] == "34px"             # clear of the toolbar
    assert result["count"] == 5                # every timeframe, not a sliver
    assert result["closed"] is True


def test_the_active_chart_is_visibly_marked():
    """The chart that drives the others has to be tellable at a glance."""
    import AlgoTradeKit.visual.server as _srv
    page = (_srv.STATIC_DIR / "page.html").read_text(encoding="utf-8")
    assert ".cell.active::after" in page
    assert "inset 0 0 0 2px var(--accent)" in page, "a hairline is not visible enough"


def test_a_drawing_between_candles_still_has_a_position():
    """Switching timeframe leaves drawings on times that are no longer candle
    starts. Without interpolation they lose their coordinate and vanish, which
    is what made boxes look wrong after a switch."""
    result = _run(CHART_HTML, """
const bars = [];
for (let i = 0; i < 10; i++) bars.push({time: 1000 + i * 300, open: 1, high: 2,
                                        low: 0.5, close: 1.5, volume: 1});
ctx.__bars = bars;
ev('handleMsg({type: "init", title: "x", bars: globalThis.__bars,'
   + ' indicators: [], drawings: []})');
// tell the stubbed scale which times it knows, as a real chart would
mainChartStub()._state.barTimes = bars.map(b => b.time);

out.onCandle  = ev('timeToX(1300)');     // candle 1  → 10
out.between   = ev('timeToX(1450)');     // half way between candles 1 and 2
out.before    = ev('timeToX(850)');      // before the first candle
out.after     = ev('timeToX(3850)');     // past the last one
out.noBars    = ev('(() => {const keep = allBars; allBars = []; '
                 + 'const v = timeToX(1450); allBars = keep; return v;})()');
""")
    assert result["topLevelError"] is None
    assert result["onCandle"] == 10                  # straight from the scale
    assert result["between"] == 15                   # interpolated, not lost
    assert result["before"] == -5                    # extrapolated backwards
    assert result["after"] == 95                     # and forwards
    assert result["noBars"] is None                  # nothing to interpolate from


# ---------------------------------------------------------------------------
# Replay: a shape that outlives the cursor is cut short, not hidden
# ---------------------------------------------------------------------------

def test_a_zone_that_extends_past_the_cursor_is_drawn_up_to_it():
    """A zone marked from candle N to N+10 exists as soon as N is reached. It
    must appear, ending at the cursor — hiding it until N+10 loses information
    the trader already had, and drawing it whole gives away the future."""
    result = _run(CHART_HTML, _REPLAY_SETUP + """
const t = ctx.__bars.map(b => b.time);
ctx.__d = [
  {id: 'zone',   type: 'box',       time1: t[2], price1: 1, time2: t[9], price2: 2},
  {id: 'ahead',  type: 'box',       time1: t[8], price1: 1, time2: t[9], price2: 2},
  {id: 'past',   type: 'box',       time1: t[1], price1: 1, time2: t[3], price2: 2},
  {id: 'line',   type: 'trendline', time1: t[2], price1: 1, time2: t[9], price2: 2},
  {id: 'level',  type: 'hline',     price: 100},
  {id: 'trade',  type: 'position_box', open_time: t[2], close_time: t[9],
   label: 'TP +2R'},
];
ev('globalThis.__d.forEach(d => { drawings[d.id] = d; })');

ev('replayToggle()');
ev('handleMsg({type: "replay_data", stepSeconds: 60, sourceBars: globalThis.__src})');
ev('replayPick(globalThis.__bars[4].time)');       // cursor sits at candle 5

out.cursor  = ev('replay.cursor');
out.visible = ev('replayVisibleDrawings().map(d => d.id)');
out.shapes  = ev('(() => {const m = {};'
              + ' replayVisibleDrawings().forEach(d => m[d.id] ='
              + '   {t1: d.time1 ?? null, t2: d.time2 ?? null,'
              + '    close: d.close_time ?? null, label: d.label ?? null});'
              + ' return m;})()');
out.storedZoneEnd = ev('drawings.zone.time2');

// A real price scale only answers for the candles the series was given, so
// teach the stub exactly that. Without it the test cannot see the failure:
// the far corner of a zone lands on a candle replay has not revealed, the
// scale has no position for it, and the renderer drops the whole shape.
const onScale = (ev('mainSeries').setData._last || []).map(b => b.time);
mainChartStub()._state.barTimes = onScale;
out.shownCount = onScale.length;
out.totalBars  = ev('allBars.length');
out.xAtClip    = ev('timeToX(replay.cursor)');
out.xAtStart   = ev('timeToX(replay.shown[0].time)');
// what the old code did: measure against every candle, including hidden ones
out.xBeyond    = ev('timeToX(allBars[allBars.length - 1].time)');

ev('replayExit()');
out.afterExit = ev('replayVisibleDrawings().map(d => d.id).sort()');
out.zoneWhole = ev('replayVisibleDrawings().find(d => d.id === "zone").time2');
""")
    assert result["topLevelError"] is None
    cursor = result["cursor"]

    # the zone is on the chart, ending at the cursor rather than at N+10
    assert "zone" in result["visible"]
    assert result["shapes"]["zone"]["t2"] == cursor
    assert result["shapes"]["zone"]["t1"] < cursor          # it started earlier

    # a zone that has not begun is still withheld
    assert "ahead" not in result["visible"]

    # one that already finished is untouched
    assert result["shapes"]["past"]["t2"] < cursor

    # trendlines are spans too
    assert result["shapes"]["line"]["t2"] == cursor

    # timeless shapes are unaffected
    assert "level" in result["visible"]

    # a trade still open keeps its outcome hidden
    assert result["shapes"]["trade"]["close"] == cursor
    assert result["shapes"]["trade"]["label"] == ""

    # only the drawn copy is clipped, and the clipped edge has a real position
    assert result["storedZoneEnd"] > cursor
    assert result["shownCount"] < result["totalBars"]      # replay is hiding some
    assert isinstance(result["xAtClip"], (int, float))     # the clipped edge lands
    assert result["xAtClip"] > result["xAtStart"]          # and to the right of the start
    assert isinstance(result["xBeyond"], (int, float))     # extrapolated, not lost

    # leaving replay restores every shape in full
    assert result["afterExit"] == ["ahead", "level", "line", "past", "trade", "zone"]
    assert result["zoneWhole"] == result["storedZoneEnd"]


# ---------------------------------------------------------------------------
# index.html — the screenshot mode (v1.2.0)
# ---------------------------------------------------------------------------
# BTCUSDT 15m from 2026-10-14 08:00 to 14:00 UTC, shown in Asia/Tehran (+03:30):
# what a chart picture's headless browser opens.

_T0800, _T1400 = 1791964800, 1791986400

# Every chart the page builds records the options applied to it, and its line series.
_RECORD_OPTIONS = """
ctx.__applied = [];
ctx.__lines = [];
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: () => {
  const chart = makeChartStub();
  const seen = [];
  ctx.__applied.push(seen);
  chart.applyOptions = o => { seen.push(o); };
  chart.addLineSeries = opts => {
    const series = autoStub('line');
    ctx.__lines.push({opts: opts || {}, series});
    return series;
  };
  return chart;
}});
"""

_SNAPSHOT = _RECORD_OPTIONS + f"""
ctx.location.search = '?snapshot=1&from={_T0800}&to={_T1400}&tz=Asia%2FTehran'
  + '&title=BTCUSDT%20%C2%B7%2015m%20%C2%B7%202026-10-14%2011%3A30%20%E2%80%93%2017%3A30';
"""

_SNAPSHOT_INIT = f"""
const bars = [];
for (let t = {_T0800} - 20 * 900; t <= {_T1400}; t += 900)
  bars.push({{time: t, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1}});
ctx.__init = {{type: 'init', title: 'BTCUSDT', bars,
  indicators: [{{name: 'RSI(14)', color: '#7b1fa2', overlay: false, pane: 1, lineWidth: 1,
                 seriesType: 'line',
                 data: bars.slice(14).map(b => ({{time: b.time, value: 50}}))}}],
  drawings: [], sourceTimeframe: '15m', timeframes: ['15m']}};
ev('ws = {{readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}}');
const frames = () => new Promise(r => setTimeout(r, 30));
"""


@pytest.fixture(scope="module")
def snapshot_result() -> dict:
    return _run(CHART_HTML, _SNAPSHOT_INIT + f"""
out.snapshot = ev('snapshot');
out.bodyClass = document.body._cls.has('snapshot');
out.hidden = ['tbar', 'sb', 'rp-hint', 'ctx-menu', 'ind-overlay', 'settings-overlay']
  .map(id => [id, document.getElementById(id).style.display]);
out.readyAtLoad = ctx.window.__atkSnapshotReady;

ev('handleMsg(globalThis.__init)');
out.readyRightAfterInit = ctx.window.__atkSnapshotReady;
await frames();
out.readyAfterFrames = ctx.window.__atkSnapshotReady;

out.title = document.getElementById('chart-title').textContent;
out.paneCount = ev('Object.keys(panes).length');
out.ranges = ev('Object.values(panes).map(p => p.chart.timeScale().getVisibleRange())');

// the zone, through the formatters the page gave every pane
const zoned = ctx.__applied.flat().filter(o => o.timeScale && o.timeScale.tickMarkFormatter);
out.zonedPanes = zoned.length;
const tick = zoned[0].timeScale.tickMarkFormatter, cross = zoned[0].localization.timeFormatter;
out.tick1400 = tick({_T1400}, 3);
out.tickDay = tick({_T1400}, 2);
out.tickMonth = tick({_T1400}, 1);
out.tickSeconds = tick({_T1400} + 5, 4);
out.cross1400 = cross({_T1400});
out.readBack = ev('snapTicks.map(t => t[2])');

// the sub-pane got every candle's time, as whitespace, to line up with the candles
out.whitespace = ctx.__lines.filter(l => l.opts.visible === false)
  .map(l => l.series.setData._last);
out.barTimes = bars.map(b => b.time);
out.sent = ctx.__sent.slice();
""", extra_globals=_SNAPSHOT)


class TestScreenshotMode:
    def test_page_script_runs_clean(self, snapshot_result):
        assert snapshot_result["topLevelError"] is None
        assert snapshot_result["snapshot"] is True

    def test_controls_are_hidden(self, snapshot_result):
        assert snapshot_result["bodyClass"] is True
        assert dict(snapshot_result["hidden"]) == {
            "tbar": "none", "sb": "none", "rp-hint": "none", "ctx-menu": "none",
            "ind-overlay": "none", "settings-overlay": "none",
        }

    def test_ready_only_after_the_data_is_painted(self, snapshot_result):
        assert snapshot_result["readyAtLoad"] is False
        assert snapshot_result["readyRightAfterInit"] is False    # frames still to come
        assert snapshot_result["readyAfterFrames"] is True

    def test_the_title_line_replaces_the_chart_title(self, snapshot_result):
        assert snapshot_result["title"] == "BTCUSDT · 15m · 2026-10-14 11:30 – 17:30"

    def test_every_pane_shows_from_to(self, snapshot_result):
        assert snapshot_result["paneCount"] == 2                   # the candles and RSI
        assert snapshot_result["ranges"] == [{"from": _T0800, "to": _T1400}] * 2

    def test_the_axis_reads_in_the_zone(self, snapshot_result):
        assert snapshot_result["zonedPanes"] == 2
        assert snapshot_result["tick1400"] == "17:30"
        assert snapshot_result["tickDay"] == "14"
        assert snapshot_result["tickMonth"] == "Oct"
        assert snapshot_result["tickSeconds"] == "17:30:05"
        assert snapshot_result["cross1400"] == "2026-10-14 17:30"
        assert "17:30" in snapshot_result["readBack"]

    def test_a_sub_pane_lines_up_with_the_candles(self, snapshot_result):
        # RSI's points start 14 candles in; its pane also gets every candle's time
        (whitespace,) = snapshot_result["whitespace"]
        assert whitespace == [{"time": t} for t in snapshot_result["barTimes"]]

    def test_it_sends_the_server_nothing(self, snapshot_result):
        assert snapshot_result["sent"] == []


# A time range sets the stub's logical range as the library would: candles 0 to 24.
_LOGICAL_FROM_TIME = """
const _plainCreate = ctx.LightweightCharts.createChart;
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: (...a) => {
  const chart = _plainCreate(...a);
  const scale = chart.timeScale();
  const setRange = scale.setVisibleRange;
  scale.setVisibleRange = r => { setRange(r); chart._state.logical = {from: 0, to: 24}; };
  return chart;
}});
"""


def test_a_picture_leaves_room_for_an_open_position():
    """An OPEN's picture ends at the entry: the live position's lines need room after
    the last candle, and get the plot's right edge."""
    position = (f"{{id: 'pos', type: 'live_position', open_time: {_T1400}, entry_price: 1.5,"
                " stop_loss: 1, direction: 'long', next_tp: 2}")
    result = _run(CHART_HTML, _SNAPSHOT_INIT + f"""
ctx.__init.drawings = [{position}];
ev('handleMsg(globalThis.__init)');
await frames();
out.logical = ev('Object.values(panes).map(p => p.chart.timeScale().getVisibleLogicalRange())');
out.ready = ctx.window.__atkSnapshotReady;
""", extra_globals=_SNAPSHOT + _LOGICAL_FROM_TIME)
    assert result["topLevelError"] is None and result["ready"] is True
    # 25 candles shown, so an eighth of them is 3: at least 8 candles of room
    assert result["logical"] == [{"from": 0, "to": 32}] * 2


def test_a_picture_without_a_position_ends_at_its_last_candle():
    result = _run(CHART_HTML, _SNAPSHOT_INIT + """
ev('handleMsg(globalThis.__init)');
await frames();
out.logical = ev('Object.values(panes).map(p => p.chart.timeScale().getVisibleLogicalRange())');
""", extra_globals=_SNAPSHOT + _LOGICAL_FROM_TIME)
    assert result["logical"] == [{"from": 0, "to": 24}] * 2


def test_the_interactive_page_has_no_screenshot_mode():
    """Without ?snapshot=1 nothing of it runs: no flag, no hidden controls, UTC axis."""
    result = _run(CHART_HTML, _SNAPSHOT_INIT + """
ev('handleMsg(globalThis.__init)');
await frames();
out.snapshot = ev('snapshot');
out.flag = ctx.window.__atkSnapshotReady === undefined ? 'unset' : ctx.window.__atkSnapshotReady;
out.bodyClass = document.body._cls.has('snapshot');
out.toolbar = document.getElementById('tbar').style.display;
out.zoned = ctx.__applied.flat().filter(o => o.timeScale && o.timeScale.tickMarkFormatter).length;
out.title = document.getElementById('chart-title').textContent;
""", extra_globals=_RECORD_OPTIONS)
    assert result["topLevelError"] is None
    assert result["snapshot"] is False
    assert result["flag"] == "unset"
    assert result["bodyClass"] is False
    assert result["toolbar"] == ""
    assert result["zoned"] == 0
    assert result["title"] == "BTCUSDT"


# ---------------------------------------------------------------------------
# index.html / page.html — colours and the grid (v1.3.0)
# ---------------------------------------------------------------------------
# Three layers, each over the one before: the theme's default, the program's
# style (the init's, for the theme the chart starts in), and the browser's own
# choice from the Settings panel, saved per theme.

# Every chart the page builds: the options it was made with, what was applied to
# it after, and its candle and volume series.
_STYLE_RECORD = """
ctx.__charts = [];
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: (el, opts) => {
  const chart = makeChartStub();
  const rec = {made: opts || {}, applied: [], candles: null, volume: null};
  ctx.__charts.push(rec);
  chart.applyOptions = o => { rec.applied.push(o); };
  chart.addCandlestickSeries = o => {
    const series = autoStub('candles');
    rec.candles = {made: o || {}, applied: []};
    series.applyOptions = more => { rec.candles.applied.push(more); };
    return series;
  };
  chart.addHistogramSeries = () => {
    const series = autoStub('volume');
    rec.volume = series;
    return series;
  };
  return chart;
}});
// What a chart or a series shows now: the options it was made with, then every
// applyOptions on top, merged the way lightweight-charts merges them.
ctx.__merge = (made, applied) => {
  const deep = (to, from) => {
    Object.entries(from || {}).forEach(([k, v]) => {
      to[k] = v && typeof v === 'object' && !Array.isArray(v)
        ? deep(to[k] && typeof to[k] === 'object' ? {...to[k]} : {}, v) : v;
    });
    return to;
  };
  return applied.reduce((acc, o) => deep(acc, o), deep({}, made));
};
"""

# A browser's storage, which a test can read and fill
_STORAGE = """
ctx.__store = {};
ctx.window.localStorage = {
  getItem: k => (k in ctx.__store ? ctx.__store[k] : null),
  setItem: (k, v) => { ctx.__store[k] = String(v); },
};
"""

_STYLE_KEY = "atk.chart.style.v1"

# An up candle, then a down one; `look()` is what the newest main chart shows.
_STYLE_INIT = """
const bars = [{time: 1700000000, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1},
              {time: 1700000060, open: 1.5, high: 2, low: 0.5, close: 1, volume: 1}];
const init = (extra = {}) => ev('handleMsg')(Object.assign(
  {type: 'init', title: 'BTC', theme: 'dark', bars, indicators: [], drawings: [],
   timeframes: []}, extra));
const look = () => {
  const m = ctx.__charts[ctx.__charts.length - 1];
  const opts = ctx.__merge(m.made, m.applied);
  const candles = ctx.__merge(m.candles.made, m.candles.applied);
  return {background: opts.layout.background.color,
          grid: [opts.grid.vertLines.visible, opts.grid.horzLines.visible],
          up: candles.upColor, down: candles.downColor,
          borders: [candles.borderUpColor, candles.borderDownColor],
          wicks: [candles.wickUpColor, candles.wickDownColor],
          volume: (m.volume.setData._last || []).map(p => p.color)};
};
const saved = () => JSON.parse(ctx.__store['atk.chart.style.v1'] || 'null');
"""

_DEFAULT_LOOK = {
    "background": "#0d1117", "grid": [True, True], "up": "#3fb950", "down": "#f85149",
    "borders": ["#3fb950", "#f85149"], "wicks": ["#3fb950", "#f85149"],
    "volume": ["#3fb95055", "#f8514955"],
}


@pytest.fixture(scope="module")
def colours_result() -> dict:
    """A chart with no style of its own, in a browser that has saved nothing:
    every control of the panel in turn, in both themes."""
    return _run(CHART_HTML, _STYLE_INIT + """
init();
out.start = look();

ev("onStyleInput('background', '#000000')");
out.background = look().background;
ev("onStyleInput('upColor', '#ffffff')");
ev("onStyleInput('downColor', '#808080')");
out.candles = look();
ev("onGridToggle(false)");
out.gridOff = look().grid;
out.savedDark = saved();

ev('toggleTheme()');                          // ☀: light keeps its own colours
out.light = look();
out.savedAfterSun = saved();
ev("onStyleInput('background', '#eeeeee')");
out.lightChanged = look().background;
ev('toggleTheme()');                          // and dark has kept its own
out.darkAgain = look();

ev('resetStyle()');                           // forgets dark's, never light's
out.afterReset = look();
out.savedAfterReset = saved();
""", extra_globals=_STYLE_RECORD + _STORAGE)


class TestColours:
    def test_page_script_runs_clean(self, colours_result):
        assert colours_result["topLevelError"] is None

    def test_a_chart_starts_in_its_themes_colours(self, colours_result):
        assert colours_result["start"] == _DEFAULT_LOOK

    def test_the_background_control_sets_the_charts_background(self, colours_result):
        assert colours_result["background"] == "#000000"

    def test_the_candle_controls_set_body_border_wick_and_volume(self, colours_result):
        look = colours_result["candles"]
        assert (look["up"], look["down"]) == ("#ffffff", "#808080")
        assert look["borders"] == ["#ffffff", "#808080"]
        assert look["wicks"] == ["#ffffff", "#808080"]
        assert look["volume"] == ["#ffffff55", "#80808055"]       # at a third, as before

    def test_grid_off_hides_both_lines(self, colours_result):
        assert colours_result["gridOff"] == [False, False]

    def test_only_what_was_changed_is_saved_for_the_theme(self, colours_result):
        assert colours_result["savedDark"] == {
            "dark": {"background": "#000000", "upColor": "#ffffff", "downColor": "#808080",
                     "grid": False},
            "light": {},
        }

    def test_each_theme_keeps_its_own_colours(self, colours_result):
        assert colours_result["light"] == dict(_DEFAULT_LOOK, background="#ffffff")
        assert colours_result["savedAfterSun"] == colours_result["savedDark"]  # ☀ not saved
        assert colours_result["lightChanged"] == "#eeeeee"
        dark = colours_result["darkAgain"]
        assert (dark["background"], dark["up"], dark["grid"]) == ("#000000", "#ffffff",
                                                                  [False, False])

    def test_reset_forgets_the_current_themes_choice_only(self, colours_result):
        assert colours_result["afterReset"] == _DEFAULT_LOOK
        assert colours_result["savedAfterReset"] == {"dark": {},
                                                     "light": {"background": "#eeeeee"}}


@pytest.fixture(scope="module")
def program_style_result() -> dict:
    """A program's style, with this browser's own choice saved over part of it."""
    return _run(CHART_HTML, _STYLE_INIT + f"""
ctx.__store[{_STYLE_KEY!r}] = JSON.stringify({{dark: {{background: '#000000'}}}});
init({{style: {{background: '#101820', up_color: '#ffffff', grid: false}}}});
out.start = look();
ev('resetStyle()');
out.afterReset = look();
ev('toggleTheme()');
out.light = look();
ev('toggleTheme()');

// chart.set_style(): the program's whole style, the browser's choice still on top
ev("onStyleInput('downColor', '#808080')");
ev('handleMsg')({{type: 'style', style: {{background: '#202020', down_color: '#00ff00'}}}});
out.afterSetStyle = look();
""", extra_globals=_STYLE_RECORD + _STORAGE)


class TestProgramColours:
    def test_the_browsers_choice_sits_over_the_programs(self, program_style_result):
        look = program_style_result["start"]
        assert look["background"] == "#000000"                    # the browser's
        assert (look["up"], look["grid"]) == ("#ffffff", [False, False])   # the program's
        assert look["down"] == "#f85149"                           # the theme's

    def test_reset_shows_the_programs_colours_again(self, program_style_result):
        look = program_style_result["afterReset"]
        assert (look["background"], look["up"], look["grid"]) == ("#101820", "#ffffff",
                                                                  [False, False])

    def test_q1_2_a_the_programs_colours_belong_to_its_theme(self, program_style_result):
        """☀ on a chart whose program set dark colours: light as it has always been."""
        assert program_style_result["light"] == dict(_DEFAULT_LOOK, background="#ffffff")

    def test_set_style_replaces_the_programs_style_under_the_browsers(
            self, program_style_result):
        look = program_style_result["afterSetStyle"]
        assert look["background"] == "#202020"
        assert look["down"] == "#808080"                           # the browser's, on top
        assert look["up"] == "#3fb950" and look["grid"] == [True, True]   # no longer set


def test_a_colour_with_alpha_or_three_digits_reaches_the_panel_and_the_volume():
    result = _run(CHART_HTML, _STYLE_INIT + """
init({style: {background: '#abc', up_color: '#11223344'}});
ev('toggleSettings()');
out.panel = ['sc-background', 'sc-up', 'sc-down']
  .map(id => document.getElementById(id).value);
out.grid = document.getElementById('stog-grid').checked;
out.look = look();
""", extra_globals=_STYLE_RECORD + _STORAGE)
    assert result["topLevelError"] is None
    assert result["panel"] == ["#aabbcc", "#112233", "#f85149"]   # what a picker can hold
    assert result["grid"] is True
    assert result["look"]["background"] == "#abc"                 # the colour as written
    assert result["look"]["up"] == "#11223344"
    assert result["look"]["volume"] == ["#11223355", "#f8514955"]  # 55 in place of 44


def test_a_selected_drawings_hollow_handles_take_the_charts_background():
    result = _run(CHART_HTML, _STYLE_INIT + """
init({style: {background: '#101820'}});
const pen = {save() {}, restore() {}, beginPath() {}, arc() {}, fill() {}, stroke() {}};
ev('drawHandle')(pen, 10, 10, '#ff0000', false);
out.hollow = pen.fillStyle;
ev('drawHandle')(pen, 10, 10, '#ff0000', true);
out.filled = pen.fillStyle;
""", extra_globals=_STYLE_RECORD + _STORAGE)
    assert (result["hollow"], result["filled"]) == ("#101820", "#ff0000")


def test_a_picture_shows_the_programs_colours_and_never_touches_storage():
    stored = json.dumps({"dark": {"background": "#000000", "grid": False}})
    result = _run(CHART_HTML, _STYLE_INIT + f"""
ctx.__store[{_STYLE_KEY!r}] = {json.dumps(stored)};
init({{style: {{background: '#101820'}}}});
out.look = look();
ev("onStyleInput('background', '#ff0000')");
out.stored = ctx.__store[{_STYLE_KEY!r}];
""", extra_globals=_STYLE_RECORD + _STORAGE
        + f"ctx.location.search = '?snapshot=1&from={_T0800}&to={_T1400}&tz=UTC';\n")
    assert result["topLevelError"] is None
    assert result["look"]["background"] == "#101820"
    assert result["look"]["grid"] == [True, True]
    assert result["stored"] == stored


@pytest.mark.parametrize("storage", [
    # a private window, or site data blocked: the property itself throws
    "Object.defineProperty(ctx.window, 'localStorage', "
    "{get() { throw new Error('SecurityError'); }});\n",
    # storage there, but every call refused
    "ctx.window.localStorage = {getItem() { throw new Error('SecurityError'); },"
    " setItem() { throw new Error('QuotaExceededError'); }};\n",
], ids=["no-storage", "refused"])
def test_storage_that_throws_leaves_a_working_chart(storage):
    result = _run(CHART_HTML, _STYLE_INIT + """
init({style: {background: '#101820'}});
out.start = look().background;
ev("onStyleInput('background', '#000000')");
ev("onGridToggle(false)");
out.changed = look();
ev('resetStyle()');
out.reset = look().background;
""", extra_globals=_STYLE_RECORD + storage)
    assert result["topLevelError"] is None
    assert result["start"] == "#101820"
    assert result["changed"]["background"] == "#000000"     # applies, though not kept
    assert result["changed"]["grid"] == [False, False]
    assert result["reset"] == "#101820"


def test_a_frame_tells_the_page_when_a_colour_is_picked_and_follows_the_others():
    result = _run(CHART_HTML, _STYLE_INIT + f"""
init();
ctx.__toParent.length = 0;
ev("onStyleInput('background', '#000000')");     // the picker moving: this chart only
out.whileMoving = ctx.__toParent.slice();
ev('onStylePicked()');                           // a colour picked: the page follows
ev('onGridToggle(false)');
ev('resetStyle()');
out.told = ctx.__toParent.slice();

// another chart of the page saved the grid off, and the shell says so
ctx.__toParent.length = 0;
ctx.__store[{_STYLE_KEY!r}] = JSON.stringify({{dark: {{grid: false}}, light: {{}}}});
(docListeners.message || []).forEach(fn =>
  fn({{source: ctx.window.parent, data: {{t: 'style'}}}}));
out.followed = look().grid;
out.panelGrid = document.getElementById('stog-grid').checked;
out.echoed = ctx.__toParent.slice();
""", extra_globals=_STYLE_RECORD + _STORAGE + _EMBED)
    assert result["topLevelError"] is None
    assert result["whileMoving"] == []
    assert result["told"] == [{"view": "v2", "t": "style"}] * 3
    assert result["followed"] == [False, False]
    assert result["panelGrid"] is False
    assert result["echoed"] == []                   # a relayed change is not sent back


def test_the_shell_passes_a_colour_change_to_every_other_chart():
    result = _run(PAGE_HTML, _SETTLE + """
clearAll();
fromFrame('v2', {t: 'style'});
out.posted = Object.fromEntries(['v1', 'v2', 'v3'].map(id => [id, win(id)._posted.slice()]));
""", extra_globals=_LAYOUT)
    assert result["topLevelError"] is None
    assert result["posted"] == {"v1": [{"t": "style"}], "v2": [], "v3": [{"t": "style"}]}


# ---------------------------------------------------------------------------
# index.html / page.html — edits on the page reach Python (v1.3.0, Part 2)
# ---------------------------------------------------------------------------
# A 5m display of 1m data: ten 5m candles 300 s apart, 10 px apart on screen.
# Prices map linearly: y = 1000 - 10 * price, so 100 is the top of the 400 px pane.

# Elements that keep their listeners, a socket that keeps its address, and a
# canvas pen that records what is drawn.
_EDIT_HARNESS = """
['draw-cv', 'panes'].forEach(id => {
  const el = document.getElementById(id);
  el._ls = {};
  el.addEventListener = (type, fn) => { (el._ls[type] ??= []).push(fn); };
});
ctx.__fireOn = (id, type, ev) =>
  (document.getElementById(id)._ls[type] || []).forEach(fn => fn(ev));
ctx.__wsUrls = [];
ctx.WebSocket = function (url) {
  ctx.__wsUrls.push(url);
  return {readyState: 0, send() {}, close() {}};
};
ctx.__penCalls = [];
ctx.__pen = new Proxy({}, {
  get: (t, k) => (k in t ? t[k] : (...a) => { ctx.__penCalls.push([String(k), ...a]);
                                              return {width: 10}; }),
  set: (t, k, v) => { t[k] = v; return true; },
});
document.getElementById('draw-cv').getContext = () => ctx.__pen;
ctx.__confirms = [];
ctx.__confirmAnswer = true;
ctx.confirm = text => { ctx.__confirms.push(text); return ctx.__confirmAnswer; };
"""

_EDIT_SETUP = """
const bars = [];
for (let i = 0; i < 10; i++) bars.push({time: 1000 + i * 300, open: 90, high: 95, low: 85,
                                        close: 92, volume: 1});
ctx.__bars = bars;
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
const init = (extra = {}) => {
  ev('handleMsg')(Object.assign({type: 'init', title: 'BTC', bars, indicators: [],
    drawings: [], sourceTimeframe: '1m', displayTimeframe: '5m', timeframes: ['1m', '5m']},
    extra));
  const chart = mainChartStub();
  chart._state.barTimes = bars.map(b => b.time);
  const scale = chart.timeScale();
  scale.coordinateToTime = x => 1000 + x * 30;
  scale.coordinateToLogical = x => x / 10;
  const series = ev('mainSeries');
  series.priceToCoordinate = p => 1000 - p * 10;
  series.coordinateToPrice = y => (1000 - y) / 10;
};
// A box from candle 2 to candle 6 (x 20 to 60), price 90 to 80 (y 100 to 200)
const box = (extra = {}) => Object.assign({type: 'box', id: 'zone', time1: 1600, price1: 90,
  time2: 2800, price2: 80, color: '#26a69a', borderColor: '#26a69a', opacity: 0.2, label: 'Zone',
  locked: false, source: 'server'}, extra);
const press = (x, y) => ctx.__fireOn('draw-cv', 'mousedown',
  {button: 0, clientX: x, clientY: y, stopPropagation() {}});
const dragTo = (x, y) => fire('mousemove', document.body, {clientX: x, clientY: y});
const release = () => fire('mouseup', document.body);
const lastSent = type => ctx.__sent.filter(m => m.type === type).slice(-1)[0];
const rightClick = (id, x, y) => {
  const e = {clientX: x, clientY: y, prevented: false,
             preventDefault() { this.prevented = true; }, stopPropagation() {}};
  ctx.__fireOn(id, 'contextmenu', e);
  return e;
};
const shown = id => document.getElementById(id).style.display;
"""


def _edits(body: str, extra_globals: str = "") -> dict:
    return _run(CHART_HTML, _EDIT_SETUP + body, extra_globals=_EDIT_HARNESS + extra_globals)


def test_a_price_only_box_moves_only_its_prices():
    result = _edits("""
init({drawings: [box({editable: ['price']})]});
out.rightEdge = ev('hitTest(60, 150)');         // its time edge: nothing to grab
out.inside    = ev('hitTest(40, 150)');         // its inside would move it: no
out.topEdge   = ev('hitTest(40, 100)');

press(40, 100); dragTo(40, 80); release();      // the top edge, 2 up in price
const top = lastSent('drawing_updated').drawing;
out.afterTop = [top.time1, top.time2, top.price1, top.price2];

press(60, 80); dragTo(90, 70); release();       // a corner, up and to the right
const corner = lastSent('drawing_updated').drawing;
out.afterCorner = [corner.time1, corner.time2, corner.price1, corner.price2];
""")
    assert result["topLevelError"] is None
    assert result["rightEdge"] is None and result["inside"] is None
    assert result["topEdge"] == {"id": "zone", "handle": "tc"}
    assert result["afterTop"] == [1600, 2800, 92, 80]
    assert result["afterCorner"] == [1600, 2800, 93, 80]   # vertically only


def test_an_editable_box_moves_as_before():
    result = _edits("""
init({drawings: [box()]});
press(60, 150); dragTo(90, 150); release();     // its right edge, three candles on
const d = lastSent('drawing_updated').drawing;
out.after = [d.time1, d.time2, d.price1, d.price2];
""")
    assert result["after"] == [1600, 3700, 90, 80]


def test_the_menu_follows_editable_and_deletable():
    result = _edits("""
init({drawings: [box({editable: false, deletable: false, locked: true, title: 'Sell POI'})]});
rightClick('draw-cv', 40, 150);
out.fixed = {menu: shown('ctx-menu'), title: document.getElementById('ctx-title').textContent,
             unlock: shown('ctx-lock-row'), del: shown('ctx-delete-row')};
ev('ctxTargetId = "zone"'); ev('ctxToggleLock()'); ev('ctxDelete()');
out.fixedAfter = {locked: ev('drawings.zone.locked'), there: ev('"zone" in drawings'),
                  sent: ctx.__sent.length};

ev('handleMsg')({type: 'add_drawing', drawing: box({id: 'free', time1: 2200, time2: 2500,
                                                     price1: 98, price2: 96})});
rightClick('draw-cv', 55, 30);                  // inside the second box
out.free = {title: shown('ctx-title'), unlock: shown('ctx-lock-row'), del: shown('ctx-delete-row')};
""")
    assert result["fixed"] == {"menu": "block", "title": "Sell POI", "unlock": "none",
                               "del": "none"}
    assert result["fixedAfter"] == {"locked": True, "there": True, "sent": 0}
    assert result["free"] == {"title": "none", "unlock": "", "del": ""}


def test_deleting_a_keyed_drawing_asks_first():
    result = _edits("""
init({drawings: [box({key: 'poi:sell:1', title: 'Sell POI 4019.5–4026.7'}),
                 box({id: 'labelled', key: 'poi:buy:2', label: 'Buy POI', time1: 1000,
                      time2: 1300}),
                 box({id: 'plain', label: '', time1: 1000, time2: 1300, key: 'z:3'}),
                 box({id: 'unkeyed', time1: 1000, time2: 1300})]});
ctx.__confirmAnswer = false;
ev('ctxTargetId = "zone"'); ev('ctxDelete()');
out.kept = ev('"zone" in drawings') && !lastSent('drawing_deleted');
ctx.__confirmAnswer = true;
['zone', 'labelled', 'plain', 'unkeyed'].forEach(id => {
  ev(`ctxTargetId = "${id}"`);
  ev('ctxDelete()');
});
out.confirms = ctx.__confirms;
out.deleted = ctx.__sent.filter(m => m.type === 'drawing_deleted').map(m => m.id);
""")
    assert result["kept"] is True
    assert result["confirms"] == [
        "Delete Sell POI 4019.5–4026.7? The program is told.",
        "Delete Sell POI 4019.5–4026.7? The program is told.",
        "Delete Buy POI? The program is told.",
        "Delete box? The program is told.",
    ]                                           # the unkeyed box goes without asking
    assert result["deleted"] == ["zone", "labelled", "plain", "unkeyed"]


def test_the_candle_menu_sends_the_candles_opening():
    result = _edits("""
init({actions: ['Mark here', 'Restart here']});
const e = rightClick('panes', 34, 150);         // over candle 3 (x 30), price 85
out.menu = shown('candle-menu');
out.items = document.getElementById('candle-menu').children.map(c => c.textContent);
out.prevented = e.prevented;
document.getElementById('candle-menu').children[1].onclick();
out.sent = lastSent('chart_action');
out.closed = shown('candle-menu');

rightClick('panes', 112, 120);                  // two candles past the last one
document.getElementById('candle-menu').children[0].onclick();
out.future = lastSent('chart_action');

ev('handleMsg')({type: 'actions', actions: []});
out.noneLeft = rightClick('panes', 34, 150).prevented;
""")
    assert result["topLevelError"] is None
    assert result["menu"] == "block" and result["prevented"] is True
    assert result["items"] == ["Mark here", "Restart here"]
    assert result["sent"] == {"type": "chart_action", "label": "Restart here", "time": 1900,
                              "price": 85}
    assert result["closed"] == "none"
    assert result["future"]["time"] == 1000 + 11 * 300       # a candle not there yet
    assert result["noneLeft"] is False                       # the browser's own menu


def test_without_actions_a_right_click_is_left_alone():
    result = _edits("""
init();
const e = rightClick('panes', 34, 150);
out.prevented = e.prevented;
out.menu = shown('candle-menu');
""")
    assert result["prevented"] is False
    assert result["menu"] in ("", "none")


def test_a_vertical_line_sits_on_the_candle_that_holds_its_time():
    result = _edits("""
init({drawings: [{type: 'vline', id: 'v', time: 2300, color: '#e3b341', label: 'Restart',
                  style: 'dashed', locked: true, source: 'server', key: 'restart:1',
                  editable: false, deletable: true, title: null}]});
ctx.__penCalls.length = 0;
ev('redrawAll()');
const calls = ctx.__penCalls;
const i = calls.findIndex(c => c[0] === 'moveTo' && c[1] === 40);
out.line = [calls[i], calls[i + 1]];
out.dash = calls.slice(0, i).filter(c => c[0] === 'setLineDash').slice(-1)[0];
out.label = calls.find(c => c[0] === 'fillText' && c[1] === 'Restart');
out.hit = ev('hitTestAny(42, 300)');
out.miss = ev('hitTestAny(55, 300)');
out.drag = ev('hitTest(42, 300)');
rightClick('draw-cv', 42, 300);
out.menu = {unlock: shown('ctx-lock-row'), del: shown('ctx-delete-row')};
""")
    assert result["topLevelError"] is None
    assert result["line"] == [["moveTo", 40, 0], ["lineTo", 40, 400]]   # 2300 is in candle 4
    assert result["dash"] == ["setLineDash", [5, 4]]
    assert result["label"] is not None
    assert result["hit"] == {"id": "v", "handle": "body"}
    assert result["miss"] is None and result["drag"] is None             # never dragged
    assert result["menu"] == {"unlock": "none", "del": ""}


def test_a_page_without_the_key_only_looks():
    result = _edits("""
init({actions: ['Mark here'], drawings: [box({key: 'z', title: 'Zone'}),
     {type: 'box', id: 'mine', time1: 1000, price1: 99, time2: 1300, price2: 97, label: '',
      locked: false, source: 'user', color: '#fff'}]});
ev('handleMsg')({type: 'access', edit: false});
out.body = document.body._cls.has('no-edit');
out.tfTitle = document.getElementById('tf-btn').title;
out.dragProgram = ev('hitTest(40, 100)');
out.dragMine = ev('hitTest(10, 30)');
rightClick('draw-cv', 40, 150);
out.programMenu = {unlock: shown('ctx-lock-row'), del: shown('ctx-delete-row'),
  rename: document.getElementById('ctx-rename-row')._cls.has('disabled')};
ev('ctxTargetId = "zone"'); ev('ctxDelete()');
out.zoneThere = ev('"zone" in drawings');
out.candleMenu = rightClick('panes', 34, 150).prevented;
ctx.__sent.length = 0;
ev('selectTimeframe("1m")'); ev('toggleIndPanel()'); ev('removeIndicator("EMA")');
out.sent = ctx.__sent.slice();
out.panelOpen = document.getElementById('ind-overlay')._cls.has('open');
out.status = document.getElementById('sbmsg').textContent;
ev('ctxTargetId = "mine"'); ev('ctxDelete()');
out.mineGone = !ev('"mine" in drawings');
""")
    assert result["topLevelError"] is None
    assert result["body"] is True and result["tfTitle"] == "needs the edit key"
    assert result["dragProgram"] is None
    assert result["dragMine"] == {"id": "mine", "handle": "br"}   # your own lines move
    assert result["programMenu"] == {"unlock": "none", "del": "none", "rename": True}
    assert result["zoneThere"] is True
    assert result["candleMenu"] is False
    assert result["sent"] == []
    assert result["panelOpen"] is False
    assert result["status"] == "needs the edit key"
    assert result["mineGone"] is True


def test_a_refusal_says_why_in_the_status_bar():
    result = _edits("""
init({drawings: [box({key: 'z'})]});
ev('handleMsg')({type: 'update_drawing', drawing: {id: 'zone', price1: 90}});
ev('handleMsg')({type: 'edit_refused', id: 'zone', message: 'too tall'});
out.status = document.getElementById('sbmsg').textContent;
out.price1 = ev('drawings.zone.price1');
""")
    assert result["status"] == "Refused: too tall"
    assert result["price1"] == 90


def test_the_page_gives_its_key_when_it_connects():
    result = _edits("""
out.urls = ctx.__wsUrls.slice();
""", extra_globals=_EMBED.replace("title=BTC%205m'", "title=BTC%205m&key=s%203cret'"))
    assert result["urls"][-1] == "ws://vps.example:9100/ws?view=v2&key=s+3cret"


def test_the_shell_passes_its_key_to_every_frame():
    keyed = _run(PAGE_HTML, _SETTLE + "out.src = iframes.map(f => f.src);",
                 extra_globals=_LAYOUT + "ctx.location.search = '?key=s3cret';\n")
    plain = _run(PAGE_HTML, _SETTLE + "out.src = iframes.map(f => f.src);",
                 extra_globals=_LAYOUT)
    assert all(src.endswith("&key=s3cret") for src in keyed["src"]) and len(keyed["src"]) == 3
    assert not any("key=" in src for src in plain["src"])


def test_the_programs_buttons_ask_first_and_only_an_editor_has_them():
    """``chart.add_button`` (v1.3.0): «Re-run with edits» is one."""
    result = _edits("""
const question = 'Re-run with the saved edits? The session stops and starts again.';
init({buttons: [{label: 'Re-run with edits', confirm: question}, {label: 'Plain', confirm: null}]});
const bar = document.getElementById('prog-btns');
out.labels = bar.children.map(b => b.textContent);
ctx.__confirmAnswer = false;
bar.children[0].onclick();
out.afterNo = ctx.__sent.filter(m => m.type === 'button');
ctx.__confirmAnswer = true;
bar.children[0].onclick();
bar.children[1].onclick();
out.sent = ctx.__sent.filter(m => m.type === 'button');
out.confirms = ctx.__confirms.slice();
ev('handleMsg')({type: 'access', edit: false});
out.viewer = bar.children.length;
ev('handleMsg')({type: 'buttons', buttons: [{label: 'Another'}]});
out.viewerLater = bar.children.length;
""")
    assert result["topLevelError"] is None
    assert result["labels"] == ["Re-run with edits", "Plain"]
    assert result["afterNo"] == []
    assert result["sent"] == [{"type": "button", "label": "Re-run with edits"},
                              {"type": "button", "label": "Plain"}]
    question = "Re-run with the saved edits? The session stops and starts again."
    assert result["confirms"] == [question, question]
    assert result["viewer"] == 0 and result["viewerLater"] == 0


# A box reaching into the future (v1.3.0, found in the user's check of Part 3): the
# library's coordinateToTime answers only where it has a candle, so a drag that read
# a time for the box's far edge gave up, and the box could not be resized at all.
_ONLY_ON_CANDLES = """
ev('mainChart').timeScale().coordinateToTime = x =>        // as lightweight-charts does
  (x >= 0 && x <= 90 ? 1000 + Math.round(x / 10) * 300 : null);
"""


def test_a_box_reaching_past_the_last_candle_can_be_resized():
    result = _edits("""
init({drawings: [box({editable: ['price'], time2: 1000 + 12 * 300}),          // to x 120
                 box({id: 'free', time1: 1600, time2: 4600, price1: 99, price2: 97})]});
""" + _ONLY_ON_CANDLES + """
press(70, 100); dragTo(70, 80); release();       // the price-only box's top edge, up 2
const top = lastSent('drawing_updated').drawing;
out.priceOnly = [top.time1, top.time2, top.price1, top.price2];

press(120, 20); dragTo(140, 20); release();      // the other box's right edge, further out
const right = lastSent('drawing_updated').drawing;
out.further = [right.time1, right.time2, right.price1, right.price2];
""")
    assert result["topLevelError"] is None
    assert result["priceOnly"] == [1600, 4600, 92, 80]      # its edges past the candles kept
    assert result["further"] == [1600, 5200, 99, 97]        # 3700 + 50 px at 30 s a pixel


def test_a_corner_drag_keeps_the_edges_it_does_not_move():
    result = _edits("""
init({drawings: [box({time1: 1650, time2: 2750, price1: 90.25, price2: 80.125})]});
""" + _ONLY_ON_CANDLES + """
press(60, 98); dragTo(70, 90); release();        // the top-right corner
const d = lastSent('drawing_updated').drawing;
out.after = [d.time1, d.time2, d.price1, d.price2];
""")
    after = result["after"]
    assert (after[0], after[3]) == (1650, 80.125)           # left and bottom exactly as they were
    assert after[1] == 3100 and after[2] == 91


def test_a_box_edge_can_be_grabbed_away_from_its_handles():
    """A zone reaching into the future has its middle handles off the screen: its
    edges answer anywhere along them (v1.3.0, the user's check of Part 3)."""
    result = _edits("""
init({drawings: [box({editable: ['price']})]});      // x 20 to 60, y 100 to 200
out.alongTop  = ev('hitTest(30, 101)');              // between the handles at 20 and 40
out.alongLeft = ev('hitTest(20, 130)');              // a time edge, and this box is price only
press(30, 101); dragTo(30, 80); release();
const d = lastSent('drawing_updated').drawing;
out.after = [d.time1, d.time2, d.price1, d.price2];
""")
    assert result["alongTop"] == {"id": "zone", "handle": "tc"}
    assert result["alongLeft"] is None
    assert result["after"] == [1600, 2800, 92, 80]


def test_a_view_address_without_its_view_opens_the_page():
    """A ChartPage's frame is ``/view?view=<id>``.  Typed without the view — the
    user's check of Part 4: ``/view?key=…`` stayed blank — it opens the page, with
    the key; a frame, and a chart served on its own, stay where they are."""
    go = ("ctx.location.pathname = '/view';\n"
          "ctx.location.replace = u => { ctx.__replaced = u; };\n")
    read = "out.to = ctx.__replaced === undefined ? null : ctx.__replaced;"
    keyed = _run(CHART_HTML, read, extra_globals=go + "ctx.location.search = '?key=s 3';\n")
    bare = _run(CHART_HTML, read, extra_globals=go)
    framed = _run(CHART_HTML, read,
                  extra_globals=go + "ctx.location.search = '?view=v1&key=k';\n")
    alone = _run(CHART_HTML, read, extra_globals=go.replace("'/view'", "'/'")
                 + "ctx.location.search = '?key=k';\n")
    assert keyed["to"] == "/?key=s%203"
    assert bare["to"] == "/"
    assert framed["to"] is None and alone["to"] is None


# ---------------------------------------------------------------------------
# v1.3.0 Part 4b — go to a date and time, the brand, the countdown
# ---------------------------------------------------------------------------

#: 200 five-minute candles from T0; `chart` is the main chart's stub.
_TOOLS_INIT = """
const T0 = 1793000100;
const bars = [];
for (let i = 0; i < 200; i++) {
  bars.push({time: T0 + i * 300, open: 1, high: 2, low: 0.5, close: 1.5 + (i % 2) * 0.1,
             volume: 1});
}
ev('handleMsg')({type: 'init', title: 'BTC', bars, indicators: [], drawings: [],
                 timeframes: ['5m'], sourceTimeframe: '5m', displayTimeframe: '5m'});
const chart = mainChartStub();
let cross = null;
chart.setCrosshairPosition = (price, time) => { cross = [price, time]; };
const status = () => document.getElementById('sbmsg').textContent;
"""


def _utc_minute(sec: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%d %H:%M")


def test_go_to_centres_the_candle_that_holds_the_time_at_the_zoom_the_chart_has():
    result = _run(CHART_HTML, _TOOLS_INIT + """
chart._state.logical = {from: 10, to: 70};             // a view 60 candles wide
ctx.__toParent.length = 0;
ev('goToTime')(T0 + 120 * 300 + 170, {announce: true});  // 2 min 50 s into candle 120
out.range = chart._state.logical;
out.cross = cross;
out.told = ctx.__toParent.filter(m => m.t === 'navigate');
out.status = status();
""", extra_globals=_EMBED_SYNC)
    t0 = 1793000100
    assert result["topLevelError"] is None
    assert result["range"] == {"from": 90, "to": 150}          # candle 120 in the middle
    assert result["cross"] == [1.5, t0 + 120 * 300]           # the crosshair on it
    assert result["told"] == [{"view": "v2", "t": "navigate", "time": t0 + 120 * 300 + 170,
                               "keep": True}]
    assert result["status"] == ""


def test_go_to_before_the_first_after_the_last_and_past_the_replay():
    result = _run(CHART_HTML, _TOOLS_INIT + """
ev('goToTime')(T0 - 86400);
out.before = [chart._state.logical, status()];
ev('goToTime')(T0 + 400 * 300);
out.after = [chart._state.logical, status()];
ev('replay').active = true;
ev('replay').shown = bars.slice(0, 50);
ev('goToTime')(T0 + 80 * 300);
out.replay = [chart._state.logical, status()];
""")
    t0 = 1793000100
    before, after, replay = result["before"], result["after"], result["replay"]
    assert before == [{"from": -50, "to": 50},
                      f"{_utc_minute(t0 - 86400)} is before the first candle on this chart "
                      f"({_utc_minute(t0)})"]
    assert after == [{"from": 149, "to": 249},
                     f"{_utc_minute(t0 + 400 * 300)} is after the last candle on this chart "
                     f"({_utc_minute(t0 + 199 * 300)})"]
    assert replay == [{"from": -1, "to": 99},
                      f"the replay has not reached {_utc_minute(t0 + 80 * 300)}"]


def test_a_go_to_relayed_by_the_shell_keeps_this_charts_zoom_and_is_not_sent_back():
    result = _run(CHART_HTML, _TOOLS_INIT + """
chart._state.logical = {from: 0, to: 20};
ctx.__toParent.length = 0;
(docListeners.message || []).forEach(fn => fn({source: ctx.window.parent,
  data: {t: 'navigate', time: T0 + 100 * 300, keep: true}}));
out.range = chart._state.logical;
out.sentBack = ctx.__toParent.filter(m => m.t === 'navigate');
""", extra_globals=_EMBED_SYNC)
    assert result["range"] == {"from": 90, "to": 110}
    assert result["sentBack"] == []


def test_the_shell_relays_a_go_to_with_keep():
    result = _run(PAGE_HTML, _SETTLE + """
clearAll();
fromFrame('v1', {t: 'navigate', time: 1700001234, keep: true});
out.v2 = win('v2')._posted.slice();
""", extra_globals=_LAYOUT)
    assert result["v2"] == [{"t": "navigate", "time": 1700001234, "keep": True}]


def test_alt_g_opens_go_to_at_the_middle_of_the_view_and_enter_goes():
    result = _run(CHART_HTML, _TOOLS_INIT + """
chart._state.logical = {from: 40, to: 60};
const box = document.getElementById('goto-box');
const input = document.getElementById('goto-at');
fire('keydown', document.body, {altKey: true, code: 'KeyG', key: 'g', preventDefault() {}});
out.open = box.classList.contains('open');
out.value = input.value;
input.value = ev('gotoValue')(T0 + 30 * 300 + 60);
ev('onGotoKey')({key: 'Enter', preventDefault() {}});
out.afterEnter = [box.classList.contains('open'), chart._state.logical];
fire('keydown', document.body, {altKey: true, code: 'KeyG', key: 'g', preventDefault() {}});
ev('onGotoKey')({key: 'Escape', preventDefault() {}});
out.afterEscape = box.classList.contains('open');
input.value = 'not a time';
ev('gotoSubmit')();
out.bad = status();
out.parsed = [ev('gotoParse')('2026-10-26T18:00'), ev('gotoParse')('')];
""")
    t0 = 1793000100
    assert result["open"] is True
    assert result["value"] == _utc_minute(t0 + 50 * 300).replace(" ", "T")
    assert result["afterEnter"] == [False, {"from": 20, "to": 40}]   # candle 30, 20 wide
    assert result["afterEscape"] is False
    assert result["bad"] == "Go to: that is not a date and a time"
    assert result["parsed"] == [1793037600, None]


def test_the_countdown_reads_minutes_hours_and_days():
    result = _run(CHART_HTML, """
const f = ev('countdownText');
out.texts = [f(228000), f(9011000), f(((2 * 24 + 4) * 3600 + 20 * 60 + 11) * 1000),
             f(0), f(-5000), f(59999)];
""")
    assert result["texts"] == ["3:48", "2:30:11", "2d 04:20:11", "0:00", "0:00", "0:59"]


_COUNTDOWN_STAGE = """
const last = bars[bars.length - 1];
const closeMs = (last.time + 300) * 1000;
const clockAt = left => ev('handleMsg')({type: 'clock', now: closeMs - left});
ev('mainChart').priceScale = () => ({width: () => 60});
ev('mainSeries').priceToCoordinate = () => 120;
ev('panes').main.paneWrap.getBoundingClientRect =
  () => ({left: 0, top: 40, right: 800, bottom: 440, width: 800, height: 400});
const tag = document.getElementById('cd-tag');
const look = () => { ev('updateCountdown')();
  return tag.style.display === 'block' ? [tag.textContent, tag.style.left, tag.style.top,
                                           tag.style.width, tag.style.background] : null; };
"""


def test_the_countdown_shows_under_the_last_price_once_the_feeds_clock_is_known():
    result = _run(CHART_HTML, _TOOLS_INIT + _COUNTDOWN_STAGE + """
out.noClock = look();
clockAt(228500);                                  // 3:48 left, with half a second to spare
out.shown = look();
clockAt(-30000);                                  // closed 30 s ago, no new candle yet
out.justClosed = look();
clockAt(-90000);                                  // closed a minute and a half ago: shut
out.shut = look();
clockAt(228500);
ev('onCountdownToggle')(false);
out.off = [look(), ctx.__store['atk.chart.countdown.v1']];
ev('onCountdownToggle')(true);
ev('replay').active = true;
out.replay = look();
""", extra_globals=_STORAGE + _EMBED_SYNC)
    assert result["topLevelError"] is None
    assert result["noClock"] is None
    # 1.6 is the last close, over its open: the up colour; 12px font → 17px tall
    assert result["shown"] == ["3:48", "740px", "168.5px", "60px", "#3fb950"]
    assert result["justClosed"][0] == "0:00"
    assert result["shut"] is None
    assert result["off"] == [None, "0"]
    assert result["replay"] is None


def test_the_countdown_switch_is_kept_and_travels_with_the_colours():
    result = _run(CHART_HTML, _TOOLS_INIT + """
out.atStart = [ev('countdownOn'), document.getElementById('stog-countdown').checked];
ctx.__store['atk.chart.countdown.v1'] = '1';      // another chart of the page switched it on
(docListeners.message || []).forEach(fn => fn({source: ctx.window.parent,
  data: {t: 'style'}}));
out.relayed = ev('countdownOn');
""", extra_globals=_STORAGE + _EMBED_SYNC + "ctx.__store['atk.chart.countdown.v1'] = '0';\n")
    assert result["atStart"] == [False, False]
    assert result["relayed"] is True


def test_a_picture_never_shows_the_countdown():
    result = _run(CHART_HTML, _TOOLS_INIT + """
ev('handleMsg')({type: 'clock', now: (bars[199].time + 100) * 1000});
out.now = ev('countdownNow')();
""", extra_globals="ctx.location.search = '?snapshot=1&from=1&to=2&tz=UTC';\n")
    assert result["now"] is None


def test_the_brand_opens_the_repository_in_a_new_tab_on_both_pages():
    from html.parser import HTMLParser

    class Find(HTMLParser):
        def __init__(self):
            super().__init__()
            self.logo = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get("id") == "logo":
                self.logo = (tag, attrs)

    for page in (CHART_HTML, PAGE_HTML):
        finder = Find()
        finder.feed(page.read_text(encoding="utf-8"))
        tag, attrs = finder.logo
        assert tag == "a"
        assert attrs["href"] == "https://github.com/AmirMohammadBazdar/AlgoTradeKit"
        assert attrs["target"] == "_blank" and "noopener" in attrs["rel"]


# ---------------------------------------------------------------------------
# v1.3.0 Part 4c — time zones, the countdown's ink, the replay, running ends,
# room after the last candle, the fib, the menu on the viewer's own drawings
# ---------------------------------------------------------------------------

#: 2026-10-30 22:45 as MetaTrader stamps it (EET): 20:45 UTC, 00:15 in Tehran.
_STAMP = 1_793_400_300


def test_the_programs_zones_label_the_times_and_only_then_are_formatters_applied():
    result = _run(CHART_HTML, f"""
const init = extra => ev('handleMsg')(Object.assign({{type: 'init', title: 'XAU',
  bars: [{{time: {_STAMP}, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1}}],
  indicators: [], drawings: [], timeframes: []}}, extra));
init({{}});
out.utc = [ev('zonesActive')(), ev('zoneTickLabel')({_STAMP}, 3)];
const applied = () => ctx.__applied.flat()
  .filter(o => o.timeScale && o.timeScale.tickMarkFormatter).length;
out.formattersAtUtc = applied();
init({{timezone: 'Asia/Tehran', sourceTimezone: 'Europe/Athens'}});
out.zoned = [ev('zones'), ev('zoneTickLabel')({_STAMP}, 3), ev('zoneTimeLabel')({_STAMP}),
             ev('gotoValue')({_STAMP}), ev('gotoParse')('2026-10-31T00:15')];
out.formattersZoned = applied() > 0;
out.note = document.getElementById('sz-source-note').textContent;
ev('streamBar')({{time: {_STAMP}, open: 1, high: 2, low: 0.5, close: 1.6, volume: 2}});
out.updated = document.getElementById('lupd').textContent;
""", extra_globals=_RECORD_OPTIONS)
    assert result["topLevelError"] is None
    assert result["utc"] == [False, "22:45"]
    assert result["formattersAtUtc"] == 0
    zones, tick, cross, field, back = result["zoned"]
    assert zones == {"source": "Europe/Athens", "display": "Asia/Tehran"}
    assert (tick, cross, field, back) == ("00:15", "31 Oct '26 00:15", "2026-10-31T00:15", _STAMP)
    assert result["formattersZoned"] is True
    assert result["note"].startswith("Set by the program (Europe/Athens).")
    assert re.fullmatch(r"⟳ \d\d:\d\d:\d\d", result["updated"])   # 24 h, the zone shown


def test_a_viewers_zones_are_kept_and_travel_to_the_pages_other_charts():
    result = _run(CHART_HTML, f"""
ev('handleMsg')({{type: 'init', title: 'XAU', bars: [{{time: {_STAMP}, open: 1, high: 2,
  low: 0.5, close: 1.5, volume: 1}}], indicators: [], drawings: [], timeframes: [],
  sourceTimezone: 'Europe/Athens'}});
document.getElementById('sz-source').value = 'Europe/Athens';
document.getElementById('sz-display').value = 'Asia/Tehran';
ctx.__toParent.length = 0;
ev('onZoneChange')();
out.stored = JSON.parse(ctx.__store['atk.chart.zones.v1']);
out.relayed = ctx.__toParent.filter(m => m.t === 'style').length;
out.clock = (ev('replay').active = true, ev('replay').cursor = {_STAMP}, ev('updateReplayUI')(),
             document.getElementById('rp-clock').textContent);
ctx.__store['atk.chart.zones.v1'] = JSON.stringify({{display: 'UTC'}});
(docListeners.message || []).forEach(fn => fn({{source: ctx.window.parent, data: {{t: 'style'}}}}));
out.afterRelay = ev('zones');
""", extra_globals=_STORAGE + _EMBED_SYNC)
    assert result["topLevelError"] is None
    assert result["stored"] == {"display": "Asia/Tehran"}     # the source was the program's
    assert result["relayed"] == 1
    assert result["clock"] == "2026-10-31 00:15 Asia/Tehran"
    assert result["afterRelay"] == {"source": "Europe/Athens", "display": "UTC"}


def test_a_picture_reads_its_zones_from_its_address():
    result = _run(CHART_HTML, f"""
out.label = ev('snapParts')({_STAMP});
""", extra_globals="ctx.location.search = '?snapshot=1&from=1&to=2&tz=Asia%2FTehran"
                   "&stz=Europe%2FAthens';\n")
    assert (result["label"]["hour"], result["label"]["minute"], result["label"]["day"]) == (
        "00", "15", "31")


def test_the_countdowns_ink_is_the_higher_contrast():
    result = _run(CHART_HTML, """
const ink = ev('tagInk');
out.inks = ['#cca300', '#ffff00', '#d4a017', '#3fb950', '#1f6feb', '#f85149', '#0d1117']
  .map(c => [c, ink(c)]);
""")
    assert dict(result["inks"]) == {"#cca300": "#000000", "#ffff00": "#000000",
                                    "#d4a017": "#000000", "#3fb950": "#000000",
                                    "#1f6feb": "#ffffff", "#f85149": "#000000",
                                    "#0d1117": "#ffffff"}


def test_the_chart_keeps_room_after_its_last_candle():
    # 10 empty candles from v1.4.0 (the user, 2026-12-10: «you shgould open the chgart
    # with 10 candle space by default in everywhare»); 8 before
    result = _run(CHART_HTML, "out.room = [ev('tOpts')().timeScale.rightOffset];")
    assert result["room"] == [10]


def test_in_a_replay_your_drawings_stay_and_an_open_trade_shows_its_planned_rr():
    result = _edits("""
init({drawings: [box({id: 'mine', time1: 3100, time2: 3700, source: 'user'}),
                 {type: 'position_box', id: 'trade', open_time: 1300, close_time: 3400,
                  entry_price: 90, stop_loss: 89, label: '✓ TP  +2.00R',
                  planned_label: 'L  1:2.0R'}]});
ev('replay').active = true; ev('replay').cursor = 2200;
ev('replay').shown = ctx.__bars.slice(0, 5);
const vis = Object.fromEntries(ev('replayVisibleDrawings')().map(d => [d.id, d]));
out.mine = [vis.mine.time1, vis.mine.time2];
out.trade = [vis.trade.close_time, vis.trade.label];
""")
    assert result["mine"] == [3100, 3700]                    # past the cursor, whole
    assert result["trade"] == [2200, "L  1:2.0R"]            # cut, its plan, not its result


def test_a_running_drawing_ends_five_candles_past_the_last_and_keeps_running():
    result = _edits("""
init({drawings: [box({editable: ['price'], time2: null})]});
out.drawnTo = ev('liveEnded')(ev('drawings').zone).time2;   // 3700 + 5 × 300
press(70, 100); dragTo(70, 80); release();                   // its top edge, up 2
const d = ev('drawings').zone;
out.after = [d.time2, d.price1];
out.trade = ev('liveEnded')({type: 'position_box', open_time: 3000, close_time: null}).close_time;
""")
    assert result["drawnTo"] == 5200
    assert result["after"] == [None, 92]                     # still running, moved
    assert result["trade"] == 5200


def test_a_running_box_stays_running_unless_its_end_is_dragged_and_is_never_trimmed():
    result = _edits("""
init({drawings: [box({id: 'run', time2: null, source: 'user'})]});
press(40, 100); dragTo(40, 80); release();                   // its top edge: a price
out.top = [ev('drawings').run.time2, ev('drawings').run.price1];
press(40, 150); dragTo(30, 150); release();                  // inside: moved, still running
out.moved = [ev('drawings').run.time1, ev('drawings').run.time2];
out.kept = ev('drawingEndTime')(ev('drawings').run);
press(140, 150); dragTo(80, 150); release();                 // its right edge (x 140): fixed
out.ended = ev('drawings').run.time2;
""")
    assert result["topLevelError"] is None
    assert result["top"] == [None, 92]
    assert result["moved"] == [1300, None]                   # 10 px left = 300 s earlier
    assert result["kept"] is None
    assert result["ended"] == 3400                           # x 80


def test_a_fib_resizes_from_its_other_corners_and_takes_its_own_levels():
    result = _edits("""
init({drawings: [{type: 'fib', id: 'f', time1: 1600, price1: 90, time2: 2800, price2: 80,
                  color: '#9c27b0', levels: [0, 0.5, 1], source: 'user', locked: false}]});
out.corner = ev('hitTest(60, 100)');                 // (time2, price1): the 3rd corner
press(60, 100); dragTo(70, 90); release();
const f = ev('drawings').f;
out.afterCorner = [f.time2, f.price1, f.time1, f.price2];
ctx.prompt = () => '0, 50, 100, 200';
rightClick('draw-cv', 45, 150);
out.levelsShown = shown('ctx-levels-row');
ev('ctxFibLevels')();
out.levels = ev('drawings').f.levels;
out.sent = lastSent('drawing_updated').drawing.levels;
ev('onFibLevelsChange')('0, 61.8, 100');
out.defaults = [ev('fibLevels'), ctx.__store['atk.chart.fib.v1']];
out.parsed = [ev('parseFibLevels')('0 50 100 200'), ev('parseFibLevels')('a, 50')];
""", extra_globals=_STORAGE)
    assert result["corner"] == {"id": "f", "handle": "c3"}
    assert result["afterCorner"] == [3100, 91, 1600, 80]     # 10 px up = 1.0
    assert result["levelsShown"] == ""
    assert result["levels"] == [0, 0.5, 1, 2] and result["sent"] == [0, 0.5, 1, 2]
    assert result["defaults"] == [[0, 0.618, 1], "0, 61.8, 100"]
    assert result["parsed"] == [[0, 0.5, 1, 2], None]


def test_the_programs_items_show_on_your_drawings_only_and_send_the_drawing():
    result = _edits("""
init({drawingActions: ['Make it a buy POI', 'Make it a sell POI'],
      drawings: [box({id: 'mine', source: 'user'}),
                 box({id: 'theirs', time1: 2500, time2: 3700, price1: 70, price2: 60})]});
const rows = () => document.getElementById('ctx-dactions').children
  .filter(c => c.className === 'mi').map(c => c.textContent);
rightClick('draw-cv', 40, 150);                       // mine
out.mine = rows();
document.getElementById('ctx-dactions').children.filter(c => c.className === 'mi')[0].onclick();
const sent = lastSent('drawing_action');
out.sent = [sent.label, sent.drawing.id];
rightClick('draw-cv', 70, 350);                       // theirs (x 50–90, y 300–400)
out.theirs = rows();
ev('canEdit = false');
rightClick('draw-cv', 40, 150);
out.viewer = rows();
""")
    assert result["mine"] == ["Make it a buy POI", "Make it a sell POI"]
    assert result["sent"] == ["Make it a buy POI", "mine"]
    assert result["theirs"] == []
    assert result["viewer"] == []


def test_the_pages_replay_clock_reads_the_zones_of_the_chart_in_use():
    result = _run(PAGE_HTML, _SETTLE + f"""
ev('replayToggle()');
['v1', 'v2', 'v3'].forEach(id => fromFrame(id, {{t: 'replay-info', first: {_STAMP - 3600},
                                                 last: {_STAMP + 3600}, step: 300, tf: 300}}));
fromFrame('v1', {{t: 'replay-pick', time: {_STAMP}}});
out.utc = document.getElementById('rp-clock').textContent;
fromFrame('v2', {{t: 'zones', source: 'Europe/Athens', display: 'Asia/Tehran'}});
fromFrame('v1', {{t: 'zones', source: 'UTC', display: 'UTC'}});
fromFrame('v1', {{t: 'focus'}});
out.v1 = document.getElementById('rp-clock').textContent;
fromFrame('v2', {{t: 'focus'}});
out.v2 = document.getElementById('rp-clock').textContent;
""", extra_globals=_LAYOUT)
    assert result["topLevelError"] is None
    assert result["utc"] == "2026-10-30 22:45 UTC"
    assert result["v1"] == "2026-10-30 22:45 UTC"
    assert result["v2"] == "2026-10-31 00:15 Asia/Tehran"


# ---------------------------------------------------------------------------
# v1.3.0 Part 4d — the zone lists: the offset first, then the city, by offset
# ---------------------------------------------------------------------------

def test_the_zone_lists_show_the_offset_first_and_go_by_it():
    result = _run(CHART_HTML, f"""
ev('handleMsg')({{type: 'init', title: 'XAU', bars: [{{time: {_STAMP}, open: 1, high: 2,
  low: 0.5, close: 1.5, volume: 1}}], indicators: [], drawings: [], timeframes: [],
  sourceTimezone: 'Europe/Athens'}});
const list = ev('zoneChoices')({_STAMP} * 1000);              // 2026-10-30
const label = z => (list.find(c => c.zone === z) || {{}}).label;
out.labels = ['UTC', 'Asia/Tehran', 'Europe/Athens', 'America/St_Johns', 'Asia/Kathmandu',
              'America/Argentina/Buenos_Aires', 'Asia/Dubai', 'Europe/Kyiv'].map(label);
out.oldNames = list.filter(c => /Kiev|Calcutta|Katmandu|Saigon/.test(c.label + c.zone)).length;
out.bratislava = label('Europe/Bratislava');          // its own city, though Prague's rules
out.inOrder = list.every((c, i) => i === 0 || list[i - 1].offset < c.offset
  || (list[i - 1].offset === c.offset && list[i - 1].city.localeCompare(c.city) <= 0));
out.ends = [list[0].label.slice(0, 3), list[list.length - 1].label.slice(0, 6)];
out.beforeSettings = document.getElementById('sz-source').children.length;   // not yet
ev('toggleSettings')();
const options = document.getElementById('sz-source').children;
const tehran = options.find(o => o.value === 'Asia/Tehran');
out.option = [options.length === list.length, tehran.textContent.slice(7), tehran.title,
              document.getElementById('sz-source').value];
""")
    assert result["topLevelError"] is None
    assert result["labels"] == ["+00:00 UTC", "+03:30 Tehran", "+02:00 Athens",
                                "-02:30 St Johns", "+05:45 Kathmandu", "-03:00 Buenos Aires",
                                "+04:00 Dubai", "+02:00 Kyiv"]
    assert result["oldNames"] == 0                       # ICU's old names, shown as today's
    assert result["bratislava"] == "+01:00 Bratislava"
    assert result["inOrder"] is True
    assert result["ends"] == ["-11", "+14:00"]
    assert result["beforeSettings"] == 0                 # filled when Settings first opens
    assert result["option"] == [True, "Tehran", "Asia/Tehran", "Europe/Athens"]


# ---------------------------------------------------------------------------
# index.html / page.html — copy and paste a drawing (v1.3.0, Part 4f)
# ---------------------------------------------------------------------------
# Ctrl+C and Ctrl+V reach a page as copy and paste events whose clipboardData
# carries text both ways; a page served over plain http has no clipboard API.
# `clip.text` stands for the PC's clipboard. The example: XAUUSD 5m on 2026-11-10,
# candle i at x = 10 i, price p at y = (4060 - p) * 10.

_CLIP = """
const clip = {text: ''};
const clipEvent = (type, target) => {
  const e = {prevented: false};
  fire(type, target || document.body, {
    clipboardData: {setData: (t, v) => { if (t === 'text/plain') clip.text = v; },
                    getData: t => (t === 'text/plain' ? clip.text : '')},
    preventDefault: () => { e.prevented = true; },
  });
  return e;
};
const copyKey = target => clipEvent('copy', target);
const pasteKey = target => clipEvent('paste', target);
const mine = () => Object.values(ev('drawings')).filter(d => d.source === 'user');
const status = () => document.getElementById('sbmsg').textContent;
const T0 = Date.UTC(2026, 10, 10, 6, 0) / 1000;                  // 06:00
const at = (h, m) => T0 + ((h - 6) * 60 + m) * 60;
const xOf = (h, m) => (at(h, m) - T0) / 30;
const yOf = p => (4060 - p) * 10;
const xau = [];
for (let i = 0; i < 84; i++) xau.push({time: T0 + i * 300, open: 4025, high: 4030, low: 4020,
                                       close: 4026, volume: 1});
const stage = (drawings, extra = {}) => {
  init(Object.assign({bars: xau, drawings}, extra));
  const chart = mainChartStub();
  chart._state.barTimes = xau.map(b => b.time);
  const scale = chart.timeScale();
  scale.coordinateToTime = x => {
    const i = Math.round(x / 10);
    return i >= 0 && i < xau.length ? xau[i].time : null;
  };
  scale.coordinateToLogical = x => x / 10;
  const series = ev('mainSeries');
  series.priceToCoordinate = p => (4060 - p) * 10;
  series.coordinateToPrice = y => 4060 - y / 10;
};
// The program's sell POI from 08:00 to 09:00, 4,010.20–4,015.80: locked, keyed
const poi = (extra = {}) => Object.assign({type: 'box', id: 'poi', time1: at(8, 0),
  price1: 4015.80, time2: at(9, 0), price2: 4010.20, color: '#f85149', borderColor: '#f85149',
  opacity: 0.2, label: 'Sell POI', title: 'Sell POI 4010.2–4015.8', key: 'poi:sell:1',
  locked: true, editable: ['price'], deletable: false, source: 'server'}, extra);
const r2 = v => Math.round(v * 100) / 100;
"""


def _clip(body: str, extra_globals: str = "") -> dict:
    return _edits(_CLIP + body, extra_globals=_STORAGE + extra_globals)


def test_ctrl_c_copies_the_selected_drawing_and_ctrl_v_pastes_it_where_it_was():
    result = _clip("""
stage([poi()]);
out.nothingSelected = copyKey().prevented;
press(xOf(8, 30), yOf(4013));                    // inside the POI: locked, but selected
out.selected = ev('selectedId');
out.copied = copyKey().prevented;
out.text = JSON.parse(clip.text);
out.stored = ctx.__store['atk.chart.clipboard.v1'] === clip.text;
out.copyStatus = status();
const p = pasteKey();
out.pasted = p.prevented;
const copy = mine()[0];
out.copy = copy;
out.copySelected = ev('selectedId') === copy.id;
out.told = lastSent('drawing_updated').drawing.id === copy.id;
out.pasteStatus = status();
ev("setTool('fib')"); ev("draftState = {tool: 'fib', time1: 1794294000, price1: 4040}");
pasteKey();                                      // a half-made Fib goes first
out.tool = [ev('activeTool'), ev('draftState')];
out.copies = mine().map(d => d.id);
out.original = ['key', 'title', 'locked', 'source'].map(k => ev('drawings').poi[k]);
""")
    assert result["topLevelError"] is None
    assert result["nothingSelected"] is False            # the browser's own copy
    assert result["selected"] == "poi"
    assert result["copied"] is True
    assert result["text"] == {"atk": "drawing", "v": 1, "drawing": {
        "type": "box", "time1": 1794297600, "price1": 4015.8, "time2": 1794301200,
        "price2": 4010.2, "color": "#f85149", "opacity": 0.2, "borderColor": "#f85149",
        "label": "Sell POI"}}                            # 08:00–09:00: its look, not its key
    assert result["stored"] is True
    assert result["copyStatus"] == ("Copied: box — Ctrl+V pastes it; right-click the chart → "
                                    "Paste here")
    assert result["pasted"] is True
    copy = result["copy"]
    assert re.fullmatch(r"box_\d+", copy["id"])
    assert {k: copy[k] for k in ("time1", "price1", "time2", "price2", "locked", "source")} == {
        "time1": 1794297600, "price1": 4015.8, "time2": 1794301200, "price2": 4010.2,
        "locked": False, "source": "user"}               # where it was, yours
    assert not {"key", "title", "editable", "deletable"} & set(copy)
    assert result["copySelected"] is True and result["told"] is True
    assert result["pasteStatus"] == "Pasted: box"
    assert result["tool"] == ["cursor", None]
    assert len(set(result["copies"])) == 2               # each paste a new copy
    assert result["original"] == ["poi:sell:1", "Sell POI 4010.2–4015.8", True, "server"]


def test_paste_here_puts_each_kind_at_the_click_and_keeps_its_size():
    """Q4f.1 (c): a right-click at 11:27 and 4,031.00 → «📋 Paste here»."""
    result = _clip("""
stage([poi(),
  {type: 'fib', id: 'fib', time1: at(6, 0), price1: 4050, time2: at(7, 30), price2: 4000,
   color: '#9c27b0', levels: [0, 0.382, 0.618, 1], source: 'user', locked: false},
  {type: 'hline', id: 'level', price: 4045, color: '#ef5350', lineWidth: 1, lineStyle: 2,
   label: 'H', source: 'user', locked: false},
  {type: 'text', id: 'note', time: at(7, 0), price: 4055, text: 'look', color: '#e6edf3',
   fontSize: 12, source: 'user', locked: false},
  {type: 'position_box', id: 'plan', open_time: at(9, 30), close_time: at(10, 30),
   entry_price: 4040, stop_loss: 4035, visual_tp: 4050, profit_color: '#3fb950',
   loss_color: '#f85149', opacity: 0.15, direction: 'long', label: 'L  1:2.0R',
   source: 'user', locked: false},
  {type: 'trendline', id: 'order', time1: at(10, 0), price1: 4045, time2: null, price2: 4035,
   color: '#2196f3', lineWidth: 1, label: 'SL', source: 'server', locked: true}]);
const pasteHere = id => {
  ev('copyDrawing')(id);
  rightClick('panes', xOf(11, 27), yOf(4031));
  const items = document.getElementById('candle-menu').children;
  out.item = items[0].textContent;
  items[0].onclick();
  const d = ev('drawings')[ev('selectedId')];
  ev(`delete drawings[${JSON.stringify(d.id)}]`);        // out of the next click's way
  return d;
};
const zone = pasteHere('poi');
out.box = [zone.time1 - at(11, 25), zone.time2 - at(12, 25), r2(zone.price1), r2(zone.price2)];
const fib = pasteHere('fib');
out.fib = [fib.time1 - at(11, 25), fib.time2 - at(12, 55), r2(fib.price1), r2(fib.price2),
           r2(fib.price1 + (fib.price2 - fib.price1) * 0.618), fib.levels];
out.hline = pasteHere('level').price;
const note = pasteHere('note');
out.text = [note.time - at(11, 25), note.price, note.text];
const plan = pasteHere('plan');
out.plan = [plan.open_time - at(11, 25), plan.close_time - at(12, 25), plan.entry_price,
            plan.stop_loss, plan.visual_tp, plan.label];
const order = pasteHere('order');
out.order = [order.time1 - at(11, 25), order.time2, order.price1, order.price2, order.source];
""")
    assert result["topLevelError"] is None
    assert result["item"] == "📋 Paste here"
    assert result["box"] == [0, 0, 4031.0, 4025.4]          # 11:25–12:25, its top at the click
    assert result["fib"] == [0, 0, 4031.0, 3981.0, 4000.1, [0, 0.382, 0.618, 1]]
    assert result["hline"] == 4031
    assert result["text"] == [0, 4031, "look"]
    assert result["plan"] == [0, 0, 4031, 4026, 4041, "L  1:2.0R"]
    assert result["order"] == [0, None, 4031, 4021, "user"]   # still runs to the live edge


def test_paste_here_needs_no_key_and_sits_above_the_programs_items():
    result = _clip("""
stage([poi({id: 'mine', source: 'user', key: undefined, title: undefined, locked: false})],
      {actions: ['Mark here']});
const items = () => document.getElementById('candle-menu').children
  .map(c => c.tagName === 'HR' ? '—' : c.textContent);
rightClick('panes', xOf(11, 27), yOf(4031));
out.before = items();                                      // nothing copied yet
ev('copyDrawing')('mine');
rightClick('panes', xOf(11, 27), yOf(4031));
out.editor = items();
ev('handleMsg')({type: 'access', edit: false});
const e = rightClick('panes', xOf(11, 27), yOf(4031));
out.viewer = [items(), e.prevented];
document.getElementById('candle-menu').children[0].onclick();
out.pasted = mine().length;
""")
    assert result["topLevelError"] is None
    assert result["before"] == ["Mark here"]
    assert result["editor"] == ["📋 Paste here", "—", "Mark here"]
    assert result["viewer"] == [["📋 Paste here"], True]   # a page without the key pastes too
    assert result["pasted"] == 2


def test_the_menu_copies_any_of_the_six_kinds_and_a_copy_keeps_only_its_look():
    result = _clip("""
document.execCommand = cmd => { if (cmd === 'copy') copyKey(); return true; };
stage([
  {type: 'position_box', id: 'trade', open_time: at(9, 30), close_time: at(10, 30),
   entry_price: 4040, stop_loss: 4035, visual_tp: 4050, profit_top: 4050,
   profit_bottom: 4040, loss_top: 4040, loss_bottom: 4035, profit_color: '#3fb950',
   loss_color: '#f85149', opacity: 0.15, direction: 'long', net_pnl: 12.5,
   close_reason: 'tp', trade_id: 7, rr_ratio: 2, label: '✓ TP  +2.00R', planned_tp: 4050,
   locked: true, source: 'server'},
  {type: 'trendline', id: 'dotted', time1: at(10, 0), price1: 4045, time2: null, price2: 4045,
   color: '#2196f3', lineWidth: 1, dots: true, alpha: 0.45, key: 'order:1', locked: true,
   source: 'server'},
  {type: 'vline', id: 'restart', time: at(7, 0), label: 'RESTART_AT', source: 'server'},
  {type: 'signal', id: 'sig', time: at(8, 0), side: 'buy', price: 4021, source: 'server'}],
  {drawingActions: ['Make it a buy POI', 'Make it a sell POI']});
rightClick('draw-cv', xOf(10, 15), yOf(4047));             // the trade box, inside
out.tradeRow = shown('ctx-copy-row');
ev('ctxCopy')();
out.tradeText = JSON.parse(clip.text).drawing;
pasteKey();
const trade = mine()[0];
out.tradeCopy = [trade.label, trade.net_pnl, trade.trade_id, trade.close_reason,
                 trade.direction, trade.profit_top, trade.loss_bottom];
rightClick('draw-cv', xOf(10, 15), yOf(4047));             // the copy, on top of it
out.programsItems = document.getElementById('ctx-dactions').children
  .filter(c => c.className === 'mi').map(c => c.textContent);
out.badge = document.getElementById('ctx-source-badge').textContent;
ev('ctxCopy')(); ev('ctxTargetId = "dotted"'); ev('ctxCopy')();
out.lineText = JSON.parse(clip.text).drawing;
rightClick('draw-cv', xOf(7, 0), yOf(4040));               // the vertical line
out.vlineRow = shown('ctx-copy-row');
clip.text = 'unchanged';
out.vlineKey = copyKey().prevented;
rightClick('draw-cv', xOf(8, 0), yOf(4021) + 5);          // the signal arrow
out.signalRow = shown('ctx-copy-row');
out.after = clip.text;
""")
    assert result["topLevelError"] is None
    assert result["tradeRow"] == ""
    assert result["tradeText"] == {
        "type": "position_box", "open_time": 1794303000, "close_time": 1794306600,
        "entry_price": 4040, "stop_loss": 4035, "visual_tp": 4050, "profit_color": "#3fb950",
        "loss_color": "#f85149", "opacity": 0.15}         # no result, no trade number
    assert result["tradeCopy"] == ["L  1:2.0R", 0, -1, "", "long", 4050, 4035]
    assert result["programsItems"] == ["Make it a buy POI", "Make it a sell POI"]
    assert result["badge"] == "User"
    assert result["lineText"] == {"type": "trendline", "time1": 1794304800, "price1": 4045,
                                  "time2": None, "price2": 4045, "color": "#2196f3",
                                  "lineWidth": 1}         # running; a program's dots stay its own
    assert result["vlineRow"] == "none" and result["vlineKey"] is False
    assert result["signalRow"] == "none"
    assert result["after"] == "unchanged"


def test_what_is_not_a_drawing_and_text_fields_are_left_to_the_browser():
    result = _clip("""
stage([poi({id: 'mine', source: 'user', locked: false, key: undefined})]);
const tries = {
  words: 'hello',
  json: '{"a": 1}',
  badTime: JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'box', time1: 'x',
    price1: 1, time2: 2, price2: 3}}),
  vline: JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'vline', time: 5}}),
  later: JSON.stringify({atk: 'drawing', v: 2, drawing: {type: 'hline', price: 4031}}),
};
out.refused = Object.fromEntries(Object.entries(tries).map(([k, text]) => {
  clip.text = text;
  return [k, pasteKey().prevented];
}));
clip.text = JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'fib', time1: 10,
  price1: 4050, time2: 20, price2: 4000, levels: [0, 'x'], color: 5, label: 'F'}});
pasteKey();
const fib = mine().find(d => d.type === 'fib');
out.fib = [fib.levels, fib.color, fib.label];             // what is wrong is left out
out.count = mine().length;

press(xOf(8, 30), yOf(4013));                             // select the box
clip.text = 'before';
out.inField = copyKey({tagName: 'INPUT'}).prevented;
ctx.window.getSelection = () => ({isCollapsed: false, toString: () => 'Sell POI'});
out.withText = copyKey().prevented;
ctx.window.getSelection = () => ({isCollapsed: true, toString: () => ''});
out.clip = clip.text;
out.selectedOnly = copyKey().prevented;
out.pasteInField = pasteKey({tagName: 'TEXTAREA'}).prevented;
out.countAfter = mine().length;
""")
    assert result["topLevelError"] is None
    assert result["refused"] == {"words": False, "json": False, "badTime": False,
                                 "vline": False, "later": False}
    assert result["fib"] == [None, None, "F"]
    assert result["count"] == 2
    assert result["inField"] is False and result["withText"] is False
    assert result["clip"] == "before"
    assert result["selectedOnly"] is True
    assert result["pasteInField"] is False
    assert result["countAfter"] == 2


def test_a_click_selects_any_drawing_and_a_click_away_ends_the_selection():
    result = _clip("""
stage([poi()]);
ev('handleMsg')({type: 'access', edit: false});
press(xOf(8, 30), yOf(4013));                             // the program's, on a viewer's page
out.selected = [ev('selectedId'), ev('dragState')];
const away = {button: 0, clientX: xOf(11, 0), clientY: yOf(4031)};
ctx.__fireOn('panes', 'mousedown', Object.assign({}, away, {button: 2}));
out.rightKept = ev('selectedId');
ctx.__fireOn('panes', 'mousedown', away);
out.cleared = ev('selectedId');
clip.text = 'kept';
out.copied = [copyKey().prevented, clip.text];
""")
    assert result["topLevelError"] is None
    assert result["selected"] == ["poi", None]               # selected, never dragged
    assert result["rightKept"] == "poi"
    assert result["cleared"] is None
    assert result["copied"] == [False, "kept"]               # no old selection copied


def test_in_a_page_a_chart_passes_ctrl_v_to_the_chart_the_pointer_is_on():
    result = _clip("""
stage([poi()]);
ctx.__toParent.length = 0;
clip.text = JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'hline', price: 4031,
  color: '#ef5350'}});
const passed = pasteKey();
out.passed = [passed.prevented, mine().length, ctx.__toParent.slice()];
(docListeners.message || []).forEach(fn =>
  fn({source: ctx.window.parent, data: {t: 'paste', text: clip.text}}));
out.fromPage = mine().map(d => [d.type, d.price]);
ev('hasPointer = true');
pasteKey();
out.here = mine().length;
out.toParent = ctx.__toParent.length;
""", extra_globals=_EMBED_SYNC)
    assert result["topLevelError"] is None
    text = ('{"atk":"drawing","v":1,"drawing":{"type":"hline","price":4031,'
            '"color":"#ef5350"}}')
    assert result["passed"] == [True, 0, [{"view": "v2", "t": "paste", "text": text}]]
    assert result["fromPage"] == [["hline", 4031]]
    assert result["here"] == 2 and result["toParent"] == 1


def test_the_page_passes_a_paste_to_the_chart_in_use():
    result = _run(PAGE_HTML, _SETTLE + """
const text = JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'hline', price: 4031}});
const posted = () => Object.fromEntries(['v1', 'v2', 'v3'].map(id =>
  [id, win(id)._posted.filter(m => m.t === 'paste').length]));
fromFrame('v3', {t: 'focus'});
clearAll();
fromFrame('v1', {t: 'paste', text});                 // v1 had the keyboard, v3 the pointer
out.relayed = [posted(), win('v3')._posted[0]];
clearAll();
const own = (data, target) => {
  let prevented = false;
  fire('paste', target || document.body, {clipboardData: {getData: () => data},
                                          preventDefault: () => { prevented = true; }});
  return prevented;
};
out.own = [own(text), posted()];
clearAll();
out.words = [own('hello'), own(text, {tagName: 'INPUT'}), posted()];
""", extra_globals=_LAYOUT)
    assert result["topLevelError"] is None
    text = '{"atk":"drawing","v":1,"drawing":{"type":"hline","price":4031}}'
    assert result["relayed"] == [{"v1": 0, "v2": 0, "v3": 1}, {"t": "paste", "text": text}]
    assert result["own"] == [True, {"v1": 0, "v2": 0, "v3": 1}]
    assert result["words"] == [False, False, {"v1": 0, "v2": 0, "v3": 0}]


def test_a_picture_never_copies_or_pastes():
    result = _run(CHART_HTML, _CLIP.split("const T0")[0] + """
ev('handleMsg')({type: 'init', title: 'XAU', bars: [{time: 1794290400, open: 1, high: 2,
  low: 0.5, close: 1.5, volume: 1}], indicators: [], drawings: [{type: 'hline', id: 'h',
  price: 1.2, color: '#fff', source: 'user'}]});
ev('selectedId = "h"');
clip.text = JSON.stringify({atk: 'drawing', v: 1, drawing: {type: 'hline', price: 1.4}});
out.keys = [copyKey().prevented, pasteKey().prevented];
out.drawings = Object.keys(ev('drawings'));
""", extra_globals="ctx.location.search = '?snapshot=1&from=1794290400&to=1794290460';")
    assert result["topLevelError"] is None
    assert result["keys"] == [False, False]
    assert result["drawings"] == ["h"]


def test_a_box_20_px_tall_can_be_grabbed_and_selected_in_its_middle():
    """Its inside kept 11 px clear of each edge and the edges reach 9 px: a box 18 to
    22 px tall had a band across its middle that no click reached (Part 4f, found in
    Chromium on a running zone 21.7 px tall)."""
    result = _edits("""
init({drawings: [box({price1: 90, price2: 88, locked: false})]});    // y 100 to 120
out.middle = ev('hitTest(40, 110)');
out.edge = ev('hitTest(40, 111)');                  // 11 px below the top: in the band
out.top = ev('hitTest(40, 101)');
""")
    assert result["topLevelError"] is None
    assert result["middle"] == {"id": "zone", "handle": "interior"}
    assert result["edge"] == {"id": "zone", "handle": "interior"}
    assert result["top"] == {"id": "zone", "handle": "tc"}


# ---------------------------------------------------------------------------
# page.html — the page on a phone, and the viewer's own arrangement (v1.3.0, Part 4h)
# ---------------------------------------------------------------------------
# _LAYOUT's page: v1 across the top, v2 and v3 side by side under it. The harness's
# window is 1200 × 900, wide; `upright()` turns it to a phone held upright.

_ARRANGE = """
// a browser's document forgets a listener; the stub's could not
document.removeEventListener = (type, fn) => {
  const list = docListeners[type] || [];
  if (list.includes(fn)) list.splice(list.indexOf(fn), 1);
};
const upright = () => { ctx.window.innerWidth = 390; ctx.window.innerHeight = 844;
                        fire('resize', ctx.window); };
const wide = () => { ctx.window.innerWidth = 1200; ctx.window.innerHeight = 900;
                     fire('resize', ctx.window); };
const rows = () => ev('rowsNow');
const KEY = 'atk.page.layout.v2';
const saved = () => JSON.parse(ctx.__store[KEY] || 'null');
const rect = (left, top, width, height) => () => ({left, top, width, height});
const place = () => {                      // v1 across the top, v2 | v3 under it
  document.getElementById('cell-v1').getBoundingClientRect = rect(0, 34, 1200, 430);
  document.getElementById('cell-v2').getBoundingClientRect = rect(0, 469, 597, 431);
  document.getElementById('cell-v3').getBoundingClientRect = rect(602, 469, 598, 431);
};
const drag = (id, x, y) => {
  ev('arrangeStart')({preventDefault() {}, currentTarget: null}, id);
  fire('pointermove', document.body, {clientX: x, clientY: y});
  const label = document.getElementById('drop').textContent;
  fire('pointerup', document.body, {clientX: x, clientY: y});
  return label;
};
"""


def _layout_with(**extra) -> str:
    """_LAYOUT's page with more in its /layout answer."""
    return _LAYOUT.replace("rows: [['v1'], ['v2', 'v3']],",
                           "rows: [['v1'], ['v2', 'v3']], " + json.dumps(extra)[1:-1] + ",")


def test_upright_a_rows_charts_stack_and_no_frame_is_made_again():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
const made = queryAll('iframe').length;
const pair = queryAll('.row').find(r => r._cls.has('multi'));
const handle = queryAll('.cdiv')[0];
handle.parentElement = pair;
out.wide = [document.body._cls.has('upright'), ev('dividerIsVertical')(handle)];
upright();
out.upright = [document.body._cls.has('upright'), ev('dividerIsVertical')(handle)];
out.stacked = document.body._cls.has('stacked');
out.multi = queryAll('.row').filter(r => r._cls.has('multi')).length;
wide();
out.back = document.body._cls.has('upright');
out.framesMade = queryAll('iframe').length - made;
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["topLevelError"] is None
    assert result["wide"] == [False, False]
    assert result["upright"] == [True, True]          # stacked: its divider drags up and down
    assert result["stacked"] is True                   # the default for an upright screen
    assert result["multi"] == 1                        # the v2 | v3 row
    assert result["back"] is False
    assert result["framesMade"] == 0                   # a turn is CSS only


def test_a_program_may_keep_its_rows_side_by_side():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
upright();
out.stacked = document.body._cls.has('stacked');
""", extra_globals=_layout_with(stackUpright=False) + _STORAGE)
    assert result["stacked"] is False


def test_each_drop_moves_a_chart_where_its_label_says():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
const R = ev('rearranged');
const base = [['v1'], ['v2', 'v3']];
out.cases = [R(base, 'v1', 'v3', 'swap'), R(base, 'v1', 'v3', 'left'),
             R(base, 'v3', 'v2', 'left'), R(base, 'v1', 'v2', 'right'),
             R(base, 'v3', 'v1', 'above'), R(base, 'v1', 'v2', 'below'),
             R(base, 'v2', 'v2', 'left')];
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["cases"] == [
        [["v3"], ["v2", "v1"]],                        # swap
        [["v2", "v1", "v3"]],                          # beside, on the left
        [["v1"], ["v3", "v2"]],
        [["v2", "v1", "v3"]],                          # beside, on the right
        [["v3"], ["v1"], ["v2"]],                      # above, a row of its own
        [["v2", "v3"], ["v1"]],                        # below
        [["v1"], ["v2", "v3"]],                        # onto itself: nothing
    ]


def test_arranging_by_dragging_is_kept_and_reset_forgets_it():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
out.button = document.getElementById('lay-btn').style.display;
ev('arrangeToggle()');
out.arranging = document.body._cls.has('arranging');
place();
out.labels = [drag('v3', 30, 250)];                    // v1's left side
out.afterLeft = rows();
out.saved = saved().rows.wide;
out.labels.push(drag('v2', 900, 680));                 // v3's middle: swap
out.afterSwap = rows();
out.labels.push(drag('v1', 1100, 250));                // onto its own cell: nothing
out.afterSelf = rows();
ev('arrangeReset()');
out.reset = [rows(), saved().rows.wide || null];
ev('arrangeToggle(false)');
out.done = document.body._cls.has('arranging');
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["topLevelError"] is None
    assert result["button"] == "" and result["arranging"] is True
    assert result["labels"] == ["beside it, on the left", "swap places", ""]
    assert result["afterLeft"] == [["v3", "v1"], ["v2"]]
    assert result["saved"] == [["v3", "v1"], ["v2"]]
    assert result["afterSwap"] == [["v2", "v1"], ["v3"]]
    assert result["afterSelf"] == [["v2", "v1"], ["v3"]]
    assert result["reset"] == [[["v1"], ["v2", "v3"]], None]
    assert result["done"] is False


def test_a_kept_arrangement_follows_the_programs_changes():
    store = json.dumps({"rows": {"wide": [["v3", "gone"], ["v1"]]}})
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
out.rows = rows();
out.active = queryAll('.cell').filter(c => c._cls.has('active')).map(c => c.id);
""", extra_globals=_LAYOUT + _STORAGE + f"ctx.__store['atk.page.layout.v2'] = {json.dumps(store)};")
    # «gone» is no longer on the page; v2, new to it, goes beside v3, as the program has it
    assert result["rows"] == [["v3", "v2"], ["v1"]]
    assert result["active"] == ["cell-v3"]


def test_a_dividers_place_is_kept_for_wide_and_for_upright_apart():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
document.getElementById('cell-v2').style.flex = 2;
ev('saveSizes()');
out.kept = saved().sizes.wide.cells.v2;
upright();
out.upright = document.getElementById('cell-v2').style.flex;
document.getElementById('cell-v2').style.flex = 0.5;
ev('saveSizes()');
wide();
out.wide = document.getElementById('cell-v2').style.flex;
upright();
out.uprightAgain = document.getElementById('cell-v2').style.flex;
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["kept"] == 2
    assert result["upright"] == 1 and result["wide"] == 2 and result["uprightAgain"] == 0.5


def test_a_moved_chart_keeps_its_frame_where_the_browser_can():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
const made = queryAll('iframe').length;
const moved = [];
const mk = document.createElement;
document.createElement = tag => {
  const el = mk(tag);
  el.moveBefore = (node, ref) => { moved.push(node.id); el.children.push(node); };
  return el;
};
['v1', 'v2', 'v3'].forEach(id => { document.getElementById('cell-' + id).parentElement = {}; });
const before = document.getElementById('cell-v3');
ev('arrangeTo')([['v2'], ['v3', 'v1']]);
out.moved = moved;
out.same = document.getElementById('cell-v3') === before;
out.framesMade = queryAll('iframe').length - made;
out.rows = rows();
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["moved"] == ["cell-v2", "cell-v3", "cell-v1"]
    assert result["same"] is True and result["framesMade"] == 0
    assert result["rows"] == [["v2"], ["v3", "v1"]]


def test_arranging_and_a_replay_exclude_each_other():
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
ev('arrangeToggle(true)');
ev('replayToggle()');
out.noReplay = [ev('replay.picking'), document.getElementById('rp-btn').disabled];
ev('arrangeToggle(false)');
ev('replayToggle()');
out.replay = [ev('replay.picking'), document.getElementById('lay-btn').disabled];
ev('arrangeToggle(true)');
out.noArranging = ev('arranging');
ev('replayExit()');
out.after = document.getElementById('lay-btn').disabled;
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["noReplay"] == [False, True]
    assert result["replay"] == [True, True]
    assert result["noArranging"] is False
    assert result["after"] is False


def test_one_chart_has_nothing_to_arrange():
    one = _LAYOUT.replace("rows: [['v1'], ['v2', 'v3']],", "rows: [['v1']],")
    result = _run(PAGE_HTML, _SETTLE + """
out.button = document.getElementById('lay-btn').style.display;
""", extra_globals=one + _STORAGE)
    assert result["button"] == "none"


@pytest.mark.parametrize("room, position, last", [(10, False, 34), (10, True, 34),
                                                  (20, True, 44), (0, False, 24)])
def test_a_picture_leaves_its_room_after_the_last_candle(room, position, last):
    """v1.3.0 Part 4h: the program's room (Chart.picture_room, 10) after the last of the
    25 candles shown; an open position still gets at least 8."""
    drawing = (f"ctx.__init.drawings = [{{id: 'pos', type: 'live_position', open_time: {_T1400},"
               " entry_price: 1.5, stop_loss: 1, direction: 'long', next_tp: 2}];"
               if position else "")
    result = _run(CHART_HTML, _SNAPSHOT_INIT + drawing + """
ev('handleMsg(globalThis.__init)');
await frames();
out.logical = ev('Object.values(panes).map(p => p.chart.timeScale().getVisibleLogicalRange())');
""", extra_globals=_SNAPSHOT + _LOGICAL_FROM_TIME + f"ctx.location.search += '&room={room}';")
    assert result["logical"] == [{"from": 0, "to": last}] * 2


def test_a_pictures_room_is_free_space_when_later_candles_exist():
    """A picture of 08:00–14:00 on a chart that goes on to 16:00: its room shows no
    candle after 14:00, nor the indicator past it."""
    result = _run(CHART_HTML, _SNAPSHOT_INIT + f"""
for (let t = {_T1400} + 900; t <= {_T1400} + 8 * 900; t += 900)
  ctx.__init.bars.push({{time: t, open: 1, high: 2, low: 0.5, close: 1.5, volume: 1}});
ctx.__init.indicators[0].data = ctx.__init.bars.slice(14).map(b => ({{time: b.time, value: 50}}));
ev('handleMsg(globalThis.__init)');
await frames();
const last = s => {{
  const d = s.setData._last || [];
  return d.length ? d[d.length - 1].time : null;
}};
out.candles = last(ev('mainSeries'));
out.indicator = last(ev('indMeta')['RSI(14)'].series);
""", extra_globals=_SNAPSHOT + _LOGICAL_FROM_TIME + "ctx.location.search += '&room=10';")
    assert result["topLevelError"] is None
    assert result["candles"] == _T1400 and result["indicator"] == _T1400


def test_on_a_phone_the_viewer_may_set_any_layout_and_it_is_kept_for_that_shape():
    """The user, 2026-11-12: «the user should have this ability to set the layout what he
    wants» — stacking is only the upright default; on a phone the 5m and 15m charts may
    go side by side, and that is kept for upright screens, the wide one untouched."""
    result = _run(PAGE_HTML, _SETTLE + _ARRANGE + """
upright();
out.start = [document.body._cls.has('stacked'), ev('visibleRows')('upright')];
ev('arrangeToggle()');
// stacked, one chart under another on a 390 px screen
document.getElementById('cell-v1').getBoundingClientRect = rect(0, 34, 390, 270);
document.getElementById('cell-v2').getBoundingClientRect = rect(0, 309, 390, 270);
document.getElementById('cell-v3').getBoundingClientRect = rect(0, 584, 390, 260);
out.label = drag('v3', 380, 440);                      // the 5m chart's right side
out.side = [rows(), document.body._cls.has('stacked'), saved().rows.upright];
wide();
out.wide = [rows(), document.body._cls.has('stacked'), saved().rows.wide || null];
place();
out.wideLabel = drag('v3', 600, 60);                   // wide: above the 1h chart
out.wideRows = rows();
upright();
out.uprightAgain = [rows(), document.body._cls.has('stacked')];
ev('arrangeReset()');
out.reset = [rows(), document.body._cls.has('stacked'), saved().rows.upright || null,
             saved().rows.wide];
""", extra_globals=_LAYOUT + _STORAGE)
    assert result["topLevelError"] is None
    assert result["start"] == [True, [["v1"], ["v2"], ["v3"]]]   # what the viewer sees
    assert result["label"] == "beside it, on the right"
    assert result["side"] == [[["v1"], ["v2", "v3"]], False, [["v1"], ["v2", "v3"]]]
    assert result["wide"] == [[["v1"], ["v2", "v3"]], False, None]
    assert result["wideLabel"] == "above it"
    assert result["wideRows"] == [["v3"], ["v1"], ["v2"]]
    assert result["uprightAgain"] == [[["v1"], ["v2", "v3"]], False]
    assert result["reset"] == [[["v1"], ["v2", "v3"]], True, None, [["v3"], ["v1"], ["v2"]]]



# ---------------------------------------------------------------------------
# index.html / page.html — the chart's prices and the pointer (v1.3.1)
# ---------------------------------------------------------------------------
# XAUUSD 1m: ten candles 10 px apart, 40 px to the dollar, 3910 at the top. Candle 5
# is the 14:00 candle of 3 November (O 3905.86 H 3906.86 L 3904.00 C 3904.57).

# A chart that keeps the options it was made with and given; a candle series that
# keeps its price lines and, as lightweight-charts does, moves the crosshair again
# from where the pointer is whenever a candle is drawn; a pen on the preview canvas.
_POINTER_HARNESS = _EDIT_HARNESS + """
ctx.__lastCross = null;
const _plainChart = ctx.LightweightCharts.createChart;
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: (el, opts) => {
  const chart = _plainChart(el, opts);
  chart._made = opts || {};
  chart._applied = [];
  chart.applyOptions = o => { chart._applied.push(o); };
  chart._crossAt = null;
  chart.setCrosshairPosition = (price, time) => { chart._crossAt = [price, time]; };
  chart.addCandlestickSeries = o => {
    const series = autoStub('candles');
    const rec = {made: o || {}, applied: [], lines: []};
    series.applyOptions = more => { rec.applied.push(more); };
    series.createPriceLine = opts => {
      const line = {opts: Object.assign({}, opts), removed: false,
                    applyOptions(more) { Object.assign(this.opts, more); }};
      rec.lines.push(line);
      return line;
    };
    series.removePriceLine = line => { if (line) line.removed = true; };
    const draw = series.update;
    series.update = bar => {
      draw(bar);
      if (ctx.__lastCross) chart._cbs.cross.forEach(cb => cb(ctx.__lastCross));
    };
    chart._candles = rec;
    return series;
  };
  return chart;
}});
ctx.__ghostCalls = [];
ctx.__ghost = new Proxy({}, {
  get: (t, k) => (k in t ? t[k] : (...a) => { ctx.__ghostCalls.push([String(k), ...a]); }),
  set: (t, k, v) => { t[k] = v; return true; },
});
document.getElementById('ghost-cv').getContext = () => ctx.__ghost;
"""

_POINTER_SETUP = """
const T0 = 1793700000, T = i => T0 + i * 60;
const bars = [];
for (let i = 0; i < 10; i++)
  bars.push({time: T(i), open: 3905, high: 3906, low: 3904, close: 3905.5, volume: 100 + i});
bars[5] = {time: T(5), open: 3905.86, high: 3906.86, low: 3904.00, close: 3904.57, volume: 175};
bars[7] = {time: T(7), open: 3902.10, high: 3903.40, low: 3900.90, close: 3901.30, volume: 120};
bars[9] = {time: T(9), open: 3901.30, high: 3902.00, low: 3900.20, close: 3900.80, volume: 90};
const yOf = p => (3910 - p) * 40, priceAt = y => 3910 - y / 40;
const r2 = v => Math.round(v * 100) / 100;
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
const chart = () => mainChartStub();
const init = (extra = {}) => {
  ev('handleMsg')(Object.assign({type: 'init', title: 'XAUUSD', bars, indicators: [],
    drawings: [], pricePrecision: 2, sourceTimeframe: '1m', timeframes: ['1m']}, extra));
  const c = chart();
  c._state.barTimes = bars.map(b => b.time);
  const scale = c.timeScale();
  // as lightweight-charts answers: a time only where there is a candle
  scale.coordinateToTime = x => {
    const i = Math.round(x / 10);
    return i >= 0 && i < bars.length ? bars[i].time : null;
  };
  scale.coordinateToLogical = x => x / 10;
  const series = ev('mainSeries');
  series.priceToCoordinate = p => yOf(p);
  series.coordinateToPrice = y => priceAt(y);
};
// the pointer over candle i at price p, as lightweight-charts reports it; its own
// move again, on a candle drawn, comes without the pointer's event
const cross = (i, p, shift = false) => {
  const param = {time: i >= 0 && i < bars.length ? bars[i].time : undefined, logical: i,
                 point: {x: i * 10, y: yOf(p)}, seriesData: new Map(),
                 sourceEvent: {shiftKey: shift}};
  ctx.__lastCross = Object.assign({}, param, {sourceEvent: undefined});
  chart()._cbs.cross.forEach(cb => cb(param));
};
const leave = () => {
  ctx.__lastCross = null;
  chart()._cbs.cross.forEach(cb => cb({time: undefined, point: undefined, seriesData: new Map()}));
};
const lines = () => chart()._candles.lines.filter(l => !l.removed);
const axis = () => lines().filter(l => l.opts.lineVisible === false)
  .map(l => [r2(l.opts.price), l.opts.color]);
const magnet = () => lines().filter(l => l.opts.lineVisible === true).map(l => l.opts.price);
const horz = () => {
  const set = chart()._applied.filter(o => o.crosshair && o.crosshair.horzLine);
  return set.length ? set[set.length - 1].crosshair.horzLine : null;
};
const legend = id => document.getElementById(id).innerHTML.replace(/<[^>]+>/g, '');
const stream = bar => ev('handleMsg')({type: 'stream', bar});
const press = (x, y) => ctx.__fireOn('draw-cv', 'mousedown',
  {button: 0, clientX: x, clientY: y, stopPropagation() {}});
const dragTo = (x, y) => fire('mousemove', document.body, {clientX: x, clientY: y});
const release = () => fire('mouseup', document.body);
"""


def _pointer(body: str, extra_globals: str = "") -> dict:
    return _run(CHART_HTML, _POINTER_SETUP + body, extra_globals=_POINTER_HARNESS + extra_globals)


_T2, _T4, _T5, _T7, _T9 = (1793700000 + 60 * i for i in (2, 4, 5, 7, 9))


def test_the_axis_shows_the_pointers_price_and_a_streamed_candle_moves_nothing():
    result = _pointer("""
init();
out.modes = [chart()._made.crosshair.mode, ev('LIGHT').crosshair.mode];
out.libraryLabelHidden = chart()._applied.some(o => o.crosshair && o.crosshair.horzLine
  && o.crosshair.horzLine.labelVisible === false);
out.legendBefore = legend('oi-c');                 // the newest candle, until the pointer comes
cross(5, 3906.71);
out.legendOn = ['oi-o', 'oi-c', 'oi-v'].map(legend);
// a minute from the feed: the newest candle grows, then the next one opens; each time
// the library moves its crosshair again from where the pointer is
for (let s = 1; s <= 6; s++)
  stream({time: T(9), open: 3901.3, high: 3902 + s, low: 3900.2, close: 3901 + s, volume: 90 + s});
stream({time: T(10), open: 3907, high: 3907.5, low: 3906.5, close: 3907.2, volume: 3});
out.pageLines = lines().length;                    // no label of the page's own, at no close
out.legendAfter = legend('oi-c');
leave();
out.legendLeft = legend('oi-c');                   // the pointer left: the newest candle
stream({time: T(10), open: 3907, high: 3908, low: 3906.5, close: 3907.9, volume: 4});
out.legendFollows = legend('oi-c');
""")
    assert result["topLevelError"] is None
    assert result["modes"] == [0, 0]  # Normal: the crosshair at the pointer
    assert result["libraryLabelHidden"] is False  # its label shows the pointer's price
    assert result["legendBefore"] == "C 3,900.80"
    assert result["legendOn"] == ["O 3,905.86", "C 3,904.57", "V 175"]
    assert result["pageLines"] == 0
    assert result["legendAfter"] == "C 3,904.57"  # still the candle under the pointer
    assert result["legendLeft"] == "C 3,907.20"
    assert result["legendFollows"] == "C 3,907.90"


def test_shift_snaps_the_crosshair_to_the_nearest_of_the_candles_four_prices():
    result = _pointer("""
init();
cross(5, 3906.71, true);                  // nearest: the high, 3906.86
out.shift = [magnet(), horz()];
cross(5, 3904.2, true);                   // the low, 3904.00
out.low = magnet();
cross(5, 3904.4, true);                   // the close, 3904.57
out.close = magnet();
cross(5, 3906.71, false);                 // Shift let go: the price under the pointer
out.free = [magnet(), horz()];
fire('keydown', document.body, {key: 'Shift'});      // Shift pressed, the pointer still
out.keyDown = magnet();
fire('keyup', document.body, {key: 'Shift'});
out.keyUp = magnet();
fire('keydown', document.body, {key: 'Shift'});
fire('blur', document.body);                         // the window lost the keys
out.blur = magnet();
cross(15, 3901.1, true);                  // past the last candle: the last one's prices
out.pastLast = magnet();
stream({time: T(9), open: 3901.3, high: 3902, low: 3900.2, close: 3901.05, volume: 91});
out.streamed = magnet();                  // the snapped price follows that candle
leave();
out.left = [magnet(), horz()];
""")
    assert result["topLevelError"] is None
    assert result["shift"] == [[3906.86], {"visible": False, "labelVisible": False}]
    assert result["low"] == [3904.0]
    assert result["close"] == [3904.57]
    assert result["free"] == [[], {"visible": True, "labelVisible": True}]
    assert result["keyDown"] == [3906.86]
    assert result["keyUp"] == []
    assert result["blur"] == []
    assert result["pastLast"] == [3901.3]  # candle 9's open
    assert result["streamed"] == [3901.05]  # ... and now its close
    assert result["left"] == [[], {"visible": True, "labelVisible": True}]


def test_a_trend_line_placed_with_shift_lands_on_candle_prices_and_a_drag_does_too():
    result = _pointer("""
init();
const click = (x, y, shift) =>
  ctx.__fireOn('panes', 'click', {clientX: x, clientY: y, shiftKey: shift});
const trend = n => Object.values(ev('drawings')).filter(d => d.type === 'trendline')[n];
ev('setTool')('tline');
click(50, yOf(3906.71), true);                      // candle 5: its high
ctx.__fireOn('panes', 'mousemove', {clientX: 68, clientY: yOf(3901.9), shiftKey: true});
const to = ctx.__ghostCalls.filter(c => c[0] === 'lineTo').slice(-1)[0];
out.preview = [to[1], r2(priceAt(to[2]))];          // the preview reaches the snapped point
click(68, yOf(3901.9), true);                       // candle 7: its open, 3902.10
const a = trend(0);
out.withShift = [a.time1, a.price1, a.time2, a.price2];
ev('setTool')('tline');
click(20, yOf(3904.53), false);                     // Shift let go: the pointer's price
click(38, yOf(3908.31), false);
const b = trend(1);
out.free = [b.time1, r2(b.price1), b.time2, r2(b.price2)];
// the first line's end dragged with Shift to candle 9, near its low (3900.20)
press(70, yOf(3902.1));
dragTo(88, yOf(3900.4));
fire('mousemove', document.body, {clientX: 88, clientY: yOf(3900.4), shiftKey: true});
release();
out.dragged = [a.time2, a.price2];
// moved whole by its middle, with Shift: it keeps its shape, a dollar lower
press(70, yOf((3906.86 + 3900.2) / 2));
fire('mousemove', document.body, {clientX: 70, clientY: yOf((3906.86 + 3900.2) / 2 - 1),
                                   shiftKey: true});
release();
out.moved = [r2(a.price1), r2(a.price2)];
""")
    assert result["topLevelError"] is None
    assert result["preview"] == [70, 3902.1]
    assert result["withShift"] == [_T5, 3906.86, _T7, 3902.1]
    assert result["free"] == [_T2, 3904.53, _T4, 3908.31]
    assert result["dragged"] == [_T9, 3900.2]
    assert result["moved"] == [3905.86, 3899.2]


def test_a_horizontal_line_dragged_with_shift_takes_a_candle_price():
    result = _pointer("""
init({drawings: [{type: 'hline', id: 'h', price: 3908, color: '#ef5350', lineWidth: 1,
                  lineStyle: 0, label: '', locked: false, source: 'user'}]});
press(50, yOf(3908));
fire('mousemove', document.body, {clientX: 50, clientY: yOf(3906.71), shiftKey: true});
release();
out.price = ev('drawings').h.price;
out.axis = axis();
""")
    assert result["topLevelError"] is None
    assert result["price"] == 3906.86
    assert result["axis"] == [[3906.86, "#ef5350"]]


def test_the_magnet_button_is_kept_by_the_browser_and_read_again_on_a_relay():
    result = _pointer(
        """
init();
(docListeners.mouseover || []).forEach(fn => fn({}));      // the pointer on this chart
ctx.__toParent.length = 0;
ev('toggleMagnet')();
out.stored = ctx.__store['atk.chart.magnet.v1'];
out.on = document.getElementById('magnet-btn')._cls.has('on');
out.told = ctx.__toParent.filter(m => m.t === 'style').length;
cross(5, 3906.71, false);                                   // on without Shift
out.snapped = magnet();
// another chart of the page turned it off: the page relays its {t: 'style'}
ctx.__store['atk.chart.magnet.v1'] = '0';
(docListeners.message || []).forEach(fn =>
  fn({source: ctx.window.parent, data: {t: 'style'}}));
out.afterRelay = [ev('magnetLocked'), document.getElementById('magnet-btn')._cls.has('on'),
                  magnet()];
""",
        extra_globals=_STORAGE + _EMBED_SYNC,
    )
    assert result["topLevelError"] is None
    assert result["stored"] == "1" and result["on"] is True
    assert result["told"] == 1
    assert result["snapped"] == [3906.86]
    assert result["afterRelay"] == [False, False, []]


def test_a_page_opened_with_the_magnet_kept_on_starts_with_it():
    result = _pointer(
        """
init();
out.locked = ev('magnetLocked');
out.on = document.getElementById('magnet-btn')._cls.has('on');
""",
        extra_globals=_STORAGE + "ctx.__store['atk.chart.magnet.v1'] = '1';\n",
    )
    assert result["topLevelError"] is None
    assert result["locked"] is True and result["on"] is True
    html = CHART_HTML.read_text(encoding="utf-8")
    assert (
        '<button class="tb" id="magnet-btn" onclick="toggleMagnet()"\n          title='
        '"Magnet — snap to the candle\'s open, high, low or close (or hold Shift)">🧲'
        "</button>"
    ) in html


def test_a_page_hears_the_pointers_price_and_nothing_from_the_feed():
    result = _pointer(
        """
init();
ctx.__toParent.length = 0;
cross(5, 3906.71, true);                  // the pointer is not on this chart: no magnet here
out.elsewhere = magnet();
(docListeners.mouseover || []).forEach(fn => fn({}));    // now it is
ctx.__toParent.length = 0;
const sent = () => ctx.__toParent.filter(m => m.t === 'crosshair')
  .map(m => [m.time, r2(m.price)]);
cross(5, 3906.71);
out.sent = sent();
ctx.__toParent.length = 0;
stream({time: T(9), open: 3901.3, high: 3902, low: 3900.2, close: 3901.6, volume: 91});
out.afterFeed = ctx.__toParent.filter(m => /^crosshair/.test(m.t)).length;
cross(5, 3907.5);                         // the same candle, higher: only the price moves
out.higher = sent();
ctx.__toParent.length = 0;
cross(5, 3906.71, true);                  // with Shift: the price the crosshair shows
out.snapped = sent();
(docListeners.mouseout || []).forEach(fn => fn({relatedTarget: null}));
(docListeners.message || []).forEach(fn =>
  fn({source: ctx.window.parent, data: {t: 'crosshair', time: T(7), price: 3901.5}}));
out.placed = chart()._crossAt;
out.magnetAfterRelay = magnet();
out.library = horz();
""",
        extra_globals=_EMBED_SYNC,
    )
    assert result["topLevelError"] is None
    assert result["elsewhere"] == []
    assert result["sent"] == [[_T5, 3906.71]]
    assert result["afterFeed"] == 0
    assert result["higher"] == [[_T5, 3907.5]]
    assert result["snapped"] == [[_T5, 3906.86]]
    assert result["placed"] == [3901.5, _T7]
    assert result["magnetAfterRelay"] == []
    assert result["library"] == {"visible": True, "labelVisible": True}


def test_the_page_relays_a_pointer_moving_inside_one_candle():
    result = _run(
        PAGE_HTML,
        _SETTLE + """
win('v2')._posted.length = 0;
fromFrame('v1', {t: 'crosshair', time: 1700000000, price: 42});
fromFrame('v1', {t: 'crosshair', time: 1700000000, price: 43.5});   // higher, same candle
fromFrame('v1', {t: 'crosshair', time: 1700000000, price: 43.5});   // a repeat
out.v2 = win('v2')._posted.filter(m => m.t === 'crosshair').map(m => m.price);
""",
        extra_globals=_LAYOUT,
    )
    assert result["topLevelError"] is None
    assert result["v2"] == [42, 43.5]


_LABEL_DRAWINGS = """
const hline = {type: 'hline', id: 'h1', price: 3908.25, color: '#ef5350', lineWidth: 1,
               lineStyle: 0, label: '', locked: true, source: 'server'};
const open = {type: 'live_position', id: 'lp', open_time: T(6), entry_price: 3905.86,
              stop_loss: 3903.86, next_tp: 3909.86, direction: 'long', sl_color: '#f85149',
              tp_color: '#3fb950', locked: true, source: 'server'};
const box = (id, t1, t2, extra = {}) => Object.assign({type: 'position_box', id,
  open_time: T(t1), close_time: t2 == null ? null : T(t2), entry_price: 3905, stop_loss: 3903,
  visual_tp: 3909, profit_top: 3909, profit_bottom: 3905, loss_top: 3905, loss_bottom: 3903,
  profit_color: '#3fb950', loss_color: '#f85149', direction: 'long', net_pnl: 40,
  label: 'TP', locked: true, source: 'server'}, extra);
"""


def test_lines_and_open_trades_show_their_prices_and_a_closed_trade_only_when_pointed_at():
    result = _pointer(_LABEL_DRAWINGS + """
const closed = [];
for (let i = 0; i < 150; i++) closed.push(box('t' + i, 1, 3));
init({drawings: [hline, open, box('run', 2, null, {entry_price: 3904, stop_loss: 3902.5,
                                                    visual_tp: 3907})].concat(closed)});
out.atStart = axis();
// the pointer on one of the 150 closed trades: its entry, stop and target
ctx.__fireOn('panes', 'mousemove', {clientX: 20, clientY: yOf(3906)});
out.pointed = axis().filter(([p, c]) => [3905, 3903, 3909].includes(p));
ctx.__fireOn('panes', 'mouseleave', {});              // off the chart, from the box
out.leftChart = axis().length;
ctx.__fireOn('panes', 'mousemove', {clientX: 20, clientY: yOf(3906)});
ctx.__fireOn('panes', 'mousemove', {clientX: 90, clientY: yOf(3901)});
out.away = axis().length;
press(20, yOf(3906));                                 // selected stays
ctx.__fireOn('panes', 'mousemove', {clientX: 90, clientY: yOf(3901)});
out.selected = axis().length;
ctx.__fireOn('panes', 'mousedown', {button: 0, clientX: 90, clientY: yOf(3901)});
out.unselected = axis().length;
ev('handleMsg')({type: 'update_drawing', drawing: {id: 'lp', stop_loss: 3905.86,
                                                    sl_color: '#e3b341'}});
out.moved = axis().filter(([p, c]) => c === '#e3b341');
ev('handleMsg')({type: 'remove_drawing', id: 'h1'});
out.removed = axis().filter(([p]) => p === 3908.25);
""")
    assert result["topLevelError"] is None
    assert result["atStart"] == [
        [3908.25, "#ef5350"],  # the line, its colour
        [3905.86, "#8b949e"],
        [3903.86, "#f85149"],
        [3909.86, "#3fb950"],  # the open trade
        [3904.0, "#8b949e"],
        [3902.5, "#f85149"],
        [3907.0, "#3fb950"],  # still running
    ]
    assert result["pointed"] == [[3905.0, "#8b949e"], [3903.0, "#f85149"], [3909.0, "#3fb950"]]
    assert result["leftChart"] == 7
    assert result["away"] == 7 and result["selected"] == 10 and result["unselected"] == 7
    assert result["moved"] == [[3905.86, "#e3b341"]]
    assert result["removed"] == []


def test_a_drawing_the_replay_withholds_has_no_price_on_the_axis():
    result = _pointer(_LABEL_DRAWINGS + """
init({drawings: [hline, open]});
out.before = axis().length;
ev('replay.active = true; replay.cursor = ' + T(4) + '; replayRender(true)');
out.inReplay = axis();
ev('replayExit()');
out.after = axis().length;
""")
    assert result["topLevelError"] is None
    assert result["before"] == 4
    assert result["inReplay"] == [[3908.25, "#ef5350"]]  # the open trade starts at 06:00
    assert result["after"] == 4


def test_a_picture_shows_the_lines_and_open_trades_prices():
    result = _pointer(
        _LABEL_DRAWINGS + """
init({drawings: [hline, open, box('t', 1, 3)]});
out.axis = axis();
""",
        extra_globals="ctx.location.search = '?snapshot=1&from=1793700000&to=1793700540';\n",
    )
    assert result["topLevelError"] is None
    assert result["axis"] == [
        [3908.25, "#ef5350"],
        [3905.86, "#8b949e"],
        [3903.86, "#f85149"],
        [3909.86, "#3fb950"],
    ]


def test_the_digits_worked_out_from_the_closes_reach_the_axis_the_legend_and_the_fib():
    import pandas as pd

    from AlgoTradeKit.visual import Chart

    inits = {}
    for name, closes in (
        ("EURUSD", [1.08347, 1.0835, 1.08341]),
        ("XAUUSD", [3905.86, 3906.8, 3904.57]),
        ("US30", [50945.5, 50946.0, 50944.5]),
    ):
        chart = Chart(title=name)
        chart.set_data(
            pd.DataFrame(
                {
                    "timestamp": [1_793_700_000_000 + i * 60_000 for i in range(3)],
                    "open": closes,
                    "high": closes,
                    "low": closes,
                    "close": closes,
                    "volume": [1.0] * 3,
                }
            )
        )
        chart.add_fib(1_793_700_000, closes[0], 1_793_700_120, closes[-1], levels=[0, 1])
        inits[name] = chart._build_init_payload()
    result = _run(
        CHART_HTML,
        "const inits = " + json.dumps(inits) + ";\n" + """
out.seen = {};
for (const [name, init] of Object.entries(inits)) {
  ev('handleMsg')(init);
  const c = mainChartStub();
  c._state.barTimes = init.bars.map(b => b.time);
  ev('mainSeries').priceToCoordinate = () => 100;
  ctx.__penCalls.length = 0;
  ev('redrawAll')();
  const fmt = c._candles.made.priceFormat || {};
  out.seen[name] = {
    precision: fmt.precision, minMove: fmt.minMove,
    close: document.getElementById('oi-c').innerHTML.replace(/<[^>]+>/g, ''),
    fib: ctx.__penCalls.filter(p => p[0] === 'fillText' && / {2}/.test(p[1])).map(p => p[1]),
  };
}
""",
        extra_globals=_POINTER_HARNESS,
    )
    assert result["topLevelError"] is None
    assert result["seen"] == {
        "EURUSD": {
            "precision": 5,
            "minMove": 0.00001,
            "close": "C 1.08341",
            "fib": ["0.0%  1.08347", "100.0%  1.08341"],
        },
        "XAUUSD": {
            "precision": 2,
            "minMove": 0.01,
            "close": "C 3,904.57",
            "fib": ["0.0%  3905.86", "100.0%  3904.57"],
        },
        "US30": {
            "precision": 1,
            "minMove": 0.1,
            "close": "C 50,944.5",
            "fib": ["0.0%  50945.5", "100.0%  50944.5"],
        },
    }


def test_a_chart_without_digits_keeps_the_librarys_format():
    result = _pointer("""
init({pricePrecision: null});
out.format = chart()._candles.made.priceFormat === undefined;
out.close = legend('oi-c');
""")
    assert result["topLevelError"] is None
    assert result["format"] is True
    assert result["close"] == "C 3,900.80"


# ---------------------------------------------------------------------------
# v1.4.0 Part 5 — the pages under a path; the manual backtest's panel
# ---------------------------------------------------------------------------
# The chart and report pages open `ws` beside their own address, so they work under
# a manual backtest's /s/<id>/ as at a server's root.  The panel lists the backtests,
# the venue's symbols and a new backtest's form, and asks the server for the rest.

PANEL_HTML = ROOT / "src" / "AlgoTradeKit" / "manual" / "static" / "panel.html"

_SOCKET_URLS = """
ctx.__wsUrls = [];
ctx.WebSocket = function (url) {
  ctx.__wsUrls.push(url);
  return {readyState: 0, send() {}, close() {}};
};
"""


@pytest.mark.parametrize(
    ("path", "search", "url"),
    [
        ("/", "", "ws://vps.example:9100/ws"),
        ("/view", "?view=v2&key=k", "ws://vps.example:9100/ws?view=v2&key=k"),
        ("/s/ab12cd34/", "", "ws://vps.example:9100/s/ab12cd34/ws"),
        (
            "/s/ab12cd34/view",
            "?view=v1&key=s%203",
            "ws://vps.example:9100/s/ab12cd34/ws?view=v1&key=s+3",
        ),
    ],
)
def test_the_chart_page_opens_its_socket_beside_its_own_address(path, search, url):
    result = _run(
        CHART_HTML,
        "out.urls = ctx.__wsUrls;",
        extra_globals=_SOCKET_URLS
        + f"ctx.location.pathname = {json.dumps(path)};"
        + f"ctx.location.search = {json.dumps(search)};",
    )
    assert result["topLevelError"] is None
    assert result["urls"] == [url]


@pytest.mark.parametrize(
    ("path", "url"),
    [
        ("/", "ws://vps.example:9100/ws"),
        ("/s/ab12cd34/report/", "ws://vps.example:9100/s/ab12cd34/report/ws"),
    ],
)
def test_the_report_opens_its_socket_beside_its_own_address(path, url):
    result = _run(
        REPORT_HTML,
        "out.urls = ctx.__wsUrls;",
        extra_globals=_SOCKET_URLS + f"ctx.location.pathname = {json.dumps(path)};",
    )
    assert result["topLevelError"] is None
    assert result["urls"] == [url]


def test_the_report_shows_a_report_with_no_trade_its_socket_brings():
    """A report with no trade (a manual backtest's, from its start) has a profit factor
    of inf.  Written as Infinity, the page's JSON.parse refused the whole message and
    the report stayed on «Loading report data…»: the payload writes it as null."""
    from AlgoTradeKit.report import build_report_payload
    from AlgoTradeKit.simulate._config import SimulateConfig
    from AlgoTradeKit.simulate._report import build_report

    report = build_report([], [], [], SimulateConfig(symbol="XAUUSD"))
    assert report.profit_factor == float("inf")
    text = json.dumps({"type": "report_data", **build_report_payload(report)})
    result = _run(
        REPORT_HTML,
        "ev('ws').onmessage({data: " + json.dumps(text) + "});\n"
        "out.loading = document.getElementById('loading').style.display;\n"
        "out.content = document.getElementById('report-content').style.display;\n"
        "out.factor = ev('reportData') ? ev('reportData').summary.profit_factor : 'no data';\n",
    )
    assert result == {"topLevelError": None, "loading": "none", "content": "block", "factor": None}


def test_the_chart_page_shell_asks_for_its_layout_and_frames_beside_its_address():
    """page.html already uses relative addresses: under /s/<id>/ they are its own."""
    result = _run(
        PAGE_HTML,
        """
await new Promise(r => setTimeout(r, 20));
out.asked = ctx.__fetched;
out.frames = queryAll('iframe').map(f => f.src);
""",
        extra_globals="""
ctx.__fetched = [];
ctx.fetch = async url => { ctx.__fetched.push(url);
  return {json: async () => ({title: 'XAUUSD', rows: [['v1']],
                              views: [{id: 'v1', title: 'XAUUSD 1m'}]})}; };
ctx.location.pathname = '/s/ab12cd34/';
""",
    )
    assert result["topLevelError"] is None
    assert result["asked"] == ["layout"]
    assert result["frames"] == ["view?view=v1&chrome=compact&title=XAUUSD%201m"]


_PANEL_HARNESS = """
ctx.__wsUrls = [];
ctx.__sent = [];
ctx.WebSocket = function (url) {
  ctx.__wsUrls.push(url);
  return {readyState: 1, send(m) { ctx.__sent.push(JSON.parse(m)); }, close() {}};
};
ctx.__confirms = [];
ctx.__confirmAnswer = true;
ctx.confirm = text => { ctx.__confirms.push(text); return ctx.__confirmAnswer; };
ctx.__prompts = [];
ctx.__promptAnswer = null;
ctx.prompt = (text, value) => { ctx.__prompts.push([text, value]); return ctx.__promptAnswer; };
"""

_HELLO = {
    "type": "hello",
    "edit": True,
    "venue": {
        "name": "metatrader",
        "server": "Alpari-MT5-Demo",
        "label": "MetaTrader · Alpari-MT5-Demo",
        "metatrader": True,
    },
    "folder": "/home/me/manual_backtests",
    "strategy": None,
    "defaults": {
        "history_days": 30,
        "balance": 10000,
        "leverage": 100,
        "commission": "per_lot",
        "ticks": ["venue", "candles"],
        "venue_ask": True,
        "today": "2026-12-06",
    },
}

_LIST = {
    "type": "list",
    "backtests": [
        {
            "name": "XAUUSD 2026-11-03 to 2026-11-05",
            "id": "ab12cd34",
            "symbol": "XAUUSD",
            "venue": "MetaTrader · Alpari-MT5-Demo",
            "other_venue": False,
            "start": "2026-11-03",
            "end": "2026-11-05",
            "clock": "2026-11-03 14:59",
            "trades": 1,
            "net": 60.0,
            "currency": "USD",
            "opened": 1796600000000,
            "created": 1796500000000,
            "open": True,
            "busy": None,
        },
        {
            "name": "BTCUSDT 2026-12-06 10-13 UTC",
            "id": None,
            "symbol": "BTCUSDT",
            "venue": "Binance spot",
            "other_venue": True,
            "start": "2026-12-06",
            "end": "2026-12-06",
            "clock": "not started",
            "trades": 0,
            "net": -12.5,
            "currency": "USDT",
            "opened": None,
            "created": 1796400000000,
            "open": False,
            "busy": None,
        },
    ],
}


def _panel(body: str, extra_globals: str = "") -> dict:
    """Run *body* on the panel; ``msg(m)`` hands the page a message from the server."""
    helper = "const msg = m => ev('handleMsg(' + JSON.stringify(m) + ')');\n"
    return _run(PANEL_HTML, helper + body, extra_globals=_PANEL_HARNESS + extra_globals)


def test_the_panel_lists_the_backtests_with_their_links_and_actions():
    result = _panel(
        f"""
msg({json.dumps(_HELLO)});
msg({json.dumps(_LIST)});
out.rows = document.getElementById('rows').innerHTML;
out.empty = document.getElementById('empty').hidden;
out.form = document.getElementById('sec-new').hidden;
out.looker = document.getElementById('looker').hidden;
out.venue = document.getElementById('venue').textContent;
""",
        extra_globals="ctx.location.search = '?key=s%203';",
    )
    assert result["topLevelError"] is None
    rows = result["rows"]
    open_row, other_row = rows.split("</tr>")[:2]
    assert 'href="/s/ab12cd34/?key=s%203"' in open_row  # the key goes with the links
    assert 'href="/s/ab12cd34/report/?key=s%203"' in open_row
    assert 'data-act="open"' not in open_row  # it is open already
    assert 'data-act="extend"' in open_row and 'data-act="delete"' in open_row
    assert "+60.00 USD" in open_row and "2026-11-03 14:59" in open_row
    assert 'data-act="open" data-name="BTCUSDT 2026-12-06 10-13 UTC"' in other_row
    assert "on Binance spot" in other_row and "-12.50 USDT" in other_row and "never" in other_row
    assert (result["empty"], result["form"], result["looker"]) == (True, False, True)
    assert result["venue"] == "MetaTrader · Alpari-MT5-Demo"


def test_a_panel_without_the_key_only_looks():
    hello = dict(_HELLO, edit=False)
    result = _panel(f"""
msg({json.dumps(hello)});
msg({json.dumps(_LIST)});
out.rows = document.getElementById('rows').innerHTML;
out.form = document.getElementById('sec-new').hidden;
out.looker = document.getElementById('looker').hidden;
""")
    assert result["topLevelError"] is None
    assert "data-act=" not in result["rows"]  # no button at all
    assert 'href="/s/ab12cd34/"' in result["rows"]  # the links stay
    assert (result["form"], result["looker"]) == (True, False)


def test_the_panels_socket_carries_its_key():
    result = _panel("out.urls = ctx.__wsUrls;", extra_globals="ctx.location.search = '?key=a%20b';")
    assert result["urls"] == ["ws://vps.example:9100/ws?key=a%20b"]


def test_the_form_sends_a_new_backtest():
    result = _panel(f"""
msg({json.dumps(_HELLO)});
msg({json.dumps({"type": "symbol", "symbol": "XAUUSD", "description": "Gold (Spot)",
                       "digits": 2, "currency": "USD", "volume_min": 0.01, "volume_step": 0.01,
                       "spread": 0.1, "commission": 0.0,
                       "text": "XAUUSD — Gold (Spot): 2 digits"})});
const v = (id, value) => {{ document.getElementById(id).value = value; }};
v('f-start', '2026-11-03'); v('f-end', '2026-11-05'); v('f-spread', '0.30');
document.getElementById('f-venue-ask').checked = true;
fire('click', {{dataset: {{act: 'create'}}}});
out.sent = ctx.__sent.filter(m => m.type === 'create');
out.spec = document.getElementById('spec').textContent;
out.currency = document.getElementById('f-currency').textContent;
out.unit = document.getElementById('f-commission-unit').textContent;
""")
    assert result["topLevelError"] is None
    assert result["sent"] == [
        {
            "type": "create",
            "symbol": "XAUUSD",
            "start": "2026-11-03",
            "end": "2026-11-05",
            "history_days": 30,
            "balance": 10000,
            "leverage": 100,
            "spread": 0.3,
            "commission": 0,
            "ticks": "venue",
            "venue_ask": True,
            "size_mode": "lots",
            "size_value": 0.01,
            "strategy_on_charts": False,
        }
    ]
    assert result["spec"] == "XAUUSD — Gold (Spot): 2 digits"
    assert (result["currency"], result["unit"]) == ("USD", "per lot, round turn")


def test_the_forms_defaults_never_overwrite_what_was_typed():
    result = _panel(f"""
document.getElementById('f-balance').value = '25000';
msg({json.dumps(_HELLO)});
msg({json.dumps(_HELLO)});
out.balance = document.getElementById('f-balance').value;
out.history = document.getElementById('f-history').value;
out.start = document.getElementById('f-start').value;
out.end = document.getElementById('f-end').value;
""")
    assert (result["balance"], result["history"]) == ("25000", "30")
    assert (result["start"], result["end"]) == ("2026-11-29", "2026-12-05")


def test_a_refusal_shows_beside_the_form_or_above_the_list():
    result = _panel(f"""
msg({json.dumps(_HELLO)});
msg({{type: 'refused', about: 'create', text: 'Pick a symbol first.'}});
out.form = document.getElementById('form-msg').textContent;
msg({{type: 'refused', about: 'rename', text: 'A name cannot start with _ or a dot.'}});
out.notice = document.getElementById('notice').textContent;
out.shown = document.getElementById('notice').hidden;
""")
    assert result["form"] == "Pick a symbol first."
    assert (result["notice"], result["shown"]) == ("A name cannot start with _ or a dot.", False)


def test_the_symbols_are_grouped_and_the_ones_shown_are_asked_for_first():
    symbols = {
        "type": "symbols",
        "groups": "path",
        "read": 2,
        "total": 4,
        "done": False,
        "error": None,
        "symbols": [
            ["EURUSD", "Euro vs US Dollar", "Forex\\Fx Majors"],
            ["US30", "", None],
            ["XAGUSD", "", None],
            ["XAUUSD", "Gold (Spot)", "Metals\\Spot Metals"],
        ],
    }
    result = _panel(f"""
msg({json.dumps(_HELLO)});
msg({json.dumps(symbols)});
const html = () => document.getElementById('sym-results').innerHTML;
const heads = () => [...html().matchAll(/class="grp">([^<]*)</g)].map(m => m[1]);
out.heads = heads();
out.status = document.getElementById('sym-status').textContent;
document.getElementById('f-search').value = 'xa';
ev('renderSymbols()');
out.narrowed = heads();
await new Promise(r => setTimeout(r, 400));
out.asked = ctx.__sent.filter(m => m.type === 'search').map(m => m.names);
msg({{type: 'symbols_update', symbols: [['XAGUSD', 'Silver', 'Metals\\\\Spot Metals']],
           read: 3, total: 4, done: false}});
out.after = heads();
fire('click', {{dataset: {{act: 'pick', symbol: 'XAUUSD'}}}});
out.picked = ctx.__sent.filter(m => m.type === 'pick');
""")
    assert result["topLevelError"] is None
    assert result["heads"] == ["Forex\\Fx Majors", "Metals\\Spot Metals", "Group not read yet"]
    assert result["status"] == (
        "4 symbols — reading MetaTrader's groups: 2 of 4 (the ones shown first)"
    )
    assert result["narrowed"] == ["Metals\\Spot Metals", "Group not read yet"]
    assert result["asked"][-1] == ["XAGUSD"]  # the one shown and not read yet
    assert result["after"] == ["Metals\\Spot Metals"]
    assert result["picked"] == [{"type": "pick", "symbol": "XAUUSD"}]


def test_delete_asks_first_and_extend_asks_for_the_date():
    result = _panel(f"""
msg({json.dumps(_HELLO)});
msg({json.dumps(_LIST)});
const name = 'XAUUSD 2026-11-03 to 2026-11-05';
ctx.__confirmAnswer = false;
fire('click', {{dataset: {{act: 'delete', name}}}});
ctx.__confirmAnswer = true;
fire('click', {{dataset: {{act: 'delete', name}}}});
ctx.__promptAnswer = ' 2026-11-06 ';
fire('click', {{dataset: {{act: 'extend', name}}}});
out.confirms = ctx.__confirms;
out.prompts = ctx.__prompts;
out.sent = ctx.__sent.filter(m => ['delete', 'extend'].includes(m.type));
""")
    assert result["topLevelError"] is None
    assert (
        result["confirms"]
        == [
            "Delete «XAUUSD 2026-11-03 to 2026-11-05»? It moves to manual_backtests/_deleted/.",
        ]
        * 2
    )
    assert result["prompts"] == [
        [
            "Extend «XAUUSD 2026-11-03 to 2026-11-05» to a later end date (YYYY-MM-DD, after "
            "2026-11-05):",
            "2026-11-05",
        ]
    ]
    assert result["sent"] == [
        {"type": "delete", "name": "XAUUSD 2026-11-03 to 2026-11-05"},
        {"type": "extend", "name": "XAUUSD 2026-11-03 to 2026-11-05", "end": "2026-11-06"},
    ]


def test_the_jobs_show_their_progress():
    jobs = {
        "type": "jobs",
        "jobs": [
            {
                "id": 1,
                "kind": "open",
                "title": "a",
                "name": "XAUUSD 2026-11-03 to 2026-11-05",
                "state": "running",
                "text": "XAUUSD: 1m candles 2026-11 (1 of 2)",
                "done": 1,
                "total": 2,
            },
        ],
    }
    result = _panel(f"""
msg({json.dumps(jobs)});
out.html = document.getElementById('jobs').innerHTML;
out.hidden = document.getElementById('sec-jobs').hidden;
""")
    assert result["hidden"] is False
    assert "XAUUSD: 1m candles 2026-11 (1 of 2)" in result["html"]
    assert "opening it" in result["html"] and 'style="width:50%"' in result["html"]


# ---------------------------------------------------------------------------
# v1.4.0 Part 6 — a manual backtest's page: its replay bar and its charts
# ---------------------------------------------------------------------------
# The layout says "replay": "server": the page opens a socket of its own beside its
# address, shows the replay's state as the server sends it, and sends what is
# pressed.  XAUUSD on Tuesday 3 November 2026 (broker time, shown as UTC): the
# replay stands at 14:07:12.

_NOV3_1407 = 1_793_714_832_000  # 2026-11-03 14:07:12, ms
_NOV3_1400 = 1_793_714_400_000  # 2026-11-03 14:00

_MANUAL = """
ctx.__sockets = [];
ctx.WebSocket = function (url) {
  const s = {url, readyState: 1, sent: [], send(m) { this.sent.push(JSON.parse(m)); },
             close() {}};
  ctx.__sockets.push(s);
  return s;
};
ctx.__confirms = [];
ctx.__answer = true;
ctx.confirm = text => { ctx.__confirms.push(text); return ctx.__answer; };
ctx.location.pathname = '/s/ab12cd34/';
ctx.location.search = '?key=k';
ctx.__layout = {title: 'XAUUSD 2026-11-03', theme: 'dark', sync: {time: true, crosshair: true},
  stackUpright: true, rows: [['v1'], ['v2']],
  views: [{id: 'v1', title: 'XAUUSD 1m'}, {id: 'v2', title: 'XAUUSD 15m'}],
  replay: 'server', sizes: null};
ctx.fetch = async () => ({json: async () => JSON.parse(JSON.stringify(ctx.__layout))});
"""


def _filled(text: str, **values: int) -> str:
    """*text* with each ``$NAME`` in it replaced by its value (a script's braces stay)."""
    for name, value in values.items():
        text = text.replace("$" + name, str(value))
    return text


_MANUAL_SETTLE = _SETTLE + _filled(
    """
const sock = ctx.__sockets[0];
const tell = msg => sock.onmessage({data: JSON.stringify(msg)});
const sent = () => sock.sent.splice(0);
const STATE = {type: 'replay', clock: $CLOCK - 1, start: $START, end: $END, playing: false,
  speed: 10,
  speeds: [1, 2, 5, 10, 30, 60, 300, 900, 3600], step: '1m', steps: ['tick', '1m', '15m'],
  pause: true, status: '', waiting: false,
  charts: {v1: {title: 'XAUUSD 1m', timeframe: '1m', drawings: 0, indicators: 0},
           v2: {title: 'XAUUSD 15m', timeframe: '15m', drawings: 3, indicators: 1}}};
tell({type: 'access', edit: true});
tell(STATE);
const text = id => document.getElementById(id).textContent;
const key = (code, k, shift = false, target = document.body) =>
  fire('keydown', target, {code, key: k, shiftKey: shift, preventDefault() {}});
""",
    CLOCK=_NOV3_1407,
    START=_NOV3_1400 - 14 * 3_600_000,
    END=_NOV3_1400 + 10 * 3_600_000 - 1,
)


def _manual(body: str, extra: str = "") -> dict:
    return _run(PAGE_HTML, _MANUAL_SETTLE + body, extra_globals=_MANUAL + extra)


def test_a_manual_backtests_page_opens_its_own_socket_and_shows_the_replays_state():
    result = _manual("""
out.url = sock.url;
out.manual = ev('manual');
out.body = document.body._cls.has('manual');
out.clock = text('mb-clock');
out.play = text('mb-play');
out.speed = document.getElementById('mb-speed').value;
out.speeds = document.getElementById('mb-speed').children.map(o => o.textContent);
out.size = document.getElementById('mb-size').value;
out.sizes = document.getElementById('mb-size').children.map(o => o.value);
out.pause = document.getElementById('mb-pause').checked;
out.xs = queryAll('.cell-x').length;
tell(Object.assign({}, STATE, {playing: true, status: 'Paused: #1 buy limit filled at 3899.31'}));
out.playing = [text('mb-play'), text('mb-status')];
""")
    assert result["topLevelError"] is None
    assert result["url"] == "ws://vps.example:9100/s/ab12cd34/ws?view=page&key=k"
    assert result["manual"] is True and result["body"] is True
    assert result["clock"] == "Tue 2026-11-03 14:07:12"
    assert result["play"] == "▶"
    assert (result["speed"], result["size"], result["pause"]) == ("10", "1m", True)
    assert result["speeds"] == ["×1", "×2", "×5", "×10", "×30", "×60", "×300", "×900", "×3600"]
    assert result["sizes"] == ["tick", "1m", "15m"]
    assert result["xs"] == 2  # each chart has its ✕
    assert result["playing"] == ["⏸", "Paused: #1 buy limit filled at 3899.31"]


def test_a_plain_chart_page_opens_no_socket_of_its_own():
    result = _run(
        PAGE_HTML,
        _SETTLE + """
out.sockets = ctx.__sockets.length;
out.manual = ev('manual');
out.xs = queryAll('.cell-x').length;
""",
        extra_globals=_MANUAL + _LAYOUT,
    )
    assert result == {"topLevelError": None, "sockets": 0, "manual": False, "xs": 0}


def test_the_bars_controls_send_what_is_pressed():
    result = _manual("""
sent();
ev('manualPlay')();
ev('manualStep')();
ev('manualSpeed')('300');
ev('manualSize')('15m');
ev('manualPauseSwitch')(false);
tell(Object.assign({}, STATE, {playing: true}));
ev('manualPlay')();
out.sent = sent();
""")
    assert result["sent"] == [
        {"type": "play"},
        {"type": "step"},
        {"type": "speed", "speed": 300},
        {"type": "size", "size": "15m"},
        {"type": "pause_switch", "on": False},
        {"type": "pause"},
    ]


def test_space_and_shift_right_play_and_step_from_the_page_and_from_its_charts():
    result = _manual("""
sent();
key('Space', ' ');
key('ArrowRight', 'ArrowRight', true);
key('Space', ' ', false, {tagName: 'INPUT'});       // typing: left alone
fromFrame('v2', {t: 'replay-key', key: 'step'});
fromFrame('v1', {t: 'replay-key', key: 'play'});
out.sent = sent();
""")
    assert result["sent"] == [
        {"type": "play"},
        {"type": "step"},
        {"type": "step"},
        {"type": "play"},
    ]


def test_go_to_reads_its_field_in_the_zone_shown_and_an_earlier_time_asks_first():
    result = _manual(
        _filled(
            """
sent();
ev('manualGotoOpen')();
out.field = document.getElementById('mb-goto-at').value;
document.getElementById('mb-goto-at').value = '2026-11-03T14:30';
ev('manualGotoSubmit')();
out.later = sent();
tell({type: 'back_preview', to: $BACK1, actions: 1, positions: 1});
out.back = sent();
ctx.__answer = false;
tell({type: 'back_preview', to: $BACK2, actions: 2, positions: 0});
out.declined = sent();
out.confirms = ctx.__confirms;
// a chart that shows Tehran's time: the clock and the field follow it
fromFrame('v1', {t: 'zones', source: 'UTC', display: 'Asia/Tehran'});
out.tehran = text('mb-clock');
document.getElementById('mb-goto-at').value = '2026-11-03T18:00';
ev('manualGotoSubmit')();
out.fromTehran = sent();
""",
            BACK1=_NOV3_1400,
            BACK2=_NOV3_1400 - 86_400_000,
        )
    )
    assert result["topLevelError"] is None
    assert result["field"] == "2026-11-03T14:07"
    assert result["later"] == [{"type": "goto", "to": _NOV3_1400 + 30 * 60_000}]
    assert result["back"] == [{"type": "goto", "to": _NOV3_1400, "confirm": True}]
    assert result["declined"] == []
    assert result["confirms"] == [
        "Going back to 14:00 removes 1 position and 1 action.",
        "Going back to 2026-11-02 14:00 removes no position and 2 actions.",
    ]
    assert result["tehran"] == "Tue 2026-11-03 17:37:12"
    assert result["fromTehran"] == [{"type": "goto", "to": _NOV3_1400 + 30 * 60_000}]


def test_charts_are_added_from_the_menu_and_removed_by_their_x_asking_first():
    result = _manual("""
sent();
ev('toggleAddMenu')();
out.open = document.getElementById('add-menu')._cls.has('open');
out.choices = document.getElementById('add-menu').children.map(b => b.textContent);
ev('addChart')('3m');
out.added = sent();
out.closed = document.getElementById('add-menu')._cls.has('open');
ev('removeChart')('v2');                  // 3 drawings and an indicator: asks
ev('removeChart')('v1');                  // nothing of the viewer's: does not
out.removed = sent();
out.confirms = ctx.__confirms;
""")
    assert result["open"] is True
    assert result["choices"] == [
        "1m",
        "3m",
        "5m",
        "15m",
        "30m",
        "1h",
        "2h",
        "4h",
        "6h",
        "8h",
        "12h",
        "1d",
        "3d",
        "1w",
    ]
    assert result["added"] == [{"type": "add_chart", "timeframe": "3m"}]
    assert result["closed"] is False
    assert result["removed"] == [
        {"type": "remove_chart", "view": "v2"},
        {"type": "remove_chart", "view": "v1"},
    ]
    assert result["confirms"] == ["Remove XAUUSD 15m with its 3 drawings and 1 indicator?"]


def test_a_page_without_the_key_sends_nothing_and_says_why():
    result = _manual("""
tell({type: 'access', edit: false});
sent();
ev('manualPlay')();
key('ArrowRight', 'ArrowRight', true);
ev('addChart')('5m');
ev('removeChart')('v2');
out.sent = sent();
out.looker = document.body._cls.has('looker');
out.status = text('mb-status');
""")
    assert result["sent"] == []
    assert result["looker"] is True
    assert result["status"] == "This page only looks: open it with its key."


def test_on_a_wide_screen_the_arrangement_is_the_backtests_and_charts_keep_their_frames():
    result = _manual(
        """
// this browser kept an arrangement of its own for both shapes
ctx.__store['atk.page.layout.v2'] = JSON.stringify(
  {rows: {wide: [['v2', 'v1']], upright: [['v2'], ['v1']]}});
out.wide = ev('rowsFor')('wide');
out.upright = ev('rowsFor')('upright');
sent();
ev('saveSizes')();
ev('arrangeReset')();
out.sent = sent().map(m => m.type === 'sizes' ? {type: 'sizes', rows: m.sizes.rows.length,
                                                  cells: Object.keys(m.sizes.cells)} : m);
out.store = JSON.parse(ctx.__store['atk.page.layout.v2']).sizes || null;
// the server adds a chart beside v1: only its frame is made
const before = queryAll('iframe').slice();
ctx.__layout.rows = [['v1', 'v3'], ['v2']];
ctx.__layout.views.push({id: 'v3', title: 'XAUUSD 3m'});
tell({type: 'layout_changed'});
await new Promise(r => setTimeout(r, 20));
out.frames = queryAll('iframe').length;
out.kept = before.every(f => queryAll('iframe').includes(f));
out.rows = ev('rowsNow');
// and takes v2 off
ctx.__layout.rows = [['v1', 'v3']];
ctx.__layout.views = ctx.__layout.views.filter(v => v.id !== 'v2');
tell({type: 'layout_changed'});
await new Promise(r => setTimeout(r, 20));
out.after = [ev('rowsNow'), queryAll('iframe').length];
""",
        extra=_STORAGE,
    )
    assert result["topLevelError"] is None
    assert result["wide"] == [["v1"], ["v2"]]  # the backtest's, not the browser's
    assert result["upright"] == [["v2"], ["v1"]]  # the phone's stays the browser's
    assert result["sent"] == [
        {"type": "sizes", "rows": 2, "cells": ["v1", "v2"]},
        {"type": "arrange", "reset": True},
    ]
    assert result["store"] is None  # nothing written in the browser
    assert result["frames"] == 3 and result["kept"] is True
    assert result["rows"] == [["v1", "v3"], ["v2"]]
    assert result["after"] == [[["v1", "v3"]], 3]


# index.html — a chart of a manual backtest: its init, its candles, its keys

_REPLAY_CHART = """
ctx.__ts = [];
ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: () => {
  const chart = makeChartStub();
  const ts = chart.timeScale();
  const calls = [];
  ctx.__ts.push(calls);
  ts.fitContent = () => calls.push(['fit']);
  ts.scrollToRealTime = () => calls.push(['real']);
  ts.applyOptions = o => calls.push(['spacing', o.barSpacing]);
  ts.options = () => ({barSpacing: 9});
  ts.setVisibleRange = r => calls.push(['range', r.from, r.to]);
  return chart;
}});
"""

_REPLAY_INIT = """
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
const T = 1793714340;
const bars = [];
for (let i = 0; i < 10; i++) bars.push({time: T + i * 60, open: 3900 + i, high: 3902 + i,
                                        low: 3899 + i, close: 3901 + i, volume: 100});
const ema = {name: 'EMA(3)', data: bars.slice(0, 9).map(b => ({time: b.time, value: b.close})),
             color: '#2962ff', overlay: true, pane: 0, lineWidth: 1, seriesType: 'line',
             group: 'EMA(3)'};
const init = (extra = {}) => ev('handleMsg')(Object.assign({type: 'init', title: 'XAUUSD 1m',
  bars: bars.slice(), indicators: [ema], drawings: [], sourceTimeframe: '1m',
  displayTimeframe: null, timeframes: ['1m', '3m'], serverReplay: true}, extra));
const calls = () => ctx.__ts[ctx.__ts.length - 1];
"""


def test_a_replay_chart_opens_on_its_newest_candles_and_keeps_the_viewers_zoom():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
out.first = calls().slice();
out.replayButton = [document.getElementById('rp-btn').style.display,
                    document.getElementById('rp-sep').style.display];
const stub = mainChartStub();
stub._state.logical = {from: 2, to: 6};                 // zoomed in, scrolled back
stub._state.range = {from: T + 120, to: T + 360};
init();
out.back = calls().slice();
mainChartStub()._state.logical = {from: 4, to: 9.4};    // the newest candle in sight
mainChartStub()._state.range = {from: T + 240, to: T + 540};
init();
out.edge = calls().slice();
init({serverReplay: false});                             // any other chart: fitted
out.plain = calls().slice();
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["first"] == [["real"]]
    assert result["replayButton"] == ["none", "none"]
    assert result["back"] == [["spacing", 9], ["range", 1793714460, 1793714700]]
    assert result["edge"] == [["spacing", 9], ["real"]]
    assert result["plain"] == [["fit"]]


def test_a_replay_chart_takes_its_candles_and_indicator_points_as_they_come():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
const series = ev('mainSeries');
const line = ev('indMeta')['EMA(3)'].series;
const updates = () => series.update._calls.length;
ev('handleMsg')({type: 'candles', clock: (T + 600) * 1000 + 30000,
  bars: [{time: T + 540, open: 3909, high: 3912, low: 3908, close: 3911.5, volume: 100},
         {time: T + 600, open: 3911, high: 3913, low: 3910.5, close: 3912, volume: 12}],
  points: {'EMA(3)': [{time: T + 540, value: 3910.2}]}});
out.bars = ev('allBars').length;
out.last = ev('allBars').slice(-2).map(b => [b.time - T, b.close]);
out.updates = updates();
out.points = line.update._calls.map(p => [p.time - T, p.value]);
out.legend = document.getElementById('oi-c').innerHTML.includes('3,912.00');
ev('handleMsg')({type: 'candles', bars: [{time: T + 120, open: 1, high: 1, low: 1, close: 1}],
                 points: {'EMA(3)': [{time: T + 60, value: 1}]}});      // older: not drawn
out.after = [ev('allBars').length, updates(), line.update._calls.length,
             ev('allBars')[2].close];
out.countdown = (ev('venueDelta = 0'), ev('countdownNow')());
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["bars"] == 11
    assert result["last"] == [[540, 3911.5], [600, 3912]]
    assert result["updates"] == 2
    assert result["points"] == [[540, 3910.2]]
    assert result["legend"] is True
    assert result["after"] == [11, 2, 1, 3903]
    assert result["countdown"] is None  # the replay's clock is not the feed's


def test_a_replay_chart_answers_each_update_at_the_next_frame_drawn_or_not():
    """The server holds a chart's next update until the page answers the last one, so
    a page slower than the replay gets the newest state instead of a backlog."""
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
await new Promise(r => setTimeout(r, 5));
ctx.__sent.length = 0;
ev('handleMsg')({type: 'candles', clock: (T + 600) * 1000,
  bars: [{time: T + 600, open: 3911, high: 3913, low: 3910.5, close: 3912, volume: 12}],
  points: {}});
out.at_once = ctx.__sent.slice();                     // not before the frame
await new Promise(r => setTimeout(r, 5));
out.after_frame = ctx.__sent.splice(0);
ev('handleMsg')({type: 'candles', bars: [{time: T + 120, open: 1, high: 1, low: 1, close: 1}],
                 points: {}});                        // older: nothing drawn, still answered
ev('handleMsg')({type: 'add_drawing', drawing: {type: 'hline', id: 'h1', price: 3905}});
await new Promise(r => setTimeout(r, 5));
out.older = ctx.__sent.splice(0);
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["at_once"] == []
    assert result["after_frame"] == [{"type": "ack"}]
    assert result["older"] == [{"type": "ack"}]  # one: a drawing is not answered


def test_the_page_answers_each_replay_state_at_the_next_frame():
    result = _manual("""
await new Promise(r => setTimeout(r, 5));
sent();
tell(Object.assign({}, STATE, {clock: STATE.clock + 60000}));
out.at_once = sent();
await new Promise(r => setTimeout(r, 5));
out.after_frame = sent();
out.clock = text('mb-clock');
tell({type: 'layout_changed'});
await new Promise(r => setTimeout(r, 25));
out.layout = sent().filter(m => m.type === 'ack');
""")
    assert result["topLevelError"] is None
    assert result["at_once"] == []
    assert result["after_frame"] == [{"type": "ack"}]
    assert result["clock"] == "Tue 2026-11-03 14:08:12"
    assert result["layout"] == []


def test_clear_tells_the_server_of_the_viewers_drawings_only():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init({drawings: [
  {type: 'trendline', id: 'tline_1', time1: T, price1: 1, time2: T + 60, price2: 2,
   source: 'user'},
  {type: 'box', id: 'zone', time1: T, price1: 1, time2: T + 60, price2: 2, locked: false,
   source: 'server'}]});
ctx.__sent.length = 0;
ev('clearDrawings')();
out.sent = ctx.__sent.slice();
out.left = Object.keys(ev('drawings'));
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["sent"] == [{"type": "drawing_deleted", "id": "tline_1"}]
    assert result["left"] == []


def test_in_a_page_a_replay_chart_passes_space_and_shift_right_to_the_page():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
ctx.__toParent.length = 0;
const key = (code, k, shift = false, target = document.body) =>
  fire('keydown', target, {code, key: k, shiftKey: shift, preventDefault() {}});
key('Space', ' ');
key('ArrowRight', 'ArrowRight', true);
key('Space', ' ', false, {tagName: 'INPUT'});
out.toPage = ctx.__toParent.filter(m => m.t === 'replay-key');
init({serverReplay: false});
ctx.__toParent.length = 0;
key('Space', ' ');
out.plain = ctx.__toParent.filter(m => m.t === 'replay-key');
""",
        extra_globals=_REPLAY_CHART + _EMBED.replace("view=v2", "view=v1"),
    )
    assert result["topLevelError"] is None
    assert result["toPage"] == [
        {"view": "v1", "t": "replay-key", "key": "play"},
        {"view": "v1", "t": "replay-key", "key": "step"},
    ]
    assert result["plain"] == []


# ---------------------------------------------------------------------------
# v1.4.0 Part 7 — trading on a manual backtest's page: the toolbox, the order
# ticket, «Place by lines», and the lines of every position and order
# ---------------------------------------------------------------------------
# The page as Part 6's tests open it, its replay at 14:07:12; the server's state
# now carries the account, the positions, the orders and the last tick's quote.

_TRADING = """
tell({type: 'trading', symbol: 'XAUUSD', digits: 2, point: 0.01, contract: 100,
      volume_min: 0.01, volume_step: 0.01, volume_max: 100, currency: 'USD', leverage: 100,
      default_size: ['lots', 0.2]});
const POSITION = {ticket: 1, time: $NOV3_1407 - 15000, side: 'buy', kind: 'limit', lots: 0.1,
  lots_opened: 0.2, price: 3899.31, stop_loss: 3899.31,
  targets: [[3901.31, 0.5], [3903.31, 1.0]], targets_hit: 1, rules: [true, false],
  price_now: 3902.8, profit: 34.9, r: 0.8725};
const ORDER = {ticket: 2, time: $NOV3_1407 - 5000, side: 'sell', kind: 'stop', lots: 0.3,
  price: 3895.5, stop_loss: 3898.0, targets: [[3890.0, 1.0]], rules: [false, false],
  expiry: null, price_now: 3899.83};
const TRADED = Object.assign({}, STATE, {
  quote: {bid: 3899.83, ask: 3900.13}, positions: [POSITION], orders: [ORDER],
  account: {balance: 10020.0, equity: 10054.9, margin: 389.93, free_margin: 9664.97}});
const asked = type => sock.sent.filter(m => m.type === type);
const lastOf = type => { const a = asked(type); return a[a.length - 1]; };
const tick = ms => new Promise(r => setTimeout(r, ms));
"""


def _trading(body: str) -> dict:
    return _manual(_filled(_TRADING, NOV3_1407=_NOV3_1407) + body)


def test_the_toolbox_is_built_from_the_replays_state():
    result = _trading("""
tell(TRADED);
const rows = ev('tbRows');
out.keys = Object.keys(rows);
const cells = key => rows[key]._cells.map(c => c.textContent);
out.position = cells('p1');
out.order = cells('o2');
out.hit = rows.p1._cells[6].className;
out.profit = rows.p1._cells[10].className;
out.foot = document.getElementById('tb-foot').textContent;
out.buttons = [rows.p1._buttons.map(b => b.textContent), rows.o2._buttons.map(b => b.textContent)];
tell(Object.assign({}, TRADED, {orders: []}));
out.after = Object.keys(ev('tbRows'));
""")
    assert result["topLevelError"] is None
    assert result["keys"] == ["p1", "o2"]
    assert result["position"] == [
        "#1", "11-03 14:06:57", "buy", "0.1 / 0.2", "3899.31", "3899.31",
        "3901.31 · 50 %", "3903.31", "", "3902.80", "$34.90", "+0.87R", "",
    ]  # fmt: skip
    assert result["order"] == [
        "#2", "11-03 14:07:07", "sell stop", "0.3", "3895.50", "3898.00", "3890.00", "", "",
        "3899.83", "", "", "",
    ]  # fmt: skip
    assert result["hit"] == "tb-hit"  # TP1 reached: struck through
    assert result["profit"] == "tb-pos"
    assert result["foot"] == (
        "Balance $10,020.00 · Equity $10,054.90 · Margin $389.93 · Free margin $9,664.97"
    )
    assert result["buttons"] == [["Modify…", "Close part…", "½", "✕"], ["Modify…", "✕"]]
    assert result["after"] == ["p1"]


def test_a_rows_buttons_and_dialogs_send_what_they_say():
    result = _trading("""
tell(TRADED);
sent();
const rows = ev('tbRows');
rows.p1._buttons[2].onclick();                              // ½ of 0.1 lots
rows.o2._buttons[1].onclick();                              // ✕ on an order cancels it
rows.p1._buttons[1].onclick();                              // «Close part…»
document.getElementById('dlg-amount').value = '30';         // 30 % of 0.1 → 0.03
document.getElementById('dlg-ok').onclick();
const part = lastOf('close');
tell({type: 'refused', id: part.id, text: '0.03 lots is more than is open'});
out.partError = document.getElementById('dlg-err').textContent;
rows.p1._buttons[0].onclick();                              // «Modify…»: TP1 was reached
out.tp1Disabled = document.getElementById('dlg-tp1').disabled === true;
document.getElementById('dlg-sl').value = '3900.00';
document.getElementById('dlg-tp2').value = '3904.00';
document.getElementById('dlg-ok').onclick();
const modify = lastOf('modify');
tell({type: 'done', id: modify.id, action: 'modify', ticket: 1});
out.closed = !document.getElementById('dlg-veil').classList.contains('open');
out.sent = sent().map(m => { const c = Object.assign({}, m); delete c.id; return c; });
""")
    assert result["topLevelError"] is None
    assert result["sent"] == [
        {"type": "close", "ticket": 1, "lots": 0.05},
        {"type": "cancel", "ticket": 2},
        {"type": "close", "ticket": 1, "lots": 0.03},
        {"type": "modify", "ticket": 1, "changes": {
            "stop_loss": 3900.0, "targets": [[3904.0, 1]],
            "stop_to_entry_after_tp1": True, "stop_to_tp1_after_tp2": False}},
    ]  # fmt: skip
    assert result["partError"] == "0.03 lots is more than is open"
    assert result["tp1Disabled"] is True
    assert result["closed"] is True


def test_half_and_double_keep_lots_on_the_step_and_the_rest_halve_and_double():
    result = _trading("""
const size = () => document.getElementById('tk-size').value;
out.start = [document.getElementById('tk-size-m').value, size()];
ev('tkSize')(0.5); out.half = size();
ev('tkSize')(0.5); ev('tkSize')(0.5); ev('tkSize')(0.5); out.floor = size();   // 0.01 at least
ev('tkSize')(2); ev('tkSize')(2); out.double = size();
document.getElementById('tk-size').value = '0.03';
ev('tkSize')(0.5); out.odd = size();                                          // down to the step
document.getElementById('tk-size-m').value = 'risk_percent';
document.getElementById('tk-size').value = '1';
ev('tkSize')(0.5); out.risk = size();
ev('tkSize')(2); ev('tkSize')(2); out.risk2 = size();
""")
    assert result["topLevelError"] is None
    assert result["start"] == ["lots", "0.2"]
    assert result["half"] == "0.1"
    assert result["floor"] == "0.01"
    assert result["double"] == "0.04"
    assert result["odd"] == "0.01"
    assert (result["risk"], result["risk2"]) == ("0.5", "2")


def test_the_ticket_shows_the_servers_preview_or_its_refusal():
    result = _trading("""
tell(TRADED);
await tick(5);
sent();
document.getElementById('tk-sl').value = '3897.13';
document.getElementById('tk-tp1').value = '2';
document.getElementById('tk-tp1-u').value = 'R';
ev('tkChanged')();
await tick(200);
const ask = lastOf('preview');
out.order = Object.assign({}, ask.order);
tell({type: 'preview', id: ask.id, entry: 3900.13, lots: 0.2, target_lots: [null],
      margin: 780.03, commission: 0, risk: 60.0, target_r: [2.0], balance: 10020.0});
out.preview = document.getElementById('tk-preview').textContent;
out.place = document.getElementById('tk-place').textContent;
document.getElementById('tk-size').value = '0.015';
ev('tkChanged')();
await tick(200);
const second = lastOf('preview');
tell({type: 'preview', id: second.id,
      refused: '0.015 lots is not a multiple of the lot step 0.01'});
out.refused = [document.getElementById('tk-preview').textContent,
               document.getElementById('tk-preview').classList.contains('bad')];
""")
    assert result["topLevelError"] is None
    # TP1 in R goes as an R: it counts from the fill (Q7.6 a); the stop typed as a price
    # stays a price
    assert result["order"] == {
        "side": "buy", "kind": "market", "price": None, "size": ["lots", 0.2],
        "stop_loss": 3897.13, "targets": [[{"r": 2}, 1]], "stop_to_entry_after_tp1": False,
        "stop_to_tp1_after_tp2": False, "expiry": None,
    }  # fmt: skip
    assert result["preview"] == ("0.2 lots · risk $60.00 (0.60 %) · margin $780.03 · TP1 2.00R")
    assert result["place"] == "Buy 0.2"
    assert result["refused"] == ["0.015 lots is not a multiple of the lot step 0.01", True]


def test_a_market_orders_points_and_r_go_as_distances_from_its_fill_a_limits_as_prices():
    """Q7.6 (a), the check of P7.3: counted from the price the page showed, a market
    buy's «S/L 200 points, TP1 2R» filled a tick later had its stop 0.57 from the fill.
    A market order's go to the server as distances, which counts them from its fill; a
    limit's count from its own price, as before."""
    result = _trading("""
tell(TRADED);
await tick(5);
sent();
const put = (id, v) => { document.getElementById(id).value = v; };
put('tk-sl', '200'); put('tk-sl-u', 'points');
put('tk-tp1', '2'); put('tk-tp1-u', 'R');
put('tk-tp2', '600'); put('tk-tp2-u', 'points');
ev('tkChanged')();
await tick(200);
out.market = Object.assign({}, lastOf('preview').order);
ev('tkKind')('limit');
put('tk-price', '3899.00');
ev('tkChanged')();
await tick(200);
out.limit = Object.assign({}, lastOf('preview').order);
""")
    assert result["topLevelError"] is None
    assert result["market"]["stop_loss"] == {"from_fill": 2}
    assert result["market"]["targets"] == [[{"r": 2}, 0.5], [{"from_fill": 6}, 1]]
    assert result["limit"]["stop_loss"] == 3897.0
    assert result["limit"]["targets"] == [[3903.0, 0.5], [3905.0, 1]]


def test_place_by_lines_arms_the_charts_and_the_ticket_and_the_lines_follow_each_other():
    result = _trading("""
tell(TRADED);
sent(); clearAll();
ev('tkKind')('limit');
ev('tkLinesArm')();
const atr = lastOf('atr');
tell({type: 'atr', id: atr.id, atr: {v1: 1.53, v2: 5.85}, clock: STATE.clock});
out.armed = ['v1', 'v2'].map(id => win(id)._posted.filter(m => m.t === 'lines-arm')
                                                .map(m => [m.side, m.atr]));
clearAll();
fromFrame('v2', {t: 'lines-placed', price: 3896.5});          // a click on the 15m chart
const fields = () => ['tk-price', 'tk-sl', 'tk-tp1'].map(id => document.getElementById(id).value);
out.placed = [ev('tk.kind'), ...fields()];
out.disarmed = win('v1')._posted.map(m => m.t);
const linesOf = id => {
  const p = win(id)._posted.filter(m => m.t === 'lines-set');
  return p.length ? p[p.length - 1].lines.map(l => [l.which, l.price]) : null;
};
out.lines = linesOf('v2');
fromFrame('v2', {t: 'lines-moved', which: 'entry', price: 3902.0});   // over the ask: a stop
out.crossed = [ev('tk.kind'), document.getElementById('tk-price').value, linesOf('v2')[0]];
fromFrame('v2', {t: 'lines-moved', which: 'sl', price: 3896.0});
out.stop = document.getElementById('tk-sl').value;
document.getElementById('tk-tp1').value = '3910.00';                    // typed: the line moves
ev('tkChanged')();
out.typed = linesOf('v2');
fromFrame('v1', {t: 'lines-moved', which: 'sl', price: 1});              // not the chart's lines
out.ignored = document.getElementById('tk-sl').value;
sent();
fire('keydown', {tagName: 'DIV', id: ''}, {key: 'Enter', preventDefault() {}});
out.placedOrder = Object.assign({}, lastOf('place').order);
fromFrame('v2', {t: 'ticket-key', key: 'escape'});
out.cleared = [ev('tk.lines'), win('v2')._posted.some(m => m.t === 'lines-clear')];
""")
    assert result["topLevelError"] is None
    assert result["armed"] == [[["buy", 1.53]], [["buy", 5.85]]]
    assert result["placed"] == ["limit", "3896.50", "3890.65", "3908.20"]
    assert result["disarmed"] == ["lines-disarm"]
    assert result["lines"] == [["entry", 3896.5], ["sl", 3890.65], ["tp1", 3908.2]]
    assert result["crossed"] == ["stop", "3902.00", ["entry", 3902.0]]
    assert result["stop"] == "3896.00"
    assert result["typed"] == [["entry", 3902.0], ["sl", 3896.0], ["tp1", 3910.0]]
    assert result["ignored"] == "3896.00"
    assert result["placedOrder"]["kind"] == "stop"
    assert result["placedOrder"]["price"] == 3902.0
    assert result["placedOrder"]["stop_loss"] == 3896.0
    assert result["placedOrder"]["targets"] == [[3910.0, 1]]
    assert result["cleared"] == [None, True]


def test_a_chart_with_too_few_candles_puts_the_stop_one_percent_away_and_says_so():
    result = _trading("""
tell(TRADED);
ev('tkKind')('limit');
ev('tkLinesArm')();
const atr = lastOf('atr');
tell({type: 'atr', id: atr.id, atr: {v1: null, v2: 5.85}, clock: STATE.clock});
fromFrame('v1', {t: 'lines-placed', price: 3950.0});        // over the ask: a buy stop
out.fields = [ev('tk.kind'), document.getElementById('tk-sl').value,
              document.getElementById('tk-tp1').value];
out.msg = document.getElementById('tk-msg').textContent;
""")
    assert result["topLevelError"] is None
    assert result["fields"] == ["stop", "3910.50", "4029.00"]
    assert result["msg"] == "Not enough candles on this chart for ATR(14): the stop is 1 % away."


def test_a_page_without_the_key_trades_nothing():
    result = _trading("""
tell(TRADED);
tell({type: 'access', edit: false});
sent();
ev('tkPlace')();
ev('tbRows').p1._buttons[3].onclick();
ev('tkLinesArm')();
out.sent = sent();
out.said = text('mb-status');
""")
    assert result["topLevelError"] is None
    assert result["sent"] == []
    assert result["said"] == "This page only looks: open it with its key."


# The dock's divider (fixed 2026-12-10).  The charts above it are frames, and a frame
# takes the pointer once it crosses into it: dragged up, the divider stopped at the first
# chart, so the dock could only be made lower.  While it drags, the frames let the pointer
# through, as they do for the charts' own dividers.

_DOCK = """
// a browser's document forgets a listener; the stub's could not
document.removeEventListener = (type, fn) => {
  const list = docListeners[type] || [];
  if (list.includes(fn)) list.splice(list.indexOf(fn), 1);
};
const dock = document.getElementById('tdock');
dock.getBoundingClientRect = () => ({left: 0, top: 560, width: 1200, height: 300});
const frames = () => queryAll('iframe').map(f => f.style.pointerEvents);
const stored = () => JSON.parse(ctx.__store['atk.manual.dock.v1'] || 'null');
"""

# the page reaches this browser's storage as `localStorage`, which is the window's
_DOCK_STORAGE = _STORAGE + "ctx.localStorage = ctx.window.localStorage;\n"


def test_the_docks_divider_drags_up_over_the_charts_and_down_over_the_dock():
    result = _manual(
        _DOCK + """
out.first = dock.style.height;
let prevented = false;
ev('dockDragStart')({clientY: 560, preventDefault() { prevented = true; }});
out.during = frames();
fire('pointermove', document.body, {clientY: 360});     // up, the pointer over a chart
out.up = [dock.style.height, stored()];
fire('pointermove', document.body, {clientY: 660});     // down, over the dock
out.down = [dock.style.height, stored()];
fire('pointerup', document.body, {clientY: 660});
out.after = frames();
fire('pointermove', document.body, {clientY: 100});     // the drag is over
out.over = dock.style.height;
out.prevented = prevented;
""",
        _DOCK_STORAGE,
    )
    assert result["topLevelError"] is None
    assert result["first"] == "300px"
    assert result["during"] == ["none", "none"]  # the charts let the pointer through
    assert result["up"] == ["500px", {"height": 500, "folded": False}]
    assert result["down"] == ["200px", {"height": 200, "folded": False}]
    assert result["after"] == ["", ""]  # and take it again once the divider is let go
    assert result["over"] == "200px"
    assert result["prevented"] is True


def test_a_cancelled_drag_of_the_docks_divider_gives_the_charts_the_pointer_back():
    result = _manual(
        _DOCK + """
ev('dockDragStart')({clientY: 560, preventDefault() {}});
fire('pointermove', document.body, {clientY: 460});
fire('pointercancel', document.body, {});                // a finger's drag the browser took
out.after = frames();
fire('pointermove', document.body, {clientY: 100});
out.height = dock.style.height;
""",
        _DOCK_STORAGE,
    )
    assert result["topLevelError"] is None
    assert result["after"] == ["", ""]
    assert result["height"] == "400px"  # where the drag was, not where the pointer went after


class _Inside(HTMLParser):
    """The ids of the elements inside the one with id *outer*, in their order."""

    _VOID = {"input", "br", "img", "hr", "meta", "link", "source", "wbr", "col", "area"}

    def __init__(self, outer: str):
        super().__init__()
        self.outer, self.depth, self.ids = outer, 0, []

    def handle_starttag(self, tag, attrs):
        found = dict(attrs).get("id")
        if self.depth:
            if found:
                self.ids.append(found)
            if tag not in self._VOID:
                self.depth += 1
        elif found == self.outer:
            self.depth = 1

    def handle_endtag(self, tag):
        if self.depth and tag not in self._VOID:
            self.depth -= 1


def test_the_divider_takes_a_finger_and_the_tickets_last_lines_stay_in_view():
    """A string check (Chromium was looked at for the rest): the divider listens for any
    pointer and keeps a finger's drag from scrolling; the ticket's preview, «Place by lines»,
    the place button and its message sit together at the ticket's bottom, kept in view while
    its fields scroll above them."""
    html = PAGE_HTML.read_text(encoding="utf-8")
    assert '<div id="tsplit" onpointerdown="dockDragStart(event)"' in html
    assert re.search(r"#tsplit\{[^}]*touch-action:none", html)
    inside = _Inside("tk-foot")
    inside.feed(html)
    assert inside.ids == ["tk-preview", "tk-lines", "tk-unlines", "tk-place", "tk-msg"]
    assert re.search(r"#ticket\{[^}]*overflow:auto", html)
    assert re.search(r"#tk-foot\{[^}]*position:sticky;bottom:0;background:var\(--bg\)", html)


# The chart's side: a trade's lines are the program's, dragged with the key; the
# ticket's lines are the page's and never reach the server.

_TRADE_LINE = (
    "{type: 'hline', id: 't1_sl', price: 3897.31, color: '#ef5350', lineWidth: 1, "
    "lineStyle: 0, label: '#1 S/L', labelAlign: 'left', locked: false, source: 'server', "
    "editable: ['price'], deletable: false}"
)


def test_a_dragged_stop_line_sends_its_change_to_the_server():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init({drawings: [LINE]});
ctx.__sent.length = 0;
const d = ev('drawings')['t1_sl'];
out.editable = [ev('mayChange')(d), ev('handleAxes')(d, 'body')];
d.price = 3896.8;                                      // where the drag left it
ev('dragState = {id: "t1_sl"}');
fire('mouseup', document);
out.sent = ctx.__sent.slice();
""".replace("LINE", _TRADE_LINE),
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["editable"] == [True, {"price": True, "time": False, "move": False}]
    assert result["sent"] == [{"type": "drawing_updated", "drawing": {
        "type": "hline", "id": "t1_sl", "price": 3896.8, "color": "#ef5350", "lineWidth": 1,
        "lineStyle": 0, "label": "#1 S/L", "labelAlign": "left", "locked": False,
        "source": "server", "editable": ["price"], "deletable": False}}]  # fmt: skip


def test_the_tickets_lines_are_the_pages_and_outlive_a_whole_new_chart():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
ctx.__sent.length = 0; ctx.__toParent.length = 0;
const shell = ev('window.parent');
const tell = data => fire('message', null, {source: shell, data});
tell({t: 'lines-set', lines: [
  {which: 'entry', price: 3896.5, label: 'Buy limit', color: '#58a6ff', drag: true},
  {which: 'sl', price: 3890.65, label: 'S/L', color: '#ef5350', drag: true}]});
const mine = () => Object.values(ev('drawings')).filter(d => d.source === 'ticket')
                         .map(d => [d.id, d.price]);
out.drawn = mine();
init();                                                 // a Go to sends the chart whole
out.kept = mine();
const sl = ev('drawings')['ticket_sl'];
sl.price = 3891.0;
ev('dragState = {id: "ticket_sl"}');
fire('mouseup', document);
out.toPage = ctx.__toParent.filter(m => m.t === 'lines-moved');
out.toServer = ctx.__sent.slice();
ev('clearDrawings')();
out.afterClear = mine();
tell({t: 'lines-clear'});
out.gone = mine();
""",
        extra_globals=_EMBED + _REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["drawn"] == [["ticket_entry", 3896.5], ["ticket_sl", 3890.65]]
    assert result["kept"] == result["drawn"]
    assert result["toPage"] == [{"view": "v2", "t": "lines-moved", "which": "sl", "price": 3891.0}]
    assert result["toServer"] == []
    assert result["afterClear"] == [["ticket_entry", 3896.5], ["ticket_sl", 3891.0]]
    assert result["gone"] == []


def test_an_armed_chart_shows_the_lines_under_the_pointer_and_a_click_tells_the_page():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
ctx.__toParent.length = 0;
const shell = ev('window.parent');
fire('message', null, {source: shell, data: {t: 'lines-arm', side: 'sell', kind: 'limit',
                                             atr: 2.0, quote: {bid: 3905, ask: 3905.3}}});
out.armed = ev('ticketArm') !== null && document.body._cls.has('ticket-arm');
const lines = ev('ticketArmLines')(3910);
out.ghost = lines.map(l => [l.which, l.price]);
ev('fromXY = () => ({time: 1793714640, price: 3910})');  // the pointer's place, magnet or not
ev('ticketArmClick')(10, 10);
out.toPage = ctx.__toParent.filter(m => m.t === 'lines-placed');
out.disarmed = ev('ticketArm') === null;
""",
        extra_globals=_EMBED + _REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["armed"] is True
    assert result["ghost"] == [["entry", 3910], ["sl", 3912.0], ["tp1", 3906.0]]
    assert result["toPage"] == [{"view": "v2", "t": "lines-placed", "price": 3910}]
    assert result["disarmed"] is True


# ---------------------------------------------------------------------------
# v1.4.0 Part 8 — the strategy on a manual backtest's charts
# ---------------------------------------------------------------------------


def test_a_charts_strategy_button_is_there_only_while_its_backtest_shows_the_strategy():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
const btn = document.getElementById('strat-btn');
const tell = m => ev('handleMsg')(m);
tell({type: 'strategy_switch', available: false, on: false});
out.off = [btn.style.display, btn._cls.has('on')];
tell({type: 'strategy_switch', available: true, on: false});
out.there = [btn.style.display, btn._cls.has('on')];
ctx.__sent.length = 0;
ev('toggleStrategy')();
out.asked = ctx.__sent.slice();
tell({type: 'strategy_switch', available: true, on: true});
out.lit = btn._cls.has('on');
ctx.__sent.length = 0;
ev('toggleStrategy')();
out.askedOff = ctx.__sent.slice();
tell({type: 'access', edit: false});
ctx.__sent.length = 0;
ev('toggleStrategy')();
out.looker = ctx.__sent.slice();
tell({type: 'strategy_switch', available: false, on: true});
out.gone = [btn.style.display, btn._cls.has('on')];
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["off"] == ["none", False]
    assert result["there"] == ["", False]
    assert result["asked"] == [{"type": "strategy", "on": True}]
    assert result["lit"] is True
    assert result["askedOff"] == [{"type": "strategy", "on": False}]
    assert result["looker"] == []  # a page without the key only looks
    assert result["gone"] == ["none", False]


# Every candle series the page makes records what it is marked with (an init makes a
# new one)
_MARKED = """
ctx.__marked = [];
{
  const made = ctx.LightweightCharts.createChart;
  ctx.LightweightCharts = autoStub('LightweightCharts', {createChart: (...a) => {
    const chart = made(...a);
    chart.addCandlestickSeries = () =>
      autoStub('candles', {setMarkers: list => ctx.__marked.push(list)});
    return chart;
  }});
}
"""


def test_a_strategys_signals_are_marked_on_their_candles_and_say_their_prices():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
Object.defineProperty(out, 'marked', {get: () => ctx.__marked[ctx.__marked.length - 1],
                                      set: v => { if (v === null) ctx.__marked.length = 0; },
                                      enumerable: true});
ev('handleMsg')({type: 'markers', markers: [
  {time: T + 180, kind: 'exit', reason: 'line taken out', price: 3903.5},
  {time: T + 60, kind: 'signal', side: 'buy', entry: 3901.25, stop: 3899.5, target: 3904.75},
  {time: T + 120, kind: 'signal', side: 'sell', entry: 3902, stop: 3903, target: null}]});
out.first = out.marked;
const cross = time => mainChartStub()._cbs.cross.forEach(
  cb => cb({time, point: {x: 30, y: 40}, seriesData: new Map()}));
cross(T + 60);
const tip = document.getElementById('mk-tip');
out.buy = [tip.textContent, tip.style.display];
cross(T + 120);
out.sell = tip.textContent;
cross(T + 180);
out.exit = tip.textContent;
cross(T + 240);
out.none = tip.style.display;
out.marked = null;
init();                                  // a Go to sends the chart whole: they stay
out.again = (out.marked || []).length;
ev('handleMsg')({type: 'markers', markers: []});
out.cleared = out.marked;
""",
        extra_globals=_REPLAY_CHART + _MARKED,
    )
    assert result["topLevelError"] is None
    T = 1793714340
    assert result["first"] == [
        {"time": T + 60, "position": "belowBar", "shape": "arrowUp", "color": "#26a69a",
         "text": ""},
        {"time": T + 120, "position": "aboveBar", "shape": "arrowDown", "color": "#ef5350",
         "text": ""},
        {"time": T + 180, "position": "aboveBar", "shape": "circle", "color": "#e3b341",
         "text": "", "size": 0.6},
    ]  # fmt: skip
    assert result["buy"] == ["Buy · entry 3901.25 · S/L 3899.50 · TP 3904.75", ""]
    assert result["sell"] == "Sell · entry 3902.00 · S/L 3903.00 · TP —"
    assert result["exit"] == "Exit · line taken out · 3903.50"
    assert result["none"] == "none"
    assert result["again"] == 3
    assert result["cleared"] == []


def test_on_a_manual_backtests_chart_clear_leaves_what_may_not_be_deleted():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init({drawings: [
  {type: 'trendline', id: 'tline_1', time1: T, price1: 1, time2: T + 60, price2: 2,
   source: 'user'},
  {type: 'trendline', id: 's:buy1', time1: T, price1: 3, time2: null, price2: 3,
   source: 'server', editable: false, deletable: false}]});
ctx.__sent.length = 0;
ev('clearDrawings')();
out.sent = ctx.__sent.slice();
out.left = Object.keys(ev('drawings'));
ev('handleMsg')({type: 'clear_drawings'});       // the server clears the chart: all go
out.cleared = Object.keys(ev('drawings'));
init({serverReplay: false, drawings: [                 // a live chart: as before 1.4.0
  {type: 'box', id: 'zone', time1: T, price1: 1, time2: T + 60, price2: 2,
   source: 'server', editable: false, deletable: false}]});
ev('clearDrawings')();
out.live = Object.keys(ev('drawings'));
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["sent"] == [{"type": "drawing_deleted", "id": "tline_1"}]
    assert result["left"] == ["s:buy1"]
    assert result["cleared"] == []
    assert result["live"] == []


def test_the_replay_bar_says_where_the_strategy_is():
    result = _manual("""
tell(Object.assign({}, STATE, {strategy: {state: 'walking', text: 'walking 2026-11-03 (40 %)'}}));
const el = document.getElementById('mb-strategy');
out.walking = [el.textContent, el._cls.has('failed')];
tell(Object.assign({}, STATE, {strategy: {state: 'failed',
  text: 'stopped at 2026-11-04 10:15: ZeroDivisionError: division by zero'}}));
out.failed = [el.textContent, el._cls.has('failed')];
tell(Object.assign({}, STATE, {strategy: {state: 'done', text: ''}}));
out.done = el.textContent;
tell(Object.assign({}, STATE, {strategy: null}));
out.none = el.textContent;
""")
    assert result["topLevelError"] is None
    assert result["walking"] == ["Strategy: walking 2026-11-03 (40 %)", False]
    assert result["failed"] == [
        "Strategy: stopped at 2026-11-04 10:15: ZeroDivisionError: division by zero",
        True,
    ]
    assert result["done"] == "" and result["none"] == ""


def test_the_panel_turns_the_strategy_on_or_off_for_a_backtest():
    with_strategy = json.loads(json.dumps(_LIST))
    with_strategy["backtests"][0]["strategy"] = True
    with_strategy["backtests"][1]["strategy"] = False
    result = _panel(f"""
msg({json.dumps(_HELLO)});
msg({json.dumps(_LIST)});
out.plain = document.getElementById('rows').innerHTML;
msg({json.dumps(with_strategy)});
out.rows = document.getElementById('rows').innerHTML;
const click = (act, name) => fire('click', {{dataset: {{act, name}}}});
ctx.__sent.length = 0;
click('strategy', 'XAUUSD 2026-11-03 to 2026-11-05');
click('strategy', 'BTCUSDT 2026-12-06 10-13 UTC');
out.sent = ctx.__sent.slice();
""")
    assert result["topLevelError"] is None
    assert 'data-act="strategy"' not in result["plain"]  # a program without a strategy
    on_row, off_row = result["rows"].split("</tr>")[:2]
    assert '<button class="btn primary" data-act="strategy"' in on_row
    assert ">Strategy: on</button>" in on_row
    assert ">Strategy: off</button>" in off_row
    assert result["sent"] == [
        {"type": "strategy", "name": "XAUUSD 2026-11-03 to 2026-11-05", "on": False},
        {"type": "strategy", "name": "BTCUSDT 2026-12-06 10-13 UTC", "on": True},
    ]


# ---------------------------------------------------------------------------
# v1.4.0 Part 9 — what if: the report page's section, the replay bar's selector
# ---------------------------------------------------------------------------
# The report page of a manual backtest gets a «whatif» message after the report:
# a row per scenario, each trade's R in each.  With the key it sends a trade's
# edited plan, a scenario of one's own, a ready-made one's switch.  Q6.1's buy:
# +$60.00 as traded, +$40.00 all at TP1, +$80.00 all at TP2.

_REPORT_SOCKET = """
ctx.__sockets = [];
ctx.WebSocket = function (url) {
  const s = {url, readyState: 1, sent: [], send(m) { this.sent.push(JSON.parse(m)); },
             close() {}};
  ctx.__sockets.push(s);
  return s;
};
ctx.__confirms = [];
ctx.confirm = text => { ctx.__confirms.push(text); return true; };
ctx.location.pathname = '/s/ab12cd34/report/';
ctx.location.search = '?key=k';
"""

_WHATIF = {
    "type": "whatif",
    "clock": 1_793_718_059_999,
    "currency": "USD",
    "digits": 2,
    "balance": 10_000,
    "working": False,
    "shown": None,
    "own_max": 8,
    "scenarios": [
        {"id": "traded", "name": "As traded", "ready": True, "keep": None, "exits": None,
         "state": "done", "trades": 1, "open": 0, "win_rate": 100.0, "net": 60.0,
         "dd_peak": 0.0, "dd_peak_amount": 0.0, "dd_start": 0.0, "dd_start_amount": 0.0,
         "profit_factor": None, "avg_r": 1.5,
         "curve": [[1_793_714_340_000, 10_000.0], [1_793_715_208_920, 10_060.0]]},
        {"id": "tp1", "name": "All at TP1", "ready": True, "keep": False,
         "exits": [["tp1", 1.0, None]], "state": "done", "trades": 1, "open": 0,
         "win_rate": 100.0, "net": 40.0, "dd_peak": 0.0, "dd_peak_amount": 0.0,
         "dd_start": 0.0, "dd_start_amount": 0.0, "profit_factor": None, "avg_r": 1.0,
         "curve": [[1_793_714_340_000, 10_000.0], [1_793_714_905_401, 10_040.0]]},
        {"id": "u1", "name": "Thirds", "ready": False, "keep": False,
         "exits": [["tp1", 0.3333, "entry"], ["tp2", 0.3333, "previous"], [3.0, 1.0, None]],
         "state": "working"},
    ],
    "trades": [
        {"ticket": 1, "time": 1_793_714_820_000, "side": "buy", "lots": 0.2, "entry": 3899.31,
         "stop_loss": 3897.31, "targets": [3901.31, 3903.31], "edited": False,
         "filled": {"stop_loss": 3897.31, "targets": [3901.31, 3903.31]},
         "cells": {"traded": {"r": 1.5, "net": 60.0, "open": False},
                   "tp1": {"r": 1.0, "net": 40.0, "open": False}}},
    ],
}  # fmt: skip


def _report_whatif(body: str, *, edit: bool = True) -> dict:
    """The report page fed its report and *_WHATIF* through its socket, then *body*."""
    from AlgoTradeKit.report import build_report_payload
    from AlgoTradeKit.simulate._config import SimulateConfig
    from AlgoTradeKit.simulate._report import build_report

    report = build_report([], [], [], SimulateConfig(symbol="XAUUSD"))
    first = json.dumps({"type": "report_data", **build_report_payload(report)})
    script = _filled(
        """
const sock = ctx.__sockets[0];
const tell = msg => sock.onmessage({data: JSON.stringify(msg)});
const sent = () => sock.sent.splice(0);
sock.onmessage({data: $FIRST});
tell({type: 'access', edit: $EDIT});
tell($WHATIF);
const text = el => el ? el.textContent : null;
const row = id => ev('wiRows')[id];
const cells = id => row(id).children.map(td => td.textContent);
""",
        FIRST=json.dumps(first),
        EDIT="true" if edit else "false",
        WHATIF=json.dumps(_WHATIF),
    )
    return _run(REPORT_HTML, script + body, extra_globals=_REPORT_SOCKET)


def test_the_report_opens_its_socket_with_its_key():
    result = _report_whatif("out.url = sock.url;")
    assert result["url"] == "ws://vps.example:9100/s/ab12cd34/report/ws?key=k"


def test_the_report_shows_a_backtests_what_if():
    result = _report_whatif("""
out.shown = document.getElementById('sec-whatif').style.display;
out.ids = Object.keys(ev('wiRows'));
out.traded = cells('traded');
out.tp1 = cells('tp1');
out.thirds = cells('u1');
out.keep = [!!row('traded')._keep, row('tp1')._keep.checked, !!row('u1')._edit];
out.head = document.getElementById('wi-trades-head').children[0].children.map(th => th.textContent);
const trade = document.getElementById('wi-trades-body').children[0];
out.trade = trade.children.slice(4).map(td => td.textContent);
out.plan = ['1:sl', '1:tp1', '1:tp2', '1:tp3'].map(k => ev('wiInputs')[k].value);
out.datasets = ev('wiChart') !== null;
""")
    assert result["topLevelError"] is None
    assert result["shown"] == "block"
    assert result["ids"] == ["traded", "tp1", "u1"]
    assert result["traded"] == [
        "As tradedthe trades as you managed them", "1", "100.0%", "+$60.00", "0.00%", "0.00%",
        "—", "+1.50R", "",
    ]  # fmt: skip
    assert result["tp1"][:8] == [
        "All at TP1all at TP1", "1", "100.0%", "+$40.00", "0.00%", "0.00%", "—", "+1.00R",
    ]  # fmt: skip
    assert result["tp1"][8] == " Keep my hand closes"
    assert result["thirds"][0] == (
        "Thirds33.3 % at TP1, stop to entry · 33.3 % at TP2, stop to exit 1 · the rest at 3R"
    )
    assert result["thirds"][1:8] == ["…"] * 7  # still worked out
    assert result["keep"] == [False, False, True]
    assert result["head"] == ["#", "Time", "Side", "Lots", "Entry", "S/L", "TP1", "TP2", "TP3",
                              "As traded", "All at TP1", "Thirds"]  # fmt: skip
    assert result["trade"][0] == "3899.31"
    assert result["trade"][5:] == ["+1.50R", "+1.00R", "…"]
    assert result["plan"] == ["3897.31", "3901.31", "3903.31", ""]
    assert result["datasets"] is True


def test_the_report_sends_an_edited_plan_and_says_a_refusal():
    result = _report_whatif("""
sent();
const inputs = ev('wiInputs');
inputs['1:tp2'].value = '3905.31';
inputs['1:tp2'].onchange();
out.sent = sent();
tell({type: 'refused', id: out.sent[0].id, text: 'TP2 must be above TP1'});
out.status = text(document.getElementById('wi-status'));
inputs['1:sl'].value = '';
inputs['1:sl'].onchange();
out.nostop = sent();
""")
    assert result["topLevelError"] is None
    assert result["sent"] == [{"type": "whatif_plan", "ticket": 1, "stop_loss": 3897.31,
                               "targets": [3901.31, 3905.31], "id": 1}]  # fmt: skip
    assert result["status"] == "#1: TP2 must be above TP1"
    assert result["nostop"][0]["stop_loss"] is None


def test_the_report_sends_a_scenario_of_ones_own_from_its_dialog():
    result = _report_whatif("""
sent();
ev('wiOpenScenario')(null);
out.open = document.getElementById('wi-veil')._cls.has('open');
const dlg = ev('wiDlg');
dlg.name.value = 'Thirds';
dlg.count.value = '3';
dlg.count.onchange();
const [a, b, c] = dlg.exits;
a.at.value = 'tp1'; a.share.value = '33.3'; a.stop.value = 'entry';
b.at.value = 'tp2'; b.share.value = '33.3'; b.stop.value = 'previous';
c.at.value = 'r'; c.at.onchange(); c.r.value = '25';
dlg.save.onclick();
out.err = text(document.getElementById('wi-dlg-err'));
out.none = sent();
out.lastShare = c.share.style.display;
c.r.value = '3';
dlg.save.onclick();
out.sent = sent();
tell({type: 'done', about: 'whatif_scenario', id: out.sent[0].id});
out.closed = !document.getElementById('wi-veil')._cls.has('open');
ev('wiDelete')('u1');
out.asked = ctx.__confirms;
out.deleted = sent();
""")
    assert result["topLevelError"] is None
    assert result["open"] is True
    assert result["err"] == "R must be from 0.1 to 20."
    assert result["none"] == []
    assert result["lastShare"] == "none"  # the last exit closes the rest
    assert result["sent"] == [{
        "type": "whatif_scenario", "scenario_id": None,
        "scenario": {"name": "Thirds", "exits": [["tp1", 0.333, "entry"],
                                                 ["tp2", 0.333, "previous"], [3, 1, None]],
                     "keep": False},
        "id": 1,
    }]  # fmt: skip
    assert result["closed"] is True
    assert result["asked"] == ["Delete «Thirds»?"]
    assert result["deleted"] == [{"type": "whatif_delete", "scenario_id": "u1", "id": 2}]


def test_a_report_without_the_key_shows_the_what_if_and_changes_nothing():
    result = _report_whatif(
        """
sent();
out.inputs = Object.keys(ev('wiInputs')).length;
const trade = document.getElementById('wi-trades-body').children[0];
out.stop = trade.children[5].textContent;
ev('wiOpenScenario')(null);
out.status = text(document.getElementById('wi-status'));
out.open = document.getElementById('wi-veil')._cls.has('open');
row('tp1')._keep.checked = true;
row('tp1')._keep.onchange();
out.keep = row('tp1')._keep.checked;
out.sent = sent();
out.looker = document.body._cls.has('looker');
""",
        edit=False,
    )
    assert result["topLevelError"] is None
    assert result["inputs"] == 0 and result["stop"] == "3897.31"
    assert result["status"] == "This page only looks: open it with its key."
    assert result["open"] is False and result["keep"] is False
    assert result["sent"] == [] and result["looker"] is True


def test_the_replay_bar_lists_the_scenarios_and_shows_one_on_the_charts():
    result = _manual("""
const options = [['traded', 'As traded'], ['tp1', 'All at TP1'], ['u1', 'Thirds']];
out.before = document.getElementById('mb-whatif-label')._cls.has('on');
tell(Object.assign({}, STATE, {whatif: {options, shown: null}}));
const sel = document.getElementById('mb-whatif');
out.label = document.getElementById('mb-whatif-label')._cls.has('on');
out.options = sel.children.map(o => [o.value, o.textContent]);
out.value = sel.value;
sent();
ev('manualWhatIf')('tp1');
ev('manualWhatIf')('');
out.sent = sent();
tell(Object.assign({}, STATE, {whatif: {options, shown: 'u1'}}));
out.shown = sel.value;
tell({type: 'access', edit: false});
ev('manualWhatIf')('tp1');
out.looker = [sent(), text('mb-status')];
""")
    assert result["topLevelError"] is None
    assert (result["before"], result["label"]) == (False, True)
    assert result["options"] == [["", "off"], ["traded", "As traded"], ["tp1", "All at TP1"],
                                 ["u1", "Thirds"]]  # fmt: skip
    assert result["value"] == ""
    assert result["sent"] == [
        {"type": "whatif_show", "scenario": "tp1"},
        {"type": "whatif_show", "scenario": None},
    ]
    assert result["shown"] == "u1"
    assert result["looker"] == [[], "This page only looks: open it with its key."]


# ---------------------------------------------------------------------------
# index.html — a late candle goes to its place (v1.4.0).  The worked example of
# v140/QUESTIONS-STREAM.md: a 1m chart seeded 09:00 … 09:11, the candle forming
# at 09:18 first, then a backfill of 09:12 … 09:17.
# ---------------------------------------------------------------------------

_LATE_SETUP = """
const T0 = 1796893200;                                 // 2026-12-10 09:00 UTC
const bar = (m, extra) => Object.assign({time: T0 + 60 * m, open: 100 + m, high: 101 + m,
                                         low: 99 + m, close: 100.5 + m, volume: 1}, extra || {});
const seed = [];
for (let m = 0; m < 12; m++) seed.push(bar(m));
ev('ws = {readyState: 1, send: m => globalThis.__sent.push(JSON.parse(m))}');
ctx.__init = Object.assign({type: 'init', title: 'US30', bars: seed, drawings: [],
                            indicators: []}, globalThis.__initExtra || {});
ev('handleMsg(globalThis.__init)');
const hhmm = t => new Date(t * 1000).toISOString().slice(11, 16);
const times = list => list.map(b => hhmm(b.time));
const stream = b => ev('streamBar')(b);
const scale = () => ev('mainChart').timeScale();
const calls = name => ev(name)._calls.length;
"""


def test_a_late_candle_goes_to_its_place_on_the_page():
    result = _run(
        CHART_HTML,
        _LATE_SETUP + """
stream(bar(18, {high: 130}));
const updates = calls('mainSeries.update'), drawn = calls('mainSeries.setData');
for (let m = 12; m < 18; m++) stream(bar(m));
out.times    = times(ev('allBars')).slice(-9);
out.count    = ev('allBars').length;
out.updates  = calls('mainSeries.update') - updates;
out.redrawn  = calls('mainSeries.setData') - drawn;
out.drawn    = times(ev('mainSeries.setData._last')).slice(-9);
out.volume   = times(ev('volumeSeries.setData._last')).slice(-9);
out.barcnt   = ev('document.getElementById("barcnt").textContent');
""",
    )
    want = ["09:10", "09:11", "09:12", "09:13", "09:14", "09:15", "09:16", "09:17", "09:18"]
    assert result["topLevelError"] is None
    assert result["times"] == want
    assert result["count"] == 19
    assert result["updates"] == 0  # update() draws only the newest
    assert result["redrawn"] == 6  # each late candle: the list again
    assert result["drawn"] == want
    assert result["volume"] == want
    assert result["barcnt"] == "19 bars"


def test_a_late_candle_keeps_the_candles_at_the_views_right_edge():
    result = _run(
        CHART_HTML,
        _LATE_SETUP + """
stream(bar(18));
scale().setVisibleLogicalRange({from: 4, to: 14});    // the newest in view
stream(bar(12));                                      // goes in at 12: inside the view
out.liveEdge = scale().getVisibleLogicalRange();
scale().setVisibleLogicalRange({from: 0, to: 6});     // scrolled back
stream(bar(13));                                      // goes in at 13: after the view
out.scrolledBack = scale().getVisibleLogicalRange();
stream(bar(12, {close: 113.75}));                     // a time on the chart: replaced
out.replaced = scale().getVisibleLogicalRange();
""",
    )
    assert result["topLevelError"] is None
    assert result["liveEdge"] == {"from": 5, "to": 15}
    assert result["scrolledBack"] == {"from": 0, "to": 6}
    assert result["replaced"] == {"from": 0, "to": 6}


def test_a_late_candle_with_a_time_on_the_page_replaces_it():
    result = _run(
        CHART_HTML,
        _LATE_SETUP + """
stream(bar(12)); stream(bar(13));
stream(bar(12, {close: 113.75}));
out.times = times(ev('allBars')).slice(-3);
out.close = ev('allBars')[12].close;
out.count = ev('allBars').length;
""",
    )
    assert result["topLevelError"] is None
    assert result["times"] == ["09:11", "09:12", "09:13"]
    assert result["close"] == 113.75
    assert result["count"] == 14


def test_older_than_a_full_windows_first_is_dropped_on_the_page():
    result = _run(
        CHART_HTML,
        "globalThis.__initExtra = {candleCountLimit: 12};\n" + _LATE_SETUP + """
stream(bar(12));                                      // the window: 09:01 … 09:12
const kept = times(ev('allBars')), drawn = calls('mainSeries.setData');
stream(bar(-1));                                      // 08:59
out.same   = JSON.stringify(times(ev('allBars'))) === JSON.stringify(kept);
out.drawn  = calls('mainSeries.setData') - drawn;
out.first  = times(ev('allBars'))[0];
""",
    )
    assert result["topLevelError"] is None
    assert result["same"] is True
    assert result["drawn"] == 0
    assert result["first"] == "09:01"


def test_a_late_candle_while_replaying_is_kept_in_place_not_drawn():
    result = _run(
        CHART_HTML,
        _REPLAY_SETUP + """
ev('allBars.splice(7, 1)');                           // a hole where the feed was late
const late = ctx.__bars[7];
const calls = name => ev(name)._calls.length;
ev('replayToggle()');
ev('handleMsg({type: "replay_data", stepSeconds: 60, sourceBars: globalThis.__src})');
ev('replayPick(globalThis.__bars[3].time)');
const drawn = calls('mainSeries.setData'), updates = calls('mainSeries.update');
ev('streamBar')(late);
out.drawnDuring   = calls('mainSeries.setData') - drawn;
out.updatesDuring = calls('mainSeries.update') - updates;
out.inPlace = ev('allBars').map(b => b.time).indexOf(late.time);
ev('replayExit()');
const exitShown = ev('mainSeries.setData._last').map(b => b.time);
out.afterExit = JSON.stringify(exitShown) === JSON.stringify(ctx.__bars.map(b => b.time));
""",
    )
    assert result["topLevelError"] is None
    assert result["drawnDuring"] == 0
    assert result["updatesDuring"] == 0
    assert result["inPlace"] == 7
    assert result["afterExit"] is True


def test_a_whole_chart_out_of_order_is_put_in_order():
    result = _run(
        CHART_HTML,
        """
ctx.__warns = [];
ctx.console = Object.assign({}, console, {warn: (...a) => ctx.__warns.push(a.join(' '))});
const T0 = 1796893200;
const bar = (m, extra) => Object.assign({time: T0 + 60 * m, open: 1, high: 2, low: 0.5,
                                         close: 1.5, volume: 1}, extra || {});
ev('handleMsg')({type: 'init', title: 'US30', drawings: [], indicators: [],
                 bars: [bar(0), bar(1), bar(3), bar(2), bar(3, {close: 1.9})]});
out.times  = ev('allBars').map(b => b.time - T0);
out.closeOfThree = ev('allBars')[3].close;
out.drawn  = ev('mainSeries.setData._last').map(b => b.time - T0);
out.warns  = ctx.__warns;
""",
    )
    assert result["topLevelError"] is None
    assert result["times"] == [0, 60, 120, 180]
    assert result["closeOfThree"] == 1.9  # the later of one time stays
    assert result["drawn"] == [0, 60, 120, 180]
    assert len(result["warns"]) == 1
    assert "1796893320" in result["warns"][0]  # the first out of order: 09:02


def test_a_full_window_keeps_the_candles_in_view_and_the_room_after_the_newest():
    """v1.4.0 (the user, 2026-12-10: «in each new candle that space gone»). The trim
    restored the time range, which put the newest candle against the price axis on
    every new candle; it now moves the view down by the candles it cut."""
    result = _run(
        CHART_HTML,
        "globalThis.__initExtra = {candleCountLimit: 12};\n" + _LATE_SETUP + """
const ts = scale();
const ranges = [];
ts.setVisibleRange = r => ranges.push(r);
ev('allBars').push(bar(12));                  // a new candle, as update() left it ...
ts.setVisibleLogicalRange({from: 6, to: 22});  // ... and the library moved the view by one
ev('enforceCandleLimit()');
out.view   = ts.getVisibleLogicalRange();
out.room   = out.view.to - (ev('allBars').length - 1);
out.first  = times(ev('allBars'))[0];
out.ranges = ranges.length;
ev('allBars').push(bar(13), bar(14));         // two at once (a manual backtest's message)
ts.setVisibleLogicalRange({from: 7, to: 23});
ev('enforceCandleLimit()');
out.view2 = ts.getVisibleLogicalRange();
""",
    )
    assert result["topLevelError"] is None
    assert result["view"] == {"from": 5, "to": 21}  # the same candles, 10 empty after
    assert result["room"] == 10
    assert result["first"] == "09:01"
    assert result["ranges"] == 0
    assert result["view2"] == {"from": 5, "to": 21}


# ---------------------------------------------------------------------------
# v1.4.0 — a manual backtest's chart: the strategy's parts and your closed trades;
# the History tab's ticks (QUESTIONS-POSITIONS)
# ---------------------------------------------------------------------------


def test_a_charts_strategy_menu_ticks_its_parts_and_asks_the_server():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
const tell = m => ev('handleMsg')(m);
const more = document.getElementById('strat-more'), menu = document.getElementById('strat-menu');
const items = () => menu.children.filter(c => c.tagName === 'BUTTON')
  .map(c => [c.textContent.replace('\\u2003', ''), c._cls.has('on')]);
const click = name => menu.children.find(c => c.textContent.endsWith(name)).onclick();
const asked = () => { const a = ctx.__sent.slice(); ctx.__sent.length = 0; return a; };
tell({type: 'strategy_switch', available: false, on: false});
out.before = more.style.display;
tell({type: 'strategy_switch', available: true, on: true});
tell({type: 'strategy_parts', parts: ['Zones', 'Orders', 'Signals', 'Positions'],
      ticked: ['Zones', 'Signals']});
out.shown = more.style.display;
out.items = items();
asked();
ev('toggleStratMenu')();
out.open = menu._cls.has('open');
click('Orders');
out.orders = asked();
click('Zones');
out.zones = asked();
click('All');
out.all = [asked(), menu._cls.has('open')];
ev('toggleStratMenu')();
click('None');
out.none = asked();
tell({type: 'strategy_switch', available: true, on: false});
out.off = items().map(([, on]) => on);
click('Positions');
out.whileOff = asked();
tell({type: 'access', edit: false});
click('Zones');
ev('toggleStratMenu')();
out.looker = asked();
tell({type: 'strategy_switch', available: false, on: false});
out.gone = more.style.display;
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert (result["before"], result["shown"], result["open"]) == ("none", "", True)
    assert result["items"] == [
        ["✓ Zones", True], ["Orders", False], ["✓ Signals", True], ["Positions", False],
        ["All", False], ["None", False],
    ]  # fmt: skip
    assert result["orders"] == [{"type": "strategy_ticks", "ticks": ["Zones", "Orders", "Signals"]}]
    assert result["zones"] == [{"type": "strategy_ticks", "ticks": ["Signals"]}]
    assert result["all"] == [
        [{"type": "strategy_ticks", "ticks": ["Zones", "Orders", "Signals", "Positions"]}],
        False,
    ]
    assert result["none"] == [{"type": "strategy_ticks", "ticks": []}]
    assert result["off"] == [False] * 6  # nothing shows while the switch is off
    assert result["whileOff"] == [{"type": "strategy_ticks", "ticks": ["Positions"]}]
    assert result["looker"] == []  # a page without the key only looks
    assert result["gone"] == "none"


def test_a_charts_positions_menu_says_which_closed_trades_it_draws():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
init();
const tell = m => ev('handleMsg')(m);
const btn = document.getElementById('pos-btn'), menu = document.getElementById('pos-menu');
const items = () =>
  menu.children.map(c => [c.textContent.replace('\\u2003', ''), c._cls.has('on')]);
const click = name => menu.children.find(c => c.textContent.endsWith(name)).onclick();
const asked = () => { const a = ctx.__sent.slice(); ctx.__sent.length = 0; return a; };
tell({type: 'positions_switch', mode: 'none'});
out.shown = [btn.style.display, btn._cls.has('on'), items()];
asked();
ev('togglePosMenu')();
out.open = menu._cls.has('open');
click('Ticked');
out.ticked = [asked(), menu._cls.has('open')];
tell({type: 'positions_switch', mode: 'ticked'});
out.lit = [btn._cls.has('on'), items()];
ev('togglePosMenu')();
click('Ticked');
out.same = asked();
tell({type: 'access', edit: false});
ev('togglePosMenu')();
click('All');
out.looker = asked();
""",
        extra_globals=_REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    assert result["shown"] == ["", False, [["✓ None", True], ["Ticked", False], ["All", False]]]
    assert result["open"] is True
    assert result["ticked"] == [[{"type": "positions", "mode": "ticked"}], False]
    assert result["lit"] == [True, [["None", False], ["✓ Ticked", True], ["All", False]]]
    assert result["same"] == []
    assert result["looker"] == []


def test_the_history_tabs_ticks_say_which_trades_ticked_charts_draw():
    body = """
const closed = (ticket, profit) => ({ticket, side: 'buy', open: $NOV3_1407 - 600000 + ticket,
  close: $NOV3_1407 - 60000 + ticket, lots: 0.1, entry: 3899.31, profit, r: profit / 40,
  commission: 0, slices: [{time: $NOV3_1407 - 60000 + ticket, lots: 0.1, price: 3900.51,
  reason: 'by hand', profit}]});
tell({type: 'history', trades: [closed(2, -4), closed(1, 12)], ticked: [2]});
ev('tbTab')('history');
const body = document.getElementById('tb-body');
const rows = () => body.children[0].children.slice(1);
out.head = body.children[0].children[0].children.map(c => c.textContent);
out.ticks = rows().map(r => r._tick.checked);
out.first = rows()[0].children.map(c => c.textContent).slice(1, 3);
sent();
rows()[1]._tick.checked = true;
rows()[1]._tick.onchange();
out.tick = asked('tick');
const foot = body.children[1];
out.foot = foot.children.map(b => b.textContent);
sent();
foot.children[0].onclick();
foot.children[1].onclick();
out.all = asked('tick');
tell({type: 'history', trades: [closed(2, -4), closed(1, 12)], ticked: [1, 2]});
out.after = rows().map(r => r._tick.checked);
tell({type: 'access', edit: false});
sent();
rows()[0]._tick.checked = false;
rows()[0]._tick.onchange();
out.looker = [asked('tick'), rows()[0]._tick.checked];
"""
    result = _trading(_filled(body, NOV3_1407=_NOV3_1407))
    assert result["topLevelError"] is None
    assert result["head"][:3] == ["", "Ticket", "Open"]
    assert result["ticks"] == [True, False]
    assert result["first"] == ["#2", "11-03 13:57:12"]  # the tick first, then as before
    assert result["tick"] == [{"type": "tick", "tickets": [1], "on": True}]
    assert result["foot"] == ["Tick all", "Untick all"]
    assert result["all"] == [
        {"type": "tick", "tickets": [2, 1], "on": True},
        {"type": "tick", "tickets": [2, 1], "on": False},
    ]
    assert result["after"] == [True, True]
    assert result["looker"] == [[], True]  # refused: the box goes back


# ---------------------------------------------------------------------------
# v1.4.0 — «Go to» by a click on a candle (QUESTIONS-GOTO: QG.1 a, QG.2 a)
# ---------------------------------------------------------------------------


def test_go_to_arms_every_chart_and_a_clicked_candle_goes_there_at_once():
    result = _manual("""
const asked = type => sock.sent.filter(m => m.type === type);
const box = document.getElementById('mb-goto-box');
const posted = id => win(id)._posted.map(m => m.t);
sent(); clearAll();
ev('manualGotoOpen')();
out.armed = [box._cls.has('open'), posted('v1'), posted('v2')];
clearAll();
fromFrame('v2', {t: 'goto-picked', to: STATE.clock - 1800000});   // a 15m candle's close
out.went = [asked('goto'), box._cls.has('open'), posted('v1'), posted('v2')];
sent();
fromFrame('v1', {t: 'goto-picked', to: STATE.clock - 600000});    // the box is closed: nothing
out.late = asked('goto');
ev('manualGotoOpen')(); clearAll();
fromFrame('v1', {t: 'ticket-key', key: 'escape'});                // Esc in a chart
out.esc = [box._cls.has('open'), posted('v1'), posted('v2')];
ev('manualGotoOpen')(); clearAll(); sent();
document.getElementById('mb-goto-at').value = ev('manualInputValue')(STATE.clock - 59999);
ev('manualGotoSubmit')();                                          // a typed time, as before
out.typed = [asked('goto').length, posted('v2')];
tell({type: 'access', edit: false}); clearAll(); sent();
ev('manualGotoOpen')();
out.looker = [box._cls.has('open'), posted('v1')];
""")
    assert result["topLevelError"] is None
    assert result["armed"] == [True, ["goto-arm"], ["goto-arm"]]
    went = [{"type": "goto", "to": _NOV3_1407 - 1 - 1_800_000}]
    assert result["went"] == [went, False, ["goto-disarm"], ["goto-disarm"]]
    assert result["late"] == []
    assert result["esc"] == [False, ["goto-disarm"], ["goto-disarm"]]
    assert result["typed"] == [1, ["goto-disarm"]]
    assert result["looker"] == [False, []]  # a page without the key only looks


def test_a_charts_click_sends_the_close_of_the_candle_under_it():
    result = _run(
        CHART_HTML,
        _REPLAY_INIT + """
const tell = m => ev('handleMsg')(m);
const at = x => { ctx.__toParent.length = 0; ev('gotoClick')(x); return ctx.__toParent.slice(); };
init();
mainChartStub().timeScale().coordinateToLogical = x => x / 10;   // a candle every 10 px
ev('gotoArmOn')();
out.armed = [ev('gotoArmed'), document.body._cls.has('goto-arm'),
             document.getElementById('goto-note').style.display];
out.minute = at(30);                                // the 4th 1m candle, T + 180
out.after = [ev('gotoArmed'), document.body._cls.has('goto-arm'),
             document.getElementById('goto-note').style.display];
ev('gotoArmOn')();
out.room = at(120);                                 // three candles right of the newest
ev('gotoArmOn')();
out.before = [at(-20), ev('gotoArmed')];            // left of the first: nothing, still armed
tell({type: 'init', title: 'XAUUSD 15m', bars: bars.map((b, i) => Object.assign({}, b,
  {time: T + i * 900})), indicators: [], drawings: [], sourceTimeframe: '1m',
  displayTimeframe: '15m', timeframes: ['1m', '15m'], serverReplay: true});
mainChartStub().timeScale().coordinateToLogical = x => x / 10;
out.quarter = at(20);                               // the 3rd 15m candle, T + 1800
ev('gotoArmOff')();
""",
        extra_globals=_EMBED + _REPLAY_CHART,
    )
    assert result["topLevelError"] is None
    t = 1793714340
    assert result["armed"] == [True, True, ""]
    assert result["minute"] == [{"view": "v2", "t": "goto-picked", "to": (t + 180 + 60) * 1000}]
    assert result["after"] == [False, False, "none"]
    assert result["room"] == [{"view": "v2", "t": "goto-picked", "to": (t + 720 + 60) * 1000}]
    assert result["before"] == [[], True]
    assert result["quarter"] == [{"view": "v2", "t": "goto-picked", "to": (t + 1800 + 900) * 1000}]
