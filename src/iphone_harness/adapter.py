"""Phone Harness's send/supports/ops seam and policy-checked WDA operations."""

import io
import json
import math
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

from .apps import resolve_app
from .ocr import ocr_png
from .safety import SafetyBlockedError, SafetyPolicy, private_json, record_action, redaction_png, utc_timestamp
from .som import CONTROLS, annotate_png, extract_marks, tappable_area
from .ui import Element, matches
from .usb import USBManager
from .wda import WDAClient, WDAError


class Unsupported(RuntimeError):
    """The USB iOS backend has no implementation for the requested operation."""


def _box(node: Element) -> dict:
    center = node.center
    return {
        "text": node.label or node.name or node.value or "",
        "confidence": 1.0, "source": "tree", "x": center[0], "y": center[1],
        "w": node.rect.width, "h": node.rect.height,
    }


def _node(node: Element) -> dict:
    result = node.to_dict(nested=False)
    result.update({
        "text": node.label or node.value or "", "desc": node.name or "",
        "clickable": node.enabled is not False and tappable_area(node) and node.type in CONTROLS,
        "x": node.center[0] if node.center else None, "y": node.center[1] if node.center else None,
    })
    return result


def _text_boxes(trees, query, exact=False):
    return [_box(node) for root in trees for node in root.walk()
            if tappable_area(node) and matches(node, query, exact=exact, field="text")]


def _mark_identity(mark):
    return mark["type"], mark["label"], mark["name"] or mark["id"], mark["rect"]


