"""MCP tools for a configured local WDA endpoint, over stdio or loopback Streamable HTTP."""

import signal
from functools import partial, wraps
from inspect import signature
from typing import Any, Literal

from .adapter import PhoneHarnessAdapter
from .safety import SafetyBlockedError
from .ui import render_tree
from .usb import USBError
from .viewer import LOOPBACK


HTTP_PORT = 8790


def build_server(adapter: PhoneHarnessAdapter, *, host: str = "127.0.0.1", port: int = HTTP_PORT):
    """Build the FastMCP server. Every phone tool call runs in a worker thread under one lock.

    The lock serializes calls across all sessions (a whole phone_exec batch is one call), so
    concurrent clients never share the WDA session, mark files or the device mid-operation.
    The worker thread keeps blocking WDA and USB I/O off the event loop, so other sessions can
    still initialize and list tools while a call runs.
    """
    try:
        import anyio
        from mcp.server.fastmcp import FastMCP, Image
        from mcp.types import CallToolResult, TextContent
        from pydantic import BaseModel, Field
    except ImportError as exc:
        raise USBError("Install the MCP extra with uv pip install -e '.[mcp]'") from exc

    server = FastMCP("iphone-harness", instructions=(
        "Drive the configured iPhone through WebDriverAgent. Coordinates are iOS points. "
        "Use phone_ui and phone_find for touch coordinates, or request an annotated phone_screenshot "
        "and use tap_id in phone_exec. Sensitive actions require explicit approval."
    ), host=host, port=port)
    lock = anyio.Lock()

    def tool(function):
        @wraps(function)
        async def locked(**kwargs):
            async with lock:
                return await anyio.to_thread.run_sync(partial(function, **kwargs))
        return server.tool()(locked)

    @tool
    def phone_info() -> dict[str, Any]:
        """Read device details, screen points and scale, battery, lock and foreground app."""
        return adapter.device_info()

    @tool
    def phone_screenshot(annotate: bool = False) -> CallToolResult:
        """Capture a privacy-checked PNG with optional numbered interactive elements."""
        data, metadata = adapter.screenshot_data(annotate=annotate)
        content = [Image(data=data, format="png").to_image_content()]
        if metadata["redacted"]:
            content.append(TextContent(type="text", text=f"Screen redacted ({metadata['reason']})"))
        return CallToolResult(content=content, structuredContent=metadata)

    @tool
    def phone_ui(limit: int = 120, visible_only: bool = True) -> str:
        """Read a compact accessibility tree with tappable coordinates in iOS points."""
        return render_tree(adapter.source(), limit=limit, visible_only=visible_only)

    @tool
    def phone_find(text: str | None = None, exact: bool = False, field: str = "text",
                   predicate: str | None = None) -> list[dict[str, Any]]:
        """Find visible UI elements by text or a native iOS predicate and return their centers."""
        if text is None and predicate is None:
            raise ValueError("Specify text or predicate")
        return [node.to_dict(nested=False) for node in
                adapter.find_elements(text, exact=exact, field=field, predicate=predicate, visible_only=True)]

    @tool
    def phone_marks() -> list[dict[str, Any]]:
        """Refresh and return the numbered interactive elements for use with tap_id."""
        return adapter.marks()

    @tool
    def phone_wait(query: str, *, gone: bool = False, timeout: float = 10, interval: float = 0.35,
                   exact: bool = False, use_ocr: bool = False) -> dict[str, Any] | bool:
        """Wait for visible text, or wait for it to disappear when gone is true."""
        if gone:
            return adapter.wait_until_gone(query, timeout=timeout, interval=interval, exact=exact)
        return adapter.wait_for_text(query, timeout=timeout, interval=interval, exact=exact, use_ocr=use_ocr)

    @tool
    def phone_scroll_find(query: str, *, direction: str = "down", max_scrolls: int = 8, amount: float = 0.45,
                          exact: bool = False, settle: float = 0.35, use_ocr: bool = False,
                          confirm: bool = False) -> dict[str, Any]:
        """Search for visible text, scrolling and checking until it appears or scrolling stops."""
        return adapter.scroll_until_found(query, direction=direction, max_scrolls=max_scrolls, amount=amount,
                                          exact=exact, settle=settle, use_ocr=use_ocr, confirm=confirm)

    @tool
    def phone_ocr() -> list[dict[str, Any]]:
        """Read visible text with local Tesseract OCR. Boxes use iOS points."""
        return adapter.ocr_text()

    @tool
    def phone_open_url(url: str, *, confirm: bool = False) -> dict[str, Any]:
        """Open a web URL or iOS deep link."""
        adapter.open_url(url, confirm=confirm)
        return {"opened": True}

    @tool
    def phone_alert(action: Literal["get", "buttons", "accept", "dismiss"] = "get", *,
                    button: str | None = None, confirm: bool = False) -> str | list[str] | None:
        """Read, accept, or dismiss the alert. Accept and dismiss can select a named button."""
        return adapter.alert(action, button=button, confirm=confirm)

    @tool
    def phone_clipboard(action: Literal["get", "set"] = "get", *, text: str | None = None,
                        confirm: bool = False) -> str | None:
        """Read or replace the clipboard. Set requires text."""
        if action == "get" and text is None:
            return adapter.get_clipboard(confirm=confirm)
        if action == "set" and text is not None:
            adapter.set_clipboard(text, confirm=confirm)
            return None
        raise ValueError("Use get without text or set with text")

    @tool
    def phone_policy() -> dict[str, Any]:
        """Read the effective safety policy and screenshot redaction setting."""
        return adapter.policy_info()

    class Step(BaseModel):
        op: Literal[
            "tap", "tap_text", "tap_id", "double_tap", "long_press", "swipe", "type_text", "home",
            "press_button", "lock", "unlock", "alert", "alert_buttons", "open_app", "launch_app",
            "activate_app", "terminate_app", "app_state", "current_app", "list_apps", "running_apps",
            "screen", "find_text", "wait_for_text", "wait_until_gone", "scroll_until_found", "open_url",
            "get_clipboard", "set_clipboard", "orientation", "ocr_text",
        ]
        args: list[Any] = Field(default_factory=list, description="Positional arguments for the operation.")
        kwargs: dict[str, Any] = Field(default_factory=dict, description="Optional named arguments.")

    @tool
    def phone_exec(steps: list[Step]) -> list[dict[str, Any]]:
        """Run an ordered batch of up to 20 phone operations. Stops at the first failure.

        Use tap [x,y], tap_id [mark], tap_text [query], swipe [x1,y1,x2,y2,seconds],
        open_app [name or bundle_id], or an operation from the schema. Pass optional parameters in
        kwargs. Set confirm to true only with explicit approval for the sensitive operation.
        """
        if not 1 <= len(steps) <= 20:
            raise ValueError("Supply one to twenty steps")
        operations = [adapter.swipe_points if step.op == "swipe" else getattr(adapter, step.op)
                      for step in steps]
        calls = [signature(operation).bind(*step.args, **step.kwargs)
                 for operation, step in zip(operations, steps, strict=True)]
        results = []
        for index, (step, operation, call) in enumerate(zip(steps, operations, calls, strict=True), 1):
            try:
                result = operation(*call.args, **call.kwargs)
            except SafetyBlockedError as exc:
                raise SafetyBlockedError(f"Step {index} ({step.op}) failed: {exc}") from exc
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                raise RuntimeError(f"Step {index} ({step.op}) failed: {exc}") from exc
            results.append({"op": step.op, "result": result})
        return results

    return server


