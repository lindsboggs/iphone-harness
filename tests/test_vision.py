import json
import time
from pathlib import Path

import pytest
from PIL import Image

from iphone_harness.adapter import PhoneHarnessAdapter
from iphone_harness.ocr import ocr_png
from iphone_harness.som import extract_marks
from iphone_harness.ui import parse_source
from iphone_harness.usb import USBManager
from iphone_harness.wda import WDAClient, WDAError

from mock_wda import SETTINGS, TREE, WIFI, node
from vision_fakes import screenshot_png, text_screen


def test_marks_deduplicate_and_skip_noninteractive_nodes():
    tree = parse_source(node("Application", "App", None, 0, 0, 393, 852, children=(
        node("Cell", "Row", None, 12, 100, 360, 44, children=(
            WIFI, node("StaticText", "Wi-Fi", None, 12, 100, 360, 44),
        )),
        node("Button", "Disabled", None, 10, 200, 30, 30, enabled="0"),
        node("Button", "Hidden", None, 10, 240, 30, 30, visible="0"),
        node("Button", "No area", None, 10, 280, 0, 30),
        node("Image", "Profile", None, 10, 320, 20, 30),
        node("SearchField", "Search", None, 30, 380, 90, 40),
        node("StaticText", "Header", None, 30, 460, 90, 40),
    )))
    marks = extract_marks(tree)
    assert [(m["mark"], m["type"], m["label"]) for m in marks] == [
        (1, "Button", "Wi-Fi"), (2, "Image", "Profile"), (3, "SearchField", "Search"),
    ]
    assert marks[0]["center"] == [192, 122] and marks[0]["id"] == "0.0.0"
    fallback = parse_source(node("StaticText", "Empty list", None, 30, 460, 90, 40))
    assert extract_marks(fallback)[0]["label"] == "Empty list"


def test_springboard_marks_labeled_icons_and_widgets(wda, tmp_path):
    from iphone_harness.viewer import collect_marks

    wda.tree = node("Application", "SpringBoard", None, 0, 0, 393, 852, children=(
        node("Icon", None, None, 0, 0, 0, 0, children=(
            node("Icon", "Fitness", "Widget", 22, 110, 160, 160),
            node("Icon", "Settings", None, 23, 300, 60, 60),
            node("Icon", None, "Moblin", 105, 300, 60, 60),
        )),
        node("Icon", None, None, 22, 400, 60, 60),
        node("Icon", "Empty", None, 22, 470, 0, 0),
        node("Icon", "Invalid", None, 22, 550, float("inf"), 60),
    ))
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    expected = [(1, "Fitness", "Widget"), (2, "Settings", None), (3, None, "Moblin")]
    for marks in (phone.marks(), collect_marks(parse_source(wda.tree))):
        assert [(mark["mark"], mark["label"], mark["name"]) for mark in marks] == expected
        assert all(mark["type"] == "Icon" for mark in marks)
    assert phone.tap_id(2)["center"] == [53, 330]


def test_annotation_and_mark_tap_in_separate_cli_processes(wda, cli, tmp_path):
    wda.active = SETTINGS
    wda.image = screenshot_png()
    work = tmp_path / "mark-work"
    options = ("--work-dir", work, "--url", wda.url, "--json")
    output = tmp_path / "annotated.png"
    shot = json.loads(cli("screenshot", output, "--annotate", *options).stdout)
    assert shot["redacted"] is False
    assert shot["marks"][0] == {"mark": 1, "id": "0.0.0", "type": "Button", "label": "Wi-Fi",
                               "name": "wifi-row", "value": "Home network",
                               "rect": {"x": 12, "y": 100, "width": 360, "height": 44}, "center": [192, 122]}
    with Image.open(output) as image:
        image.verify()
    with Image.open(output) as image:
        assert image.size == (786, 1704)
        assert image.getpixel((60, 200)) == (255, 195, 99)
        assert image.getpixel((400, 244)) == (255, 255, 255)
    cache = work / "last-som.json"
    state = json.loads(cache.read_text())
    assert state["app"] == SETTINGS and state["ts"].endswith("Z")
    assert cache.stat().st_mode & 0o777 == 0o600
    marked = json.loads(cli("tap", "--id", 1, *options).stdout)
    assert marked["center"] == [192, 122]
    assert any(p.endswith("/wda/tap") and data == {"x": 192, "y": 122} for _, p, data in wda.requests)
    wda.active = "com.example.Different"
    assert "foreground app changed" in cli("tap", "--id", 1, *options, expected=1).stdout


