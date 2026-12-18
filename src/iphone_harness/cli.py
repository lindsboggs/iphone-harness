"""The iphone-harness command line."""

import argparse
import io
import json
import os
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from pathlib import Path

from . import WDAClient
from .adapter import PhoneHarnessAdapter, Unsupported
from .safety import SafetyBlockedError, SafetyPolicy
from .ui import render_tree
from .usb import DEFAULT_RUNNER, MJPEG_PORT, USBError, USBManager
from .viewer import DEFAULT_PORT as VIEWER_PORT
from .wda import WDAError


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--url", help="WDA base URL; default: the local forwarded port")
    common.add_argument("--port", type=int, help="Local WDA port (default: 8100)")
    common.add_argument("--mjpeg-port", type=int, help="Local WDA MJPEG port (default: 9100)")
    common.add_argument("--timeout", type=float, help="WDA HTTP timeout in seconds (default: 10)")
    common.add_argument("--work-dir", type=Path, help="Directory for local WDA state, logs and default screenshots")
    common.add_argument("--udid", help="USB device selector when more than one device is connected")
    common.add_argument("--bundle-id", dest="runner_id", help="Installed WDA .xctrunner bundle ID")
    common.add_argument("--tunneld-port", type=int, help="Local tunneld HTTP API port (default: 49151)")
    common.add_argument("--json", action="store_true", help="Print JSON output")
    common.add_argument("--policy", type=Path, help="Read a JSON safety policy")
    common.add_argument("--policy-mode", choices=("enforce", "audit", "off"), help="Override the policy mode")
    common.add_argument("--allow-sensitive", action="store_true", help="Confirm sensitive actions for this invocation")
    parser = argparse.ArgumentParser(description="Drive an iPhone over USB from Linux.", parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, help_text):
        return commands.add_parser(name, parents=[common], help=help_text)

    def transport(subparser):
        subparser.add_argument("--transport", choices=("auto", "userspace", "tunneld"), default="auto")

    doctor = add("doctor", "Check Linux USB, Developer Mode, RSD, WDA installation and HTTP")
    doctor.add_argument("--ipa", type=Path, help="Check the structure of a local signed WDA IPA")
    transport(doctor)
    add("devices", "List USB devices and Developer Mode state")
    start = add("start", "Mount the DDI, launch WDA and forward its HTTP and MJPEG ports")
    transport(start)
    start.add_argument("--wait", type=float, default=45, help="Seconds to wait for WDA after spawning (default: 45)")
    add("stop", "Stop this workspace's WDA runner and forwarder")
    add("status", "Show tracked processes and WDA HTTP status")
    tunnel = add("tunnel-command", "Print the command to run a privileged, foreground tunneld")
    tunnel.add_argument("--legacy", action="store_true", help="Use USB CDC-NCM QUIC for iOS 17.0–17.3")
    add("info", "Read device, screen, battery, lock and foreground app")
    screenshot = add("screenshot", "Save a screenshot PNG")
    screenshot.add_argument("path", nargs="?", type=Path, help="Default: a PNG under work/")
    screenshot.add_argument("--annotate", action="store_true", help="Overlay numbered interactive elements")
    ui = add("ui", "Read the normalized accessibility tree")
    ui.add_argument("--format", choices=("json", "xml"), default="json", help="WDA source format")
    ui.add_argument("--limit", type=int, default=200, help="Maximum compact output rows")
    ui.add_argument("--visible", action="store_true", help="Show visible rows in compact output")
    find = add("find", "Look up accessibility elements by text or native iOS predicate")
    find.add_argument("query", nargs="?")
    find.add_argument("--predicate")
    find.add_argument("--exact", action="store_true")
    find.add_argument("--field", choices=("text", "label", "name", "value", "identifier", "type"), default="text")
    find.add_argument("--visible", action="store_true")
    tap = add("tap", "Tap coordinates in iOS points or a matching text label")
    tap.add_argument("x", type=float, nargs="?")
    tap.add_argument("y", type=float, nargs="?")
    tap.add_argument("--text")
    tap.add_argument("--id", type=int, help="Tap a mark from the latest annotated screenshot")
    tap.add_argument("--exact", action="store_true")
    tap.add_argument("--index", type=int, default=0)
    for name, description in (("double-tap", "Double tap"), ("long-press", "Press and hold")):
        action = add(name, description)
        action.add_argument("x", type=float)
        action.add_argument("y", type=float)
        if name == "long-press":
            action.add_argument("--duration", type=float, default=0.8)
    swipe = add("swipe", "Swipe between two points")
    for coordinate in ("x1", "y1", "x2", "y2"):
        swipe.add_argument(coordinate, type=float)
    swipe.add_argument("--duration", type=float, default=0.35)
    add("type", "Type in the focused field").add_argument("text")
    add("home", "Go to the Home Screen")
    add("button", "Press a hardware button").add_argument("name", choices=("home", "volumeUp", "volumeDown"))
    add("launch", "Launch an app").add_argument("app", help="Friendly app name or bundle ID")
    add("terminate", "Terminate an app").add_argument("app", help="Friendly app name or bundle ID")
    apps = add("apps", "List installed apps over USB, or active apps through WDA")
    apps.add_argument("--running", action="store_true", help="Use the WDA active apps list")
    apps.add_argument("--user", action="store_true", help="List only installed user apps")
    for name, help_text in (("wait-for", "Wait for text to appear"), ("wait-gone", "Wait for text to disappear"),
                            ("scroll-find", "Scroll until text is visible")):
        navigation = add(name, help_text)
        navigation.add_argument("query")
        navigation.add_argument("--exact", action="store_true")
        if name != "wait-gone":
            navigation.add_argument("--ocr", action="store_true", help="Fall back to local OCR")
        if name == "scroll-find":
            navigation.add_argument("--direction", choices=("up", "down", "left", "right"), default="down")
            navigation.add_argument("--max-scrolls", type=int, default=8)
            navigation.add_argument("--amount", type=float, default=0.45)
            navigation.add_argument("--settle", type=float, default=0.35)
        else:
            navigation.add_argument("--wait", "--wait-timeout", type=float, help="Wait deadline in seconds")
            navigation.add_argument("--interval", type=float, default=0.35)
    add("ocr", "Read visible text using local Tesseract")
    add("open-url", "Open a web URL or iOS deep link").add_argument("link")
    alert = add("alert", "Read or interact with an iOS alert")
    alert.add_argument("action", nargs="?", choices=("get", "buttons", "accept", "dismiss"), default="get")
    alert.add_argument("--button", help="Select a named button for accept or dismiss")
    clipboard = add("clipboard", "Read or write clipboard text")
    clipboard.add_argument("action", nargs="?", choices=("get", "set"), default="get")
    clipboard.add_argument("text", nargs="?")
    add("orientation", "Read or set the screen orientation").add_argument("value", nargs="?")
    add("lock", "Lock the iPhone")
    add("unlock", "Ask iOS to unlock the iPhone")
    syslog = add("syslog", "Read live USB device logs")
    syslog.add_argument("--match", help="Keep lines containing this text")
    syslog.add_argument("--max-lines", type=int)
    syslog.add_argument("--duration", type=float, help="Capture time in seconds")
    syslog.add_argument("--stream", action="store_true", help="Print lines as they arrive until interrupted")
    crashes = add("crashes", "List or pull USB crash reports")
    crashes.add_argument("action", nargs="?", choices=("list", "pull"), default="list")
    crashes.add_argument("output", nargs="?", type=Path, help="Pull destination. Defaults to work/crashes/")
    crashes.add_argument("--match", help="Pull only basenames matching this regular expression")
    add("policy", "Show the effective safety policy")
    add("install-wda", "Install a signed WDA runner IPA over USB").add_argument("ipa", type=Path)
    setup = add("setup", "Guided zero-Mac Apple signing, GitHub Actions, and host setup wizard")
    setup.add_argument("--step", choices=("all", "host", "csr", "validate", "p12", "github", "download"), default="all")
    setup.add_argument("--check", "--check-only", dest="check_only", action="store_true",
                       help="Validate state without generating files, uploading secrets, or dispatching builds")
    setup.add_argument("--p12-password-env", help="Environment variable holding the P12 export password")
    setup.add_argument("--force", action="store_true", help="Overwrite existing key/CSR/P12 files")
    setup.add_argument("--non-interactive", action="store_true", help="Disable interactive prompts")
    setup.add_argument("--upload-secrets", action="store_true", help="Upload signing secrets to the private repo")
    setup.add_argument("--dispatch-workflow", action="store_true", help="Trigger the private GitHub Actions WDA build")
    setup.add_argument("--wda-ref", default="v16.15.3", help="WebDriverAgent git ref for workflow dispatch")
    view = add("view", "Run an on-demand loopback live screen viewer in the foreground")
    view.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1)")
    view.add_argument("--viewer-port", type=int, default=VIEWER_PORT,
                      help=f"Local viewer HTTP port (default: {VIEWER_PORT})")
    view.add_argument("--fps", type=float, default=2.0, help="Polling frame rate in frames per second (default: 2)")
    view.add_argument("--mjpeg-url", help="Loopback WDA MJPEG URL (default: detect the forwarded port)")
    view.add_argument("--open", action="store_true", help="Open the viewer URL in the default browser")
    script = add("exec", "Run trusted local Python with phone helpers pre-imported")
    script.add_argument("file", type=Path, nargs="?", help="Python script; default: stdin")
    script.add_argument("-c", "--code", help="Run inline Python")
    mcp = add("mcp", "Serve local iPhone tools over MCP stdio, or shared loopback Streamable HTTP")
    mcp.add_argument("--http", action="store_true",
                     help="Serve Streamable HTTP at http://HOST:PORT/mcp; --port is then the HTTP port "
                          "(default: 8790 or IPHONE_HARNESS_MCP_PORT)")
    mcp.add_argument("--host", default=argparse.SUPPRESS,
                     help="Loopback HTTP host with --http (default: 127.0.0.1 or IPHONE_HARNESS_MCP_HOST)")
    mcp.add_argument("--wda-port", type=int, default=argparse.SUPPRESS,
                     help="Local WDA port; use with --http, where --port is the HTTP port")
    return parser


