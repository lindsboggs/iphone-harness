import re
import tomllib
from pathlib import Path

from iphone_harness.cli import _parser
from iphone_harness.setup_wizard import DEFAULT_WDA_REF

ROOT = Path(__file__).resolve().parents[1]
SEMVER = r"\d+\.\d+\.\d+"


def test_wda_ref_matches_workflow_and_cli():
    workflow = (ROOT / ".github" / "workflows" / "build-wda.yml").read_text()
    pin = re.search(r"\bwda_ref:\n(?:[ \t]+\w+:.*\n)*?[ \t]+default:[ \t]*(\S+)", workflow).group(1)
    assert re.fullmatch(rf"v{SEMVER}", pin), f"unexpected build-wda.yml wda_ref {pin!r}"
    assert DEFAULT_WDA_REF == pin
    assert _parser().parse_args(["setup", "--bundle-id", "com.example.wda"]).wda_ref == pin


def test_pymobiledevice3_pin_is_exact_semver():
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    [pin] = [spec.split("==", 1)[1] for spec in extras["usb"] if spec.startswith("pymobiledevice3==")]
    assert re.fullmatch(SEMVER, pin), f"unexpected pymobiledevice3 pin {pin!r}"
