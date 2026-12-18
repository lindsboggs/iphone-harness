"""Linux USB discovery and supervised WebDriverAgent launch."""

import fcntl
import grp
import json
import math
import os
import plistlib
import pwd
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from .wda import WDAClient, WDAError

USB_PORT = 8100
MJPEG_PORT = 9100
DEFAULT_RUNNER = "com.facebook.WebDriverAgentRunner.xctrunner"
USB_SYSFS = Path("/sys/bus/usb/devices")
USB_DEVFS = Path("/dev/bus/usb")
UDEV_FIX = ("sudo udevadm control --reload-rules && sudo udevadm trigger --action=add --attr-match=idVendor=05ac "
            "&& sudo systemctl restart usbmuxd")


class USBError(RuntimeError):
    pass


def _owner(uid: int, gid: int) -> str:
    with suppress(KeyError):
        uid = pwd.getpwuid(uid).pw_name
    with suppress(KeyError):
        gid = grp.getgrgid(gid).gr_name
    return f"{uid}:{gid}"


def usbmux_access_problem() -> str | None:
    """Explain why usbmuxd likely cannot open a connected iOS device, or return None.

    Read-only and rootless: inspects sysfs/devfs ownership of Apple mobile devices
    (the products usbmuxd's udev rule hands to the usbmux user) and recent usbmuxd
    journal lines for LIBUSB_ERROR_ACCESS. Only meaningful when usbmuxd lists no device.
    """
    if not sys.platform.startswith("linux"):
        return None
    problems = []
    try:
        usbmux_uid = pwd.getpwnam("usbmux").pw_uid
    except KeyError:
        usbmux_uid = None
    with suppress(OSError):
        for device in sorted(USB_SYSFS.iterdir()):
            try:
                vendor, product, bus, number = (
                    (device / name).read_text().strip() for name in ("idVendor", "idProduct", "busnum", "devnum"))
                if vendor != "05ac" or not (product[:3] in {"129", "12a"} or product == "8600"):
                    continue
                node = USB_DEVFS / f"{int(bus):03d}" / f"{int(number):03d}"
                info = node.stat()
            except (OSError, ValueError):
                continue
            if usbmux_uid is not None and info.st_uid != usbmux_uid:
                problems.append(f"Apple USB device 05ac:{product} at {node} is {_owner(info.st_uid, info.st_gid)} "
                                f"mode {info.st_mode & 0o777:04o}, not owned by usbmux")
    journalctl = shutil.which("journalctl")
    if journalctl:
        with suppress(OSError, subprocess.TimeoutExpired):
            log = subprocess.run([journalctl, "-u", "usbmuxd", "-n", "50", "--no-pager", "--since", "-15 min",
                                  "-o", "cat"], capture_output=True, text=True, timeout=5).stdout
            if "LIBUSB_ERROR_ACCESS" in log:
                problems.append("usbmuxd logged LIBUSB_ERROR_ACCESS in the last 15 minutes")
    return "; ".join(problems) or None


@dataclass(frozen=True)
class Device:
    udid: str
    name: str | None
    version: str | None
    developer_mode: bool | None
    error: str | None = None

    @property
    def release(self) -> tuple[int, int]:
        try:
            major, minor, *_ = (self.version or "").split(".") + ["0"]
            return int(major), int(minor)
        except ValueError as exc:
            raise USBError("Could not read the iOS version. Unlock the phone and approve USB Trust.") from exc


def _pmd_path() -> str:
    sibling = Path(sys.executable).parent / "pymobiledevice3"
    return str(sibling) if sibling.is_file() else "pymobiledevice3"


def default_work_dir() -> Path:
    project = Path(__file__).resolve().parents[2]
    return (project if (project / "pyproject.toml").is_file() else Path.cwd()) / "work"


