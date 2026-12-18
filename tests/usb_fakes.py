"""Fake USB toolchain shared by the USB and power-feature tests."""

import contextlib
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

FAKE_UDID = "test-iphone"


@contextlib.contextmanager
def fake_usb(tmp_path):
    """Fake pymobiledevice3, iproxy and idevice_id on PATH plus a listening usbmuxd socket."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    events = tmp_path / "events.jsonl"
    marker = tmp_path / "runner-active"
    installed = tmp_path / "installed"
    installed.touch()
    sock_dir = tempfile.TemporaryDirectory(prefix="ih-")
    socket_path = Path(sock_dir.name) / "mux.sock"
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(socket_path))
    sock.listen(8)
    tests = Path(__file__).parent
    fake_pmd = bin_dir / "pymobiledevice3"
    fake_pmd.write_text(f"""#!{sys.executable}
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
assert os.environ["USBMUXD_SOCKET_ADDRESS"] == os.environ["IPHONE_HARNESS_USBMUX_SOCKET"]
with Path(os.environ["TEST_EVENTS"]).open("a") as log:
    print(json.dumps(["pmd", *args]), file=log)
installed = Path(os.environ["TEST_INSTALLED"])
if args == ["version"]:
    print("11.65.0")
elif args == ["usbmux", "list", "--usb"]:
    version = os.environ.get("TEST_IOS", "26.5")
    items = [dict(Identifier={FAKE_UDID!r}, DeviceName="Test iPhone", ProductVersion=version)]
    if os.environ.get("TEST_NO_DEVICES"):
        items = []
    if os.environ.get("TEST_MULTIPLE"):
        items.append(dict(Identifier="test-other", DeviceName="Other iPhone", ProductVersion=version))
    print(json.dumps(items))
elif args[:2] == ["amfi", "developer-mode-status"]:
    print("false" if os.environ.get("TEST_DEV_MODE_OFF") else "true")
elif args[:2] == ["apps", "query"]:
    print(json.dumps({{args[-1]: {{}}}} if installed.exists() else {{}}))
elif args[:2] == ["apps", "list"]:
    print(json.dumps({{
        "com.apple.Preferences": {{"CFBundleDisplayName": "Settings"}},
        "com.example.StreamKit": {{"CFBundleDisplayName": "Stream Kit"}},
        "com.example.StudyReader": {{"CFBundleDisplayName": "Study Reader"}},
        "com.example.NightReader": {{"CFBundleDisplayName": "Night Reader"}},
    }}))
elif args[:2] == ["syslog", "live"]:
    match = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--match=")), "")
    for line in ("app start", "other log", "app stop", "app still running"):
        if match in line:
            print(line, flush=True)
    if os.environ.get("TEST_LIVE_LOG"):
        time.sleep(3)
elif args[:2] == ["crash", "ls"]:
    print("/Settings.ips")
    print("/Other.ips")
elif args[:2] == ["crash", "pull"]:
    import re
    match = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--match=")), "")
    for name in ("Settings.ips", "Other.ips"):
        if re.search(match, name):
            (Path(args[2]) / name).write_text("test crash report")
elif args[:2] == ["apps", "install"]:
    installed.touch()
elif args[:2] == ["mounter", "auto-mount"]:
    pass
elif args[:3] == ["developer", "dvt", "xcuitest"]:
    if os.environ.get("TEST_RUNNER_FAIL"):
        print("simulated testmanagerd failure", file=sys.stderr)
        sys.exit(7)
    if not os.environ.get("TEST_NO_HTTP"):
        marker = next(a.split("=", 1)[1] for a in args if a.startswith("UPGRADE_TIMESTAMP="))
        Path(os.environ["TEST_MARKER"]).write_text(marker)
    while True:
        time.sleep(1)
else:
    print(f"unexpected arguments: {{args!r}}", file=sys.stderr)
    sys.exit(5)
""")
    fake_iproxy = bin_dir / "iproxy"
    fake_iproxy.write_text(f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, {str(tests)!r})
from mock_wda import MockWDA

events = Path(os.environ["TEST_EVENTS"])
with events.open("a") as log:
    print(json.dumps(["iproxy", *sys.argv[1:]]), file=log)
assert os.environ["USBMUXD_SOCKET_ADDRESS"] == "UNIX:" + os.environ["IPHONE_HARNESS_USBMUX_SOCKET"]
port = int(sys.argv[-1].split(":")[0])
MockWDA(port, marker_file=Path(os.environ["TEST_MARKER"]), events_file=events).serve()
""")
    fake_idevice = bin_dir / "idevice_id"
    fake_idevice.write_text(f"#!/bin/sh\nprintf '%s\\n' {FAKE_UDID}\n")
    for executable in (fake_pmd, fake_iproxy, fake_idevice):
        executable.chmod(0o700)

    def free_port():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    work = tmp_path / "private"
    env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "IPHONE_HARNESS_PMD": str(fake_pmd),
        "IPHONE_HARNESS_USBMUX_SOCKET": str(socket_path),
        "IPHONE_HARNESS_WORK_DIR": str(work),
        "IPHONE_HARNESS_PORT": str(free_port()),
        "IPHONE_HARNESS_MJPEG_PORT": str(free_port()),
        "IPHONE_HARNESS_TUNNELD_PORT": str(free_port()),
        "TEST_EVENTS": str(events),
        "TEST_MARKER": str(marker),
        "TEST_INSTALLED": str(installed),
    }
    try:
        yield env, work, events
    finally:
        sock.close()
        sock_dir.cleanup()


def events_from(path):
    return [json.loads(line) for line in path.read_text().splitlines()]
