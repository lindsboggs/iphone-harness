"""In-process and subprocess HTTP fixtures implementing the WDA wire contract."""

import base64
import json
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SPRINGBOARD = "com.apple.springboard"
SETTINGS = "com.apple.Preferences"
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"
PREDICATE = "type == 'XCUIElementTypeButton' AND label CONTAINS[c] 'Wi-Fi'"


def png() -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = [b"\x00" + bytes((230, 219, 194)) * 3 for _ in range(4)]
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


PNG = png()


def node(kind, label, name, x, y, w, h, *, value=None, visible="1", enabled="1", children=()):
    return {
        "type": kind, "label": label, "name": name, "value": value, "rawIdentifier": name,
        "isEnabled": enabled, "isVisible": visible, "rect": {"x": x, "y": y, "width": w, "height": h},
        "children": list(children),
    }


WIFI = node("Button", "Wi-Fi", "wifi-row", 12, 100, 360, 44, value="Home network")
TREE = node("Application", "Settings", None, 0, 0, 393, 852, children=(
    node("Window", None, None, 0, 0, 393, 852, children=(
        WIFI,
        node("Button", "Wi-Fi details", "disabled-wifi", 12, 150, 360, 44, enabled="0"),
        node("Button", "Wi-Fi hidden", "hidden-wifi", 12, 200, 360, 44, visible="0"),
        node("TextField", "Search", "search", 22, 58, 345, 32, value=""),
    )),
))
XML = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" label="Settings"
  x="0" y="0" width="393" height="852" enabled="true" visible="true">
  <XCUIElementTypeWindow type="XCUIElementTypeWindow" x="0" y="0" width="393" height="852">
    <XCUIElementTypeButton type="XCUIElementTypeButton" label="Wi-Fi" name="wifi-row" value="Home network"
      x="12" y="100" width="360" height="44" enabled="true" visible="true"/>
  </XCUIElementTypeWindow>
