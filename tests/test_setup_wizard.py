import base64
import json
import os
import plistlib
import shutil
import socket
import stat
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from iphone_harness import setup_wizard as wizard

BASE = "com.example.wda"
RUNNER = f"{BASE}.xctrunner"
DEVICE = "fixture-device-udid"
PASSWORD = "fixture p12 password !"
PASSWORD_NAME = "WDA_TEST_PASSWORD"


@pytest.fixture
def openssl():
    program = shutil.which("openssl")
    if not program:
        pytest.skip("OpenSSL is required for the signing checks")

    def run(*args, data=None):
        return subprocess.run(
            [program, *args], check=True, input=data, capture_output=True, timeout=15,
        ).stdout

    return run


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_creates_private_rsa_key_and_csr_then_reuses_pair(tmp_path, openssl):
    work = tmp_path / "work"
    assert wizard.run_setup(step="csr", work_dir=work, non_interactive=True) == 0
    key, csr = work / wizard.KEY, work / wizard.CSR
    assert _mode(work) == 0o700
    assert _mode(key) == 0o600
    assert b"(2048 bit" in openssl("pkey", "-in", key, "-noout", "-text")
    openssl("req", "-in", csr, "-noout", "-verify")
    public_key = openssl("pkey", "-in", key, "-pubout")
    assert openssl("req", "-in", csr, "-noout", "-pubkey") == public_key

    key_stamp = key.stat().st_mtime_ns
    csr_stamp = csr.stat().st_mtime_ns
    assert wizard.run_setup(step="csr", work_dir=work, non_interactive=True) == 0
    assert (key.stat().st_mtime_ns, csr.stat().st_mtime_ns) == (key_stamp, csr_stamp)

    csr.unlink()
    assert wizard.run_setup(step="csr", work_dir=work, non_interactive=True) == 0
    assert key.stat().st_mtime_ns == key_stamp
    assert openssl("req", "-in", csr, "-noout", "-pubkey") == public_key
    assert wizard.run_setup(step="csr", work_dir=work, non_interactive=True, force=True) == 0
    assert openssl("req", "-in", csr, "-noout", "-pubkey") != public_key


@pytest.fixture
def signing(tmp_path, openssl):
    work = tmp_path / "work"
    wizard.generate_csr(work)
    cert = work / wizard.CERTIFICATE
    pem = tmp_path / "signer.pem"
    openssl("x509", "-req", "-in", work / wizard.CSR, "-signkey", work / wizard.KEY, "-days", "2", "-out", pem)
    cert.write_bytes(openssl("x509", "-in", pem, "-outform", "DER"))

    def profile(**changes):
        contents = {
            "ExpirationDate": (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None),
            "DeveloperCertificates": [cert.read_bytes()],
            "ProvisionedDevices": [DEVICE],
            "Entitlements": {"application-identifier": f"FIXTURETEAM.{RUNNER}"},
        }
        contents.update(changes)
        openssl("smime", "-sign", "-binary", "-nodetach", "-signer", pem, "-inkey", work / wizard.KEY,
                "-outform", "DER", "-out", work / wizard.PROFILE, data=plistlib.dumps(contents))
    return work, profile


def test_validate_reports_apple_links_and_accepts_der_and_pem(signing, openssl, capsys):
    work, profile = signing
    profile()
    command = dict(step="validate", work_dir=work, bundle_id=BASE, udid=DEVICE, json_output=True)
    assert wizard.run_setup(**command) == 0
    result = json.loads(capsys.readouterr().out)["steps"]["validate"]
    assert result["runner_bundle_id"] == RUNNER
    assert all(check["ok"] for check in result["checks"].values())
    for resource in ("certificates", "identifiers", "devices", "profiles"):
        portal = result["portal"][resource.title()]
        assert portal["url"] == f"https://developer.apple.com/account/resources/{resource}/list"
        assert portal["click_path"].startswith("+ →")

    cert = work / wizard.CERTIFICATE
    cert.write_bytes(openssl("x509", "-in", cert, "-outform", "PEM"))
    assert wizard.run_setup(**command) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.parametrize(("pattern", "covered"), [
    (f"FIXTURETEAM.{RUNNER}", True),
    ("FIXTURETEAM.com.example.*", True),
    ("FIXTURETEAM.*", True),
    ("FIXTURETEAM.com.example.wda", False),
    ("FIXTURETEAM.com.other.*", False),
    ("FIXTURETEAM.com.example.*.xctrunner", False),
])
def test_profile_bundle_authorization(signing, pattern, covered):
    work, profile = signing
    profile(Entitlements={"application-identifier": pattern})
    result = wizard.validate_signing(work, BASE, DEVICE)
    assert result["checks"]["profile_bundle_id"]["ok"] is covered
    assert result["ok"] is covered


