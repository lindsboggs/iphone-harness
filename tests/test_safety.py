import asyncio
import base64
import io
import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from PIL import Image, ImageChops

from iphone_harness.adapter import PhoneHarnessAdapter
from iphone_harness.safety import SafetyBlockedError, SafetyPolicy, record_action
from iphone_harness.usb import USBManager
from iphone_harness.wda import WDAClient

from mock_wda import SETTINGS, TREE, node
from vision_fakes import screenshot_png


def prompt(label, kind="StaticText", *, value=None):
    return node("Application", None, None, 0, 0, 393, 852, children=(
        node(kind, label, "verification", 15, 80, 200, 30, value=value),
    ))


@pytest.mark.parametrize("bundle", ["com.chase.sig.android", "com.duosecurity.duomobile",
                                    "com.apple.PassbookUIService", "com.8bit.bitwarden"])
def test_sensitive_target_and_foreground_app_block_input(wda, tmp_path, bundle):
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    with pytest.raises(SafetyBlockedError, match="sensitive app"):
        phone.open_app(bundle)
    assert not any(path.endswith("/wda/apps/launch") for _, path, _ in wda.requests)
    phone.open_app(bundle, confirm=True)
    with pytest.raises(SafetyBlockedError, match="confirm=True"):
        phone.send("input.tap", x=35, y=88)
    with pytest.raises(SafetyBlockedError):
        phone.get_clipboard()
    assert not any(path.endswith(("/wda/tap", "/getPasteboard")) for _, path, _ in wda.requests)
    phone.tap(35, 88, confirm=True)


@pytest.mark.parametrize("text", ["Enter Passcode", "Verification Code", "Pay with Face ID",
                                 "Double Click to Pay", "Purchase", "Buy Now", "Subscribe",
                                 "Place Order", "Send Money", "Erase All Content and Settings",
                                 "Reset Network Settings", "Delete Account", "Remove eSIM"])
def test_cli_blocks_sensitive_screen_mutation(wda, cli, text):
    wda.tree = prompt(text)
    failure = cli("tap", "40", "90", "--url", wda.url, "--json", expected=1)
    assert "blocked by safety policy" in json.loads(failure.stdout)["error"]
    assert not any(path.endswith("/wda/tap") for _, path, _ in wda.requests)


def test_cli_override_and_exec_journal_do_not_record_secrets(wda, cli, tmp_path):
    wda.tree = prompt("Enter Passcode", "SecureTextField", value="tree-secret")
    work = tmp_path / "journal-work"
    args = ("--work-dir", work, "--url", wda.url)
    cli("type", "blocked-secret", *args, expected=1)
    cli("--allow-sensitive", "type", "typed-secret", *args)
    cli("exec", "-c", "set_clipboard('clipboard-secret', confirm=True)", *args)
    assert wda.text == "typed-secret" and wda.clipboard == "clipboard-secret"
    log = work / "actions.jsonl"
    content = log.read_text()
    rows = [json.loads(line) for line in content.splitlines()]
    assert [(row["source"], row["op"], row["status"], row["detail"]) for row in rows] == [
        ("cli", "type_text", "blocked", "<14 chars>"),
        ("cli", "type_text", "ok", "<12 chars>"),
        ("exec", "set_clipboard", "ok", "<16 chars>"),
    ]
    assert all(row["ts"].endswith("Z") and row["app"] == wda.active for row in rows)
    assert "secret" not in content
    assert log.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("bundle, tree", [
    ("com.bankofamerica.mobilebanking", TREE),
    (SETTINGS, prompt("Enter Passcode")),
    (SETTINGS, prompt("Verification Code 123456")),
    (SETTINGS, prompt("Pay with Face ID")),
    (SETTINGS, prompt(None, "SecureTextField", value="hidden-secret")),
    ("com.apple.AppStore", prompt("Purchase")),
])
def test_screenshot_replaces_sensitive_pixels_and_marks(wda, cli, tmp_path, bundle, tree):
    wda.active = bundle
    wda.tree = tree
    wda.image = screenshot_png("Do not expose me")
    target = tmp_path / "private.png"
    result = json.loads(cli("screenshot", target, "--annotate", "--allow-sensitive", "--json", "--url", wda.url).stdout)
    assert result["redacted"] is True and result["reason"] and result["marks"] == []
    with Image.open(io.BytesIO(wda.image)) as original, Image.open(target) as redacted:
        assert original.size == redacted.size
        assert ImageChops.difference(original, redacted).getbbox() == (0, 0, 786, 1704)
        assert redacted.getpixel((100, 400)) == (231, 215, 187)
    assert json.loads(cli("ui", "--json", "--url", wda.url).stdout) == []
    assert json.loads(cli("ocr", "--json", "--url", wda.url).stdout) == []