</XCUIElementTypeApplication></AppiumAUT>"""


class MockWDA:
    def __init__(self, port=0, *, marker_file: Path | None = None, events_file: Path | None = None):
        self.requests: list[tuple[str, str, dict | None]] = []
        self.session: str | None = None
        self.sessions_created = 0
        self.active = SPRINGBOARD
        self.apps = {SPRINGBOARD: 4}
        self.locked = False
        self.alert_text = "Allow Settings to use Bluetooth?"
        self.alert_choices = ["Don't Allow", "Allow"]
        self.last_alert_action = None
        self.text = ""
        self.clipboard = ""
        self.orientation = "PORTRAIT"
        self.opened_urls = []
        self.tree = TREE
        self.image = PNG
        self.source_states = []
        self.scroll_states = []
        self.tap_states = []
        self.delay = {}
        self.faults = {}
        self.marker_file = marker_file
        self.events_file = events_file

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                size = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(size)) if size else None
                parsed = urlsplit(self.path)
                path = parsed.path
                self.server.mock.requests.append((self.command, self.path, data))
                if self.server.mock.events_file:
                    with self.server.mock.events_file.open("a") as target:
                        print(json.dumps(["http", self.command, self.path, data]), file=target)
                if path in self.server.mock.delay:
                    time.sleep(self.server.mock.delay[path])
                status, content = self.server.mock.dispatch(self.command, path, parse_qs(parsed.query), data)
                body = content if isinstance(content, bytes) else json.dumps(content).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = handle_request

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.mock = self

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def value(self, value):
        return 200, {"value": value, "sessionId": self.session}

    @staticmethod
    def error(code, message, status=404):
        return status, {"value": {"error": code, "message": message}}

    def dispatch(self, method, path, query, data):
        fault = self.faults.get(path)
        if fault:
            return fault.pop(0) if isinstance(fault, list) else fault
        if self.marker_file and not self.marker_file.is_file():
            return self.error("unknown error", "runner not started", 503)
        if (method, path) == ("GET", "/status"):
            build = {"productBundleIdentifier": "com.facebook.WebDriverAgentRunner"}
            if self.marker_file and self.marker_file.is_file():
                build["upgradedAt"] = self.marker_file.read_text()
            return self.value({"ready": True, "build": build, "os": {"version": "26.5"}})
        if (method, path) == ("GET", "/wda/shutdown"):
            if self.marker_file:
                self.marker_file.unlink(missing_ok=True)
            return 200, b"Shutting down"
        if (method, path) == ("POST", "/session"):
            if data != {"capabilities": {"alwaysMatch": {}, "firstMatch": [{}]}}:
                return self.error("invalid argument", "Unexpected capabilities", 400)
            self.sessions_created += 1
            self.session = f"session-{self.sessions_created}"
            return self.value({"sessionId": self.session, "capabilities": {}})
        if (method, path) == ("GET", "/alert/text"):
            return self.session_command(method, path, data)
        if method == "GET" and path == "/source" and self.source_states:
            self.tree = self.source_states.pop(0)
        standalones = {
            "/wda/device/info": {"name": "Test iPhone", "model": "iPhone"},
            "/wda/screen": {"screenSize": {"width": 393, "height": 852}, "scale": 3, "displayId": 1},
            "/wda/locked": self.locked,
            "/wda/activeAppInfo": {"bundleId": self.active},
            "/screenshot": base64.b64encode(self.image).decode(),
            "/source": XML if query.get("format") == ["xml"] else self.tree,
        }
        if method == "GET" and path in standalones:
            return self.value(standalones[path])
        if method == "POST" and path == "/wda/homescreen":
            self._activate(SPRINGBOARD)
            return self.value(None)
        if method == "POST" and path in {"/wda/lock", "/wda/unlock"}:
            self.locked = path == "/wda/lock"
            return self.value(None)
        if path.startswith("/session/"):
            _, _, used, *segments = path.split("/")
            if self.session is None or self.session != used:
                return self.error("invalid session id", f"Session {used} is invalid")
            return self.session_command(method, "/" + "/".join(segments), data)
        return self.error("unknown command", path)

    def _activate(self, bundle_id):
        if self.active in self.apps:
            self.apps[self.active] = 3
        self.active = bundle_id
        self.apps[bundle_id] = 4

    def session_command(self, method, path, data):
        if (method, path) == ("GET", "/wda/batteryInfo"):
            return self.value({"level": 0.76, "state": 2})
        if (method, path) == ("GET", "/wda/apps/list"):
            return self.value([{"bundleId": key} for key in self.apps])
        if method == "POST" and path.startswith("/wda/apps/"):
            bundle_id = data["bundleId"]
            if path in {"/wda/apps/launch", "/wda/apps/activate"}:
                self._activate(bundle_id)
                return self.value(None)
            if path == "/wda/apps/state":
                return self.value(self.apps.get(bundle_id, 1))
            if path == "/wda/apps/terminate":
                killed = self.apps.pop(bundle_id, None) is not None
                if self.active == bundle_id:
                    self._activate(SPRINGBOARD)
                return self.value(killed)
        if method == "POST" and path == "/elements":
            if data != {"using": "predicate string", "value": PREDICATE}:
                return self.value([])
            return self.value([{ELEMENT_KEY: "native-element-1"}])
        if method == "GET" and path.startswith("/element/native-element-1/"):
            attr = path.rsplit("/", 1)[1]
            attrs = {**WIFI, "type": "XCUIElementTypeButton", "enabled": True, "displayed": True}
            if attr in attrs:
                return self.value(attrs[attr])
        if path.startswith("/alert/") or path == "/wda/alert/buttons":
            if self.alert_text is None:
                return self.error("no such alert", "No alert is present")
            if (method, path) == ("GET", "/alert/text"):
                return self.value(self.alert_text)
            if (method, path) == ("GET", "/wda/alert/buttons"):
                return self.value(self.alert_choices)
            if method == "POST" and path in {"/alert/accept", "/alert/dismiss"}:
                if "name" in data and data["name"] not in self.alert_choices:
                    return self.error("no such element", "No alert button with that name")
                self.last_alert_action = path, data.get("name")
                self.alert_text = None
                return self.value(None)
        if (method, path) == ("POST", "/url"):
            self.opened_urls.append(data["url"])
            return self.value(None)
        if (method, path) == ("POST", "/wda/getPasteboard") and data == {"contentType": "plaintext"}:
            return self.value(base64.b64encode(self.clipboard.encode()).decode())
        if (method, path) == ("POST", "/wda/setPasteboard") and data["contentType"] == "plaintext":
            self.clipboard = base64.b64decode(data["content"]).decode()
            return self.value(None)
        if (method, path) == ("GET", "/orientation"):
            return self.value(self.orientation)
        if (method, path) == ("POST", "/orientation"):
            value = data["orientation"]
            self.orientation = "LANDSCAPE" if "LANDSCAPE" in value else "PORTRAIT"
            return self.value(None)
        if method == "POST" and path == "/wda/keys":
            self.text += "".join(data["value"])
            return self.value(None)
        if method == "POST" and path in {
            "/wda/tap", "/wda/doubleTap", "/wda/touchAndHold", "/actions", "/wda/pressButton",
        }:
            states = self.scroll_states if path == "/actions" else self.tap_states if path == "/wda/tap" else []
            if states:
                self.tree = states.pop(0)
            return self.value(None)
        return self.error("unknown command", path)

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        return self

    def serve(self):
        self.server.serve_forever(poll_interval=0.05)

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
