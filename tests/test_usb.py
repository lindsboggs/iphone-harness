import contextlib
import json
import os
import plistlib
import socket
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from iphone_harness import usb as usb_module
from iphone_harness.usb import DEFAULT_RUNNER, UDEV_FIX, USBManager, _proc_stamp

from usb_fakes import FAKE_UDID, events_from

FAKE_IPA_APP = "Payload/WebDriverAgentRunner-Runner.app"


@contextlib.contextmanager
def tunneld():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/"
            listing = {FAKE_UDID: [{"tunnel-address": "fd56::a", "tunnel-port": 59321, "interface": "tun0"}]}
            payload = json.dumps(listing).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_doctor_devices_and_installed_apps(cli, wda, usb):
    env, _, _ = usb
    devices = json.loads(cli("devices", "--json", env=env).stdout)
    assert devices == [{"udid": FAKE_UDID, "name": "Test iPhone", "version": "26.5",
                        "developer_mode": True, "error": None}]
    report = json.loads(cli("doctor", "--json", "--url", wda.url, env=env).stdout)
    assert report["ready"] and report["checks"]["wda_http"]["ok"] and report["checks"]["wda_installed"]["ok"]
    assert not report["checks"]["tunneld"]["ok"] and not report["checks"]["tunneld"]["required"]
    assert not json.loads(cli("doctor", "--json", "--url", wda.url, expected=1,
                              env={**env, "TEST_DEV_MODE_OFF": "1"}).stdout)["checks"]["developer_mode"]["ok"]
    override = {**env, "IPHONE_HARNESS_USBMUX_SOCKET": "/no/such/fixture.sock"}
    report = json.loads(cli("doctor", "--json", "--url", wda.url, expected=1, env=override).stdout)
    assert not report["checks"]["usbmuxd"]["ok"] and "pacman" in report["checks"]["usbmuxd"]["next"]
    assert "com.apple.Preferences  Settings" in cli("apps", env=env).stdout
    assert cli("launch", "Settings", "--url", wda.url, env=env).stdout.strip() == "com.apple.Preferences"


def test_install_uses_payload_id_and_checks_inventory(cli, wda, usb, tmp_path):
    env, _, events = usb
    Path(env["TEST_INSTALLED"]).unlink()
    ipa = tmp_path / "wda.ipa"
    runner = "com.example.Harness.xctrunner"
    with zipfile.ZipFile(ipa, "w") as package:
        package.writestr(f"{FAKE_IPA_APP}/Info.plist", plistlib.dumps({"CFBundleIdentifier": runner}))
        package.writestr(f"{FAKE_IPA_APP}/embedded.mobileprovision", b"fake profile fixture")
        package.writestr(f"{FAKE_IPA_APP}/PlugIns/WebDriverAgentRunner.xctest/Info.plist",
                         plistlib.dumps({"CFBundleIdentifier": runner.removesuffix(".xctrunner")}))
    report = json.loads(cli("doctor", "--json", "--url", wda.url, "--ipa", ipa, "--bundle-id", runner,
                            expected=1, env=env).stdout)
    assert report["checks"]["wda_ipa"]["ok"] and not report["checks"]["wda_installed"]["ok"]
    installed = json.loads(cli("install-wda", ipa, "--json", env=env).stdout)
    assert installed == {"bundle_id": runner}
    assert ["pmd", "apps", "install", "--udid", FAKE_UDID, str(ipa)] in events_from(events)
    assert events_from(events)[-1] == ["pmd", "apps", "query", "--udid", FAKE_UDID, runner]
    invalid = tmp_path / "invalid.ipa"
    invalid.write_text("not an archive")
    assert "expected a development WDA runner IPA" in cli("install-wda", invalid, env=env, expected=1).stderr