def _json(value, *, pretty=False) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2 if pretty else None)


def _summarize(command: str, value) -> str:
    if command == "doctor":
        return "\n".join(
            f"{'OK' if item['ok'] else ('FAIL' if item['required'] else 'INFO')} {name}  {item['detail']}"
            + (f"\n     {item['next']}" if item["next"] else "") for name, item in value["checks"].items()
        )
    if command in {"start", "status"}:
        lines = [f"WDA {'ready' if value['wda'] else 'unavailable'} at {value['url']}"]
        if value["running"]:
            lines.append(f"Managed runner {value['bundle_id']}")
        for name, process in value["processes"].items():
            lines.append(f"{name} PID {process['pid']} · {'running' if process['alive'] else 'exited'} · {process['log']}")
        if value["error"]:
            lines.append(value["error"])
        return "\n".join(lines)
    if command == "devices":
        return "\n".join(f"{device['udid']}  {device['name'] or 'iPhone'}  iOS {device['version'] or 'unknown'}  "
                         f"Developer Mode { {True: 'on', False: 'off', None: 'unknown'}[device['developer_mode']]}"
                         + (f"\n  {device['error']}" if device["error"] else "") for device in value) or "No USB devices"
    if command == "info":
        device, screen, battery = value["device"], value["screen"], value["battery"]
        size = screen["screenSize"]
        percentage = battery.get("level", -1)
        return "\n".join([
            f"{device.get('name') or device.get('model') or 'iPhone'} · iOS {value['os'].get('version', 'unknown')}",
            f"Screen {size['width']}×{size['height']} points at {screen['scale']}×",
            f"Battery {percentage:.0%}" if percentage >= 0 else "Battery unknown",
            f"Locked {'yes' if value['locked'] else 'no'}",
            f"Active app {value['active_app'].get('bundleId') or 'unknown'}",
        ])
    if command == "screenshot":
        return value["path"] + (f"\nScreen redacted ({value['reason']})" if value["redacted"] else "")
    if command == "install-wda":
        return f"Installed {value['bundle_id']}"
    if command == "stop":
        return "Stopped WDA" if value["stopped"] else "No managed WDA instance"
    if command == "apps" and isinstance(value, dict):
        return "\n".join(f"{bundle_id}  {info.get('CFBundleDisplayName') or info.get('CFBundleName') or ''}".rstrip()
                         for bundle_id, info in sorted(value.items()))
    if value is None:
        return "OK"
    return value if isinstance(value, str) else _json(value, pretty=True)