def test_validation_diagnoses_wrong_key_expired_profile_udid_and_certificate(signing):
    work, profile = signing
    profile(ExpirationDate=datetime(2020, 1, 1), ProvisionedDevices=["other"],
            DeveloperCertificates=[b"other certificate"])
    wizard.generate_csr(work, force=True)
    result = wizard.validate_signing(work, BASE, DEVICE)
    assert not result["ok"]
    assert {key for key, check in result["checks"].items() if not check["ok"]} == {
        "key_match", "profile_expiration", "profile_udid", "profile_certificate",
    }


def _fake_executable(path, script):
    path.write_text(f"#!{sys.executable}\n{script}")
    path.chmod(0o700)


def test_p12_exports_compatible_encryption_and_never_passes_password_on_argv(signing, openssl, monkeypatch, capsys):
    work, _ = signing
    exe = work.parent / "openssl"
    real = shutil.which("openssl")
    command_log = work.parent / "openssl-argv"
    _fake_executable(exe, f"""
import json
import os
import sys
with open({str(command_log)!r}, 'a') as file:
    file.write(json.dumps(sys.argv[1:]) + '\\n')
os.execv({real!r}, [{real!r}, *sys.argv[1:]])
""")
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    monkeypatch.setenv(PASSWORD_NAME, PASSWORD)
    assert wizard.run_setup(step="p12", work_dir=work, p12_password_env=PASSWORD_NAME, json_output=True) == 0
    assert PASSWORD not in capsys.readouterr().out
    assert PASSWORD not in command_log.read_text()
    commands = [json.loads(line) for line in command_log.read_text().splitlines()]
    assert ["-passout", f"env:{wizard.PASSWORD_ENV}"] == next(
        args[args.index("-passout"):args.index("-passout") + 2] for args in commands if "-export" in args
    )
    p12 = work / wizard.P12
    assert _mode(p12) == 0o600
    cert = openssl("pkcs12", "-in", p12, "-passin", f"env:{PASSWORD_NAME}", "-clcerts", "-nokeys")
    assert openssl("x509", "-outform", "DER", data=cert) == (work / wizard.CERTIFICATE).read_bytes()


def test_host_lists_usb_and_prints_pacman_command_for_missing_arch_tools(tmp_path, monkeypatch, capsys):
    import tempfile

    shims = tmp_path / "bin"
    shims.mkdir()
    _fake_executable(shims / "idevice_id", f"print({DEVICE!r})\n")
    _fake_executable(shims / "gh", "import sys\nassert sys.argv[1:] == ['auth', 'status']\n")
    monkeypatch.setenv("PATH", str(shims))
    with tempfile.TemporaryDirectory(prefix="ih-") as sock_dir:
        sockpath = Path(sock_dir) / "mux"
        monkeypatch.setenv("IPHONE_HARNESS_USBMUX_SOCKET", str(sockpath))
        with socket.socket(socket.AF_UNIX) as mux:
            mux.bind(str(sockpath))
            assert wizard.run_setup(step="host", check_only=True, udid=DEVICE, work_dir=tmp_path / "work") == 1
    output = capsys.readouterr().out
    assert "OK  usbmuxd_socket" in output
    assert "OK  usb_device" in output
    assert "OK  usb_permissions" in output
    assert DEVICE in output
    assert wizard.INSTALL_COMMAND in output
    assert not (tmp_path / "work").exists()


