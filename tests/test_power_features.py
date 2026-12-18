import asyncio
import base64
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client

from iphone_harness.wda import WDAClient

from mock_wda import SETTINGS
from usb_fakes import FAKE_UDID, events_from
from vision_fakes import screenshot_png, text_screen


def test_friendly_alias_and_live_names_on_launch_and_terminate(wda, cli, usb):
    env, _, events = usb
    args = ("--url", wda.url, "--json")
    for name, bundle in [("mobLIN", "com.eerimoq.Moblin"), ("Settings", SETTINGS),
                         ("Stream Kit", "com.example.StreamKit"), ("Night", "com.example.NightReader")]:
        assert json.loads(cli("launch", name, *args, env=env).stdout) == bundle
        assert wda.active == bundle
        assert json.loads(cli("terminate", name, *args, env=env).stdout) is True
        assert bundle not in wda.apps
    error = cli("launch", "Reader", *args, env=env, expected=1).stdout
    assert all(text in error for text in ("ambiguous", "Study Reader", "Night Reader"))
    assert sum(event[:3] == ["pmd", "apps", "list"] for event in events_from(events)) == 5


def test_url_alert_clipboard_orientation_and_lock_cli(wda, cli):
    args = ("--url", wda.url, "--json")
    for url in ("https://example.com/a?query=test", "moblin://stream"):
        cli("open-url", url, *args)
    cli("open-url", "missing-scheme", *args, expected=1)
    assert wda.opened_urls == ["https://example.com/a?query=test", "moblin://stream"]
    assert json.loads(cli("alert", "buttons", *args).stdout) == ["Don't Allow", "Allow"]
    cli("alert", "accept", "--button", "Allow", *args)
    assert wda.last_alert_action == ("/alert/accept", "Allow")
    wda.alert_text = "Enable notifications?"
    cli("alert", "dismiss", "--button", "Don't Allow", *args)
    assert wda.last_alert_action == ("/alert/dismiss", "Don't Allow")
    text = "Clipboard café 🎛\nSecond line"
    cli("clipboard", "set", text, *args)
    assert wda.clipboard == text and json.loads(cli("clipboard", *args).stdout) == text
    assert json.loads(cli("orientation", *args).stdout) == "PORTRAIT"
    assert json.loads(cli("orientation", "landscape", *args).stdout) == "LANDSCAPE"
    client = WDAClient(wda.url)
    assert client.orientation("UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT") == "LANDSCAPE"
    assert client.orientation("UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDEDOWN") == "PORTRAIT"
    assert json.loads(cli("orientation", *args).stdout) == "PORTRAIT"
    cli("lock", *args)
    assert wda.locked
    cli("unlock", *args)
    assert not wda.locked
    operations = [(path, data) for method, path, data in wda.requests if method == "POST"]
    assert ("/session/session-1/wda/getPasteboard", {"contentType": "plaintext"}) in operations
    assert ("/session/session-1/wda/setPasteboard",
            {"contentType": "plaintext", "content": base64.b64encode(text.encode()).decode()}) in operations


def test_usb_logs_capture_limits_streaming_and_crashes(cli, usb, tmp_path):
    env, _, events = usb
    args = ("--udid", FAKE_UDID)
    captured = cli("syslog", "--match", "app", "--max-lines", 2, "--json", *args,
                   env={**env, "TEST_LIVE_LOG": "1"})
    assert json.loads(captured.stdout) == ["app start", "app stop"]
    collected = cli("syslog", "--duration", 0.3, "--json", *args, env={**env, "TEST_LIVE_LOG": "1"})
    assert json.loads(collected.stdout)[-1] == "app still running"
    assert cli("syslog", "--stream", "--max-lines", 1, *args, env=env).stdout == "app start\n"
    assert json.loads(cli("crashes", "list", "--json", *args, env=env).stdout) == ["/Settings.ips", "/Other.ips"]
    output = tmp_path / "reports"
    pulled = cli("crashes", "pull", output, "--match", r"^Settings\.ips$", "--json", *args, env=env)
    assert json.loads(pulled.stdout)["path"] == str(output)
    assert [path.name for path in output.iterdir()] == ["Settings.ips"]
    calls = events_from(events)
    assert ["pmd", "syslog", "live", "--udid", FAKE_UDID, "--match=app"] in calls
    assert ["pmd", "crash", "ls", "--udid", FAKE_UDID] in calls
    assert ["pmd", "crash", "pull", str(output), "--udid", FAKE_UDID, r"--match=^Settings\.ips$"] in calls


def test_new_mcp_tools_accept_real_calls_over_stdio(wda, tmp_path):
    async def conversation():
        executable = Path(sys.executable).with_name("iphone-harness")
        config = StdioServerParameters(
            command=str(executable), args=["mcp", "--work-dir", str(tmp_path), "--url", wda.url],
        )
        async with stdio_client(config) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def tool(name, args=None):
                result = await session.call_tool(name, args)
                assert not result.isError, (name, result.content)
                return result

            assert (await tool("phone_policy")).structuredContent["mode"] == "enforce"
            wda.image = screenshot_png("Go Live")
            shot = await tool("phone_screenshot", {"annotate": True})
            assert shot.structuredContent["marks"][0]["center"] == [192, 122]
            assert base64.b64decode(shot.content[0].data) != wda.image
            marks = (await tool("phone_marks")).structuredContent["result"]
            assert marks[0]["label"] == "Wi-Fi"
            batch = (await tool("phone_exec", {"steps": [
                {"op": "tap_id", "args": [1]}, {"op": "orientation", "args": ["landscape"]},
                {"op": "wait_for_text", "args": ["Wi-Fi"]}, {"op": "wait_until_gone", "args": ["Missing"]},
                {"op": "alert_buttons"},
            ]})).structuredContent["result"]
            assert batch[0]["result"]["center"] == [192, 122]
            assert batch[1]["result"] == "LANDSCAPE" and batch[3]["result"] is True
            assert batch[-1]["result"] == wda.alert_choices
            pending = await tool("phone_wait", {"query": "Wi-Fi"})
            assert pending.structuredContent["result"]["text"] == "Wi-Fi"
            wda.scroll_states = [text_screen("Scroll result")]
            found = await tool("phone_scroll_find", {"query": "Scroll result", "settle": 0})
            assert found.structuredContent["text"] == "Scroll result"
            await tool("phone_open_url", {"url": "moblin://stream"})
            assert wda.opened_urls == ["moblin://stream"]
            await tool("phone_alert", {"action": "dismiss", "button": "Don't Allow"})
            assert wda.last_alert_action == ("/alert/dismiss", "Don't Allow")
            await tool("phone_clipboard", {"action": "set", "text": "private entry"})
            assert (await tool("phone_clipboard")).structuredContent["result"] == "private entry"
            if Path("/usr/bin/tesseract").is_file():
                ocr = (await tool("phone_ocr")).structuredContent["result"]
                assert any(box["text"] == "Go Live" for box in ocr)
            assert "private entry" not in (tmp_path / "actions.jsonl").read_text()
    asyncio.run(asyncio.wait_for(conversation(), 18))
