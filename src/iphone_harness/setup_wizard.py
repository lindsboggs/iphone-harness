"""Guided Linux setup for development-signing WebDriverAgent."""

import base64
import getpass
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .usb import UDEV_FIX, USBError, default_work_dir, runner_from_ipa, usbmux_access_problem

STEPS = ("host", "csr", "validate", "p12", "github", "download")
DEFAULT_WDA_REF = "v16.15.3"
INSTALL_COMMAND = "sudo pacman -S --needed usbmuxd libimobiledevice libusbmuxd openssl"
PORTAL = {
    "Certificates": ("certificates", "+ → Apple Development → Continue → Choose File → Continue → Download"),
    "Identifiers": ("identifiers", "+ → App IDs → App → Explicit → Continue → Register"),
    "Devices": ("devices", "+ → iOS → Name and UDID → Continue → Register"),
    "Profiles": ("profiles", "+ → iOS App Development → App ID → Certificate → Device → Generate → Download"),
}
SECRETS = (
    "APPLE_DEVELOPMENT_P12_BASE64",
    "APPLE_DEVELOPMENT_P12_PASSWORD",
    "APPLE_DEVELOPMENT_PROFILE_BASE64",
)
WORKFLOW = "build-wda.yml"
ARTIFACT = "signed-webdriveragent"
PASSWORD_ENV = "IPHONE_HARNESS_OPENSSL_PASSWORD"
KEY = "wda-dev.key"
CSR = "wda-dev.csr"
CERTIFICATE = "apple-development.cer"
PROFILE = "wda-dev.mobileprovision"
P12 = "wda-dev.p12"
IPA = "WebDriverAgent.ipa"
BUNDLE_FILE = "runner-bundle-id.txt"


class SetupError(RuntimeError):
    """A setup step cannot complete with the available inputs."""


def _command(*args, data=None, env=None, timeout=30):
    # Keep subprocess stderr and stdin out of diagnostics, particularly during secret upload.
    try:
        result = subprocess.run(
            args, input=data, stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True, env=env, timeout=timeout, check=False, umask=0o077,
        )
    except FileNotFoundError:
        raise SetupError(f"{args[0]} is required.") from None
    except subprocess.TimeoutExpired:
        raise SetupError(f"{args[0]} timed out after {timeout} seconds.") from None
    if result.returncode:
        raise SetupError(f"{args[0]} {args[1]} failed (exit {result.returncode}).")
    return result.stdout


def _gh(*args, **kwargs):
    return _command("gh", *args, env={**os.environ, "GH_PROMPT_DISABLED": "1"}, **kwargs)


def _gh_json(*args):
    try:
        return json.loads(_gh(*args))
    except (ValueError, UnicodeError):
        raise SetupError(f"gh {args[0]} returned invalid JSON.") from None


def _check(ok, detail):
    return {"ok": bool(ok), "detail": detail}


def _checks(checks, **extra):
    return {"ok": all(check["ok"] for check in checks.values()), "checks": checks, **extra}