def test_policy_file_precedence_audit_off_and_screenshot_opt_out(wda, cli, tmp_path):
    work = tmp_path / "policy-work"
    work.mkdir()
    (work / "policy.json").write_text(json.dumps({"sensitive_apps": [r"\.private$"]}))
    other = tmp_path / "audit.json"
    other.write_text(json.dumps({"mode": "audit", "sensitive_text": ["Confidential"]}))
    no_redaction = tmp_path / "no-redaction.json"
    no_redaction.write_text(json.dumps({"redact_screenshots": False}))
    args = ("--work-dir", work, "--url", wda.url, "--json")
    wda.active = "com.example.private"
    assert "blocked" in cli("home", *args, expected=1).stdout
    wda.active = "com.squareup.cash"
    wda.tree = prompt("Confidential")
    env = {"IPHONE_HARNESS_POLICY": str(other)}
    assert json.loads(cli("policy", *args, env=env).stdout)["mode"] == "audit"
    cli("tap", 20, 20, *args, env=env)
    cli("tap", 20, 20, *args, "--policy-mode", "enforce", env=env, expected=1)
    cli("tap", 20, 20, *args, "--policy-mode", "off", env=env)
    target = tmp_path / "unredacted.png"
    shot = cli("screenshot", target, *args, "--policy", no_redaction, env=env)
    assert json.loads(shot.stdout)["redacted"] is False and target.read_bytes() == wda.image
    rows = [json.loads(line) for line in (work / "actions.jsonl").read_text().splitlines()]
    assert any(row["status"] == "ok" and row.get("reason") == "Audit: sensitive app" for row in rows)
    assert SafetyPolicy.load(work, path=other).mode == "audit"


def test_alert_outside_app_tree_and_unknown_screenshot_state(wda, tmp_path):
    phone = PhoneHarnessAdapter(WDAClient(wda.url), USBManager(tmp_path))
    wda.alert_text = "Confirm with Side Button"
    with pytest.raises(SafetyBlockedError, match="Apple Pay"):
        phone.alert("accept")
    assert wda.last_alert_action is None
    assert phone.screenshot_data()[1]["redacted"]
    wda.alert_text, wda.alert_choices = "Are you sure?", ["Cancel", "Purchase"]
    with pytest.raises(SafetyBlockedError, match="purchase"):
        phone.alert("accept")
    wda.alert_text = None
    wda.faults["/source"] = wda.error("unknown error", "cannot read source", 500)
    assert phone.screenshot_data()[1] == {"redacted": True, "reason": "could not verify the foreground screen"}
    with pytest.raises(SafetyBlockedError, match="could not verify"):
        phone.tap(20, 20)


def test_journal_rotates_with_complete_private_lines(tmp_path):
    for index in range(1400):
        record_action(tmp_path, "adapter", "type_text", f"<{index} chars>", "com.example.app", "ok")
    path = tmp_path / "actions.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert path.stat().st_size <= 128 * 1024
    assert len(events) < 1400 and events[-1]["detail"] == "<1399 chars>"
    assert path.stat().st_mode & 0o777 == 0o600


def test_mcp_blocks_batch_then_honors_explicit_approval(wda, tmp_path):
    async def call():
        executable = Path(sys.executable).with_name("iphone-harness")
        config = StdioServerParameters(command=str(executable),
                                       args=["mcp", "--url", wda.url, "--work-dir", str(tmp_path)])
        async with stdio_client(config) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            wda.active = "com.google.Authenticator"
            attempt = await session.call_tool("phone_exec", {"steps": [
                {"op": "tap", "args": [50, 50]}, {"op": "type_text", "args": ["never-sent"]},
            ]})
            assert attempt.isError and "blocked by safety policy" in attempt.content[0].text
            assert not any(path.endswith(("/wda/tap", "/wda/keys")) for _, path, _ in wda.requests)
            clip = await session.call_tool("phone_clipboard")
            assert clip.isError and "blocked" in clip.content[0].text
            shot = await session.call_tool("phone_screenshot", {"annotate": True})
            assert not shot.isError and shot.structuredContent["redacted"] is True
            assert base64.b64decode(shot.content[0].data) != wda.image
            marks = await session.call_tool("phone_marks")
            assert marks.structuredContent["result"] == []
            approved = await session.call_tool("phone_exec", {"steps": [
                {"op": "tap", "args": [50, 50], "kwargs": {"confirm": True}},
            ]})
            assert not approved.isError
            assert any(path.endswith("/wda/tap") for _, path, _ in wda.requests)
    asyncio.run(asyncio.wait_for(call(), 15))
