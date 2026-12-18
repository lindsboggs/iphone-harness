"""HTTP transport and WebDriver/Appium commands for an already-running WDA."""

import base64
import binascii
import json
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from xml.etree.ElementTree import ParseError

from .ui import Element, matches, parse_source

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"


class WDAError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def session_lost(self) -> bool:
        # W3C uses 404 for several unrelated errors, including "no such alert".
        return self.code == "invalid session id" or (
            self.status == 404 and self.code is None
        )


class WDAClient:
    def __init__(self, url: str = "http://127.0.0.1:8100", *, timeout: float = 10):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError("WDA URL must be an HTTP(S) base URL")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("HTTP timeout must be positive")
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.session_id: str | None = None
        self._lock = RLock()
        self._opener = build_opener(ProxyHandler({}))
        self._deadline = ContextVar("wda_request_deadline", default=None)

    @contextmanager
    def request_deadline(self, deadline: float | None):
        token = self._deadline.set(deadline)
        try:
            yield
        finally:
            self._deadline.reset(token)

    def _request(self, method: str, path: str, data: dict | None = None) -> dict:
        try:
            body = None if data is None else json.dumps(data, allow_nan=False).encode()
        except ValueError as exc:
            raise ValueError(f"Invalid WebDriver request data: {exc}") from exc
        request = Request(self.url + path, body, {"Content-Type": "application/json"}, method=method)
        deadline = self._deadline.get()
        timeout = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise WDAError("WDA request deadline expired")
        try:
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    status, raw = response.status, response.read()
            except HTTPError as exc:
                with exc:
                    status, raw = exc.code, exc.read()
        except (TimeoutError, URLError, OSError) as exc:
            raise WDAError(f"{method} {path}: {exc}") from exc
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            payload = None
        value = payload.get("value") if isinstance(payload, dict) else None
        detail = value if isinstance(value, dict) else {}
        code = detail.get("error")
        if status >= 400 or code:
            message = detail.get("message") or f"HTTP {status}"
            raise WDAError(f"{method} {path}: {message}", status=status, code=code)
        if not isinstance(payload, dict) or "value" not in payload:
            raise WDAError(f"{method} {path}: invalid WebDriver JSON response", status=status)
        return payload

    def _get(self, path: str):
        return self._request("GET", path)["value"]

    def status(self) -> dict:
        return self._get("/status")

    def _session(self, *, reuse: bool = True) -> str:
        if self.session_id is None and reuse:
            current = self._request("GET", "/status").get("sessionId")
            if isinstance(current, str) and current:
                self.session_id = current
        if self.session_id is None:
            payload = self._request("POST", "/session", {
                "capabilities": {"alwaysMatch": {}, "firstMatch": [{}]},
            })
            value = payload["value"]
            session_id = (value.get("sessionId") if isinstance(value, dict) else None) or payload.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise WDAError("POST /session: response has no session ID")
            self.session_id = session_id
        return self.session_id

    def _call(self, method: str, path: str, data: dict | None = None):
        with self._lock:
            session = quote(self._session(), safe="")
            try:
                return self._request(method, f"/session/{session}{path}", data)["value"]
            except WDAError as exc:
                if not exc.session_lost:
                    raise
                self.session_id = None
                # Another client may have replaced the session in the meantime.
                replacement = self._request("GET", "/status").get("sessionId")
                if isinstance(replacement, str) and replacement and quote(replacement, safe="") != session:
                    self.session_id = replacement
                session = quote(self._session(reuse=False), safe="")
                return self._request(method, f"/session/{session}{path}", data)["value"]

    def device_info(self) -> dict:
        return {
            "device": self._get("/wda/device/info"),
            "os": self.status().get("os", {}),
            "screen": self.screen_info(),
            "battery": self._call("GET", "/wda/batteryInfo"),
            "locked": self._get("/wda/locked"),
            "active_app": self.active_app(),
        }

    def screen_info(self) -> dict:
        return self._get("/wda/screen")

    def screenshot(self, path: str | Path | None = None) -> bytes:
        try:
            png = base64.b64decode(self._get("/screenshot"), validate=True)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise WDAError("GET /screenshot: invalid base64 image") from exc
        if not png.startswith(PNG_SIGNATURE):
            raise WDAError("GET /screenshot: expected PNG bytes from WDA")
        if path is not None:
            Path(path).write_bytes(png)
        return png

    def source(self, format: str = "json") -> tuple[Element, ...]:
        if format not in {"json", "xml"}:
            raise ValueError("Source format must be json or xml")
        raw = self._get(f"/source?format={format}")
        try:
            return parse_source(raw)
        except (ValueError, ParseError) as exc:
            raise WDAError(f"Invalid WDA {format} source: {exc}") from exc

    def find_elements(self, text: str | None = None, *, exact: bool = False, field: str = "text",
                      predicate: str | None = None, visible_only: bool = False) -> list[Element]:
        if predicate is not None:
            if text is not None:
                raise ValueError("Specify either text or an iOS predicate")
            refs = self._call("POST", "/elements", {"using": "predicate string", "value": predicate})
            elements = [self._element(ref, i) for i, ref in enumerate(refs)]
        else:
            elements = [node for root in self.source() for node in root.walk()
                        if text is None or matches(node, text, exact=exact, field=field)]
        return [node for node in elements if not visible_only or node.visible is not False]

    def _element(self, ref: dict, index: int) -> Element:
        element_id = ref.get(ELEMENT_KEY) or ref.get("ELEMENT")
        if not element_id:
            raise WDAError("WDA returned a search result without an element ID")
        path = f"/element/{quote(element_id, safe='')}"
        # WDA includes a set of attributes in find responses when configured,
        # but the defaults are minimal. Read only the attributes still missing.
        attrs = dict(ref)
        for key in ("type", "label", "name", "value"):
            if key not in attrs:
                attrs[key] = self._call("GET", f"{path}/attribute/{key}")
        for key, suffix in (("rect", "rect"), ("enabled", "enabled"), ("visible", "displayed")):
            if key not in attrs:
                attrs[key] = self._call("GET", f"{path}/{suffix}")
        return replace(parse_source(attrs)[0], id=element_id, index=index)

    def tap_text(self, text: str, *, index: int = 0, exact: bool = False, field: str = "text") -> Element:
        found = [node for node in self.find_elements(text, exact=exact, field=field, visible_only=True)
                 if node.enabled is not False and node.rect and node.rect.width > 0 and node.rect.height > 0]
        if not 0 <= index < len(found):
            raise WDAError(f"No tappable UI match {index} for {text!r} ({len(found)} found)")
        node = found[index]
        self.tap(*node.rect.center)
        return node

    def tap(self, x: float, y: float):
        return self._call("POST", "/wda/tap", {"x": x, "y": y})

    def double_tap(self, x: float, y: float):
        return self._call("POST", "/wda/doubleTap", {"x": x, "y": y})

    def long_press(self, x: float, y: float, duration: float = 0.8):
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Press duration must be positive")
        return self._call("POST", "/wda/touchAndHold", {"x": x, "y": y, "duration": duration})

    def swipe(self, x1: float, y1: float, x2: float, y2: float, duration: float = 0.35):
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Swipe duration must be positive")
        # WDA's dragfromtoforduration takes the pre-drag hold duration.
        # W3C pointerMove sets the duration of the travel itself.
        actions = [
            {"type": "pointerMove", "duration": 0, "x": round(x1), "y": round(y1), "origin": "viewport"},
            {"type": "pointerDown", "button": 0},
            {"type": "pointerMove", "duration": round(duration * 1000),
             "x": round(x2), "y": round(y2), "origin": "viewport"},
            {"type": "pointerUp", "button": 0},
        ]
        return self._call("POST", "/actions", {"actions": [
            {"type": "pointer", "id": "finger", "parameters": {"pointerType": "touch"}, "actions": actions},
        ]})

    def type_text(self, text: str):
        return self._call("POST", "/wda/keys", {"value": [text]})

    def home(self):
        return self._request("POST", "/wda/homescreen", {})["value"]

    def press_button(self, name: str):
        if name not in {"home", "volumeUp", "volumeDown"}:
            raise ValueError("Button must be home, volumeUp, or volumeDown")
        return self._call("POST", "/wda/pressButton", {"name": name})

    def lock(self):
        return self._request("POST", "/wda/lock", {})["value"]

    def unlock(self):
        return self._request("POST", "/wda/unlock", {})["value"]

    def open_url(self, url: str):
        if not urlsplit(url).scheme or any(char.isspace() for char in url):
            raise ValueError("URL must contain a scheme and no unescaped whitespace")
        return self._call("POST", "/url", {"url": url})

    def alert_buttons(self) -> list[str]:
        return self._call("GET", "/wda/alert/buttons")

    def alert_text(self) -> str:
        return self._get("/alert/text")

    def alert(self, action: str = "get", *, button: str | None = None):
        if button is not None and action not in {"accept", "dismiss"}:
            raise ValueError("A button is only valid for alert accept or dismiss")
        if action == "get":
            return self._call("GET", "/alert/text")
        if action == "buttons":
            return self.alert_buttons()
        if action not in {"accept", "dismiss"}:
            raise ValueError("Alert action must be get, buttons, accept, or dismiss")
        return self._call("POST", f"/alert/{action}", {"name": button} if button is not None else {})

    def get_clipboard(self) -> str:
        data = self._call("POST", "/wda/getPasteboard", {"contentType": "plaintext"})
        try:
            return base64.b64decode(data, validate=True).decode("utf-8")
        except (TypeError, ValueError, binascii.Error) as exc:
            raise WDAError("WDA returned invalid UTF-8 clipboard data") from exc

    def set_clipboard(self, text: str):
        content = base64.b64encode(text.encode("utf-8")).decode("ascii")
        return self._call("POST", "/wda/setPasteboard", {"content": content, "contentType": "plaintext"})

    def orientation(self, value: str | None = None) -> str:
        if value is not None:
            value = value.upper()
            if value not in {"PORTRAIT", "LANDSCAPE", "UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT",
                             "UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDEDOWN"}:
                raise ValueError("Use portrait, landscape, or a supported UIA_DEVICE_ORIENTATION constant")
            self._call("POST", "/orientation", {"orientation": value})
        return self._call("GET", "/orientation")

    def _app(self, action: str, bundle_id: str):
        return self._call("POST", f"/wda/apps/{action}", {"bundleId": bundle_id})

    def launch_app(self, bundle_id: str):
        return self._app("launch", bundle_id)

    def activate_app(self, bundle_id: str):
        return self._app("activate", bundle_id)

    def terminate_app(self, bundle_id: str):
        return self._app("terminate", bundle_id)

    def app_state(self, bundle_id: str):
        return self._app("state", bundle_id)

    def active_app(self) -> dict:
        return self._get("/wda/activeAppInfo")

    def running_apps(self) -> list[dict]:
        return self._call("GET", "/wda/apps/list")
