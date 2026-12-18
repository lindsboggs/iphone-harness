"""Policy checks, private action history, and screenshot redaction."""

import fcntl
import io
import json
import os
import re
import tempfile
import textwrap
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, ImageDraw

from .som import badge_font
from .ui import Element


class SafetyBlockedError(RuntimeError):
    """An action needs explicit approval under the active policy."""


_BUNDLE_PATTERN = (
    r"chase|bankofamerica|wellsfargo|(?:^|[.])citi(?:bank|mobile|cards|[.]|$)|capitalone|amex|venmo|cashapp|"
    r"squareup[.]cash|paypal|coinbase|robinhood|fidelity|schwab|vanguard|(?:^|[.])wise(?:bank|pay|[.]|$)|"
    r"transferwise|revolut|stripe|(?:^|[.])mint(?:personalfinance|app|[.]|$)|"
    r"authy|(?:^|[.])duo(?:mobile|security|auth|[.]|$)|authenticator|otp[.]auth|1password|onepassword|"
    r"bitwarden|lastpass|dashlane|keepass|okta|yubico|"
    r"^com[.]apple[.](?:passwords|keychain|passbook(?:uiservice)?|coreauthui)(?:[.]|$)|"
    r"^(?:apple-?pay|wallet|shoebox|passwd|passwords)$"
)
_PRIVACY_PATTERNS = {
    "Apple Pay prompt": (
        r"\b(?:apple pay|pay with face id|double[- ]click to pay|confirm with (?:the )?side button)\b"
    ),
    "passcode or verification prompt": (
        r"\b(?:enter (?:your )?(?:passcode|password)|"
        r"(?:verification|one[- ]time|two[- ]factor|security) code|touch id|face id)\b"
    ),
    "Apple purchase confirmation": (
        r"\b(?:double[- ]click to (?:purchase|subscribe)|confirm (?:in-app |your )?purchase with face id)\b"
    ),
}
_ACTION_PATTERNS = {
    "purchase or money transfer": (
        r"\b(?:confirm (?:your )?purchase|in-app purchase|place (?:your )?order|send money|"
        r"transfer (?:money|funds)|confirm (?:your )?subscription)\b|"
        r"^(?:purchase|buy|subscribe|transfer)(?:\b|$)"
    ),
    "destructive reset or deletion": (
        r"\b(?:erase all content and settings|reset network settings|delete (?:your )?account|"
        r"factory reset|remove (?:an? )?esim|erase (?:this )?iphone)\b"
    ),
}


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _compile(patterns: list[str] | tuple[str, ...]) -> tuple[re.Pattern, ...]:
    return tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)


