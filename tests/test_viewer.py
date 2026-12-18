import io
import json
import os
import select
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from iphone_harness import viewer
from iphone_harness.adapter import PhoneHarnessAdapter
from iphone_harness.cli import _parser as cli_parser
from iphone_harness.usb import USBManager
from iphone_harness.viewer import create_viewer_server
from iphone_harness.wda import WDAClient
from mock_wda import PNG, SETTINGS


@contextmanager
def _live(wda, work, **options):
    adapter = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(work))
    with create_viewer_server(adapter, port=0, **options) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=3)


@contextmanager
def _mjpeg(*, stall=False):
    image = io.BytesIO()
    Image.new("RGB", (12, 24), "#a45a2a").save(image, "JPEG")
    jpeg = image.getvalue()
    part = b"--BoundaryString\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)
    part += jpeg + b"\r\n\r\n"
    disconnected = threading.Event()
    clients = set()
    clients_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            if self.path == "/clients":
                with clients_lock:
                    count = len(clients)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(str(count).encode())
                return
            with clients_lock:
                clients.add(self.client_address)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=--BoundaryString")
            try:
                with suppress(OSError):
                    self.end_headers()
                    while True:
                        self.wfile.write(part)
                        ready, _, _ = select.select([self.connection], [], [], 4 if stall else 0.04)
                        if ready or stall:
                            return
            finally:
                with clients_lock:
                    clients.remove(self.client_address)
                disconnected.set()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", part, disconnected
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.12", "::", "127.0.0.2"])
def test_rejects_non_local_bind(host):
    with pytest.raises(ValueError, match="Viewer host"):
        create_viewer_server(None, host=host, port=0)


def test_default_port_is_8796(monkeypatch):
    bound = []
    monkeypatch.setattr(viewer._ViewerServer, "__init__", lambda self, address, handler: bound.append(address))
    create_viewer_server(None, mjpeg_url="http://127.0.0.1:9100")
    assert bound == [("127.0.0.1", 8796)]
    assert cli_parser().parse_args(["view"]).viewer_port == 8796


def test_busy_viewer_port_reports_viewer_port_hint(cli, wda):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(OSError, match=rf"Port {port} is already in use on 127\.0\.0\.1; .*--viewer-port"):
            create_viewer_server(None, port=port, mjpeg_url="http://127.0.0.1:9100")
        res = cli("view", "--url", wda.url, "--viewer-port", port, "--mjpeg-url", "http://127.0.0.1:9100",
                  expected=1)
    assert "already in use" in res.stderr and "--viewer-port <port>" in res.stderr
    assert "Traceback" not in res.stderr


@pytest.mark.parametrize("endpoint", [
    "http://192.0.2.12:9100", "http://127.0.0.2:9100", "http://[::2]:9100",
    "https://127.0.0.1:9100", "http://localhost@192.0.2.12", "http://user@localhost",
    "http://[::1]:65536", "http://localhost\\@192.0.2.12",
])
def test_rejects_non_loopback_or_invalid_mjpeg_url(endpoint):
    with pytest.raises(ValueError, match="MJPEG URL"):
        create_viewer_server(None, port=0, mjpeg_url=endpoint)


def test_stream_proxies_bytes_and_closes_upstream_on_browser_disconnect(wda, tmp_path):
    with _mjpeg() as (upstream, part, disconnected), _live(wda, tmp_path, mjpeg_url=upstream) as url:
        with urlopen(f"{url}/api/stream", timeout=3) as stream:
            assert stream.headers["Content-Type"] == "multipart/x-mixed-replace; boundary=--BoundaryString"
            assert stream.headers["Cache-Control"] == "no-store"
            assert stream.headers["X-Content-Type-Options"] == "nosniff"
            assert stream.headers["Cross-Origin-Resource-Policy"] == "same-origin"
            assert stream.read(2 * len(part)) == part * 2
            with urlopen(f"{url}/api/state?marks=0", timeout=3) as state:
                assert json.load(state)["mjpeg_available"] is True
            with pytest.raises(HTTPError) as bad_host:
                urlopen(Request(f"{url}/api/stream", headers={"Host": "rebind.example"}), timeout=3)
            assert bad_host.value.code == 403
            assert not disconnected.is_set()
        assert disconnected.wait(timeout=2)


