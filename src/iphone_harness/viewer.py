"""A foreground, loopback-only monitor for a running WDA session."""

import errno
import json
import math
import re
import socket
import time
import webbrowser
from collections import deque
from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock
from urllib.parse import parse_qs, urlsplit

from .usb import MJPEG_PORT, USBError
from .wda import WDAError

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DEFAULT_PORT = 8796
MJPEG_TYPE = "multipart/x-mixed-replace"
MJPEG_UNAVAILABLE = "WebDriverAgent MJPEG stream is unavailable."
CONTROL_TYPES = {
    "Button", "Cell", "CheckBox", "ComboBox", "DisclosureTriangle", "Icon", "Key", "Link",
    "MenuItem", "PickerWheel", "PopUpButton", "RadioButton", "SearchField", "SecureTextField",
    "SegmentedControl", "Slider", "Stepper", "Switch", "Tab", "TextField", "TextView", "Toggle",
}


def collect_marks(roots):
    """Number visible, enabled controls in accessibility-tree order."""
    marks = []
    for root in roots:
        for node in root.walk():
            rect = node.rect
            if (node.type not in CONTROL_TYPES or node.visible is not True or node.enabled is not True
                    or (node.type == "Icon" and not (node.label or node.name))
                    or not rect or rect.width <= 0 or rect.height <= 0
                    or not all(map(math.isfinite, (rect.x, rect.y, rect.width, rect.height)))):
                continue
            item = node.to_dict(nested=False)
            mark = {field: item[field] for field in ("id", "type", "label", "name", "value", "rect", "center")}
            if node.type == "SecureTextField":
                mark["value"] = None
            marks.append({"mark": len(marks) + 1, **mark})
    return marks


def _recent_actions(path):
    actions = deque(maxlen=50)
    try:
        with path.open(encoding="utf-8", errors="replace") as entries:
            for line in entries:
                try:
                    entry = json.loads(line, parse_constant=_invalid_constant, parse_float=_finite_float)
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict):
                    actions.append(entry)
    except OSError:
        pass
    return list(reversed(actions))


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _invalid_constant(value)
    return number


def _state(adapter, *, include_marks):
    actions = _recent_actions(adapter.usb.work / "actions.jsonl")
    marks = []
    try:
        if callable(read_marks := getattr(adapter, "marks", None)):
            info = adapter.device_info()
            device = {**info, "wda_status": {"ready": adapter.connection_state() == "ready"}}
            if include_marks:
                marks = [{**mark, "value": None} if mark["type"] == "SecureTextField" else mark
                         for mark in read_marks(persist=False, record=False)]
        else:
            # The Phase 1 adapter exposes the WDA client directly.
            client = adapter.client
            device = {**client.device_info(), "wda_status": client.status()}
            if include_marks:
                marks = collect_marks(client.source())
        return 200, {"device": device, "marks": marks, "actions": actions}
    except WDAError:
        return 503, {"device": None, "marks": [], "actions": actions, "error": "WebDriverAgent is unavailable."}


def _mjpeg_endpoint(url):
    error = "MJPEG URL must use HTTP with 127.0.0.1, localhost, or [::1]."
    try:
        parts = urlsplit(url)
        port = 80 if parts.port is None else parts.port
    except ValueError as exc:
        raise ValueError(error) from exc
    if (parts.scheme != "http" or not port or parts.fragment
            or not re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", parts.netloc, re.IGNORECASE)
            or any(ord(char) <= 32 or ord(char) >= 127 for char in url)):
        raise ValueError(error)
    # Pin localhost to a loopback IP and use a direct HTTP connection without redirects.
    host = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return host, port, target


@contextmanager
def _open_mjpeg(endpoint, *, timeout):
    host, port, target = endpoint
    connection = HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", target)
        with connection.getresponse() as response:
            media_type = response.headers.get("Content-Type", "")
            if (response.status != 200 or response.headers.get_content_type() != MJPEG_TYPE
                    or not response.headers.get_param("boundary") or any(c in media_type for c in "\r\n\0")):
                raise HTTPException("Upstream did not return an MJPEG stream")
            yield response
    finally:
        connection.close()