def check_host(udid=None):
    tools = {name: shutil.which(name) for name in ("usbmuxd", "idevice_id", "iproxy", "openssl", "gh")}
    socket_path = Path(os.getenv("IPHONE_HARNESS_USBMUX_SOCKET", "/var/run/usbmuxd"))
    checks = {
        name: _check(path, path or f"{name} is missing.") for name, path in tools.items()
    }
    socket_found = socket_path.is_socket()
    checks["usbmuxd_socket"] = _check(
        socket_found, f"usbmuxd socket at {socket_path}." if socket_found else
        f"No usbmuxd socket at {socket_path}. Connect the phone and check systemctl status usbmuxd.",
    )
    if not tools["gh"]:
        checks["gh"]["detail"] = "Install Arch's github-cli package to use gh."
    devices = []
    listed = False
    try:
        output = _command("idevice_id", "-l", env={
            **os.environ, "USBMUXD_SOCKET_ADDRESS": f"UNIX:{socket_path}",
        })
        devices = output.decode().splitlines()
        listed = True
        visible = bool(devices) if not udid else any(item.casefold() == udid.casefold() for item in devices)
        checks["usb_device"] = _check(
            visible, f"{len(devices)} USB device(s) visible." if visible else
            "Connect and unlock the expected iPhone and approve USB Trust.",
        )
    except SetupError as exc:
        checks["usb_device"] = _check(False, str(exc))
    problem = None if devices else usbmux_access_problem()
    if (socket_found and listed) or problem:
        checks["usb_permissions"] = _check(not problem, f"{problem}. Run: {UDEV_FIX} (or replug the iPhone)."
                                           if problem else "No Apple USB permission problem detected.")
    try:
        _gh("auth", "status")
        checks["github_auth"] = _check(True, "GitHub CLI authentication is ready.")
    except SetupError:
        checks["github_auth"] = _check(False, "Authenticate with gh auth login.")
    return _checks(
        checks, devices=devices,
        install_command=INSTALL_COMMAND if not all(tools.values()) else None,
    )


def _prepare_work(work: Path):
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    work.chmod(0o700)