def test_stream_shutdown_is_bounded_with_an_open_stalled_upstream(wda, tmp_path):
    with _mjpeg(stall=True) as (upstream, part, disconnected):
        start = time.monotonic()
        with _live(wda, tmp_path, mjpeg_url=upstream) as url:
            stream = urlopen(f"{url}/api/stream", timeout=3)
            assert stream.read(len(part)) == part
        with stream:
            assert stream.read() == b""
        assert disconnected.wait(timeout=0.5)
        assert time.monotonic() - start < 3


@pytest.mark.parametrize("unreachable", [True, False])
def test_stream_unavailable_returns_json(wda, tmp_path, unreachable):
    upstream = wda.url
    if unreachable:
        with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as closed:
            upstream = f"http://127.0.0.1:{closed.server_port}"
    with _live(wda, tmp_path, mjpeg_url=upstream) as url:
        with urlopen(f"{url}/api/state?marks=0", timeout=3) as state:
            assert json.load(state)["mjpeg_available"] is False
        with pytest.raises(HTTPError) as offline:
            urlopen(f"{url}/api/stream", timeout=3)
        assert offline.value.code == 503
        assert offline.value.headers["Content-Type"] == "application/json"
        assert "unavailable" in json.load(offline.value)["error"]


def test_stream_does_not_follow_upstream_redirects(wda, tmp_path):
    with _mjpeg() as (upstream, _, _), _live(wda, tmp_path, mjpeg_url=upstream + "/redirect") as url:
        with pytest.raises(HTTPError) as redirected:
            urlopen(f"{url}/api/stream", timeout=3)
        assert redirected.value.code == 503


def _write_sample_ledger(work):
    work.mkdir(parents=True, exist_ok=True)
    events = [
        {"ts": "2026-11-25T15:12:00Z", "op": "launch_app", "detail": "Opened Settings",
         "app": SETTINGS, "status": "ok"},
        {"ts": "2026-11-25T15:12:06Z", "op": "tap_id", "detail": "Wi-Fi",
         "app": SETTINGS, "status": "ok"},
        {"ts": "2026-11-25T15:12:10Z", "op": "type_text", "detail": "Secure input",
         "app": SETTINGS, "status": "blocked"},
        {"ts": "2026-11-25T15:12:15Z", "op": "screenshot", "detail": "Protected screen",
         "app": SETTINGS, "status": "redacted"},
        {"ts": "2026-11-25T15:12:19Z", "op": "swipe", "detail": "WDA did not respond",
         "app": SETTINGS, "status": "error"},
    ]
    with (work / "actions.jsonl").open("w") as log:
        for event in events:
            print(json.dumps(event), file=log)
            print("{unfinished", file=log)
        print("[]", file=log)
        print('{"invalid":NaN}', file=log)
        print('{"invalid":1e1000}', file=log)
    return events


def test_viewer_serves_png_device_marks_and_action_ledger(wda, tmp_path):
    wda.active = SETTINGS
    events = _write_sample_ledger(tmp_path)
    with _live(wda, tmp_path, host="localhost", fps=4) as url:
        with urlopen(url, timeout=5) as reply:
            assert reply.headers["Content-Type"].startswith("text/html")
            assert b"iPhone Harness" in reply.read()
        with urlopen(url + "/api/state", timeout=5) as reply:
            state = json.load(reply)
        with urlopen(url + "/api/frame", timeout=5) as reply:
            assert reply.headers["Content-Type"] == "image/png"
            assert reply.headers["Cache-Control"] == "no-store"
            assert reply.read() == PNG
        with pytest.raises(HTTPError) as bad_host:
            urlopen(Request(url + "/api/frame", headers={"Host": "rebind.example"}), timeout=5)
        assert bad_host.value.code == 403

    info = state["device"]
    assert info["active_app"]["bundleId"] == SETTINGS
    assert info["device"]["name"] == "Test iPhone"
    assert info["os"]["version"] == "26.5"
    assert info["screen"]["screenSize"] == {"width": 393, "height": 852}
    assert info["screen"]["scale"] == 3
    assert info["battery"]["level"] == 0.76
    assert info["locked"] is False
    assert info["wda_status"]["ready"] is True
    assert [(mark["mark"], mark["label"]) for mark in state["marks"]] == [(1, "Wi-Fi"), (2, "Search")]
    assert state["marks"][0] == {
        "mark": 1, "id": "0.0.0", "type": "Button", "label": "Wi-Fi", "name": "wifi-row",
        "value": "Home network", "rect": {"x": 12, "y": 100, "width": 360, "height": 44}, "center": [192, 122],
    }
    assert state["actions"] == list(reversed(events))