def test_wait_and_scroll_observe_state_transitions(wda, cli, tmp_path):
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    hidden, loading, result = (text_screen(label) for label in ("Not yet", "Loading", "Connect Stream"))
    wda.source_states = [hidden, loading, result]
    assert phone.wait_for_text("connect stream", timeout=1, interval=0.01, exact=True)["text"] == "Connect Stream"
    wda.source_states = [result, hidden]
    assert phone.wait_until_gone("Connect", timeout=1, interval=0.01) is True
    with pytest.raises(WDAError, match="Timed out"):
        phone.wait_for_text("missing", timeout=0.01, interval=0.1)
    wda.scroll_states = [loading, result]
    found = cli("scroll-find", "Connect Stream", "--settle", 0, "--json", "--url", wda.url)
    assert json.loads(found.stdout)["x"] == 92.5
    swipes = [data for _, path, data in wda.requests if path.endswith("/actions")]
    assert len(swipes) == 2
    moves = swipes[0]["actions"][0]["actions"]
    assert moves[0]["y"] > moves[2]["y"]  # Scroll down swipes upward.
    with pytest.raises(WDAError, match=r"after 1 scroll"):
        phone.scroll_until_found("missing", max_scrolls=8, settle=0)
    assert sum(path.endswith("/actions") for _, path, _ in wda.requests) == 3
    assert cli("wait-gone", "missing", "--wait", 0, "--json", "--url", wda.url).stdout.strip() == "true"


def test_tap_retries_transition_but_preserves_cached_mark_identity(wda, tmp_path):
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    wda.source_states = [text_screen("Loading"), TREE]
    wda.faults["/session/session-1/wda/tap"] = [wda.error("stale element reference", "transition")]
    assert phone.tap_text("Wi-Fi", exact=True, retries=2, retry_delay=0)["x"] == 192
    previous = len([path for _, path, _ in wda.requests if path.endswith("/wda/tap")])
    assert previous == 2
    phone.marks()
    wda.source_states = [text_screen("Different"), TREE]
    assert phone.tap_id(1, retries=1, retry_delay=0)["label"] == "Wi-Fi"
    wda.tree = text_screen("Different")
    with pytest.raises(WDAError, match="marked element changed"):
        phone.tap_id(1, retries=0)
    assert sum(path.endswith("/wda/tap") for _, path, _ in wda.requests) == previous + 1


def test_wait_deadline_also_bounds_an_unresponsive_source(wda, tmp_path):
    wda.delay["/source"] = 0.6
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    start = time.monotonic()
    with pytest.raises(WDAError, match="Timed out waiting"):
        phone.wait_for_text("Wi-Fi", timeout=0.08)
    assert time.monotonic() - start < 0.45


@pytest.mark.skipif(not Path("/usr/bin/tesseract").is_file(), reason="System Tesseract is unavailable")
def test_real_ocr_scales_boxes_and_finds_text_missing_from_tree(wda, cli, tmp_path, monkeypatch):
    monkeypatch.setenv("IPHONE_HARNESS_TESSERACT", "/usr/bin/tesseract")
    wda.image = screenshot_png("Connect Stream", "Go Live")
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    boxes = phone.ocr_text()
    labels = {box["text"]: box for box in boxes}
    assert {"Connect Stream", "Go Live", "Connect", "Stream", "Go", "Live"} <= labels.keys()
    assert 80 < labels["Connect Stream"]["y"] < 125
    assert 145 < labels["Go Live"]["y"] < 185
    assert labels["Go Live"]["confidence"] > 0.7
    assert phone.find_text("Wi-Fi", exact=True, ocr_fallback=True)[0]["source"] == "tree"
    assert phone.find_text("Go Live", exact=True, ocr_fallback=True)[0]["kind"] == "line"
    result = cli("wait-for", "Go Live", "--ocr", "--exact", "--json", "--url", wda.url)
    assert json.loads(result.stdout)["source"] == "ocr"


def test_missing_ocr_is_actionable_only_for_explicit_request(wda, cli, tmp_path, monkeypatch):
    monkeypatch.setenv("IPHONE_HARNESS_TESSERACT", str(tmp_path / "absent-tesseract"))
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    assert phone.find_text("Go Live", ocr_fallback=True) == []
    assert phone.find_text("Wi-Fi", ocr_fallback=True)[0]["source"] == "tree"
    assert ocr_png(wda.image, {}, required=False) == []
    error = cli("ocr", "--url", wda.url, expected=1)
    assert "Install tesseract" in error.stderr