def test_host_reports_usbmuxd_access_error_with_udev_fix_when_no_device_is_listed(tmp_path, monkeypatch):
    import tempfile

    shims = tmp_path / "bin"
    shims.mkdir()
    _fake_executable(shims / "idevice_id", "pass\n")
    _fake_executable(shims / "journalctl", "print('usbmuxd[812]: Could not open device 1-7: LIBUSB_ERROR_ACCESS')\n")
    monkeypatch.setenv("PATH", str(shims))
    monkeypatch.setattr("iphone_harness.usb.USB_SYSFS", tmp_path / "no-usb-devices")
    with tempfile.TemporaryDirectory(prefix="ih-") as sock_dir:
        sockpath = Path(sock_dir) / "mux"
        monkeypatch.setenv("IPHONE_HARNESS_USBMUX_SOCKET", str(sockpath))
        with socket.socket(socket.AF_UNIX) as mux:
            mux.bind(str(sockpath))
            result = wizard.check_host()
    assert not result["ok"] and not result["checks"]["usb_device"]["ok"]
    check = result["checks"]["usb_permissions"]
    assert not check["ok"] and "LIBUSB_ERROR_ACCESS" in check["detail"] and wizard.UDEV_FIX in check["detail"]


def test_host_reports_misowned_iphone_when_usbmuxd_socket_is_missing(tmp_path, monkeypatch):
    shims = tmp_path / "bin"
    shims.mkdir()
    _fake_executable(shims / "idevice_id", "import sys\nsys.stderr.write('ERROR: Unable to retrieve device list!\\n')\nsys.exit(255)\n")
    _fake_executable(shims / "journalctl", "pass\n")
    monkeypatch.setenv("PATH", str(shims))
    monkeypatch.setenv("IPHONE_HARNESS_USBMUX_SOCKET", str(tmp_path / "missing-mux"))
    sysfs = tmp_path / "sys"
    devfs = tmp_path / "dev"
    dev = sysfs / "1-7"
    dev.mkdir(parents=True)
    for name, value in (("idVendor", "05ac"), ("idProduct", "12a8"), ("busnum", "1"), ("devnum", "7")):
        (dev / name).write_text(f"{value}\n")
    node = devfs / "001" / "007"
    node.parent.mkdir(parents=True)
    node.touch()
    node.chmod(0o664)
    monkeypatch.setattr("iphone_harness.usb.USB_SYSFS", sysfs)
    monkeypatch.setattr("iphone_harness.usb.USB_DEVFS", devfs)
    result = wizard.check_host()
    assert not result["ok"] and not result["checks"]["usbmuxd_socket"]["ok"]
    check = result["checks"]["usb_permissions"]
    assert not check["ok"] and f"05ac:12a8 at {node}" in check["detail"] and "--action=add" in check["detail"]