def generate_csr(work: Path, *, force=False):
    _prepare_work(work)
    key, csr = work / KEY, work / CSR
    if not force and key.is_file():
        key.chmod(0o600)
        if csr.is_file():
            return {"ok": True, "detail": f"Using existing key and CSR at {csr}."}
    elif not force and csr.exists():
        raise SetupError(f"{csr} exists without its private key. Use --force to generate a new pair.")

    with TemporaryDirectory(prefix=".csr-", dir=work) as temporary:
        staging = Path(temporary)
        replace_key = force or not key.is_file()
        if replace_key:
            _command("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                     "-out", staging / KEY)
            (staging / KEY).chmod(0o600)
        _command("openssl", "req", "-new", "-key", staging / KEY if replace_key else key,
                 "-out", staging / CSR, "-subj", "/CN=iPhone Harness Development")
        if replace_key:
            (staging / KEY).replace(key)
        (staging / CSR).replace(csr)
    return {"ok": True, "detail": f"Created {csr}."}


def _certificate(path: Path):
    # OpenSSL detects PEM and DER input.
    return _command("openssl", "x509", "-in", path, "-outform", "DER")


def _profile(path: Path):
    decoded = _command("openssl", "smime", "-verify", "-binary", "-inform", "DER", "-noverify", "-in", path)
    try:
        profile = plistlib.loads(decoded)
    except (ValueError, plistlib.InvalidFileException):
        raise SetupError("The CMS profile does not contain a valid plist.") from None
    if not isinstance(profile, dict):
        raise SetupError("The CMS profile does not contain a plist dictionary.")
    return profile


def _runner_id(bundle_id):
    if (not bundle_id or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", bundle_id)
            or bundle_id.endswith(".xctrunner")):
        raise SetupError("Supply a reverse-DNS --bundle-id without the .xctrunner suffix.")
    return f"{bundle_id}.xctrunner"


def validate_signing(work: Path, bundle_id: str | None, udid: str | None = None):
    """Return independent checks of the certificate, key, CMS profile and authorization."""
    runner = _runner_id(bundle_id)
    checks = {}
    cert = None
    profile = None
    try:
        cert = _certificate(work / CERTIFICATE)
        checks["certificate"] = _check(True, "Development certificate decoded.")
        cert_key = _command("openssl", "x509", "-inform", "DER", "-pubkey", "-noout", data=cert)
        private_key = _command("openssl", "pkey", "-in", work / KEY, "-pubout", "-passin", "pass:")
        checks["key_match"] = _check(cert_key == private_key, "Certificate and private key match." if
                                     cert_key == private_key else "Certificate does not match the private key.")
    except SetupError as exc:
        checks["key_match" if cert else "certificate"] = _check(False, str(exc))

    try:
        profile = _profile(work / PROFILE)
        checks["profile"] = _check(True, "CMS signature and profile plist decoded.")
    except SetupError as exc:
        checks["profile"] = _check(False, str(exc))

    if profile is not None:
        embedded = profile.get("DeveloperCertificates")
        included = cert is not None and isinstance(embedded, list) and cert in embedded
        checks["profile_certificate"] = _check(
            included, "Certificate is included in DeveloperCertificates." if included else
            "DeveloperCertificates does not include the development certificate."
        )
        expires = profile.get("ExpirationDate")
        if isinstance(expires, datetime):
            expires = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
        unexpired = isinstance(expires, datetime) and expires > datetime.now(timezone.utc)
        checks["profile_expiration"] = _check(
            unexpired, f"Profile expires at {expires.isoformat()}." if unexpired else
            "Profile is expired or has no valid ExpirationDate.",
        )
        entitlements = profile.get("Entitlements")
        pattern = entitlements.get("application-identifier") if isinstance(entitlements, dict) else None
        prefix, _, allowed = pattern.partition(".") if isinstance(pattern, str) else ("", "", "")
        covered = bool(prefix) and (allowed == runner or
                                   (pattern.endswith(".*") and runner.startswith(allowed[:-1])))
        checks["profile_bundle_id"] = _check(
            covered, f"Profile {'covers' if covered else 'does not cover'} {runner}."
        )
        if udid:
            devices = profile.get("ProvisionedDevices")
            authorized = isinstance(devices, list) and any(
                isinstance(item, str) and item.casefold() == udid.casefold() for item in devices
            )
            checks["profile_udid"] = _check(
                authorized, "The requested device is authorized." if authorized else
                "ProvisionedDevices does not include the requested UDID.",
            )
    return _checks(checks, runner_bundle_id=runner)


def _password(env_name, interactive):
    if env_name:
        password = os.environ.get(env_name)
    elif interactive:
        password = getpass.getpass("PKCS#12 export password: ")
    else:
        raise SetupError("Set a password environment variable and pass its name with --p12-password-env.")
    if not password or any(char in password for char in ("\r", "\n", "\0")):
        raise SetupError("The PKCS#12 password must be nonempty and contain no newline or NUL.")
    return password


def _verify_p12(path, password, certificate):
    pem = _command("openssl", "pkcs12", "-in", path, "-passin", f"env:{PASSWORD_ENV}",
                   "-clcerts", "-nokeys", env={**os.environ, PASSWORD_ENV: password})
    der = _command("openssl", "x509", "-outform", "DER", data=pem)
    if der != certificate:
        raise SetupError("The PKCS#12 contains a different certificate. Run --step p12 --force.")


def export_p12(work: Path, password: str, *, force=False, check_only=False):
    target = work / P12
    der = _certificate(work / CERTIFICATE)
    if check_only or (target.is_file() and not force):
        _verify_p12(target, password, der)
        if not check_only:
            target.chmod(0o600)
        return {"ok": True, "detail": f"Verified existing {target}."}

    _prepare_work(work)
    with TemporaryDirectory(prefix=".p12-", dir=work) as temporary:
        staged = Path(temporary) / P12
        pem = _command("openssl", "x509", "-inform", "DER", "-outform", "PEM", data=der)
        _command("openssl", "pkcs12", "-export", "-inkey", work / KEY, "-passin", "pass:",
                 "-certpbe", "PBE-SHA1-3DES", "-keypbe", "PBE-SHA1-3DES", "-macalg", "sha1",
                 "-passout", f"env:{PASSWORD_ENV}", "-out", staged,
                 data=pem, env={**os.environ, PASSWORD_ENV: password})
        staged.chmod(0o600)
        _verify_p12(staged, password, der)
        staged.replace(target)
    return {"ok": True, "detail": f"Exported and verified {target}."}


def _private_repo():
    # Pin subsequent commands to the GitHub remote, even when GH_REPO is set.
    remotes = _command("git", "remote").decode().splitlines()
    if "origin" not in remotes and len(remotes) != 1:
        raise SetupError("Configure origin as the private GitHub repository before continuing.")
    remote = "origin" if "origin" in remotes else remotes[0]
    url = _command("git", "remote", "get-url", remote).decode().strip()
    if "://" in url:
        parsed = urlsplit(url)
        host, path = parsed.hostname, parsed.path
    else:
        match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):(/?[^:]+)", url)
        host, path = match.groups() if match else (None, "")
    # The project uses GitHub.com Actions. Avoid resolving an SSH alias or sending signing
    # materials to an arbitrary host from an unrecognized remote.
    name = path.strip("/").removesuffix(".git")
    if host != "github.com" or not re.fullmatch(r"[\w.-]+/[\w.-]+", name, flags=re.ASCII):
        raise SetupError("Use a canonical github.com HTTPS or SSH remote for the private repository.")
    repo = _gh_json("repo", "view", f"github.com/{name}", "--json", "isPrivate,nameWithOwner,defaultBranchRef")
    if not isinstance(repo, dict) or repo.get("isPrivate") is not True:
        raise SetupError("GitHub did not confirm that this repository is private. Signing operations are refused.")
    actual = repo.get("nameWithOwner")
    default = repo.get("defaultBranchRef")
    branch = default.get("name") if isinstance(default, dict) else None
    if not isinstance(actual, str) or actual.casefold() != name.casefold() or not branch:
        raise SetupError("GitHub did not confirm the configured repository and its default branch.")
    return f"github.com/{actual}", branch


