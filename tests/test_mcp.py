import asyncio
import base64
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client

from mock_wda import PNG, SETTINGS


def test_mcp_sdk_initialize_list_call_actions_and_images(wda, tmp_path):
    async def conversation():
        executable = str(Path(sys.executable).with_name("iphone-harness"))
        config = StdioServerParameters(command=executable, args=["mcp", "--url", wda.url, "--work-dir", str(tmp_path)])
        async with stdio_client(config) as (read, write), ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "iphone-harness"
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert set(tools) == {"phone_exec", "phone_ui", "phone_info", "phone_find", "phone_screenshot",
                                  "phone_marks", "phone_wait", "phone_scroll_find", "phone_ocr", "phone_open_url",
                                  "phone_alert", "phone_clipboard", "phone_policy"}
            assert tools["phone_exec"].inputSchema["required"] == ["steps"]
            ui = await session.call_tool("phone_ui", {"limit": 10})
            assert not ui.isError and "Button 'Wi-Fi'" in ui.content[0].text
            info = await session.call_tool("phone_info")
            assert not info.isError and info.structuredContent["screen"]["scale"] == 3
            find = await session.call_tool("phone_find", {"text": "Wi-Fi", "exact": True})
            assert find.structuredContent["result"][0]["center"] == [192, 122]
            result = await session.call_tool("phone_exec", {"steps": [
                {"op": "tap_text", "args": ["Wi-Fi"]},
                {"op": "launch_app", "args": [SETTINGS]},
                {"op": "current_app"},
            ]})
            assert not result.isError and result.structuredContent["result"][-1]["result"] == SETTINGS
            invalid = await session.call_tool("phone_exec", {"steps": [{"op": "tap", "args": [123]}]})
            assert invalid.isError
            shot = await session.call_tool("phone_screenshot")
            assert not shot.isError and shot.content[0].mimeType == "image/png"
            assert base64.b64decode(shot.content[0].data) == PNG
            assert wda.active == SETTINGS and wda.sessions_created == 1
            assert any(path.endswith("/wda/tap") and data == {"x": 192, "y": 122}
                       for _, path, data in wda.requests)

    asyncio.run(asyncio.wait_for(conversation(), 15))