@pytest.mark.parametrize("ios,transport,flags", [
    ("26.5", "auto", ["--userspace", "--udid", FAKE_UDID]),
    ("18.1", "tunneld", ["--rsd", "fd56::a", "59321"]),
    ("17.2", "auto", ["--rsd", "fd56::a", "59321"]),
])
def test_lifecycle_start_rsd_forward_reuse_and_stop(cli, usb, ios, transport, flags):
    env, work, events = usb
    with tunneld() as port:
        env = {**env, "IPHONE_HARNESS_TUNNELD_PORT": str(port), "TEST_IOS": ios}
        command = ("start", "--wait", 3, "--transport", transport, "--json")
        try:
            started = json.loads(cli(*command, env=env).stdout)
            assert started["running"] and all(process["alive"] for process in started["processes"].values())
            assert set(started["processes"]) == {"forward", "mjpeg", "runner"}
            assert json.loads(cli(*command, env=env).stdout)["processes"] == started["processes"]
            assert json.loads(cli("status", "--json", env=env).stdout)["running"]
            assert "393×852" in cli("info", env=env).stdout
            assert json.loads(cli("doctor", "--json", "--transport", transport, env=env).stdout)["ready"]
            assert (work / "wda-state.json").stat().st_mode & 0o777 == 0o600
            assert json.loads((work / "wda-state.json").read_text())["mjpeg_port"] == int(env["IPHONE_HARNESS_MJPEG_PORT"])
            assert USBManager(work).active_mjpeg_url() == f"http://127.0.0.1:{env['IPHONE_HARNESS_MJPEG_PORT']}"
            calls = events_from(events)
            assert ["pmd", "mounter", "auto-mount", "--udid", FAKE_UDID] in calls
            assert ["iproxy", "--local", "--source", "127.0.0.1", "--udid", FAKE_UDID,
                    f"{env['IPHONE_HARNESS_PORT']}:8100"] in calls
            assert ["iproxy", "--local", "--source", "127.0.0.1", "--udid", FAKE_UDID,
                    f"{env['IPHONE_HARNESS_MJPEG_PORT']}:9100"] in calls
            runner_call = next(call for call in calls if call[:4] == ["pmd", "developer", "dvt", "xcuitest"])
            assert runner_call[4:4 + len(flags)] == flags and runner_call[-1] == DEFAULT_RUNNER
            assert "USE_IP=127.0.0.1" in runner_call
            assert runner_call[runner_call.index("MJPEG_SERVER_PORT=9100") - 1] == "--env"
        finally:
            stopped = cli("stop", "--json", env=env)
        assert json.loads(stopped.stdout)["stopped"]
        assert all(_proc_stamp(process["pid"]) != process["stamp"] for process in started["processes"].values())
        assert USBManager(work).active_mjpeg_url() is None
        assert ["http", "GET", "/wda/shutdown", None] in events_from(events)
        assert not (work / "wda-state.json").exists()
        assert not json.loads(cli("status", "--json", env=env, expected=1).stdout)["running"]
        assert not json.loads(cli("stop", "--json", env=env).stdout)["stopped"]


def test_lifecycle_preserves_existing_listener_and_cleans_up_failed_launch(cli, usb, wda):
    env, work, _ = usb
    cli("start", "--port", wda.server.server_port, expected=1, env=env)
    busy = cli("--mjpeg-port", wda.server.server_port, "start", expected=1, env=env)
    assert f"Local port {wda.server.server_port} is busy. Choose a different --mjpeg-port." in busy.stderr
    assert not wda.requests
    assert "Multiple USB devices" in cli("start", expected=1, env={**env, "TEST_MULTIPLE": "1"}).stderr
    try:
        failed = cli("start", "--wait", 3, expected=1, env={**env, "TEST_RUNNER_FAIL": "1"})
        assert "runner exited 7" in failed.stderr
        assert "simulated testmanagerd failure" in (work / "wda-runner.log").read_text()
        assert not (work / "wda-state.json").exists()
        timeout = cli("start", "--wait", "0.5", expected=1, env={**env, "TEST_NO_HTTP": "1"})
        assert "startup exceeded" in timeout.stderr and not (work / "wda-state.json").exists()
        assert cli("start", "--wait", 3, env=env).stdout.startswith("WDA ready")
    finally:
        cli("stop", env=env)


@pytest.mark.parametrize("port", [0, 65536, 8100])
def test_rejects_invalid_mjpeg_ports(tmp_path, port):
    with pytest.raises(ValueError, match="between|different"):
        USBManager(tmp_path, mjpeg_port=port)


def test_legacy_without_tunneld_reports_explicit_foreground_command(cli, usb):
    env, _, _ = usb
    env = {**env, "TEST_IOS": "17.1"}
    error = cli("start", expected=1, env=env).stderr
    assert "tunneld API unavailable" in error and "tunnel-command --legacy" in error
    command = cli("tunnel-command", "--legacy", env=env).stdout.strip()
    assert command.startswith("sudo env XDG_DATA_HOME=")
    assert "remote tunneld --host 127.0.0.1" in command and "--protocol quic --no-usbmux" in command


def test_pymobiledevice3_resolves_manager_usbmux_env(monkeypatch, tmp_path):
    from pymobiledevice3.usbmux import MuxConnection

    socket_path = str(tmp_path / "custom-usbmuxd.sock")
    manager = USBManager(tmp_path / "work", usbmux_socket=socket_path)
    pmd_env = manager._env()
    iproxy_env = manager._iproxy_env()
    assert pmd_env["USBMUXD_SOCKET_ADDRESS"] == socket_path
    assert iproxy_env["USBMUXD_SOCKET_ADDRESS"] == f"UNIX:{socket_path}"
    monkeypatch.setenv("USBMUXD_SOCKET_ADDRESS", pmd_env["USBMUXD_SOCKET_ADDRESS"])
    assert MuxConnection._resolve_usbmux_address() == (socket_path, socket.AF_UNIX)


def plug_usb(root, product, devnum, *, vendor="05ac", bus=1):
    """Fake a sysfs USB device and its /dev/bus/usb node (owned by the test user)."""
    device = root / "sys" / f"{bus}-{devnum}"
    device.mkdir(parents=True)
    for name, value in (("idVendor", vendor), ("idProduct", product), ("busnum", bus), ("devnum", devnum)):
        (device / name).write_text(f"{value}\n")
    node = root / "dev" / f"{bus:03d}" / f"{devnum:03d}"
    node.parent.mkdir(parents=True, exist_ok=True)
    node.touch()
    node.chmod(0o664)
    return node