def _exit_cleanly(signum, frame):
    raise SystemExit(0)


def serve(adapter: PhoneHarnessAdapter, *, transport: Literal["stdio", "streamable-http"] = "stdio",
          host: str = "127.0.0.1", port: int = HTTP_PORT) -> None:
    """Serve over stdio, or over Streamable HTTP at http://host:port/mcp on a loopback host."""
    if transport == "stdio":
        build_server(adapter).run(transport="stdio")
        return
    if transport != "streamable-http":
        raise ValueError(f"Unknown MCP transport: {transport}")
    if host not in LOOPBACK:
        raise ValueError("MCP HTTP host must be 127.0.0.1, localhost, or ::1.")
    if not 0 < port < 65536:
        raise ValueError("MCP HTTP port must be between 1 and 65535.")
    server = build_server(adapter, host=host, port=port)
    import uvicorn

    # Open GET streams never finish on their own, so bound the graceful wait before the
    # session manager shuts down. uvicorn re-raises SIGTERM after shutdown; exit 0 then.
    config = uvicorn.Config(server.streamable_http_app(), host=host, port=port, log_level="info",
                            access_log=False, timeout_graceful_shutdown=2)
    previous = signal.signal(signal.SIGTERM, _exit_cleanly)
    try:
        uvicorn.Server(config).run()
    finally:
        signal.signal(signal.SIGTERM, previous)
