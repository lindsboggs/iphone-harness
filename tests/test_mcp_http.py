import asyncio
import base64
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from mock_wda import PNG, SETTINGS

EXECUTABLE = str(Path(sys.executable).with_name("iphone-harness"))
TOOLS = {"phone_exec", "phone_ui", "phone_info", "phone_find", "phone_screenshot", "phone_marks", "phone_wait",
         "phone_scroll_find", "phone_ocr", "phone_open_url", "phone_alert", "phone_clipboard", "phone_policy"}


def _env():
    return {key: value for key, value in os.environ.items() if not key.startswith("IPHONE_HARNESS_")}


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def http_server(*args):
    port = _free_port()
    process = subprocess.Popen([EXECUTABLE, "mcp", "--http", "--host", "127.0.0.1", "--port", str(port), *map(str, args)],
                               env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while True:
            assert process.poll() is None, process.communicate()
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "MCP HTTP server did not start"
                time.sleep(0.05)
        yield process, f"http://127.0.0.1:{port}/mcp"
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


@asynccontextmanager
async def connect(url):
    async with streamable_http_client(url) as (read, write, _), ClientSession(read, write) as session:
        await session.initialize()
        yield session


def test_http_initialize_list_and_call_tools(wda, tmp_path):
    async def conversation(url):
        async with streamable_http_client(url) as (read, write, _), ClientSession(read, write) as session:
            assert (await session.initialize()).serverInfo.name == "iphone-harness"
            assert {tool.name for tool in (await session.list_tools()).tools} == TOOLS
            info = await session.call_tool("phone_info")
            assert not info.isError and info.structuredContent["screen"]["scale"] == 3
            ui = await session.call_tool("phone_ui", {"limit": 10})
            assert not ui.isError and "Button 'Wi-Fi'" in ui.content[0].text
            shot = await session.call_tool("phone_screenshot")
            assert not shot.isError and base64.b64decode(shot.content[0].data) == PNG
            result = await session.call_tool("phone_exec", {"steps": [
                {"op": "tap_text", "args": ["Wi-Fi"]}, {"op": "launch_app", "args": [SETTINGS]},
                {"op": "current_app"},
            ]})
            assert not result.isError and result.structuredContent["result"][-1]["result"] == SETTINGS

    with http_server("--url", wda.url, "--work-dir", tmp_path) as (_, url):
        asyncio.run(asyncio.wait_for(conversation(url), 20))
    assert wda.active == SETTINGS and wda.sessions_created == 1


def test_http_sessions_stay_responsive_and_tool_calls_never_interleave(wda, tmp_path):
    wda.delay["/wda/homescreen"] = 0.5
    steps_a = [{"op": "home"}] * 3
    steps_b = [{"op": "orientation"}] * 3

    def homes():
        return sum(path == "/wda/homescreen" for _, path, _ in wda.requests)

    async def conversation(url):
        async with connect(url) as a, connect(url) as b:
            slow = asyncio.create_task(a.call_tool("phone_exec", {"steps": steps_a}))
            while not homes():
                await asyncio.sleep(0.02)
            # A third client connects and lists tools while A's batch blocks on WDA.
            async with connect(url) as c:
                assert {tool.name for tool in (await c.list_tools()).tools} == TOOLS
            assert not slow.done()
            assert not (await b.list_tools()).nextCursor
            assert not slow.done() and homes() < 3
            # B's batch queues behind A's batch instead of interleaving with it.
            second = await b.call_tool("phone_exec", {"steps": steps_b})
            first = await slow
            assert not first.isError and not second.isError
            assert [step["result"] for step in second.structuredContent["result"]] == ["PORTRAIT"] * 3

    with http_server("--url", wda.url, "--work-dir", tmp_path) as (_, url):
        asyncio.run(asyncio.wait_for(conversation(url), 30))
    order = [path for _, path, _ in wda.requests if path == "/wda/homescreen" or path.endswith("/orientation")]
    assert order == ["/wda/homescreen"] * 3 + [order[-1]] * 3 and order[-1].endswith("/orientation")


def test_http_port_is_listen_port_and_wda_port_is_separate(wda, tmp_path):
    async def conversation(url):
        async with connect(url) as session:
            info = await session.call_tool("phone_info")
            assert not info.isError and info.structuredContent["screen"]["scale"] == 3

    with http_server("--wda-port", wda.server.server_port, "--work-dir", tmp_path) as (_, url):
        asyncio.run(asyncio.wait_for(conversation(url), 15))
    assert any(path == "/wda/screen" for _, path, _ in wda.requests)


def test_stdio_port_still_selects_wda_port(wda, tmp_path):
    async def conversation():
        config = StdioServerParameters(command=EXECUTABLE, env=_env(), args=[
            "mcp", "--port", str(wda.server.server_port), "--work-dir", str(tmp_path)])
        async with stdio_client(config) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            info = await session.call_tool("phone_info")
            assert not info.isError and info.structuredContent["screen"]["scale"] == 3

    asyncio.run(asyncio.wait_for(conversation(), 15))


@pytest.mark.parametrize("args, message", [
    (("--http", "--host", "0.0.0.0"), "must be 127.0.0.1, localhost, or ::1"),
    (("--http", "--host", "192.168.1.10"), "must be 127.0.0.1, localhost, or ::1"),
    (("--host", "127.0.0.1"), "--host requires --http"),
])
def test_mcp_rejects_non_loopback_and_misused_flags(cli, args, message):
    result = cli("mcp", *args, "--port", _free_port(), expected=1)
    assert message in result.stderr


def test_http_sigterm_exits_cleanly_with_an_open_session(wda, tmp_path):
    exited = {}

    async def open_session(url):
        async with connect(url) as session:
            await session.list_tools()
            process.send_signal(signal.SIGTERM)
            exited["code"] = await asyncio.to_thread(process.wait, 8)

    with http_server("--url", wda.url, "--work-dir", tmp_path) as (process, url):
        try:
            asyncio.run(asyncio.wait_for(open_session(url), 20))
        except* Exception:
            pass  # The client sees its server go away on close; only the server's exit matters.
    assert exited.get("code") == 0