def _missing_secrets(repo):
    existing = _gh_json("secret", "list", "--repo", repo, "--json", "name")
    if not isinstance(existing, list) or any(not isinstance(item, dict) for item in existing):
        raise SetupError("GitHub returned an invalid Actions secret list.")
    return [name for name in SECRETS if name not in {item.get("name") for item in existing}]


def _upload(repo, work, password):
    _verify_p12(work / P12, password, _certificate(work / CERTIFICATE))
    payloads = (
        base64.b64encode((work / P12).read_bytes()),
        password.encode(),
        base64.b64encode((work / PROFILE).read_bytes()),
    )
    for name, payload in zip(SECRETS, payloads, strict=True):
        try:
            _gh("secret", "set", name, "--repo", repo, data=payload)
        except SetupError as exc:
            raise SetupError(f"Could not upload {name}. Earlier secrets may have been set. {exc}") from None


def _artifact_bundle(directory, expected):
    try:
        recorded = (directory / BUNDLE_FILE).read_text().strip()
        actual = runner_from_ipa(directory / IPA)
    except (OSError, UnicodeError, USBError):
        raise SetupError(f"Expected a valid {IPA} and {BUNDLE_FILE} in the signed artifact.") from None
    if actual != recorded or (expected and expected != actual):
        raise SetupError("Artifact bundle ID does not match the signed IPA or requested runner.")
    return actual