@pytest.fixture
def usb_host(usb, tmp_path, monkeypatch):
    env, work, _ = usb
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "sys").mkdir()
    monkeypatch.setattr(usb_module, "USB_SYSFS", tmp_path / "sys")
    monkeypatch.setattr(usb_module, "USB_DEVFS", tmp_path / "dev")
    journal = tmp_path / "journal.txt"
    journal.write_text("usbmuxd[812]: Connecting to new device on location 0x10007 as ID 1\n")
    journalctl = tmp_path / "bin" / "journalctl"
    journalctl.write_text(f"""#!{sys.executable}
import sys
assert sys.argv[1:3] == ["-u", "usbmuxd"] and "--since" in sys.argv, sys.argv
print(open({str(journal)!r}).read())
""")
    journalctl.chmod(0o700)
    manager = USBManager(work, pmd=env["IPHONE_HARNESS_PMD"], usbmux_socket=env["IPHONE_HARNESS_USBMUX_SOCKET"],
                         port=int(env["IPHONE_HARNESS_PORT"]), mjpeg_port=int(env["IPHONE_HARNESS_MJPEG_PORT"]),
                         tunneld_port=int(env["IPHONE_HARNESS_TUNNELD_PORT"]))
    return lambda: manager.doctor()["checks"], journal


def test_doctor_flags_libusb_access_error_logged_by_usbmuxd(usb_host, monkeypatch):
    doctor, journal = usb_host
    monkeypatch.setenv("TEST_NO_DEVICES", "1")
    journal.write_text("usbmuxd[812]: [3] Could not open device 1-7: LIBUSB_ERROR_ACCESS\n")
    check = doctor()["usb_permissions"]
    assert not check["ok"] and check["required"]
    assert "LIBUSB_ERROR_ACCESS" in check["detail"]
    assert "--action=add" in UDEV_FIX and check["next"].startswith(UDEV_FIX) and "replug" in check["next"]


def test_doctor_flags_misowned_iphone_even_before_usbmuxd_socket_exists(usb, tmp_path, monkeypatch):
    env, work, _ = usb
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "sys").mkdir()
    monkeypatch.setattr(usb_module, "USB_SYSFS", tmp_path / "sys")
    monkeypatch.setattr(usb_module, "USB_DEVFS", tmp_path / "dev")
    journalctl = tmp_path / "bin" / "journalctl"
    journalctl.write_text(f"#!{sys.executable}\n")
    journalctl.chmod(0o700)
    manager = USBManager(work, pmd=env["IPHONE_HARNESS_PMD"], usbmux_socket=str(tmp_path / "missing-usbmuxd"),
                         port=int(env["IPHONE_HARNESS_PORT"]), mjpeg_port=int(env["IPHONE_HARNESS_MJPEG_PORT"]),
                         tunneld_port=int(env["IPHONE_HARNESS_TUNNELD_PORT"]))
    assert "usb_permissions" not in manager.doctor()["checks"]
    iphone = plug_usb(tmp_path, "12a8", 7)
    check = manager.doctor()["checks"]["usb_permissions"]
    assert not check["ok"] and check["required"]
    assert f"05ac:12a8 at {iphone}" in check["detail"] and "--action=add" in check["next"]


def test_doctor_flags_iphone_device_node_not_owned_by_usbmux(usb_host, monkeypatch, tmp_path):
    doctor, _ = usb_host
    monkeypatch.setenv("TEST_NO_DEVICES", "1")
    iphone = plug_usb(tmp_path, "12a8", 7)
    plug_usb(tmp_path, "024f", 3)  # an Apple keyboard is not an usbmuxd device
    check = doctor()["usb_permissions"]
    assert not check["ok"] and check["next"].startswith(UDEV_FIX)
    assert f"05ac:12a8 at {iphone}" in check["detail"] and "mode 0664, not owned by usbmux" in check["detail"]
    assert "024f" not in check["detail"] and "LIBUSB" not in check["detail"]


@pytest.mark.parametrize("scenario", ["device_visible", "no_iphone_on_usb", "node_owned_by_usbmux"])
def test_doctor_usb_permissions_has_no_false_positives(usb_host, monkeypatch, tmp_path, scenario):
    import pwd

    doctor, journal = usb_host
    if scenario == "device_visible":
        # usbmuxd already lists the phone, so stale journal lines or node modes are irrelevant.
        journal.write_text("usbmuxd[812]: LIBUSB_ERROR_ACCESS\n")
        plug_usb(tmp_path, "12a8", 7)
    else:
        monkeypatch.setenv("TEST_NO_DEVICES", "1")
        plug_usb(tmp_path, "024f", 3)
    if scenario == "node_owned_by_usbmux":
        plug_usb(tmp_path, "12a8", 7)
        me = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(usb_module.pwd, "getpwnam", lambda name: me if name == "usbmux" else pwd.getpwnam(name))
    checks = doctor()
    assert checks["usb_permissions"]["ok"] and checks["usb_permissions"]["next"] is None
    assert checks["usb_device"]["ok"] is (scenario == "device_visible")