def runner_from_ipa(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            candidates = [name for name in archive.namelist()
                          if name.startswith("Payload/") and name.count("/") == 2
                          and name.endswith(".app/Info.plist")]
            if len(candidates) != 1:
                raise ValueError("expected one Payload/*.app/Info.plist")
            info = plistlib.loads(archive.read(candidates[0]))
            app = candidates[0].removesuffix("Info.plist")
            for entry in ("embedded.mobileprovision", "PlugIns/WebDriverAgentRunner.xctest/Info.plist"):
                archive.getinfo(app + entry)
            runner = info["CFBundleIdentifier"]
            if not isinstance(runner, str) or not runner.endswith(".xctrunner"):
                raise ValueError("runner bundle ID must end in .xctrunner")
            return runner
    except (OSError, KeyError, TypeError, ValueError, plistlib.InvalidFileException, zipfile.BadZipFile) as exc:
        raise USBError(f"{path}: expected a development WDA runner IPA ({exc})") from exc


def _proc_stamp(pid: int) -> str | None:
    # Linux /proc gives a PID's start time across invocations and detects PID reuse.
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] not in {"Z", "X"} else None
    except (OSError, IndexError):
        return None


def _alive(process: dict) -> bool:
    pid, stamp = process.get("pid"), process.get("stamp")
    return isinstance(pid, int) and pid > 1 and isinstance(stamp, str) and stamp == _proc_stamp(pid)