def _download(work, repo, branch, bundle_id, wda_ref, *, dispatch=False, progress):
    expected = _runner_id(bundle_id) if bundle_id else None
    if dispatch:
        expected = _runner_id(bundle_id)
        missing = _missing_secrets(repo)
        if missing:
            raise SetupError(f"Set the required Actions secrets before dispatch: {', '.join(missing)}.")
        output = _gh("workflow", "run", WORKFLOW, "--repo", repo, "--ref", branch,
                     "-f", f"bundle_id={bundle_id}", "-f", f"wda_ref={wda_ref}").decode()
        match = re.search(r"https://github\.com/[^/\s]+/[^/\s]+/actions/runs/(\d+)", output)
        if not match:
            raise SetupError("GitHub did not return a run ID. Check Actions, then resume with --step download.")
        run_id = match[1]
        progress(f"Waiting for GitHub Actions run {run_id}.")
        try:
            _gh("run", "watch", run_id, "--repo", repo, "--exit-status", timeout=1800)
        except SetupError as exc:
            raise SetupError(f"GitHub Actions run {run_id} did not finish successfully. {exc}") from None
    else:
        runs = _gh_json("run", "list", "--repo", repo, "--workflow", WORKFLOW,
                        "--branch", branch, "--event", "workflow_dispatch", "--limit", "1",
                        "--json", "databaseId,status,conclusion")
        if not isinstance(runs, list) or not runs or not isinstance(runs[0], dict):
            raise SetupError("No WDA build was found on the default branch.")
        latest = runs[0]
        run_id = latest.get("databaseId")
        if not isinstance(run_id, int):
            raise SetupError("GitHub did not return a valid run ID.")
        if latest.get("status") != "completed" or latest.get("conclusion") != "success":
            raise SetupError(f"GitHub Actions run {run_id} has not completed successfully. Check Actions.")

    _prepare_work(work)
    with TemporaryDirectory(prefix=".download-", dir=work) as temporary:
        staging = Path(temporary)
        _gh("run", "download", str(run_id), "--repo", repo, "--name", ARTIFACT, "--dir", temporary)
        actual = _artifact_bundle(staging, expected)
        for name in (IPA, BUNDLE_FILE):
            (staging / name).chmod(0o600)
            (staging / name).replace(work / name)
    return {"ok": True, "run_id": int(run_id), "runner_bundle_id": actual,
            "detail": f"Downloaded and verified {work / IPA}."}


def _portal_instructions(work, bundle_id):
    return {
        label: {"url": f"https://developer.apple.com/account/resources/{resource}/list", "click_path": guide}
        for label, (resource, guide) in PORTAL.items()
    } | {
        "files": {"csr": str(work / CSR), "certificate": str(work / CERTIFICATE), "profile": str(work / PROFILE)},
        "register": f"{bundle_id}.xctrunner" if bundle_id else "<bundle_id>.xctrunner",
    }


def _print_step(name, result):
    print(f"{'OK' if result['ok'] else 'FAIL'}  {name}")
    if "detail" in result:
        print(f"  {result['detail']}")
    for key, check in result.get("checks", {}).items():
        print(f"  {'OK' if check['ok'] else 'FAIL'}  {key}  {check['detail']}")
    for device in result.get("devices", ()):
        print(f"  USB device {device}")
    if result.get("install_command"):
        print(f"  {result['install_command']}")
    if result.get("missing_secrets"):
        print(f"  Missing Actions secrets: {', '.join(result['missing_secrets'])}")