class _ViewerServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        self.shutdown_event = Event()
        self._stream_lock = Lock()
        self.active_streams = 0
        self.mjpeg_read_at = float("-inf")
        super().__init__(address, handler)

    def shutdown(self):
        self.shutdown_event.set()
        super().shutdown()

    def server_close(self):
        self.shutdown_event.set()
        super().server_close()


class _IPv6Server(_ViewerServer):
    address_family = socket.AF_INET6


def create_viewer_server(adapter, *, host="127.0.0.1", port=DEFAULT_PORT, fps=2.0, mjpeg_url: str | None = None):
    """Bind a viewer server. The caller owns serving and closing it."""
    if host not in LOOPBACK:
        raise ValueError("Viewer host must be 127.0.0.1, localhost, or ::1.")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("Viewer FPS must be positive and finite.")

    if mjpeg_url is None:
        resolve = getattr(getattr(adapter, "usb", None), "active_mjpeg_url", None)
        if resolve is not None:
            with suppress(USBError, OSError):
                mjpeg_url = resolve()
        mjpeg_url = mjpeg_url or f"http://127.0.0.1:{MJPEG_PORT}"
    endpoint = _mjpeg_endpoint(mjpeg_url)
    page = PAGE.replace("__VIEWER_FPS__", json.dumps(fps)).encode()

    class ViewerHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _headers(self, status, media_type, *, length=None, redacted=False):
            self.send_response(status)
            self.send_header("Content-Type", media_type)
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if redacted:
                self.send_header("X-WDA-Redacted", "1")
            self.end_headers()

        def _reply(self, status, media_type, payload, *, redacted=False):
            with suppress(OSError):
                self._headers(status, media_type, length=len(payload), redacted=redacted)
                self.wfile.write(payload)

        def _json(self, status, payload):
            self._reply(status, "application/json", json.dumps(payload, allow_nan=False).encode())

        def _mjpeg_available(self):
            if endpoint[:2] == self.server.server_address[:2]:
                return False
            # Use the active stream's traffic instead of opening a probe on every state poll.
            if time.monotonic() - self.server.mjpeg_read_at < 1:
                return True
            try:
                with _open_mjpeg(endpoint, timeout=0.5):
                    return True
            except (HTTPException, OSError):
                return False

        def _stream(self):
            if endpoint[:2] == self.server.server_address[:2]:
                self._json(503, {"error": MJPEG_UNAVAILABLE})
                return
            started = False
            counted = False
            try:
                with _open_mjpeg(endpoint, timeout=2) as upstream:
                    self.connection.settimeout(2)
                    started = True
                    with self.server._stream_lock:
                        self.server.active_streams += 1
                        counted = True
                    self._headers(200, upstream.headers["Content-Type"])
                    while not self.server.shutdown_event.is_set():
                        chunk = upstream.read1(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.server.mjpeg_read_at = time.monotonic()
            except (HTTPException, OSError):
                if not started:
                    self._json(503, {"error": MJPEG_UNAVAILABLE})
            finally:
                if counted:
                    with self.server._stream_lock:
                        self.server.active_streams = max(0, self.server.active_streams - 1)

        def do_GET(self):
            # A rebinding hostname can hit a loopback socket with a foreign Host header.
            allowed = {"127.0.0.1", "localhost", "[::1]"}
            allowed |= {f"{name}:{self.server.server_port}" for name in allowed}
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0] not in allowed:
                self._json(403, {"error": "Use the local viewer address."})
                return
            request = urlsplit(self.path) if self.path.startswith("/") else None
            if request is None:
                self._json(404, {"error": "Unknown viewer route."})
                return
            params = parse_qs(request.query)
            if request.path == "/":
                self._reply(200, "text/html; charset=utf-8", page)
            elif request.path == "/favicon.ico":
                self._reply(204, "image/x-icon", b"")
            elif request.path == "/api/frame":
                try:
                    if params.get("privacy") == ["1"]:
                        capture = getattr(adapter, "screenshot_data", None)
                        if not callable(capture):
                            raise WDAError("Privacy preview is unavailable")
                        png, metadata = capture(record=False)
                    else:
                        client = getattr(adapter, "_client", None) or adapter.client
                        png, metadata = client.screenshot(), {}
                except (WDAError, OSError, ValueError):
                    self._json(503, {"error": "WebDriverAgent screenshot is unavailable."})
                else:
                    self._reply(200, "image/png", png, redacted=metadata.get("redacted", False))
            elif request.path == "/api/state":
                status, state = _state(adapter, include_marks=params.get("marks") != ["0"])
                self._json(status, {
                    **state,
                    "mjpeg_available": self._mjpeg_available(),
                    "mjpeg_streaming": self.server.active_streams > 0,
                })
            elif request.path == "/api/stream":
                self._stream()
            else:
                self._json(404, {"error": "Unknown viewer route."})

    server = _IPv6Server if host == "::1" else _ViewerServer
    try:
        return server(("127.0.0.1" if host == "localhost" else host, port), ViewerHandler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        raise OSError(f"Port {port} is already in use on {host}; "
                      "choose another port with --viewer-port <port>") from exc


def serve_viewer(adapter, *, host="127.0.0.1", port=DEFAULT_PORT, fps=2.0, open_browser=False, mjpeg_url: str | None = None):
    """Serve the monitor until interrupted from the foreground."""
    address = f"[{host}]" if host == "::1" else host
    with create_viewer_server(adapter, host=host, port=port, fps=fps, mjpeg_url=mjpeg_url) as server:
        url = f"http://{address}:{server.server_port}/"
        print(f"iPhone viewer at {url}  ·  Ctrl+C to stop", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


PAGE = """<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<script>
try {
  if (localStorage.getItem('iphone-harness-theme') === 'light') {
    document.documentElement.dataset.theme = 'light';
    document.querySelector('meta[name="color-scheme"]').content = 'light';
  }
} catch {}
</script>
<title>iPhone Harness · Live Viewer</title>
<style>
  :root {
    color-scheme: dark;
    --canvas: #1b1612; --desk: #221c16; --card: #26201a; --raised: #2f2720;
    --line: #42362b; --edge: #524436; --ink: #ebe1d1; --muted: #b5a692;
    --amber: #c98a3c; --copper: #a45a2a; --moss: #6f8f63; --oxblood: #b4554b; --teal: #5b7c7d;
    --good-text: #a0b895; --blocked-text: #e99a90; --error-text: #e7a576;
    --serif: Georgia, 'Times New Roman', serif;
    --mono: 'IBM Plex Mono', 'DejaVu Sans Mono', ui-monospace, monospace;
  }
  :root[data-theme="light"] {
    color-scheme: light;
    --canvas: #ede4d3; --desk: #e6dbc6; --card: #f6f0e4; --raised: #eee5d4;
    --line: #cfc1aa; --edge: #bfae94; --ink: #2a2118; --muted: #635544;
    --amber: #a45a2a; --copper: #a45a2a; --good-text: #3f6036; --blocked-text: #89392f;
    --error-text: #843e1c;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body {
    margin: 0; min-height: 100vh; color: var(--ink); background: var(--canvas);
    font: 15px/1.5 'Source Sans 3', 'DejaVu Sans', system-ui, sans-serif;
  }
  body::before {
    content: ""; position: fixed; inset: 0; pointer-events: none; opacity: .035; z-index: 2;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='180' height='180'%3E%3Cfilter id='g'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.82' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23g)'/%3E%3C/svg%3E");
  }
  header { border-bottom: 1px solid var(--line); background: var(--desk); }
  .shell { width: min(100% - 3rem, 90rem); margin-inline: auto; }
  .top { display: flex; justify-content: space-between; gap: 1rem 2rem; flex-wrap: wrap; padding-block: 1.2rem; }
  h1, h2 { font-family: var(--serif); font-weight: 500; margin: 0; line-height: 1.08; }
  h1 { font-size: clamp(1.7rem, 3vw, 2.15rem); letter-spacing: -.035em; }
  h2 { font-size: 1.48rem; }
  .device, .tools, .heading { display: flex; align-items: center; flex-wrap: wrap; gap: .45rem; }
  .device { margin-top: .75rem; }
  .device > span { overflow-wrap: anywhere; }
  .tools { align-self: center; }
  .pill, button, select {
    border: 1px solid var(--line); border-radius: .35rem; background: var(--card); color: var(--ink);
  }
  .pill { padding: .25rem .55rem; font-size: .785rem; }
  #app { color: var(--muted); }
  button, select { font: inherit; font-size: .84rem; min-height: 2.25rem; padding: .35rem .65rem; }
  button { cursor: pointer; }
  button:hover, button[aria-pressed="true"], select:hover { border-color: var(--amber); }
  button[aria-pressed="true"] { color: var(--ink); background: var(--raised); }
  button:focus-visible, select:focus-visible { outline: 2px solid var(--amber); outline-offset: 3px; }
  button:disabled { opacity: .65; cursor: default; }
  label, .muted { color: var(--muted); }
  .status { display: inline-flex; align-items: center; gap: .4rem; }
  .status::before { content: ""; width: .55rem; height: .55rem; border-radius: 50%; background: var(--oxblood); }
  .status[data-state="live"]::before { background: var(--moss); }
  .status[data-state="paused"]::before { background: var(--amber); }
  main { display: grid; grid-template-columns: minmax(0, 1.04fr) minmax(0, 1fr); gap: 1.1rem; padding-block: 1.35rem; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: .7rem; box-shadow: 0 8px 24px #2a211819; min-width: 0; }
  .heading { justify-content: space-between; padding: 1rem 1.1rem; border-bottom: 1px solid var(--line); }
  .heading span { font-size: .79rem; }
  .stage {
    display: grid; place-items: center; padding: 1.25rem 1rem 1.5rem; min-width: 0;
    background: radial-gradient(ellipse at top, var(--raised), var(--card) 76%);
    border-radius: 0 0 .7rem .7rem;
  }
  .phone {
    --ratio: .4613; --stage-height: clamp(25rem, calc(100vh - 17rem), 43rem);
    width: min(100%, calc(var(--stage-height) * var(--ratio) + 1.35rem));
    padding: .55rem; border: 1px solid #776452; border-radius: 2rem; background: #28201a;
    box-shadow: inset 0 0 0 2px #47392e, inset 0 1px #ac9472, 0 .75rem 1.3rem #21181050;
  }
  .glass {
    margin: 0; position: relative; width: 100%; aspect-ratio: var(--ratio);
    overflow: hidden; border: 1px solid #534436; border-radius: 1.48rem; background: #30271f;
  }
  #frame, #marks { position: absolute; inset: 0; width: 100%; height: 100%; }
  #frame-placeholder { position: absolute; inset: 0; display: grid; place-items: center; padding: .75rem; color: #ebe1d1; text-align: center; }
  .mark {
    position: absolute; padding: 0; min-height: 0; border: 1.5px solid #2a2118; border-radius: .22rem;
    outline: 1px solid #f6f0e4; color: #2a2118; background: #c98a3c31;
  }
  .mark[aria-pressed="true"], .mark:hover, .mark:focus-visible { background: #c98a3c6e; border-color: #2a2118; z-index: 1; outline: 2px solid #f6f0e4; outline-offset: 1px; }
  .mark span {
    position: absolute; left: .12rem; top: .12rem; min-width: 1.2rem; padding-inline: .18rem;
    border-radius: .15rem; background: #c98a3c; color: #2a2118; font: bold .71rem/1.15rem var(--mono);
  }
  aside { display: grid; align-content: start; gap: 1.1rem; min-width: 0; }
  .panel { padding: 1rem 1.1rem; }
  .panel p { margin: 0; }
  .details { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: .3rem .9rem; margin: 0 0 1rem; }
  dt { color: var(--muted); }
  dd { margin: 0; overflow-wrap: anywhere; }
  .mono, code, time { font-family: var(--mono); }
  .command { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; }
  code { background: var(--raised); border: 1px solid var(--line); border-radius: .35rem; padding: .46rem .6rem; font-size: .82rem; overflow-wrap: anywhere; }
  #copy-status { font-size: .8rem; color: var(--muted); }
  #entries { list-style: none; padding: 0; margin: 0; max-height: 30rem; overflow: auto; }
  .entry { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: .18rem .65rem; padding-block: .65rem; border-top: 1px solid var(--line); }
  .entry:first-child { border-top: 0; padding-top: 0; }
  .entry:last-child { padding-bottom: 0; }
  .entry strong, .entry p, .entry .mono { overflow-wrap: anywhere; }
  .entry .wide { grid-column: 1 / -1; }
  .entry time, .entry .mono { color: var(--muted); font-size: .75rem; }
  .entry strong { font-size: .92rem; }
  .badge { justify-self: end; align-self: start; border: 1px solid var(--teal); border-radius: 999px; padding: .08rem .48rem; font-size: .72rem; }
  .badge[data-kind="ok"] { border-color: var(--moss); color: var(--good-text); }
  .badge[data-kind="blocked"], .badge[data-kind="redacted"] { border-color: var(--oxblood); color: var(--blocked-text); }
  .badge[data-kind="error"] { border-color: var(--copper); color: var(--error-text); }
  @media (max-width: 53rem) { main { grid-template-columns: 1fr; } }
  @media (max-width: 30rem) { .shell { width: calc(100% - 1.25rem); } }
</style>
</head>
<body>
<header>
  <div class="shell top">
    <div>
      <h1>iPhone Harness</h1>
      <div class="device">
        <span class="pill" id="device">iPhone</span>
        <span class="pill mono" id="app">App unavailable</span>
        <span class="pill" id="battery-lock">Battery — · Lock —</span>
        <span class="pill status" id="status" data-state="offline" role="status">Connecting</span>
      </div>
    </div>
    <div class="tools" aria-label="Viewer controls">
      <label for="fps">Polling FPS</label>
      <select id="fps"><option>1</option><option>2</option><option>4</option></select>
      <button id="pause" type="button">Pause</button>
      <button id="overlay" type="button" aria-pressed="true" aria-controls="marks">Set-of-Mark</button>
      <button id="privacy" type="button" aria-pressed="false" aria-controls="frame">Privacy preview</button>
      <button id="refresh" type="button">Refresh now</button>
      <button id="theme" type="button">Light mode</button>
    </div>
  </div>
</header>
<main class="shell">
  <section class="card" aria-labelledby="screen-title">
    <div class="heading"><h2 id="screen-title">Live screen</h2><span id="dimensions" class="mono muted"></span></div>
    <div class="stage">
      <div class="phone" id="phone">
        <figure class="glass">
          <div id="frame-placeholder">Waiting for WebDriverAgent</div>
          <img id="frame" alt="Live iPhone screenshot" hidden>
          <div id="marks" aria-label="Set-of-Mark overlay"></div>
        </figure>
      </div>
    </div>
  </section>
  <aside>
    <section class="card" aria-labelledby="inspect-title">
      <div class="heading"><h2 id="inspect-title">Mark inspector</h2><span class="mono muted" id="mark-count">0 controls</span></div>
      <div class="panel">
        <p class="muted" id="inspect-empty">Hover, focus, or select a numbered control to inspect it.</p>
        <div id="inspect-detail" hidden>
          <dl class="details">
            <dt>Mark</dt><dd id="inspect-mark" class="mono"></dd>
            <dt>Type</dt><dd id="inspect-type"></dd>
            <dt>Label</dt><dd id="inspect-label"></dd>
            <dt>Name</dt><dd id="inspect-name"></dd>
            <dt>Value</dt><dd id="inspect-value"></dd>
            <dt>Center</dt><dd id="inspect-center" class="mono"></dd>
          </dl>
          <div class="command">
            <code id="snippet"></code>
            <button id="copy" type="button" command="--copy" commandfor="snippet">Copy tap command</button>
            <span id="copy-status" role="status"></span>
          </div>
        </div>
      </div>
    </section>
    <section class="card" aria-labelledby="ledger-title">
      <div class="heading"><h2 id="ledger-title">Recent action ledger</h2><span class="mono muted" id="action-count"></span></div>
      <div class="panel">
        <p class="muted" id="ledger-empty">No actions have run yet.</p>
        <ol id="entries" aria-label="Recent actions"></ol>
      </div>
    </section>
  </aside>
</main>
<script>
const byId = id => document.getElementById(id);
const text = (id, value) => {
  const element = byId(id);
  if (element.textContent !== String(value)) element.textContent = value;
};
const fps = byId('fps');
let rate = __VIEWER_FPS__;
if (![1, 2, 4].includes(rate)) fps.add(new Option(String(rate), String(rate)));
fps.value = String(rate);

let paused = false, frameOK = false, stateOK = false, wdaReady = false;
let frameRedacted = false, marksEnabled = true;
let privacy = false, mjpegAvailable = false, mjpegStreaming = false, streaming = false, streamStartedAt = 0;
let connectedApp, imageUrl, selected, hovered, focused, copyTimer;
let marks = [], actionKey = '', markKey = '';
const buttons = new Map();
const overlay = byId('marks');
const frame = byId('frame');
const placeholder = byId('frame-placeholder');

function showTheme(theme) {
  document.documentElement.dataset.theme = theme;
  document.querySelector('meta[name="color-scheme"]').content = theme;
  text('theme', theme === 'dark' ? 'Light mode' : 'Dark mode');
}
showTheme(document.documentElement.dataset.theme);
byId('theme').addEventListener('click', () => {
  const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  showTheme(theme);
  try { localStorage.setItem('iphone-harness-theme', theme); } catch {}
});
window.addEventListener('storage', event => {
  if (event.key === 'iphone-harness-theme' || event.key === null) showTheme(event.newValue === 'light' ? 'light' : 'dark');
});

function setStatus() {
  const liveFrame = frameOK && (streaming || (stateOK && wdaReady));
  const state = paused ? 'paused' : liveFrame ? 'live' : 'offline';
  byId('status').dataset.state = state;
  const live = privacy ? 'Privacy preview' : streaming ? 'Live · MJPEG' : 'Live · Polling';
  text('status', {paused: 'Paused', live, offline: 'WDA offline'}[state]);
}

function showMark() {
  const active = hovered ?? focused ?? selected;
  const mark = overlay.hidden ? null : marks.find(item => item.id === active);
  byId('inspect-empty').hidden = Boolean(mark);
  byId('inspect-detail').hidden = !mark;
  for (const [id, button] of buttons) button.setAttribute('aria-pressed', String(id === active));
  if (!mark) return;
  for (const field of ['mark', 'type', 'label', 'name', 'value']) {
    text('inspect-' + field, mark[field] ?? '—');
  }
  text('inspect-center', '(' + mark.center.join(', ') + ') pt');
  text('snippet', 'iphone-harness tap ' + mark.center[0] + ' ' + mark.center[1]);
}

function renderMarks(items, width, height) {
  const key = JSON.stringify([items, width, height]);
  if (key === markKey) return;
  markKey = key;
  marks = items;
  const ids = new Set(items.map(item => item.id));
  for (const [id, button] of buttons) {
    if (!ids.has(id)) {
      button.remove();
      buttons.delete(id);
      if (selected === id) selected = undefined;
      if (hovered === id) hovered = undefined;
      if (focused === id) focused = undefined;
    }
  }
  items.forEach((item, index) => {
    const id = item.id;
    let button = buttons.get(id);
    if (!button) {
      button = document.createElement('button');
      button.type = 'button';
      button.className = 'mark';
      button.append(document.createElement('span'));
      button.addEventListener('pointerenter', () => { hovered = id; showMark(); });
      button.addEventListener('pointerleave', () => { hovered = undefined; showMark(); });
      button.addEventListener('focus', () => { focused = id; showMark(); });
      button.addEventListener('blur', () => { focused = undefined; showMark(); });
      button.addEventListener('click', () => { selected = id; showMark(); });
      buttons.set(id, button);
    }
    if (overlay.children[index] !== button) overlay.insertBefore(button, overlay.children[index] ?? null);
    const {x, y, width: w, height: h} = item.rect;
    Object.assign(button.style, {
      left: 100 * x / width + '%', top: 100 * y / height + '%',
      width: 100 * w / width + '%', height: 100 * h / height + '%',
    });
    button.dataset.mark = item.mark;
    button.firstElementChild.textContent = item.mark;
    button.setAttribute('aria-label', [item.mark, item.type, item.label || item.name].filter(Boolean).join(' '));
  });
  text('mark-count', items.length + (items.length === 1 ? ' control' : ' controls'));
  showMark();
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  return node;
}

function renderActions(actions) {
  const key = JSON.stringify(actions);
  if (key === actionKey) return;
  actionKey = key;
  byId('ledger-empty').hidden = actions.length > 0;
  text('action-count', actions.length ? actions.length + (actions.length === 1 ? ' entry' : ' entries') : '');
  const rows = actions.map(action => {
    const row = element('li', '', 'entry');
    const status = action.status || 'unknown';
    const badge = element('span', status, 'badge');
    badge.dataset.kind = status;
    const detail = action.detail ?? action.reason;
    const app = action.active_app ?? action.app;
    const timestamp = action.timestamp ?? action.ts;
    row.append(element('strong', action.op ?? 'Action'), badge);
    if (detail != null) row.append(element('p', typeof detail === 'string' ? detail : JSON.stringify(detail), 'wide'));
    if (app) row.append(element('div', typeof app === 'string' ? app : app.bundleId ?? '', 'wide mono'));
    if (timestamp != null) {
      const datetime = new Date(typeof timestamp === 'number' ? timestamp * 1000 : timestamp);
      const time = element('time', Number.isNaN(datetime.getTime()) ? timestamp : datetime.toLocaleString(), 'wide');
      if (!Number.isNaN(datetime.getTime())) time.dateTime = datetime.toISOString();
      row.append(time);
    }
    return row;
  });
  byId('entries').replaceChildren(...rows);
}

function syncOverlay() {
  overlay.hidden = !marksEnabled || frameRedacted || frame.hidden;
  showMark();
}

function showFrame(redacted) {
  frame.hidden = false;
  placeholder.hidden = true;
  if (frameRedacted !== redacted) selected = hovered = focused = undefined;
  frameRedacted = redacted;
  frameOK = true;
  syncOverlay();
  setStatus();
}

function clearFrame(message) {
  frame.removeAttribute('src');
  frame.hidden = true;
  placeholder.hidden = false;
  text('frame-placeholder', message);
  if (imageUrl) URL.revokeObjectURL(imageUrl);
  imageUrl = undefined;
  frameOK = false;
  syncOverlay();
}

async function fetchFrame(signal) {
  try {
    const response = await fetch(privacy ? '/api/frame?privacy=1' : '/api/frame', {signal});
    if (!response.ok) throw new Error();
    const data = await response.blob();
    if (signal.aborted) return;
    const nextUrl = URL.createObjectURL(data);
    frame.src = nextUrl;
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    imageUrl = nextUrl;
    showFrame(response.headers.has('X-WDA-Redacted'));
  } catch {
    if (signal.aborted) return;
    frameOK = false;
    if (frame.hidden) text('frame-placeholder', 'WebDriverAgent screenshot unavailable');
    setStatus();
  }
}

async function fetchState(signal) {
  try {
    const response = await fetch('/api/state?marks=' + Number(marksEnabled), {signal});
    const state = await response.json();
    if (signal.aborted) return;
    if (state.actions) renderActions(state.actions);
    stateOK = response.ok;
    mjpegAvailable = state.mjpeg_available === true;
    mjpegStreaming = state.mjpeg_streaming === true;
    if (!stateOK) return;
    const info = state.device;
    const app = info.active_app?.bundleId;
    if (connectedApp !== app) {
      selected = hovered = focused = undefined;
      connectedApp = app;
      markKey = '';
    }
    text('device', [info.device?.name || 'iPhone', info.os?.version && 'iOS ' + info.os.version].filter(Boolean).join(' · '));
    text('app', app || 'App unavailable');
    const level = info.battery?.level;
    const battery = typeof level === 'number' && level >= 0 ? 'Battery ' + Math.round(level * 100) + '%' : 'Battery —';
    const lock = info.locked === true ? 'Locked' : info.locked === false ? 'Unlocked' : 'Lock —';
    text('battery-lock', battery + ' · ' + lock);
    wdaReady = info.wda_status?.ready === true;
    const {width, height} = info.screen?.screenSize ?? {};
    if (width > 0 && height > 0) {
      byId('phone').style.setProperty('--ratio', width / height);
      text('dimensions', width + ' × ' + height + ' pt' + (info.screen.scale ? ' · ' + info.screen.scale + '×' : ''));
      renderMarks(state.marks, width, height);
    } else {
      text('dimensions', '');
      renderMarks([], 1, 1);
    }
  } catch {
    if (signal.aborted) return;
    stateOK = false;
    mjpegAvailable = false;
    mjpegStreaming = false;
  } finally {
    if (!signal.aborted) {
      updateFrameMode();
      setStatus();
    }
  }
}

function polling(fetchOnce, interval, enabled) {
  let timer, pending;
  const refresh = () => {
    clearTimeout(timer);
    if (pending) return;
    const controller = new AbortController();
    pending = controller;
    fetchOnce(controller.signal).finally(() => {
      if (pending !== controller) return;
      pending = undefined;
      if (enabled()) timer = setTimeout(refresh, interval());
    });
  };
  return {refresh, stop: () => {
    clearTimeout(timer);
    pending?.abort();
    pending = undefined;
  }};
}
const frames = polling(fetchFrame, () => 1000 / rate, () => !paused && !streaming);
const states = polling(fetchState, () => 1000, () => !paused);

function openStream(reconnect) {
  streamStartedAt = Date.now();
  frame.src = reconnect ? '/api/stream?t=' + streamStartedAt : '/api/stream';
}

function updateFrameMode() {
  const useStream = !paused && !privacy && mjpegAvailable;
  if (streaming === useStream) {
    if (streaming && !mjpegStreaming && Date.now() - streamStartedAt > 1500) openStream(true);
    return;
  }
  streaming = useStream;
  fps.disabled = streaming;
  if (streaming) {
    frames.stop();
    clearFrame('Connecting to the live stream');
    openStream(false);
  } else {
    const message = paused ? 'Live stream paused' : privacy ? 'Waiting for a privacy preview' : 'Waiting for a screenshot';
    clearFrame(message);
    if (!paused) frames.refresh();
  }
}

frame.addEventListener('load', () => {
  if (streaming) showFrame(false);
});
frame.addEventListener('error', () => {
  if (!streaming) return;
  mjpegAvailable = false;
  mjpegStreaming = false;
  updateFrameMode();
  setStatus();
});

function refresh(reconnect = false) {
  if (streaming && !paused && reconnect) openStream(true);
  else if (!streaming) frames.refresh();
  states.refresh();
}

fps.addEventListener('change', () => {
  rate = Number(fps.value);
  if (!paused && !streaming) frames.refresh();
});
byId('pause').addEventListener('click', () => {
  paused = !paused;
  text('pause', paused ? 'Resume' : 'Pause');
  if (paused) {
    frames.stop();
    states.stop();
  }
  updateFrameMode();
  if (!paused) refresh(false);
  setStatus();
});
byId('refresh').addEventListener('click', () => refresh(true));
byId('overlay').addEventListener('click', event => {
  marksEnabled = !marksEnabled;
  event.currentTarget.setAttribute('aria-pressed', String(marksEnabled));
  selected = hovered = focused = undefined;
  renderMarks([], 1, 1);
  syncOverlay();
  states.stop();
  if (!paused) states.refresh();
});
byId('privacy').addEventListener('click', event => {
  privacy = !privacy;
  event.currentTarget.setAttribute('aria-pressed', String(privacy));
  frames.stop();
  if (!streaming) clearFrame(privacy ? 'Waiting for a privacy preview' : 'Waiting for a screenshot');
  updateFrameMode();
  if (!paused && !streaming) frames.refresh();
  setStatus();
});

async function copyCommand() {
  let message;
  try {
    await navigator.clipboard.writeText(byId('snippet').textContent);
    message = 'Copied';
  } catch {
    message = 'Copy failed. Select the command to copy it.';
  }
  text('copy-status', byId('copy-status').textContent === message ? message + '\\u00a0' : message);
  clearTimeout(copyTimer);
  copyTimer = setTimeout(() => text('copy-status', ''), 2400);
}
if ('CommandEvent' in window) {
  document.addEventListener('command', event => {
    if (event.command === '--copy' && event.target === byId('snippet')) copyCommand();
  }, true);
} else {
  byId('copy').addEventListener('click', copyCommand);
}
refresh();
</script>
</body>
</html>
"""