class USBManager:
    def __init__(self, work_dir: Path | None = None, *, pmd: str | None = None, port: int = USB_PORT,
                 mjpeg_port: int = MJPEG_PORT, usbmux_socket: str = "/var/run/usbmuxd", tunneld_port: int = 49151):
        if not all(1 <= value <= 65535 for value in (port, mjpeg_port, tunneld_port)):
            raise ValueError("Ports must be between 1 and 65535")
        if mjpeg_port == port:
            raise ValueError("The WDA and MJPEG ports must be different")
        self.work = (work_dir or default_work_dir()).resolve()
        self.pmd = pmd or _pmd_path()
        self.port = port
        self.mjpeg_port = mjpeg_port
        self.usbmux_socket = usbmux_socket
        self.tunneld_port = tunneld_port
        self.state_path = self.work / "wda-state.json"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def mjpeg_url(self) -> str:
        return f"http://127.0.0.1:{self.mjpeg_port}"

    def active_mjpeg_url(self) -> str | None:
        state = self._state()
        if state and _alive(state.get("processes", {}).get("mjpeg", {})):
            port = state.get("mjpeg_port")
            if type(port) is int and 1 <= port <= 65535:
                return f"http://127.0.0.1:{port}"
        return None

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        for name in ("TUNNEL", "NATIVE", "USERSPACE", "REMOTEPAIRING", "FORCE_TUNNEL", "RECONNECT_ANY"):
            env.pop(f"PYMOBILEDEVICE3_{name}", None)
        env["PYMOBILEDEVICE3_USBMUX"] = self.usbmux_socket
        env["USBMUXD_SOCKET_ADDRESS"] = self.usbmux_socket
        env["XDG_DATA_HOME"] = str(self.work / "pmd-data")
        return env

    def _iproxy_env(self) -> dict[str, str]:
        env = self._env()
        env["USBMUXD_SOCKET_ADDRESS"] = f"UNIX:{self.usbmux_socket}"
        return env

    def _run(self, *args: str, timeout: float = 20) -> str:
        try:
            output = subprocess.run(
                [self.pmd, *args], capture_output=True, text=True, timeout=timeout, env=self._env(), umask=0o077,
            )
        except FileNotFoundError as exc:
            raise USBError("Install pymobiledevice3 with uv pip install -e '.[usb]'") from exc
        except subprocess.TimeoutExpired as exc:
            raise USBError(f"{shlex.join(args)} timed out after {timeout:g}s") from exc
        if output.returncode:
            error = (output.stderr or output.stdout).strip()
            raise USBError(f"{shlex.join(args)} exited {output.returncode}" + (f"\n{error}" if error else ""))
        return output.stdout.strip()

    def _json(self, *args: str):
        data = self._run(*args)
        try:
            return json.loads(data)
        except ValueError as exc:
            raise USBError(f"{shlex.join(args)} did not return JSON") from exc

    def devices(self) -> list[Device]:
        devices = self._json("usbmux", "list", "--usb")
        result = []
        for item in devices:
            udid = item.get("UniqueDeviceID") or item["Identifier"]
            try:
                mode = self._json("amfi", "developer-mode-status", "--udid", udid)
                error = None
            except USBError as exc:
                mode, error = None, str(exc)
            result.append(Device(udid, item.get("DeviceName"), item.get("ProductVersion"),
                                 mode if isinstance(mode, bool) else None, error))
        return result

    def device(self, udid: str | None = None) -> Device:
        return self._select(self.devices(), udid)

    @staticmethod
    def _select(devices: list[Device], udid: str | None) -> Device:
        matches = [device for device in devices if udid is None or device.udid == udid]
        if len(matches) != 1:
            if matches:
                raise USBError("Multiple USB devices are visible. Use --udid to select an iPhone.")
            raise USBError("iPhone not visible over USB. Connect a data cable, unlock it and approve Trust.")
        return matches[0]

    def installed_apps(self, udid: str | None = None, *, include_system: bool = True) -> dict:
        device = self.device(udid)
        return self._json("apps", "list", "--type", "Any" if include_system else "User", "--udid", device.udid)

    def stream_syslog(self, udid=None, *, match=None, max_lines=None, duration=None):
        """Yield USB log lines until the time/line limit or until the caller closes the stream."""
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            raise ValueError("Syslog duration must be positive")
        if max_lines is not None and max_lines < 1:
            raise ValueError("Syslog line limit must be positive")
        args = ["syslog", "live"]
        if udid:
            args.extend(("--udid", udid))
        if match is not None:
            args.append(f"--match={match}")
        with tempfile.TemporaryFile() as errors, selectors.DefaultSelector() as selector:
            try:
                proc = subprocess.Popen([self.pmd, *args], stdout=subprocess.PIPE, stderr=errors,
                                        env=self._env(), umask=0o077)
            except FileNotFoundError as exc:
                raise USBError("Install pymobiledevice3 with uv pip install -e '.[usb]'") from exc
            deadline = None if duration is None else time.monotonic() + duration
            count, pending = 0, b""
            try:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while deadline is None or (remaining := deadline - time.monotonic()) > 0:
                    if not selector.select(None if deadline is None else remaining):
                        return
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        wait = None if deadline is None else max(0, deadline - time.monotonic())
                        try:
                            status = proc.wait(timeout=wait)
                        except subprocess.TimeoutExpired:
                            return
                        if status:
                            errors.seek(0)
                            detail = errors.read(4096).decode(errors="replace").strip()
                            raise USBError(f"pymobiledevice3 syslog live exited {proc.returncode}: {detail}")
                        if pending:
                            yield pending.decode(errors="replace")
                        return
                    *lines, pending = (pending + chunk).split(b"\n")
                    pending = pending[:65536]
                    for line in lines:
                        yield line.decode(errors="replace").rstrip("\r")
                        count += 1
                        if max_lines is not None and count >= max_lines:
                            return
            finally:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

    def syslog(self, udid=None, *, match=None, max_lines=100, duration=5.0) -> list[str]:
        return list(self.stream_syslog(udid, match=match, max_lines=max_lines, duration=duration))

    def crash_list(self, udid=None) -> list[str]:
        args = ("--udid", udid) if udid else ()
        return self._run("crash", "ls", *args).splitlines()

    def crash_pull(self, output_dir, udid=None, *, match=None) -> Path:
        output = Path(output_dir).expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        args = ["crash", "pull", str(output)]
        if udid:
            args.extend(("--udid", udid))
        if match is not None:
            args.append(f"--match={match}")
        self._run(*args, timeout=120)
        return output

    def runner_installed(self, udid: str, bundle_id: str) -> bool:
        apps = self._json("apps", "query", "--udid", udid, bundle_id)
        return bundle_id in apps

    def install_wda(self, ipa: Path, udid: str | None = None) -> str:
        runner = runner_from_ipa(ipa)
        device = self.device(udid)
        self._prepare_work()
        self._run("apps", "install", "--udid", device.udid, str(ipa.resolve()), timeout=180)
        if not self.runner_installed(device.udid, runner):
            raise USBError(f"Installation returned but {runner} is missing from the device inventory.")
        return runner

    def tunnels(self) -> dict:
        try:
            with build_opener(ProxyHandler({})).open(
                f"http://127.0.0.1:{self.tunneld_port}/", timeout=1,
            ) as response:
                result = json.load(response)
            if not isinstance(result, dict):
                raise ValueError("expected a device map")
            return result
        except (OSError, ValueError) as exc:
            raise USBError(f"tunneld API unavailable on port {self.tunneld_port}: {exc}") from exc

    @staticmethod
    def _endpoint(tunnels: dict, udid: str) -> tuple[str, str] | None:
        entries = tunnels.get(udid, [])
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("origin"):
                continue
            address, port = entry.get("tunnel-address"), entry.get("tunnel-port")
            if isinstance(address, str) and address and isinstance(port, int) and 0 < port <= 65535:
                return address, str(port)
        return None

    def tunnel_command(self, *, legacy: bool = False) -> str:
        executable = shutil.which(self.pmd)
        if executable is None:
            raise USBError("Install pymobiledevice3 with uv pip install -e '.[usb]'")
        protocol = ["--protocol", "quic", "--no-usbmux"] if legacy else ["--protocol", "tcp", "--no-usb"]
        return shlex.join([
            "sudo", "env", f"XDG_DATA_HOME={self.work / 'pmd-data'}",
            str(Path(executable).absolute()), "remote", "tunneld", "--host", "127.0.0.1",
            "--port", str(self.tunneld_port), "--no-wifi", "--no-mobdev2",
            "--usbmux-address", self.usbmux_socket, *protocol,
        ])

    def _rsd_args(self, device: Device, transport: str) -> list[str]:
        if device.release < (17, 0):
            raise USBError("This harness targets iOS 17 and later.")
        if transport == "userspace" or (transport == "auto" and device.release >= (17, 4)):
            if device.release < (17, 4):
                raise USBError("USB userspace RSD needs iOS 17.4+. Use tunneld on iOS 17.0–17.3.")
            return ["--userspace", "--udid", device.udid]
        endpoint = self._endpoint(self.tunnels(), device.udid)
        if endpoint is None:
            option = " --legacy" if device.release < (17, 4) else ""
            raise USBError(f"No local RSD tunnel for the selected iPhone. Run iphone-harness tunnel-command{option}.")
        return ["--rsd", *endpoint]

    def mount_ddi(self, device: Device, rsd: list[str]) -> None:
        self._prepare_work()
        # The personalized DMG service is on lockdown through iOS 26.
        access = rsd if device.release >= (27, 0) else ["--udid", device.udid]
        self._run("mounter", "auto-mount", *access, timeout=240)

    def _prepare_work(self) -> None:
        self.work.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.work / "pmd-data").mkdir(exist_ok=True, mode=0o700)

    @contextmanager
    def _exclusive(self):
        self._prepare_work()
        with (self.work / "wda.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _state(self) -> dict | None:
        try:
            state = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise USBError(f"Invalid lifecycle state in {self.state_path}") from exc
        if not isinstance(state, dict) or state.get("boot") != self._boot_id():
            return None
        return state

    @staticmethod
    def _boot_id() -> str:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def _save(self, state: dict) -> None:
        temp = self.state_path.with_suffix(".tmp")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600), "w") as output:
            json.dump(state, output, indent=2)
        temp.replace(self.state_path)

    def _spawn(self, key: str, args: list[str], state: dict, children: list[subprocess.Popen],
               *, env: dict[str, str] | None = None) -> None:
        path = self.work / f"wda-{key}.log"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600), "wb") as log:
            process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, env=env if env is not None else self._env(), umask=0o077,
            )
        children.append(process)
        state["processes"][key] = {"pid": process.pid, "stamp": _proc_stamp(process.pid), "log": str(path)}
        self._save(state)

    @staticmethod
    def _probe(url: str, timeout: float = 1) -> tuple[dict, str | None]:
        try:
            status = WDAClient(url, timeout=timeout).status()
            if not isinstance(status, dict) or status.get("ready") is not True:
                return {}, "WDA did not report ready=true"
            return status, None
        except WDAError as exc:
            return {}, str(exc)

    @staticmethod
    def _owns_wda(status: dict, state: dict) -> bool:
        build = status.get("build")
        return isinstance(build, dict) and bool(state.get("marker")) and build.get("upgradedAt") == state["marker"]

    def start(self, *, udid: str | None = None, bundle_id: str = DEFAULT_RUNNER,
              transport: str = "auto", wait: float = 45) -> dict:
        if transport not in {"auto", "userspace", "tunneld"} or not 0 < wait <= 600:
            raise ValueError("Choose auto/userspace/tunneld and a wait time from 0 to 600 seconds.")
        with self._exclusive():
            old = self._state()
            if old:
                result = self._status(old)
                if result["running"]:
                    different_ports = (old["port"] != self.port
                                       or old.get("mjpeg_port", self.mjpeg_port) != self.mjpeg_port)
                    if different_ports or old["bundle_id"] != bundle_id or (udid and old["udid"] != udid):
                        raise USBError("A different WDA instance is running. Stop it first.")
                    return result
                self._cleanup(old)
                self.state_path.unlink(missing_ok=True)
            for port, option in ((self.port, "--port"), (self.mjpeg_port, "--mjpeg-port")):
                try:
                    with socket.socket() as test:
                        test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        test.bind(("127.0.0.1", port))
                except OSError as exc:
                    raise USBError(f"Local port {port} is busy. Choose a different {option}.") from exc

            iproxy = shutil.which("iproxy")
            if not iproxy:
                raise USBError("iproxy is missing. Install libusbmuxd with pacman.")
            device = self.device(udid)
            if device.developer_mode is not True:
                raise USBError("Enable Settings > Privacy & Security > Developer Mode and approve the reboot prompt."
                               + (f"\n{device.error}" if device.error else ""))
            try:
                rsd = self._rsd_args(device, transport)
            except USBError as exc:
                if transport == "tunneld" or device.release < (17, 4):
                    legacy = " --legacy" if device.release < (17, 4) else ""
                    raise USBError(f"{exc}\nRun iphone-harness tunnel-command{legacy} for the foreground launch command.") from exc
                raise
            if not self.runner_installed(device.udid, bundle_id):
                raise USBError(f"{bundle_id} is missing. Run iphone-harness install-wda with the signed IPA.")
            self.mount_ddi(device, rsd)

            marker = uuid.uuid4().hex
            state = {"boot": self._boot_id(), "udid": device.udid, "bundle_id": bundle_id,
                     "port": self.port, "mjpeg_port": self.mjpeg_port, "marker": marker, "processes": {}}
            children: list[subprocess.Popen] = []
            try:
                for key, local, remote in (("forward", self.port, USB_PORT), ("mjpeg", self.mjpeg_port, MJPEG_PORT)):
                    self._spawn(key, [iproxy, "--local", "--source", "127.0.0.1",
                                      "--udid", device.udid, f"{local}:{remote}"],
                                state, children, env=self._iproxy_env())
                self._spawn("runner", [self.pmd, "developer", "dvt", "xcuitest", *rsd,
                                       "--env", f"USE_PORT={USB_PORT}",
                                       "--env", "USE_IP=127.0.0.1",
                                       "--env", f"MJPEG_SERVER_PORT={MJPEG_PORT}",
                                       "--env", f"UPGRADE_TIMESTAMP={marker}",
                                       "--env", f"WDA_PRODUCT_BUNDLE_IDENTIFIER={bundle_id.removesuffix('.xctrunner')}",
                                       bundle_id], state, children)
                deadline = time.monotonic() + wait
                while (remaining := deadline - time.monotonic()) > 0:
                    for key, process in zip(state["processes"], children, strict=True):
                        if process.poll() is not None:
                            log = state["processes"][key]["log"]
                            raise USBError(f"WDA {key} exited {process.returncode}. See {log}")
                    status, _ = self._probe(self.url, timeout=min(remaining, 0.75))
                    if self._owns_wda(status, state):
                        return self._status(state, status=status)
                    time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                raise USBError(f"WDA startup exceeded {wait:g}s. See logs in {self.work}.")
            except BaseException:
                self._cleanup(state)
                self.state_path.unlink(missing_ok=True)
                for process in children:
                    process.wait()
                raise

    @staticmethod
    def _shutdown(url: str) -> None:
        with suppress(OSError):
            with build_opener(ProxyHandler({})).open(f"{url}/wda/shutdown", timeout=2) as response:
                response.read()

    def _cleanup(self, state: dict) -> None:
        processes = list(state.get("processes", {}).values())
        if _alive(state.get("processes", {}).get("forward", {})):
            url = f"http://127.0.0.1:{state['port']}"
            status, _ = self._probe(url)
            if self._owns_wda(status, state):
                self._shutdown(url)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for process in processes:
                if _alive(process):
                    with suppress(ProcessLookupError):
                        os.killpg(process["pid"], sig)
            deadline = time.monotonic() + 2
            while any(map(_alive, processes)) and time.monotonic() < deadline:
                time.sleep(0.05)
        if any(map(_alive, processes)):
            raise USBError("Some WDA processes did not stop. State retained for another attempt.")

    def stop(self) -> bool:
        with self._exclusive():
            state = self._state()
            if state is not None:
                self._cleanup(state)
            self.state_path.unlink(missing_ok=True)
            return state is not None

    def _status(self, state: dict | None, *, url: str | None = None, status: dict | None = None) -> dict:
        endpoint = url or (f"http://127.0.0.1:{state['port']}" if state else self.url)
        status, error = self._probe(endpoint) if status is None else (status, None)
        processes = {key: {**process, "alive": _alive(process)}
                     for key, process in (state or {}).get("processes", {}).items()}
        return {
            "url": endpoint, "running": bool(state and self._owns_wda(status, state)
                                             and {"forward", "runner"} <= processes.keys()
                                             and all(p["alive"] for p in processes.values())),
            "processes": processes, "wda": status or None, "error": error,
            "udid": state.get("udid") if state else None,
            "bundle_id": state.get("bundle_id") if state else None,
        }

    def status(self, *, url: str | None = None) -> dict:
        return self._status(self._state(), url=url)

    def doctor(self, *, udid: str | None = None, bundle_id: str = DEFAULT_RUNNER,
               ipa: Path | None = None, url: str | None = None, transport: str = "auto") -> dict:
        checks: dict[str, dict] = {}

        def add(name: str, ok: bool, detail: str, next_step: str = "", required: bool = True):
            checks[name] = {"ok": ok, "detail": detail, "next": None if ok else next_step, "required": required}

        try:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                probe.connect(self.usbmux_socket)
            add("usbmuxd", True, f"Socket accepting connections at {self.usbmux_socket}")
        except OSError as exc:
            add("usbmuxd", False, str(exc), "Install usbmuxd with pacman, plug in the phone, then check systemctl status usbmuxd.")
        idevice = shutil.which("idevice_id")
        add("libimobiledevice", bool(idevice), idevice or "idevice_id missing",
            "Install libimobiledevice with pacman.")
        iproxy = shutil.which("iproxy")
        add("iproxy", bool(iproxy), iproxy or "iproxy missing", "Install libusbmuxd with pacman.")
        if idevice and checks["usbmuxd"]["ok"]:
            try:
                visible = subprocess.run([idevice, "-l"], capture_output=True, text=True, timeout=5,
                                         env={**os.environ, "USBMUXD_SOCKET_ADDRESS": f"UNIX:{self.usbmux_socket}"})
                add("idevice_id", visible.returncode == 0 and bool(visible.stdout.strip()),
                    visible.stdout.strip() or visible.stderr.strip() or "No USB device listed",
                    "Unlock the iPhone, check the cable and approve Trust.", required=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                add("idevice_id", False, str(exc), "Run idevice_id -l to inspect USB visibility.", required=False)
        try:
            version = self._run("version", timeout=5)
            add("pymobiledevice3", True, version)
        except USBError as exc:
            add("pymobiledevice3", False, str(exc), "uv pip install -e '.[usb]'")

        device = visible = None
        if checks["usbmuxd"]["ok"] and checks["pymobiledevice3"]["ok"]:
            try:
                visible = self.devices()
                device = self._select(visible, udid)
                add("usb_device", True, f"{device.name or 'iPhone'} · iOS {device.version or 'unknown'} · {device.udid}")
            except USBError as exc:
                add("usb_device", False, str(exc), "Connect, unlock and approve USB Trust, then run iphone-harness devices.")
        else:
            add("usb_device", False, "Waiting for usbmuxd and pymobiledevice3.", "Resolve the host checks first.")
        problem = None if visible else usbmux_access_problem()
        if visible is not None or problem:
            add("usb_permissions", problem is None, problem or (
                f"usbmuxd lists {len(visible)} device(s)" if visible else "No Apple USB permission problem detected"),
                f"{UDEV_FIX}  (replugging the iPhone also re-triggers udev)")
        dev_ok = device is not None and device.developer_mode is True
        add("developer_mode", dev_ok, "Enabled" if dev_ok else (
            device.error if device and device.error else "Disabled or unknown"),
            "Settings > Privacy & Security > Developer Mode, restart, and confirm Turn On.")

        legacy = False
        if device:
            with suppress(USBError):
                legacy = device.release < (17, 4)
        external_required = transport == "tunneld" or (transport == "auto" and legacy)
        tunnel_step = "Run iphone-harness tunnel-command" + (" --legacy" if legacy else "") + " and execute the printed command."
        try:
            tunnels = self.tunnels()
            connected = bool(device and self._endpoint(tunnels, device.udid))
            add("tunneld", connected, "RSD tunnel available for the selected device" if connected else
                "HTTP API reachable. No local RSD entry for the selected device.", tunnel_step, external_required)
        except USBError as exc:
            add("tunneld", False, str(exc), tunnel_step, external_required)
        if device:
            try:
                supported = device.release >= (17, 0) and (transport != "userspace" or not legacy)
                add("rsd_transport", supported, f"iOS {device.version} · " + (
                    "kernel RSD via tunneld" if external_required else "in-process USB userspace RSD"),
                    "iOS 17.0–17.3 requires --transport tunneld. Use iOS 17 or later.")
            except USBError as exc:
                add("rsd_transport", False, str(exc), "Unlock the phone and run iphone-harness devices.")

        default_ipa = self.work / "WebDriverAgent.ipa"
        if ipa is None and default_ipa.is_file():
            ipa = default_ipa
        if ipa is not None:
            try:
                candidate = runner_from_ipa(ipa)
                add("wda_ipa", candidate == bundle_id, f"{ipa} contains {candidate}",
                    "Pass --bundle-id with the IPA's installed .xctrunner identifier.", required=False)
            except USBError as exc:
                add("wda_ipa", False, str(exc), "Download the signed IPA artifact from the private build-wda workflow.",
                    required=False)
        else:
            add("wda_ipa", False, "No local IPA specified or found in work/.",
                "Pass --ipa to check a downloaded WDA runner.", required=False)
        try:
            installed = bool(device and self.runner_installed(device.udid, bundle_id))
            add("wda_installed", installed, f"{bundle_id}: " + ("present" if installed else "unconfirmed"),
                "iphone-harness install-wda work/WebDriverAgent.ipa, then use the returned bundle ID.")
        except USBError as exc:
            add("wda_installed", False, str(exc), "Check USB trust and install the signed WDA IPA.")

        endpoint = url or self.url
        status, error = self._probe(endpoint)
        add("wda_http", bool(status), f"WDA ready at {endpoint}" if status else (error or "Unavailable"),
            "iphone-harness start --bundle-id <installed .xctrunner bundle ID>")
        return {"ready": all(check["ok"] or not check["required"] for check in checks.values()), "checks": checks}