def run_setup(*, check_only=False, step="all", bundle_id=None, udid=None, work_dir=None,
              p12_password_env=None, force=False, non_interactive=False, json_output=False,
              dispatch_workflow=False, wda_ref=DEFAULT_WDA_REF, upload_secrets=False) -> int:
    """Run setup, emitting diagnostics and returning a CLI exit status.

    JSON implies non-interactive mode. Only explicit opt-in uploads secrets
    or dispatches a GitHub Actions build. Check-only overrides both opt-ins.
    """
    if step not in ("all", *STEPS):
        raise ValueError(f"Unknown setup step: {step}")
    work = Path(work_dir or os.getenv("IPHONE_HARNESS_WORK_DIR") or default_work_dir()).expanduser().resolve()
    selected = STEPS if step == "all" else (step,)
    interactive = not (non_interactive or json_output or check_only) and sys.stdin.isatty()
    results = {}
    udid = udid or os.getenv("IPHONE_HARNESS_UDID")
    password = None

    def get_password():
        nonlocal password
        if password is None:
            password = _password(p12_password_env, interactive)
        return password

    def progress(message):
        if not json_output:
            print(message, flush=True)

    for name in selected:
        try:
            if name == "host":
                result = check_host(udid)
                devices = result["devices"]
                if not udid and len(devices) == 1:
                    udid = devices[0]
                if not udid and len(devices) > 1 and interactive and step == "all" and result["ok"]:
                    for number, device in enumerate(devices, 1):
                        print(f"  {number}  {device}")
                    choice = input("Select the iPhone by number: ").strip()
                    if not choice.isascii() or not choice.isdecimal() or not 1 <= int(choice) <= len(devices):
                        raise SetupError("Select a listed iPhone or pass --udid.")
                    udid = devices[int(choice) - 1]
            elif name == "csr":
                result = (
                    _checks({file: _check((work / file).is_file(), str(work / file)) for file in (KEY, CSR)})
                    if check_only else generate_csr(work, force=force)
                )
            elif name == "validate":
                if not bundle_id and interactive:
                    bundle_id = input("Base WDA bundle ID (without .xctrunner): ").strip()
                guide = _portal_instructions(work, bundle_id)
                if not json_output:
                    for item in PORTAL:
                        print(f"{item}  {guide[item]['url']}  {guide[item]['click_path']}")
                    print(f"Upload {work / CSR}. Register {guide['register']}.")
                    print(f"Save {work / CERTIFICATE} and {work / PROFILE}.")
                if interactive and not all((work / file).is_file() for file in (CERTIFICATE, PROFILE)):
                    input("Press Enter when the Apple downloads are in the work directory: ")
                try:
                    result = validate_signing(work, bundle_id, udid)
                except SetupError as exc:
                    result = {"ok": False, "detail": str(exc)}
                result["portal"] = guide
            elif name == "p12":
                result = export_p12(work, get_password(), force=force, check_only=check_only)
            elif name == "github":
                repo, branch = _private_repo()
                missing = _missing_secrets(repo)
                upload = not check_only and (upload_secrets or (interactive and input(
                    f"Set or replace all three local signing secrets in {repo}? [y/N] "
                ).strip().lower() == "y"))
                if upload:
                    if not bundle_id and interactive:
                        bundle_id = input("Base WDA bundle ID (without .xctrunner): ").strip()
                    validation = validate_signing(work, bundle_id, udid)
                    if not validation["ok"]:
                        raise SetupError("Signing validation failed. Run --step validate for details.")
                    _upload(repo, work, get_password())
                    missing = _missing_secrets(repo)
                result = {"ok": not missing, "repo": repo, "default_branch": branch, "uploaded": upload,
                          "missing_secrets": missing, "detail": f"Private repository verified: {repo}."}
            elif check_only:
                expected = _runner_id(bundle_id) if bundle_id else None
                result = {"ok": True, "runner_bundle_id": _artifact_bundle(work, expected),
                          "detail": "Local artifact verified."}
            else:
                dispatch = dispatch_workflow
                if interactive and not dispatch and step == "all":
                    dispatch = input(
                        "Dispatch the macOS GitHub Actions build now? It may incur charges. [y/N] "
                    ).strip().lower() == "y"
                    if not dispatch:
                        result = {"ok": True, "detail": "Build skipped. Use --step download when a run is ready."}
                        results[name] = result
                        _print_step(name, result)
                        continue
                repo, branch = _private_repo()
                result = _download(work, repo, branch, bundle_id, wda_ref, dispatch=dispatch,
                                   progress=progress)
        except (SetupError, OSError, EOFError) as exc:
            result = {"ok": False, "detail": str(exc) or "Input ended before this step finished."}

        results[name] = result
        if not json_output:
            _print_step(name, result)
        if not result["ok"] and not check_only:
            break

    ok = all(result["ok"] for result in results.values())
    if json_output:
        print(json.dumps({"ok": ok, "steps": results}, indent=2))
    return 0 if ok else 1