def test_frame_wda_failure_is_json_and_server_recovers(wda, tmp_path):
    with _live(wda, tmp_path) as url:
        with urlopen(url + "/api/state", timeout=5) as reply:
            assert json.load(reply)["actions"] == []
        wda.faults["/screenshot"] = wda.error("unknown error", "fixture offline", 503)
        with pytest.raises(HTTPError) as failure:
            urlopen(url + "/api/frame", timeout=5)
        assert failure.value.code == 503
        assert failure.value.headers["Content-Type"] == "application/json"
        assert "unavailable" in json.load(failure.value)["error"]
        del wda.faults["/screenshot"]
        with urlopen(url + "/api/frame", timeout=5) as reply:
            assert reply.read() == PNG


def test_action_ledger_keeps_only_fifty_newest_entries(wda, tmp_path):
    with (tmp_path / "actions.jsonl").open("w") as log:
        for i in range(73):
            print(json.dumps({"op": "tap", "detail": i, "status": "ok"}), file=log)
    with _live(wda, tmp_path) as url, urlopen(url + "/api/state", timeout=5) as reply:
        actions = json.load(reply)["actions"]
    assert [action["detail"] for action in actions] == list(range(72, 22, -1))


def _playwright(node):
    resolve = [node, "-p", "require.resolve('playwright')"]
    direct = subprocess.run(resolve, capture_output=True, text=True, timeout=5)
    if direct.returncode == 0:
        return direct.stdout.strip()
    if shutil.which("mise"):
        result = subprocess.run(["mise", "where", "playwright"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            package = Path(result.stdout.strip()) / "node_modules" / "playwright"
            if package.is_dir():
                return str(package)
    pytest.skip("The Playwright Node package is required for the Chromium check")


BROWSER_CHECK = """
const assert = require('node:assert/strict');
const path = require('node:path');
const [packagePath, executablePath, url, output] = process.argv.slice(1);
const { chromium } = require(packagePath);

(async () => {
  const browser = await chromium.launch({ executablePath, headless: true, args: ['--disable-gpu'] });
  try {
    const context = await browser.newContext({ viewport: {width: 1280, height: 1040},
      colorScheme: 'light', permissions: ['clipboard-read', 'clipboard-write'] });
    const page = await context.newPage();
    const errors = [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    page.on('pageerror', err => errors.push(err.message));
    await page.goto(url);
    await page.locator('#status[data-state=live]').waitFor();
    assert.equal(await page.locator('#status').textContent(), 'Live · Polling');
    await page.waitForFunction(() => document.querySelector('#frame').naturalWidth > 0);
    assert.equal(await page.locator('.mark').count(), 2);
    const sample = ['WDA did not respond', 'Protected screen', 'Secure input', 'Wi-Fi', 'Opened Settings'];
    const rendered = await page.locator('.entry p').allTextContents();
    assert.deepEqual(rendered.filter(detail => sample.includes(detail)), sample);
    assert.equal(await page.locator('.entry').filter({hasText: 'WDA did not respond'}).locator('.badge').textContent(), 'error');

    const wifi = page.getByRole('button', {name: '1 Button Wi-Fi'});
    await wifi.hover();
    assert.equal(await page.locator('#inspect-center').textContent(), '(192, 122) pt');
    await wifi.click();
    await page.getByRole('button', {name: 'Copy tap command'}).click();
    await page.getByText('Copied', {exact: true}).waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'iphone-harness tap 192 122');

    const overlay = page.getByRole('button', {name: 'Set-of-Mark'});
    await Promise.all([
      page.waitForResponse(res => res.url().endsWith('/api/state?marks=0') && res.ok()),
      overlay.click(),
    ]);
    assert.equal(await overlay.getAttribute('aria-pressed'), 'false');
    assert.equal(await wifi.isVisible(), false);
    await overlay.click();
    assert.equal(await overlay.getAttribute('aria-pressed'), 'true');
    await wifi.waitFor();

    await page.getByRole('button', {name: 'Pause', exact: true}).click();
    assert.equal(await page.locator('#status').textContent(), 'Paused');
    const requests = [];
    page.on('request', request => { if (request.url().includes('/api/')) requests.push(request.url()); });
    await page.waitForTimeout(650);
    assert.equal(requests.length, 0);
    await Promise.all([
      page.waitForResponse(res => res.url().endsWith('/api/frame') && res.ok()),
      page.getByRole('button', {name: 'Refresh now'}).click(),
    ]);
    await page.getByRole('button', {name: 'Resume', exact: true}).click();
    await page.locator('#status[data-state=live]').waitFor();

    async function theme(name, background, card) {
      assert.equal(await page.locator('html').getAttribute('data-theme'), name);
      assert.equal(await page.locator('body').evaluate(el => getComputedStyle(el).backgroundColor), background);
      assert.equal(await page.locator('.card').first().evaluate(el => getComputedStyle(el).backgroundColor), card);
      assert.equal(await page.locator('html').evaluate(el => getComputedStyle(el).colorScheme), name);
      assert.equal(await wifi.isVisible(), true);
      await page.screenshot({ path: path.join(output, 'viewer-' + name + '.png') });
    }
    await theme('dark', 'rgb(27, 22, 18)', 'rgb(38, 32, 26)');
    await page.getByRole('button', {name: 'Light mode'}).click();
    await theme('light', 'rgb(237, 228, 211)', 'rgb(246, 240, 228)');
    await page.reload();
    await page.locator('#status[data-state=live]').waitFor();
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
    assert.equal(await page.evaluate(() => localStorage.getItem('iphone-harness-theme')), 'light');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_headless_chromium_renders_both_themes_and_interactive_marks(wda, tmp_path):
    chromium = shutil.which("chromium")
    node = shutil.which("node")
    if not chromium or not node:
        pytest.skip("System Chromium and Node.js are required for the headless viewer check")
    playwright = _playwright(node)
    image = pytest.importorskip("PIL.Image")
    wda.active = SETTINGS
    _write_sample_ledger(tmp_path)
    output = Path(os.getenv("IPHONE_HARNESS_VIEWER_SCREENSHOTS", tmp_path)).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with _live(wda, tmp_path, mjpeg_url=wda.url) as url:
        result = subprocess.run(
            [node, "-e", BROWSER_CHECK, playwright, chromium, url, str(output)],
            capture_output=True, text=True, timeout=30,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("dark", "light"):
        screenshot = output / f"viewer-{name}.png"
        with image.open(screenshot) as rendered:
            assert rendered.format == "PNG"
            assert rendered.size == (1280, 1040)
            assert sum(count > 0 for count in rendered.histogram()) > 30
        with image.open(screenshot) as rendered:
            rendered.verify()


STREAM_BROWSER_CHECK = r"""
const assert = require('node:assert/strict');
const [playwright, executablePath, url, upstream] = process.argv.slice(1);
const { chromium } = require(playwright);
(async () => {
  const browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    page.on('pageerror', err => errors.push(err.message));
    await page.goto(url);
    const frame = page.locator('#frame');
    const status = value => page.waitForFunction(value =>
      document.querySelector('#status').textContent === value, value);
    const live = async () => {
      await status('Live · MJPEG');
      await frame.waitFor();
      assert.equal(await frame.getAttribute('src'), '/api/stream');
      assert.equal(await frame.evaluate(img => img.naturalWidth), 12);
      assert.equal(await page.locator('#fps').isDisabled(), true);
    };
    await live();
    await page.getByRole('button', {name: 'Pause', exact: true}).click();
    await status('Paused');
    assert.equal(await frame.getAttribute('src'), null);
    const requests = [];
    const noteRequest = request => {
      if (request.url().includes('/api/')) requests.push(request.url());
    };
    page.on('request', noteRequest);
    await page.waitForTimeout(1200);
    assert.deepEqual(requests, []);
    assert.equal(await (await fetch(upstream + '/clients')).text(), '0');
    await page.getByRole('button', {name: 'Resume', exact: true}).click();
    await live();

    const preview = page.getByRole('button', {name: 'Privacy preview'});
    const [redaction] = await Promise.all([
      page.waitForResponse(res => res.url().endsWith('/api/frame?privacy=1') && res.ok()),
      preview.press('Space'),
    ]);
    assert.equal(redaction.headers()['x-wda-redacted'], '1');
    assert.equal(await preview.getAttribute('aria-pressed'), 'true');
    await status('Privacy preview');
    assert.match(await frame.getAttribute('src'), /^blob:/);
    assert.equal(await page.locator('#marks').isHidden(), true);
    await preview.click();
    assert.equal(await preview.getAttribute('aria-pressed'), 'false');
    await live();
    const [reconnected] = await Promise.all([
      page.waitForRequest(req => req.url().includes('/api/stream?t=')),
      page.getByRole('button', {name: 'Refresh now'}).click(),
    ]);
    assert.match(reconnected.url(), /\/api\/stream\?t=\d+$/);
    await status('Live · MJPEG');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_headless_chromium_plays_pauses_and_switches_mjpeg_to_privacy_preview(wda, tmp_path):
    chromium = shutil.which("chromium")
    node = shutil.which("node")
    if not chromium or not node:
        pytest.skip("System Chromium and Node.js are required for the headless viewer check")
    playwright = _playwright(node)
    wda.active = "com.chase.mobile"
    with _mjpeg() as (upstream, _, _), _live(wda, tmp_path, mjpeg_url=upstream) as url:
        result = subprocess.run(
            [node, "-e", STREAM_BROWSER_CHECK, playwright, chromium, url, upstream],
            capture_output=True, text=True, timeout=20,
        )
    assert result.returncode == 0, result.stdout + result.stderr


def test_viewer_polling_does_not_flood_action_ledger_and_cli_wiring(cli, wda, tmp_path):
    from iphone_harness.wda import WDAError
    from mock_wda import node

    with _live(wda, tmp_path) as url:
        wda.requests.clear()
        with urlopen(f"{url}/api/frame", timeout=5) as response:
            assert response.status == 200 and response.read().startswith(b"\x89PNG\r\n\x1a\n")
        assert [path for _, path, _ in wda.requests] == ["/screenshot"]
        wda.active = "com.chase.mobile"
        with urlopen(f"{url}/api/frame", timeout=5) as response:
            assert response.headers.get("X-WDA-Redacted") is None
            assert response.read() == PNG
        with urlopen(f"{url}/api/state", timeout=5) as response:
            sensitive = json.loads(response.read())
        assert sensitive["marks"] == []
        with urlopen(f"{url}/api/frame?privacy=1", timeout=5) as response:
            assert response.headers.get("X-WDA-Redacted") == "1"
            assert response.read() != PNG
        assert not (tmp_path / "actions.jsonl").exists()

        # Viewer polling must never overwrite the agent's cached mark map in work/last-som.json.
        wda.active = SETTINGS
        wda.requests.clear()
        with urlopen(f"{url}/api/state?marks=0", timeout=5) as response:
            state = json.load(response)
        assert state["marks"] == [] and state["device"]["active_app"]["bundleId"] == SETTINGS
        assert not any(path.split("?")[0].endswith("/source") for _, path, _ in wda.requests)
        assert not (tmp_path / "last-som.json").exists()
        agent = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
        agent_marks = agent.marks()
        assert agent_marks[0]["label"] == "Wi-Fi"
        wda.tree = node("Application", "Settings", None, 0, 0, 393, 852, children=(
            node("Window", None, None, 0, 0, 393, 852, children=(
                node("Button", "Delete", "delete-row", 12, 100, 360, 44),
            )),
        ))
        with urlopen(f"{url}/api/state", timeout=5) as response:
            state = json.loads(response.read())
        assert state["marks"][0]["label"] == "Delete"
        with pytest.raises(WDAError, match="changed"):
            agent.tap_id(1, retries=0)

    work = tmp_path / "setup-work"
    res = cli("setup", "--step", "csr", "--work-dir", work, "--json")
    payload = json.loads(res.stdout)
    assert payload["ok"] and (work / "wda-dev.key").is_file() and (work / "wda-dev.csr").is_file()

    bad = cli("view", "--host", "0.0.0.0", "--url", wda.url, expected=1)
    assert "127.0.0.1" in bad.stderr
    bad_mjpeg = cli("view", "--mjpeg-url", "http://192.0.2.12:9100", expected=1)
    assert "MJPEG URL" in bad_mjpeg.stderr


def test_viewer_reports_mjpeg_streaming_state(wda, tmp_path):
    with _mjpeg() as (mjpeg_url, _, _), _live(wda, tmp_path, mjpeg_url=mjpeg_url) as url:
        with urlopen(f"{url}/api/state?marks=0", timeout=5) as response:
            before = json.load(response)
        assert before["mjpeg_available"] is True and before["mjpeg_streaming"] is False
        with urlopen(f"{url}/api/stream", timeout=5) as stream:
            assert stream.read(16)
            with urlopen(f"{url}/api/state?marks=0", timeout=5) as response:
                during = json.load(response)
            assert during["mjpeg_streaming"] is True
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with urlopen(f"{url}/api/state?marks=0", timeout=5) as response:
                after = json.load(response)
            if after["mjpeg_streaming"] is False:
                break
            time.sleep(0.05)
        assert after["mjpeg_streaming"] is False