class PhoneHarnessAdapter:
    name = "iphone-usb-wda"

    def __init__(
        self, client: WDAClient, usb: USBManager, udid: str | None = None, *,
        policy: SafetyPolicy | None = None, allow_sensitive: bool = False, source: str = "adapter",
    ):
        self._client = client
        self.usb = usb
        self.udid = udid
        self.policy = policy or SafetyPolicy.load(usb.work)
        self.allow_sensitive = allow_sensitive
        self.action_source = source
        self._som_path = usb.work / "last-som.json"
        self._som_cache = (None, None)
        self._handlers = {
            "screen.capture": self.capture, "screen.bounds": self.bounds, "screen.require": self.bounds,
            "screen.text": self.screen, "tree": self.ui,
            "input.tap": self.tap, "input.press": self.long_press, "input.drag": self.drag,
            "input.scroll": self.scroll_delta, "input.keys": self.press, "input.text": self.input_text,
            "nav.home": self.home,
            "apps.launch": self.open_app, "apps.current": self.current_app, "apps.list": self.list_apps,
            "apps.terminate": self.terminate_app,
            "session.state": self.connection_state, "session.require": self.bounds,
            "session.refocus": lambda: None, "session.detail": self.connection_detail,
            "focus.probe": lambda: (False,), "focus.diff": lambda before, after: {
                "raised": False, "stole_focus": False,
            },
        }

    def supports(self, op: str) -> bool:
        return op in self._handlers

    def ops(self) -> list[str]:
        return list(self._handlers)

    def send(self, op: str, **kwargs):
        if not self.supports(op):
            try:
                from phone_harness.transport import Unsupported as UpstreamUnsupported
            except ImportError:
                UpstreamUnsupported = Unsupported
            raise UpstreamUnsupported(f"{self.name} cannot {op!r}")
        return self._handlers[op](**kwargs)

    def _record(self, op, detail, app, status, reason=None):
        record_action(self.usb.work, self.action_source, op, detail, app, status, reason)

    def _inspect(self, *, actions=False, format="json", target=None, text=None, buttons=False,
                 need_tree=False, include_sensitive=False):
        if self.policy.mode == "off":
            try:
                app = self.current_app()
            except WDAError:
                app = None
            return app, self._client.source(format) if need_tree else (), None
        app = self.current_app()
        if not app:
            raise WDAError("WDA could not identify the foreground app")
        reason = self.policy.app_reason(app) or self.policy.app_reason(target)
        if not reason and text:
            reason = self.policy.text_reason(text, actions=actions)
        trees = self._client.source() if not reason or need_tree and include_sensitive else ()
        checks_actions = actions or app.casefold() == "com.apple.appstore"
        reason = reason or self.policy.screen_reason(trees, actions=checks_actions)
        if not reason:
            try:
                message = self._client.alert_text()
            except WDAError as exc:
                if exc.code != "no such alert":
                    raise
            else:
                reason = self.policy.text_reason(message, actions=checks_actions)
                if buttons and not reason:
                    reason = next((reason for label in self._client.alert_buttons()
                                   if (reason := self.policy.text_reason(label, actions=checks_actions))), None)
        if need_tree and format != "json" and (not reason or include_sensitive):
            trees = self._client.source(format)
            reason = reason or self.policy.screen_reason(trees, actions=checks_actions)
        if (not reason or need_tree and include_sensitive) and self.current_app() != app:
            raise WDAError("Foreground app changed during the safety check", code="stale element reference")
        return app, trees, reason

    def _blocked(self, op, detail, app, reason):
        self._record(op, detail, app, "blocked", reason)
        raise SafetyBlockedError(f"{op} blocked by safety policy ({reason}). "
                                 "Use --allow-sensitive or confirm=True only with explicit approval.")

    @contextmanager
    def _action(self, op, detail="iPhone action", *, confirm=False, target=None, text=None,
                buttons=False, need_tree=False, actions=True):
        app, reason = None, None
        allowed = confirm is True or self.allow_sensitive or self.policy.mode != "enforce"
        try:
            try:
                app, trees, reason = self._inspect(actions=actions, target=target, text=text,
                                                   buttons=buttons, need_tree=need_tree, include_sensitive=allowed)
            except WDAError as exc:
                if not allowed and exc.code != "stale element reference":
                    self._blocked(op, detail, app, "could not verify the foreground screen")
                if self.policy.mode != "off" and not need_tree:
                    app, trees, reason = None, (), "could not verify the foreground screen"
                else:
                    raise
            if reason and not allowed:
                self._blocked(op, detail, app, reason)
            yield app, trees
        except SafetyBlockedError:
            raise
        except (OSError, RuntimeError, ValueError, TypeError):
            self._record(op, detail, app, "error", "Action failed")
            raise
        else:
            prefix = "Audit" if self.policy.mode == "audit" else "Confirmed"
            self._record(op, detail, app, "ok", f"{prefix}: {reason}" if reason else None)

    def tap(self, x, y, *, confirm=False):
        with self._action("tap", "Touch at coordinates", confirm=confirm):
            return self._client.tap(x, y)

    def double_tap(self, x, y, *, confirm=False):
        with self._action("double_tap", "Double touch at coordinates", confirm=confirm):
            return self._client.double_tap(x, y)

    def long_press(self, x, y, duration=0.8, *, confirm=False):
        with self._action("long_press", "Press and hold at coordinates", confirm=confirm):
            return self._client.long_press(x, y, duration)

    def swipe_points(self, x1, y1, x2, y2, duration=0.35, *, confirm=False):
        with self._action("swipe", "Swipe between coordinates", confirm=confirm):
            return self._client.swipe(x1, y1, x2, y2, duration)

    def type_text(self, text: str, delay=0.03, keystrokes=False, *, confirm=False):
        with self._action("type_text", f"<{len(text)} chars>", confirm=confirm):
            return self._client.type_text(text)

    def input_text(self, s: str, delay=0.03, keystrokes=False, *, confirm=False):
        return self.type_text(s, delay, keystrokes, confirm=confirm)

    def home(self, *, confirm=False):
        with self._action("home", "Home Screen", confirm=confirm):
            return self._client.home()

    def press_button(self, name: str, *, confirm=False):
        with self._action("press_button", "Hardware button", confirm=confirm):
            return self._client.press_button(name)

    def lock(self, *, confirm=False):
        with self._action("lock", "Lock screen", confirm=confirm):
            return self._client.lock()

    def unlock(self, *, confirm=False):
        with self._action("unlock", "Unlock screen", confirm=confirm):
            return self._client.unlock()

    def _app_action(self, op, name, *, confirm):
        bundle_id = resolve_app(name, self.usb, self.udid)
        with self._action(op, "App operation", confirm=confirm, target=bundle_id):
            return bundle_id, getattr(self._client, "launch_app" if op == "open_app" else op)(bundle_id)

    def open_app(self, name: str, *, confirm=False) -> str:
        return self._app_action("open_app", name, confirm=confirm)[0]

    def launch_app(self, bundle_id: str, *, confirm=False):
        return self._app_action("launch_app", bundle_id, confirm=confirm)[1]

    def activate_app(self, bundle_id: str, *, confirm=False):
        return self._app_action("activate_app", bundle_id, confirm=confirm)[1]

    def terminate_app(self, bundle_id: str, *, confirm=False):
        return self._app_action("terminate_app", bundle_id, confirm=confirm)[1]

    def open_url(self, url: str, *, confirm=False):
        scheme = urlsplit(url).scheme
        with self._action("open_url", "Open URL", confirm=confirm, target=scheme):
            return self._client.open_url(url)

    def alert(self, action="get", *, button=None, confirm=False):
        mutates = action in {"accept", "dismiss"}
        with self._action("alert", "Alert operation", confirm=confirm, text=button,
                          buttons=mutates and button is None, actions=mutates):
            return self._client.alert(action, button=button)

    def alert_buttons(self, *, confirm=False) -> list[str]:
        with self._action("alert_buttons", "Read alert buttons", confirm=confirm, actions=False):
            return self._client.alert_buttons()

    def get_clipboard(self, *, confirm=False) -> str:
        with self._action("get_clipboard", "Read clipboard text", confirm=confirm, buttons=True):
            return self._client.get_clipboard()

    def set_clipboard(self, text: str, *, confirm=False):
        with self._action("set_clipboard", f"<{len(text)} chars>", confirm=confirm):
            return self._client.set_clipboard(text)

    def orientation(self, value=None, *, confirm=False) -> str:
        if value is None:
            return self._client.orientation()
        with self._action("orientation", "Change orientation", confirm=confirm):
            return self._client.orientation(value)

    def bounds(self) -> dict:
        screen = self._client.screen_info()
        size = screen["screenSize"]
        return {"x": 0, "y": 0, "w": size["width"], "h": size["height"],
                "id": screen.get("displayId", 0)}

    def _screenshot_state(self, annotate):
        try:
            return self._inspect(need_tree=annotate, include_sensitive=self.policy.mode != "enforce")
        except WDAError:
            if self.policy.mode == "off":
                raise
            return None, (), "could not verify the foreground screen"

    def screenshot_data(self, *, annotate=False, record=True) -> tuple[bytes, dict]:
        op, detail = "screenshot", "Annotated PNG" if annotate else "Screen PNG"
        app, reason = None, None
        try:
            before = self._screenshot_state(annotate) if self.policy.mode != "off" else (None, (), None)
            data = self._client.screenshot()
            app, trees, reason = self._screenshot_state(annotate)
            if self.policy.mode != "off":
                reason = before[2] or reason
                if before[0] != app:
                    reason = reason or "foreground app changed during capture"
            redacted = bool(reason and self.policy.mode == "enforce" and self.policy.redact_screenshots)
            metadata = {"redacted": redacted}
            if redacted:
                with Image.open(io.BytesIO(data)) as raw:
                    size = raw.size
                data = redaction_png(size, reason)
                metadata["reason"] = reason
            if annotate:
                marks = [] if redacted else extract_marks(trees)
                if marks and self.policy.mode != "off" and (
                    [_mark_identity(mark) for mark in extract_marks(before[1])] !=
                    [_mark_identity(mark) for mark in marks]
                ):
                    marks = []
                if marks:
                    data = annotate_png(data, marks, self._client.screen_info())
                self._save_marks(app, marks)
                metadata["marks"] = marks
        except (OSError, RuntimeError, ValueError):
            if record:
                self._record(op, detail, app, "error", "Capture failed")
            raise
        if record:
            self._record(op, detail, app, "redacted" if redacted else "ok",
                         reason if redacted else f"Audit: {reason}" if reason and self.policy.mode == "audit" else None)
        return data, metadata

    def save_screenshot(self, path=None, *, annotate=False, with_metadata=False):
        data, metadata = self.screenshot_data(annotate=annotate)
        if path is None:
            self.usb.work.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(suffix=".png", dir=self.usb.work, delete=False) as output:
                output.write(data)
                path = output.name
        else:
            path = Path(path).resolve()
            path.write_bytes(data)
        return {"path": str(path), **metadata} if with_metadata else str(path)

    def capture(self, path=None) -> tuple[str, dict]:
        return self.save_screenshot(path), self.bounds()

    def screenshot(self, path=None, *, annotate=False) -> str:
        saved = self.save_screenshot(path, annotate=annotate)
        print(saved)
        return saved

    def screen_info(self) -> dict:
        screen = self._client.screen_info()
        size, scale = screen["screenSize"], screen["scale"]
        return {"window": {"x": 0, "y": 0, "w": size["width"], "h": size["height"]},
                "frontmost": False, "img_px": [round(size["width"] * scale), round(size["height"] * scale)]}

    def image_point(self, x, y, image_size=None) -> tuple[float, float]:
        info = self.screen_info()
        width, height = image_size or info["img_px"]
        if width <= 0 or height <= 0:
            raise ValueError("Image dimensions must be positive")
        return x * info["window"]["w"] / width, y * info["window"]["h"] / height

    def tap_image_point(self, x, y, image_size=None, *, confirm=False):
        return self.tap(*self.image_point(x, y, image_size), confirm=confirm)

    def _visible_tree(self, op, format="json", *, record=True):
        app, trees, reason = self._inspect(format=format, need_tree=True,
                                           include_sensitive=self.policy.mode != "enforce")
        if reason:
            if self.policy.mode == "enforce":
                if record:
                    self._record(op, "Accessibility data", app, "redacted", reason)
                trees = None
            elif record:
                self._record(op, "Accessibility data", app, "ok", f"Audit: {reason}")
        return app, trees

    def source(self, format="json"):
        return self._visible_tree("ui", format)[1] or ()

    def find_elements(self, text=None, *, exact=False, field="text", predicate=None, visible_only=False):
        if text is not None and predicate is not None:
            raise ValueError("Specify either text or an iOS predicate")
        _, trees = self._visible_tree("find")
        if trees is None:
            return []
        if predicate is not None:
            return self._client.find_elements(predicate=predicate, visible_only=visible_only)
        return [node for root in trees for node in root.walk()
                if (not visible_only or node.visible is not False)
                and (text is None or matches(node, text, exact=exact, field=field))]

    def screen(self, min_confidence=0.3) -> list[dict]:
        return [_box(node) for node in self.find_elements(visible_only=True)
                if tappable_area(node) and (node.label or node.name or node.value) and min_confidence <= 1]

    def find_text(self, query: str, exact: bool = False, *, ocr_fallback=False) -> list[dict]:
        trees = self._visible_tree("find_text")[1]
        return self._find_text(trees, query, exact, ocr_fallback)[0]

    def _find_text(self, trees, query, exact, use_ocr, *, deadline=None):
        if trees is None:
            return [], ()
        found = _text_boxes(trees, query, exact)
        if found or not use_ocr:
            return found, ()
        query = query.casefold()
        boxes = self._ocr_text(required=False, deadline=deadline)
        return ([box for box in boxes
                 if (box["text"].casefold() == query if exact else query in box["text"].casefold())],
                tuple(box["text"] for box in boxes))

    def ocr_text(self, *, required=True) -> list[dict]:
        return self._ocr_text(required=required)

    def _ocr_text(self, *, required, deadline=None):
        data, metadata = self.screenshot_data()
        if metadata["redacted"]:
            self._record("ocr_text", "Local OCR", None, "redacted", metadata["reason"])
            return []
        screen = self._client.screen_info()
        timeout = 15 if deadline is None else min(15, deadline - time.monotonic())
        return ocr_png(data, screen, required=required, timeout=timeout) if timeout > 0 else []

    @staticmethod
    def _wait_parameters(timeout, interval):
        if not math.isfinite(timeout) or timeout < 0 or not math.isfinite(interval) or interval <= 0:
            raise ValueError("Timeout must be non-negative and poll interval must be positive")
        return time.monotonic() + timeout

    def _wait_for(self, query, timeout, interval, exact, use_ocr, *, gone):
        deadline = self._wait_parameters(timeout, interval)
        request_deadline = deadline if timeout else None  # A zero timeout still checks once.
        with self._client.request_deadline(request_deadline):
            while True:
                try:
                    _, trees = self._visible_tree("wait_until_gone" if gone else "wait_for_text")
                    results, _ = self._find_text(trees, query, exact, use_ocr, deadline=request_deadline)
                except WDAError as exc:
                    if time.monotonic() >= deadline:
                        break
                    if exc.code != "stale element reference":
                        raise
                else:
                    if gone and trees is not None and not results:
                        return True
                    if not gone and results:
                        return results[0]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(interval, remaining))
        state = "to disappear" if gone else "to appear"
        raise WDAError(f"Timed out waiting for text {query!r} {state}")

    def wait_for_text(self, query, *, timeout=10.0, interval=0.35, exact=False, use_ocr=False):
        return self._wait_for(query, timeout, interval, exact, use_ocr, gone=False)

    def wait_until_gone(self, query, *, timeout=10.0, interval=0.35, exact=False):
        return self._wait_for(query, timeout, interval, exact, False, gone=True)

    def scroll_until_found(self, query, *, direction="down", max_scrolls=8, amount=0.45,
                           exact=False, settle=0.35, use_ocr=False, confirm=False):
        if max_scrolls < 0 or not math.isfinite(settle) or settle < 0:
            raise ValueError("Scroll limit and settle time must be non-negative")
        last = None
        for attempt in range(max_scrolls + 1):
            app, trees = self._visible_tree("scroll_until_found")
            found, recognized = self._find_text(trees, query, exact, use_ocr)
            if found:
                return found[0]
            state = (app, trees, recognized)
            if state == last or attempt == max_scrolls:
                break
            last = state
            self.scroll(direction, amount, confirm=confirm)
            time.sleep(settle)
        raise WDAError(f"Could not find text {query!r} after {attempt} scroll(s)")

    @staticmethod
    @contextmanager
    def _retry(attempt, retries, retry_delay):
        try:
            yield
        except WDAError as exc:
            if attempt >= retries or exc.code not in {
                "stale element reference", "no such element", "element not interactable",
            }:
                raise
            time.sleep(retry_delay)

    @staticmethod
    def _attempts(retries, retry_delay):
        if retries < 0 or not math.isfinite(retry_delay) or retry_delay < 0:
            raise ValueError("Retries and retry delay must be non-negative")
        return range(retries + 1)

    def tap_element(self, query, index=0, exact=False, *, retries=2, retry_delay=0.35, confirm=False):
        for attempt in self._attempts(retries, retry_delay):
            with self._retry(attempt, retries, retry_delay):
                with self._action("tap_text", "Tap matching text", confirm=confirm, text=query,
                                  need_tree=True) as (_, trees):
                    found = [node for root in trees for node in root.walk()
                             if tappable_area(node) and node.enabled is not False
                             and matches(node, query, exact=exact, field="text")]
                    if not 0 <= index < len(found):
                        raise WDAError(f"No tappable UI match {index} for {query!r} ({len(found)} found)",
                                       code="no such element")
                    node = found[index]
                    self._client.tap(*node.center)
                    return node

    def tap_text(self, query: str, index: int = 0, exact: bool = False, *,
                 retries=2, retry_delay=0.35, confirm=False) -> dict:
        return _box(self.tap_element(query, index, exact, retries=retries, retry_delay=retry_delay, confirm=confirm))

    def _save_marks(self, app, marks):
        state = {"ts": utc_timestamp(), "app": app, "url": self._client.url, "udid": self.udid, "marks": marks}
        self._som_cache = private_json(self._som_path, state), state

    def _load_marks(self):
        try:
            stat = self._som_path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns)
            cached_stamp, state = self._som_cache
            if stamp != cached_stamp:
                with self._som_path.open() as file:
                    stat = os.fstat(file.fileno())
                    state = json.load(file)
                self._som_cache = (stat.st_ino, stat.st_mtime_ns), state
            if state["url"] == self._client.url and state.get("udid") == self.udid:
                return state
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        raise WDAError("No Set-of-Mark scan for this iPhone. Capture a new annotated screenshot or run phone_marks.")

    def marks(self, *, persist=True, record=True) -> list[dict]:
        app, trees = self._visible_tree("marks", record=record)
        marks = extract_marks(trees or ())
        if persist:
            self._save_marks(app, marks)
        return marks

    def tap_id(self, mark_id: int, *, retries=2, retry_delay=0.35, confirm=False) -> dict:
        for attempt in self._attempts(retries, retry_delay):
            with self._retry(attempt, retries, retry_delay):
                with self._action("tap_id", "Tap numbered mark", confirm=confirm, need_tree=True) as (app, trees):
                    state = self._load_marks()
                    if state["app"] != app:
                        raise WDAError("The foreground app changed. Capture a new annotated screenshot.")
                    mark = next((item for item in state["marks"] if item["mark"] == mark_id), None)
                    if mark is None:
                        raise WDAError(f"No mark {mark_id}. Capture a new annotated screenshot.")
                    current = next((item for item in extract_marks(trees)
                                    if _mark_identity(item) == _mark_identity(mark)), None)
                    if current is None:
                        raise WDAError("The marked element changed. Capture a new annotated screenshot.",
                                       code="stale element reference")
                    self._client.tap(*current["center"])
                    return {**current, "mark": mark_id}

    def ui(self) -> list[dict]:
        return [_node(node) for root in self.source() for node in root.walk()]

    def find_nodes(self, query=None, exact=False, clickable_only=False, nodes=None) -> list[dict]:
        items = self.ui() if nodes is None else nodes
        if clickable_only:
            items = [node for node in items if node["clickable"]]
        if query is None:
            return items
        query = query.casefold()
        return [node for node in items if any(
            (field.casefold() == query if exact else query in field.casefold())
            for field in (node["text"], node["desc"], node["identifier"], node["id"]) if field)]

    def tap_node(self, node: dict, *, confirm=False) -> dict:
        if node["x"] is None or node["y"] is None:
            raise WDAError("UI node has no coordinates.")
        self.tap(node["x"], node["y"], confirm=confirm)
        return node

    def tap_ui(self, query: str, index=0, exact=False, clickable_only=False, *, confirm=False) -> dict:
        with self._action("tap_ui", "Tap matching UI node", confirm=confirm, text=query,
                          need_tree=True) as (_, trees):
            nodes = [_node(node) for root in trees for node in root.walk()]
            hits = [node for node in self.find_nodes(query, exact, clickable_only, nodes)
                    if node["visible"] is not False and node["enabled"] is not False and node["x"] is not None]
            if not 0 <= index < len(hits):
                raise WDAError(f"No tappable UI match {index} for {query!r} ({len(hits)} found)")
            self._client.tap(hits[index]["x"], hits[index]["y"])
            return hits[index]

    def drag(self, x1, y1, x2, y2, duration=0.35, steps=14, *, confirm=False):
        return self.swipe_points(x1, y1, x2, y2, duration, confirm=confirm)

    def _gesture(self, bounds, x, y, dx, dy, duration, *, confirm=False):
        x = bounds["w"] / 2 if x is None else x
        y = bounds["h"] / 2 if y is None else y
        x1 = min(max(0, x - dx / 2), bounds["w"] - 1)
        x2 = min(max(0, x + dx / 2), bounds["w"] - 1)
        y1 = min(max(0, y - dy / 2), bounds["h"] - 1)
        y2 = min(max(0, y + dy / 2), bounds["h"] - 1)
        return self.swipe_points(x1, y1, x2, y2, duration, confirm=confirm)

    def scroll_delta(self, x, y, dy, dx=0, steps=14, *, confirm=False):
        return self._gesture(self.bounds(), x, y, -dx, -dy, 0.35, confirm=confirm)

    def swipe(self, direction: str, distance=0.4, at=None, *, duration=0.12, confirm=False):
        directions = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
        if direction not in directions or not 0 < distance <= 1:
            raise ValueError("Use up, down, left, or right and a distance above 0 and at most 1")
        mx, my = directions[direction]
        bounds = self.bounds()
        x, y = at if at is not None else (None, None)
        return self._gesture(bounds, x, y, mx * bounds["w"] * distance, my * bounds["h"] * distance,
                             duration, confirm=confirm)

    def scroll(self, direction="down", amount=0.3, at=None, *, confirm=False):
        reverse = {"up": "down", "down": "up", "left": "right", "right": "left"}
        if direction not in reverse:
            raise ValueError("Use up, down, left, or right")
        return self.swipe(reverse[direction], amount, at, duration=0.35, confirm=confirm)

    def press(self, combo: str, *, confirm=False):
        if combo in {"home", "volumeUp", "volumeDown"}:
            return self.press_button(combo, confirm=confirm)
        keys = {"return": "\n", "enter": "\n", "tab": "\t", "backspace": "\b"}
        if combo.lower() not in keys:
            raise Unsupported(f"WDA does not map key combination {combo!r}")
        return self.type_text(keys[combo.lower()], confirm=confirm)

    def current_app(self) -> str | None:
        return self.active_app().get("bundleId")

    def active_app(self) -> dict:
        return self._client.active_app()

    def running_apps(self) -> list[dict]:
        return self._client.running_apps()

    def device_info(self) -> dict:
        return self._client.device_info()

    def app_state(self, bundle_id: str):
        return self._client.app_state(bundle_id)

    def list_apps(self, include_system=False) -> list[str]:
        return list(self.usb.installed_apps(self.udid, include_system=include_system))

    def connection_state(self) -> str:
        return "ready" if not self.connection_detail() else "unavailable"

    def connection_detail(self) -> str:
        try:
            return "" if self._client.status().get("ready") else "WDA is not ready."
        except WDAError as exc:
            return str(exc)

    def policy_info(self) -> dict:
        return {**self.policy.describe(), "allow_sensitive": self.allow_sensitive}

    def script_globals(self) -> dict:
        return {
            **{name: getattr(self, name) for name in (
                "send", "supports", "ops", "screen", "screenshot", "screen_info", "image_point", "find_text",
                "tap_text", "ui", "find_nodes", "tap_ui", "tap_node", "drag", "swipe", "scroll", "press",
                "type_text", "open_app", "current_app", "list_apps", "connection_state", "connection_detail",
                "tap", "double_tap", "long_press", "home", "press_button", "lock", "unlock", "alert",
                "launch_app", "activate_app", "terminate_app", "app_state", "active_app", "device_info",
                "tap_image_point", "marks", "tap_id", "wait_for_text", "wait_until_gone", "scroll_until_found",
                "ocr_text", "open_url", "alert_buttons", "get_clipboard", "set_clipboard", "orientation",
            )},
            "wait": time.sleep, "phone": self, "json": json,
        }
