import json

from mock_wda import PNG, PREDICATE, SETTINGS


def test_cli_reads_screenshot_and_both_tree_formats(cli, wda, tmp_path):
    info = cli("info", "--url", wda.url)
    assert "393×852 points at 3×" in info.stdout and "Battery 76%" in info.stdout
    assert json.loads(cli("--json", "--url", wda.url, "info").stdout)["screen"]["scale"] == 3
    path = tmp_path / "screenshot.png"
    assert json.loads(cli("screenshot", path, "--json", "--url", wda.url).stdout)["path"] == str(path)
    assert path.read_bytes() == PNG
    assert "Button 'Wi-Fi'" in cli("ui", "--url", wda.url).stdout
    parsed = json.loads(cli("ui", "--format", "xml", "--json", "--url", wda.url).stdout)
    assert parsed[0]["children"][0]["children"][0]["center"] == [192, 122]
    matches = json.loads(cli("find", "Wi-Fi", "--visible", "--json", "--url", wda.url).stdout)
    assert [match["label"] for match in matches] == ["Wi-Fi", "Wi-Fi details"]
    assert "native-element-1" in cli("find", "--predicate", PREDICATE, "--url", wda.url).stdout
    assert cli("find", "nothing around here", "--url", wda.url).stdout.strip() == "No matches"


def test_cli_actions_reuse_session_and_change_state(cli, wda):
    commands = [
        ("tap", "31", "72"), ("tap", "--text", "Wi-Fi", "--exact"),
        ("double-tap", 30, 94), ("long-press", 37, 85, "--duration", 0.75),
        ("swipe", 10, 100, 10, 40, "--duration", 0.25),
        ("type", "test typing"), ("home",), ("button", "volumeDown"), ("launch", SETTINGS),
    ]
    for command in commands:
        cli(*command, "--url", wda.url)
    assert wda.active == SETTINGS
    assert json.loads(cli("apps", "--running", "--json", "--url", wda.url).stdout)[-1]["bundleId"] == SETTINGS
    assert json.loads(cli("terminate", SETTINGS, "--json", "--url", wda.url).stdout) is True
    assert SETTINGS not in wda.apps and wda.sessions_created == 1
    assert wda.text == "test typing"
    actions = [path for method, path, data in wda.requests if method == "POST"]
    for endpoint in ("tap", "doubleTap", "touchAndHold", "keys", "pressButton", "apps/launch", "apps/terminate"):
        assert f"/session/session-1/wda/{endpoint}" in actions
    assert "/session/session-1/actions" in actions and "/wda/homescreen" in actions


def test_exec_runs_upstream_style_helpers_and_can_use_files(cli, wda, tmp_path):
    script = """assert supports("tree") and not supports("nav.back")
assert screen()[0]["source"] == "tree"
print(find_text("Wi-Fi")[0]["x"])
tap_text("Wi-Fi")
swipe("up")
print(open_app("com.apple.Preferences"))
"""
    output = json.loads(cli("exec", "--json", "--url", wda.url, input=script).stdout)
    assert output["stdout"].splitlines() == ["192.0", SETTINGS]
    assert wda.active == SETTINGS
    assert any(path.endswith("/actions") for _, path, _ in wda.requests)
    script_path = tmp_path / "phone-script.py"
    script_path.write_text("print(current_app())")
    assert cli("exec", script_path, "--url", wda.url).stdout.strip() == SETTINGS
    assert cli("exec", "-c", "print('inline')", "--url", wda.url).stdout == "inline\n"
    assert "No tappable UI match" in json.loads(
        cli("tap", "--text", "missing", "--json", "--url", wda.url, expected=1).stdout
    )["error"]