@dataclass(frozen=True)
class SafetyPolicy:
    mode: str = "enforce"
    redact_screenshots: bool = True
    sensitive_apps: tuple[str, ...] = ()
    sensitive_text: tuple[str, ...] = ()
    path: Path | None = None

    def __post_init__(self):
        if self.mode not in {"enforce", "audit", "off"}:
            raise ValueError("Policy mode must be enforce, audit, or off")
        if not isinstance(self.redact_screenshots, bool):
            raise ValueError("redact_screenshots must be true or false")
        for key in ("sensitive_apps", "sensitive_text"):
            patterns = getattr(self, key)
            if not isinstance(patterns, (list, tuple)) or any(
                not isinstance(pattern, str) or not pattern.strip() for pattern in patterns
            ):
                raise ValueError(f"{key} must be an array of non-empty regex strings")
            object.__setattr__(self, key, tuple(patterns))
        try:
            object.__setattr__(self, "_apps", _compile((_BUNDLE_PATTERN, *self.sensitive_apps)))
            object.__setattr__(self, "_privacy", {reason: _compile((pattern,))[0]
                                                 for reason, pattern in _PRIVACY_PATTERNS.items()})
            object.__setattr__(self, "_actions", {reason: _compile((pattern,))[0]
                                                 for reason, pattern in _ACTION_PATTERNS.items()})
            object.__setattr__(self, "_text", _compile(self.sensitive_text))
        except re.error as exc:
            raise ValueError(f"Invalid safety policy regex ({exc})") from exc

    @classmethod
    def load(cls, work_dir: Path, *, path: str | Path | None = None, mode: str | None = None):
        configured = path or os.getenv("IPHONE_HARNESS_POLICY")
        candidate = Path(configured).expanduser() if configured else work_dir / "policy.json"
        settings = {}
        if configured or candidate.exists():
            candidate = candidate.resolve()
            try:
                settings = json.loads(candidate.read_text())
            except (OSError, ValueError) as exc:
                raise ValueError(f"Cannot read safety policy {candidate}: {exc}") from exc
            if not isinstance(settings, dict):
                raise ValueError("Safety policy must be a JSON object")
            unknown = settings.keys() - {"mode", "redact_screenshots", "sensitive_apps", "sensitive_text"}
            if unknown:
                raise ValueError(f"Unknown safety policy fields: {', '.join(sorted(unknown))}")
        else:
            candidate = None
        if mode is not None:
            settings["mode"] = mode
        return cls(**settings, path=candidate)

    def describe(self) -> dict:
        return {
            "mode": self.mode, "path": str(self.path) if self.path else None,
            "redact_screenshots": self.redact_screenshots and self.mode == "enforce",
            "sensitive_apps": list(self.sensitive_apps), "sensitive_text": list(self.sensitive_text),
            "built_in": {"sensitive_apps": _BUNDLE_PATTERN, "privacy_text": _PRIVACY_PATTERNS,
                         "blocked_actions": _ACTION_PATTERNS},
        }

    def app_reason(self, bundle_id: str | None) -> str | None:
        if bundle_id and any(pattern.search(bundle_id) for pattern in self._apps):
            return "sensitive app"
        return None

    def text_reason(self, text: str, *, actions: bool = False) -> str | None:
        normalized = " ".join(text.split())
        for reason, pattern in self._privacy.items():
            if pattern.search(normalized):
                return reason
        if any(pattern.search(normalized) for pattern in self._text):
            return "configured sensitive text"
        if actions:
            for reason, pattern in self._actions.items():
                if pattern.search(normalized):
                    return reason
        return None

    def screen_reason(self, nodes: tuple[Element, ...], *, actions: bool = False) -> str | None:
        for root in nodes:
            for node in root.walk():
                if node.visible is False:
                    continue
                if node.type == "SecureTextField":
                    return "secure text field"
                # Editable values can contain credentials. Look at visible prompts and control labels.
                fields = (node.label, node.name, node.value if node.type in {"StaticText", "Alert"} else None)
                for text in fields:
                    if text and (reason := self.text_reason(text, actions=actions)):
                        return reason
        return None


def private_json(path: Path, value: dict) -> tuple[int, int]:
    """Replace a cache atomically with a mode-0600 file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
            file.close()
            stat = pending.stat()
            pending.replace(path)
            return stat.st_ino, stat.st_mtime_ns
        finally:
            pending.unlink(missing_ok=True)


def record_action(
    work_dir: Path, source: str, op: str, detail: str, app: str | None,
    status: str, reason: str | None = None,
) -> None:
    event = {"ts": utc_timestamp(), "source": source, "op": op, "detail": detail, "app": app, "status": status}
    if reason:
        event["reason"] = reason
    work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = work_dir / "actions.jsonl"
    # Lock a stable inode so independent processes can append or rotate concurrently.
    fd = os.open(work_dir / ".actions.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+b") as log:
            os.fchmod(log.fileno(), 0o600)
            line = json.dumps(event, ensure_ascii=False).encode() + b"\n"
            size = log.tell()
            if size + len(line) <= 128 * 1024:
                log.write(line)
                return
            # Compact atomically so an interrupted rotation leaves the old journal readable.
            log.seek(max(0, size - 64 * 1024))
            if log.tell():
                log.readline()
            tail = log.read().splitlines(keepends=True)[-499:]
            with tempfile.NamedTemporaryFile(dir=work_dir, delete=False) as pending:
                temp = Path(pending.name)
                try:
                    pending.writelines(tail)
                    pending.write(line)
                    pending.close()
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)


def redaction_png(size: tuple[int, int], reason: str) -> bytes:
    width, height = size
    image = Image.new("RGB", size, "#e7d7bb")
    if width >= 96 and height >= 80:
        draw = ImageDraw.Draw(image)
        font = badge_font(min(40, max(11, width // 19)))
        spacing = font.getbbox("Hg")[3]
        title = "SCREEN REDACTED"
        message = textwrap.fill(f"Sensitive app/screen: {reason}", width=max(16, width // 9))
        draw.text((width / 2, height / 2 - spacing), title, font=font, fill="#392519", anchor="mm")
        draw.multiline_text((width / 2, height / 2 + spacing), message,
                            font=font, fill="#4e392a", anchor="ma", align="center")
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()