def _exec(args, adapter) -> int:
    if args.file and args.code is not None:
        raise ValueError("Specify either a script file or --code")
    if args.code is not None:
        code, filename = args.code, "<iphone-harness exec>"
    elif args.file is not None:
        code, filename = args.file.read_text(), str(args.file)
    else:
        if sys.stdin.isatty():
            raise ValueError("Pass --code, a Python script path, or pipe Python on stdin")
        code, filename = sys.stdin.read(), "<stdin>"
    namespace = {"__name__": "__main__", "__file__": filename, **adapter.script_globals()}
    if args.json:
        with redirect_stdout(io.StringIO()) as buffer:
            exec(compile(code, filename, "exec"), namespace)
        print(_json({"stdout": buffer.getvalue()}))
    else:
        exec(compile(code, filename, "exec"), namespace)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.json = getattr(args, "json", False)
    cmd = args.command
    try:
        port = getattr(args, "port", os.getenv("IPHONE_HARNESS_PORT", "8100"))
        if cmd == "mcp":
            if args.http:
                # Under --http, --port is the MCP listen port and --wda-port picks the WDA port.
                http_port = int(getattr(args, "port", os.getenv("IPHONE_HARNESS_MCP_PORT", "8790")))
                http_host = getattr(args, "host", os.getenv("IPHONE_HARNESS_MCP_HOST", "127.0.0.1"))
                port = getattr(args, "wda_port", os.getenv("IPHONE_HARNESS_PORT", "8100"))
            elif hasattr(args, "host"):
                raise ValueError("--host requires --http")
            elif hasattr(args, "wda_port"):
                if hasattr(args, "port") and args.port != args.wda_port:
                    raise ValueError("Pass the WDA port once, with --port or --wda-port")
                port = args.wda_port
        mjpeg_port = getattr(args, "mjpeg_port", os.getenv("IPHONE_HARNESS_MJPEG_PORT"))
        tunnel_port = getattr(args, "tunneld_port", os.getenv("IPHONE_HARNESS_TUNNELD_PORT", "49151"))
        usb = USBManager(
            getattr(args, "work_dir", None) or (Path(os.environ["IPHONE_HARNESS_WORK_DIR"])
                                               if "IPHONE_HARNESS_WORK_DIR" in os.environ else None),
            pmd=os.getenv("IPHONE_HARNESS_PMD"),
            port=int(port),
            mjpeg_port=MJPEG_PORT if mjpeg_port is None else int(mjpeg_port),
            usbmux_socket=os.getenv("IPHONE_HARNESS_USBMUX_SOCKET", "/var/run/usbmuxd"),
            tunneld_port=int(tunnel_port),
        )
        override = getattr(args, "url", None) or os.getenv("IPHONE_HARNESS_WDA_URL")
        udid = getattr(args, "udid", None) or os.getenv("IPHONE_HARNESS_UDID")
        runner = getattr(args, "runner_id", None) or os.getenv("IPHONE_HARNESS_RUNNER_BUNDLE_ID", DEFAULT_RUNNER)
        timeout = float(getattr(args, "timeout", os.getenv("IPHONE_HARNESS_TIMEOUT", "10")))
        client = WDAClient(override or usb.url, timeout=timeout)
        policy = SafetyPolicy.load(usb.work, path=getattr(args, "policy", None),
                                   mode=getattr(args, "policy_mode", None))
        source = cmd if cmd in {"mcp", "exec"} else "cli"
        adapter = PhoneHarnessAdapter(client, usb, udid, policy=policy,
                                      allow_sensitive=getattr(args, "allow_sensitive", False), source=source)
        exit_code = 0

        if cmd == "doctor":
            value = usb.doctor(udid=udid, bundle_id=runner, ipa=args.ipa, url=override,
                               transport=args.transport)
            exit_code = int(not value["ready"])
        elif cmd == "devices":
            value = [asdict(device) for device in usb.devices()]
        elif cmd == "start":
            if override and override.rstrip("/") != usb.url:
                raise ValueError("Managed WDA binds a local port. Use --port and omit --url for start.")
            value = usb.start(udid=udid, bundle_id=runner, transport=args.transport, wait=args.wait)
        elif cmd == "stop":
            value = {"stopped": usb.stop()}
        elif cmd == "status":
            value = usb.status(url=override)
            exit_code = int(value["wda"] is None)
        elif cmd == "tunnel-command":
            value = usb.tunnel_command(legacy=args.legacy)
        elif cmd == "info":
            value = adapter.device_info()
        elif cmd == "screenshot":
            value = adapter.save_screenshot(args.path, annotate=args.annotate, with_metadata=True)
        elif cmd == "ui":
            trees = adapter.source(args.format)
            if not args.json:
                print(render_tree(trees, limit=args.limit, visible_only=args.visible))
                return 0
            value = [root.to_dict() for root in trees]
        elif cmd == "find":
            if args.query is None and args.predicate is None:
                raise ValueError("Pass a query or --predicate")
            elements = adapter.find_elements(args.query, exact=args.exact, field=args.field,
                                            predicate=args.predicate, visible_only=args.visible)
            value = [node.to_dict(nested=False) for node in elements] if args.json else (
                "\n".join(f"{node.id}  {node.type}  {node.label or node.name or node.value or ''}"
                          + (f"  @ {node.center[0]:g},{node.center[1]:g}" if node.center else "")
                          for node in elements) or "No matches"
            )
        elif cmd == "tap":
            if args.id is not None and args.text is None and args.x is None and args.y is None:
                value = adapter.tap_id(args.id)
            elif args.text is not None and args.id is None and args.x is None and args.y is None:
                node = adapter.tap_element(args.text, index=args.index, exact=args.exact)
                value = node.to_dict(nested=False) if args.json else f"Tapped {node.label or node.name or args.text}"
            elif args.x is not None and args.y is not None and args.text is None and args.id is None:
                value = adapter.tap(args.x, args.y)
            else:
                raise ValueError("Pass both x and y, --text, or --id")
        elif cmd == "double-tap":
            value = adapter.double_tap(args.x, args.y)
        elif cmd == "long-press":
            value = adapter.long_press(args.x, args.y, args.duration)
        elif cmd == "swipe":
            value = adapter.swipe_points(args.x1, args.y1, args.x2, args.y2, args.duration)
        elif cmd == "type":
            value = adapter.type_text(args.text)
        elif cmd == "home":
            value = adapter.home()
        elif cmd == "button":
            value = adapter.press_button(args.name)
        elif cmd == "launch":
            value = adapter.open_app(args.app)
        elif cmd == "terminate":
            value = adapter.terminate_app(args.app)
        elif cmd in {"wait-for", "wait-gone"}:
            wait = args.wait if args.wait is not None else getattr(args, "timeout", 10)
            options = {"timeout": wait, "interval": args.interval, "exact": args.exact}
            if cmd == "wait-for":
                value = adapter.wait_for_text(args.query, use_ocr=args.ocr, **options)
            else:
                value = adapter.wait_until_gone(args.query, **options)
        elif cmd == "scroll-find":
            value = adapter.scroll_until_found(args.query, direction=args.direction, max_scrolls=args.max_scrolls,
                                                amount=args.amount, settle=args.settle, exact=args.exact,
                                                use_ocr=args.ocr)
        elif cmd == "ocr":
            value = adapter.ocr_text()
        elif cmd == "open-url":
            value = adapter.open_url(args.link)
        elif cmd == "alert":
            value = adapter.alert(args.action, button=args.button)
        elif cmd == "clipboard":
            if args.action == "get" and args.text is None:
                value = adapter.get_clipboard()
            elif args.action == "set" and args.text is not None:
                value = adapter.set_clipboard(args.text)
            else:
                raise ValueError("Use clipboard get or clipboard set TEXT")
        elif cmd == "orientation":
            value = adapter.orientation(args.value)
        elif cmd == "lock":
            value = adapter.lock()
        elif cmd == "unlock":
            value = adapter.unlock()
        elif cmd == "syslog":
            if args.stream:
                if args.json:
                    raise ValueError("--stream and --json cannot be combined")
                with closing(usb.stream_syslog(udid, match=args.match, max_lines=args.max_lines,
                                               duration=args.duration)) as lines:
                    for line in lines:
                        print(line, flush=True)
                return 0
            value = usb.syslog(udid, match=args.match, max_lines=100 if args.max_lines is None else args.max_lines,
                               duration=5.0 if args.duration is None else args.duration)
            if not args.json:
                value = "\n".join(value)
        elif cmd == "crashes":
            if args.action == "list":
                if args.output is not None or args.match is not None:
                    raise ValueError("Destination and --match are only valid for crashes pull")
                value = usb.crash_list(udid)
                if not args.json:
                    value = "\n".join(value)
            else:
                value = {"path": str(usb.crash_pull(args.output or usb.work / "crashes", udid, match=args.match))}
        elif cmd == "policy":
            value = adapter.policy_info()
        elif cmd == "apps":
            value = client.running_apps() if args.running else usb.installed_apps(udid, include_system=not args.user)
        elif cmd == "install-wda":
            value = {"bundle_id": usb.install_wda(args.ipa, udid)}
        elif cmd == "setup":
            from .setup_wizard import run_setup
            return run_setup(
                check_only=args.check_only,
                step=args.step,
                bundle_id=getattr(args, "runner_id", None),
                udid=udid,
                work_dir=usb.work,
                p12_password_env=args.p12_password_env,
                force=args.force,
                non_interactive=args.non_interactive,
                json_output=args.json,
                dispatch_workflow=args.dispatch_workflow,
                wda_ref=args.wda_ref,
                upload_secrets=args.upload_secrets,
            )
        elif cmd == "view":
            from .viewer import serve_viewer
            mjpeg_url = args.mjpeg_url
            if mjpeg_url is None and mjpeg_port is not None:
                mjpeg_url = usb.mjpeg_url
            serve_viewer(adapter, host=args.host, port=args.viewer_port, fps=args.fps,
                         open_browser=args.open, mjpeg_url=mjpeg_url)
            return 0
        elif cmd == "exec":
            return _exec(args, adapter)
        elif cmd == "mcp":
            from .mcp_server import serve
            if args.http:
                serve(adapter, transport="streamable-http", host=http_host, port=http_port)
            else:
                serve(adapter)
            return 0
        print(_json(value) if args.json else _summarize(cmd, value))
        return exit_code
    except (WDAError, USBError, Unsupported, SafetyBlockedError, OSError, ValueError, SyntaxError) as exc:
        if args.json:
            print(_json({"error": str(exc)}))
        else:
            print(f"iphone-harness: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
