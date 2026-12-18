import pytest

from iphone_harness import WDAClient, WDAError
from iphone_harness.ui import render_tree
from mock_wda import PNG, PREDICATE, SETTINGS, SPRINGBOARD


def test_status_device_battery_screenshot_and_shared_session(wda, tmp_path):
    client = WDAClient(wda.url)
    assert client.status()["os"]["version"] == "26.5"
    assert wda.sessions_created == 0
    assert client.device_info() == {
        "device": {"name": "Test iPhone", "model": "iPhone"},
        "os": {"version": "26.5"},
        "screen": {"screenSize": {"width": 393, "height": 852}, "scale": 3, "displayId": 1},
        "battery": {"level": 0.76, "state": 2},
        "locked": False,
        "active_app": {"bundleId": SPRINGBOARD},
    }
    path = tmp_path / "shot.png"
    assert client.screenshot(path) == path.read_bytes() == PNG
    WDAClient(wda.url).tap(20, 25)
    assert wda.sessions_created == 1
    assert wda.requests[-1] == ("POST", "/session/session-1/wda/tap", {"x": 20, "y": 25})


@pytest.mark.parametrize("error", ["w3c", "bare404", "another_client"])
def test_session_recovery(wda, error):
    client = WDAClient(wda.url)
    client.tap(2, 3)
    wda.session = None
    if error == "bare404":
        wda.faults["/session/session-1/wda/tap"] = (404, b"Not found")
    elif error == "another_client":
        WDAClient(wda.url).tap(10, 30)
    client.tap(60, 90)
    assert client.session_id == wda.session == "session-2"
    assert wda.sessions_created == 2
    assert wda.requests[-1] == ("POST", "/session/session-2/wda/tap", {"x": 60, "y": 90})


def test_gestures_and_key_input_on_real_http(wda):
    client = WDAClient(wda.url)
    client.tap(12.5, 28)
    client.double_tap(22, 128)
    client.long_press(42, 91, 0.65)
    client.swipe(20, 190, 20, 65, 0.42)
    client.type_text("café 🎵")
    client.home()
    for button in ("home", "volumeUp", "volumeDown"):
        client.press_button(button)
    actions = {path: data for method, path, data in wda.requests if method == "POST"}
    prefix = "/session/session-1"
    assert actions[prefix + "/wda/tap"] == {"x": 12.5, "y": 28}
    assert actions[prefix + "/wda/doubleTap"] == {"x": 22, "y": 128}
    assert actions[prefix + "/wda/touchAndHold"] == {"x": 42, "y": 91, "duration": 0.65}
    steps = actions[prefix + "/actions"]["actions"][0]["actions"]
    assert [step["type"] for step in steps] == ["pointerMove", "pointerDown", "pointerMove", "pointerUp"]
    assert steps[2] == {"type": "pointerMove", "duration": 420, "x": 20, "y": 65, "origin": "viewport"}
    assert [data["name"] for _, path, data in wda.requests if path.endswith("pressButton")] == [
        "home", "volumeUp", "volumeDown",
    ]
    assert "/wda/homescreen" in actions and wda.text == "café 🎵"


def test_app_lifecycle_lock_and_alert_state(wda):
    client = WDAClient(wda.url)
    assert client.app_state(SETTINGS) == 1
    client.launch_app(SETTINGS)
    assert client.app_state(SETTINGS) == 4
    assert client.active_app()["bundleId"] == SETTINGS
    assert {"bundleId": SETTINGS} in client.running_apps()
    client.home()
    assert client.app_state(SETTINGS) == 3
    client.activate_app(SETTINGS)
    assert client.active_app()["bundleId"] == SETTINGS
    assert client.terminate_app(SETTINGS) is True
    assert client.terminate_app(SETTINGS) is False
    assert client.active_app()["bundleId"] == SPRINGBOARD
    client.lock()
    assert client.device_info()["locked"] is True
    client.unlock()
    assert client.device_info()["locked"] is False
    assert "Bluetooth" in client.alert()
    client.alert("dismiss")
    with pytest.raises(WDAError, match="No alert") as exc:
        client.alert()
    assert exc.value.status == 404 and exc.value.code == "no such alert"
    assert wda.sessions_created == 1
    wda.alert_text = "Confirm"
    client.alert("accept")
    assert wda.alert_text is None


def test_tree_both_formats_search_and_native_predicate(wda):
    client = WDAClient(wda.url)
    for source_format in ("json", "xml"):
        tree = client.source(source_format)
        button = tree[0].children[0].children[0]
        assert button.id == "0.0.0" and button.index == 0
        assert button.type == "Button" and button.label == "Wi-Fi"
        assert button.name == "wifi-row" and button.value == "Home network"
        assert button.enabled is True and button.visible is True
        assert button.center == (192, 122)
        assert button.to_dict()["rect"] == {"x": 12.0, "y": 100.0, "width": 360.0, "height": 44.0}
        assert "0.0.0 Button 'Wi-Fi'" in render_tree(tree)
        assert render_tree(tree, limit=1).endswith("… more elements")
    assert len(client.find_elements("wi-FI")) == 3
    assert len(client.find_elements("wifi-row", exact=True, field="identifier")) == 1
    assert len(client.find_elements("Wi-Fi", field="label", visible_only=True)) == 2
    assert len(client.find_elements("Wi-Fi", exact=True, field="label")) == 1
    result = client.find_elements(predicate=PREDICATE)[0]
    assert result.id == "native-element-1" and result.visible and result.enabled and result.center == (192, 122)
    assert client.tap_text("Wi-Fi").id == "0.0.0"
    assert wda.requests[-1][2] == {"x": 192, "y": 122}
    with pytest.raises(WDAError, match="No tappable"):
        client.tap_text("Wi-Fi", index=1)


def test_http_error_invalid_responses_and_timeout(wda):
    client = WDAClient(wda.url, timeout=0.1)
    wda.faults["/wda/device/info"] = wda.error("invalid argument", "bad device info", 400)
    with pytest.raises(WDAError, match="bad device info") as error:
        client.device_info()
    assert error.value.status == 400
    wda.faults["/source"] = (200, {"value": "<broken>", "sessionId": None})
    with pytest.raises(WDAError, match="Invalid WDA xml source"):
        client.source("xml")
    wda.faults["/screenshot"] = (200, {"value": "###"})
    with pytest.raises(WDAError, match="invalid base64"):
        client.screenshot()
    wda.faults["/status"] = (200, b"not-json")
    with pytest.raises(WDAError, match="invalid WebDriver JSON"):
        client.status()
    wda.delay["/status"] = 0.22
    with pytest.raises(WDAError, match="timed out"):
        client.status()