@pytest.fixture
def github(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:fixture/harness.git"], check=True)
    shims = tmp_path / "bin"
    shims.mkdir()
    events = tmp_path / "gh.jsonl"
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    inside = "Payload/WebDriverAgentRunner-Runner.app/"
    with zipfile.ZipFile(artifact / wizard.IPA, "w") as archive:
        archive.writestr(inside + "Info.plist", plistlib.dumps({"CFBundleIdentifier": RUNNER}))
        archive.writestr(inside + "embedded.mobileprovision", b"fixture")
        archive.writestr(inside + "PlugIns/WebDriverAgentRunner.xctest/Info.plist", b"fixture")
    (artifact / wizard.BUNDLE_FILE).write_text(RUNNER + "\n")
    _fake_executable(shims / "gh", f"""
import base64
import json
import os
import shutil
import sys
from pathlib import Path
args = sys.argv[1:]
events = Path({str(events)!r})
previous = [json.loads(line)[0] for line in events.read_text().splitlines()] if events.exists() else []
body = sys.stdin.buffer.read()
with events.open('a') as file:
    file.write(json.dumps([args, base64.b64encode(body).decode()]) + '\\n')
repo = 'github.com/fixture/harness'
assert args[2] == repo if args[:2] == ['repo', 'view'] else args[args.index('--repo') + 1] == repo
match args[:2]:
    case ['repo', 'view']:
        print(json.dumps({{'isPrivate': json.loads(os.getenv('FAKE_GH_PRIVATE', 'true')),
            'nameWithOwner': 'fixture/harness', 'defaultBranchRef': {{'name': 'main'}}}}))
    case ['secret', 'list']:
        print(json.dumps([{{'name': call[2]}} for call in previous if call[:2] == ['secret', 'set']]))
    case ['secret', 'set']:
        assert body
    case ['workflow', 'run']:
        print('https://github.com/fixture/harness/actions/runs/1234')
    case ['run', 'watch']:
        assert args[2] == '1234' and '--exit-status' in args
    case ['run', 'list']:
        print(json.dumps([{{'databaseId': 1234, 'status': 'completed', 'conclusion': 'success'}}]))
    case ['run', 'download']:
        assert args[2] == '1234' and args[args.index('--name') + 1] == {wizard.ARTIFACT!r}
        for source in Path({str(artifact)!r}).iterdir():
            shutil.copy(source, args[args.index('--dir') + 1])
    case _:
        raise SystemExit(3)
""")
    monkeypatch.setenv("PATH", f"{shims}:{os.environ['PATH']}")
    monkeypatch.setenv("GH_REPO", "github.com/other/public")
    return events, artifact


@pytest.mark.parametrize("private", ["false", "null", '"true"'])
def test_refuses_upload_and_dispatch_without_exact_private_flag(tmp_path, github, monkeypatch, capsys, private):
    events, _ = github
    monkeypatch.setenv("FAKE_GH_PRIVATE", private)
    options = dict(work_dir=tmp_path / "work", bundle_id=BASE, json_output=True)
    assert wizard.run_setup(step="github", upload_secrets=True, **options) == 1
    assert wizard.run_setup(step="download", dispatch_workflow=True, **options) == 1
    results = capsys.readouterr().out
    assert results.count("did not confirm that this repository is private") == 2
    assert [json.loads(line)[0][:2] for line in events.read_text().splitlines()] == [["repo", "view"]] * 2


def test_private_github_upload_dispatch_and_download(signing, github, monkeypatch, capsys):
    work, profile = signing
    profile()
    events, artifact = github
    monkeypatch.setenv(PASSWORD_NAME, PASSWORD)
    options = dict(work_dir=work, bundle_id=BASE, udid=DEVICE, json_output=True, p12_password_env=PASSWORD_NAME)
    assert wizard.run_setup(step="p12", **options) == 0
    assert wizard.run_setup(step="github", upload_secrets=True, check_only=True, **options) == 1
    assert not any(json.loads(line)[0][:2] == ["secret", "set"] for line in events.read_text().splitlines())
    assert wizard.run_setup(step="github", upload_secrets=True, **options) == 0
    assert wizard.run_setup(step="download", dispatch_workflow=True, wda_ref="v16.15.3", **options) == 0
    assert PASSWORD not in capsys.readouterr().out
    calls = [json.loads(line) for line in events.read_text().splitlines()]
    secrets = {args[2]: base64.b64decode(data) for args, data in calls if args[:2] == ["secret", "set"]}
    assert secrets == {
        wizard.SECRETS[0]: base64.b64encode((work / wizard.P12).read_bytes()),
        wizard.SECRETS[1]: PASSWORD.encode(),
        wizard.SECRETS[2]: base64.b64encode((work / wizard.PROFILE).read_bytes()),
    }
    assert all(PASSWORD not in part for args, _ in calls for part in args)
    dispatch = next(args for args, _ in calls if args[:2] == ["workflow", "run"])
    assert dispatch[2] == wizard.WORKFLOW
    assert [dispatch[index + 1] for index, arg in enumerate(dispatch) if arg == "-f"] == [
        f"bundle_id={BASE}", "wda_ref=v16.15.3",
    ]
    assert (work / wizard.IPA).read_bytes() == (artifact / wizard.IPA).read_bytes()
    assert (work / wizard.BUNDLE_FILE).read_text().strip() == RUNNER
    assert _mode(work / wizard.IPA) == 0o600

    assert wizard.run_setup(step="download", check_only=True, dispatch_workflow=True, **options) == 0
    assert wizard.run_setup(step="download", **options) == 0
    assert len([1 for line in events.read_text().splitlines() if json.loads(line)[0][:2] == ["workflow", "run"]]) == 1

    (artifact / wizard.BUNDLE_FILE).write_text("com.other.wda.xctrunner\n")
    assert wizard.run_setup(step="download", **options) == 1
    assert (work / wizard.BUNDLE_FILE).read_text().strip() == RUNNER
