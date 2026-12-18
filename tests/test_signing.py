import os
import plistlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/wda_profile.py"
RUNNER = "com.example.wda.xctrunner"


@pytest.mark.parametrize("pattern,succeeds", [
    (f"TESTPREFIX.{RUNNER}", True), ("TESTPREFIX.com.example.*", True),
    ("TESTPREFIX.*", True), ("TESTPREFIX.com.example.wda", False),
    ("TESTPREFIX.com.example.*.xctrunner", False),
])
def test_profile_cli_validates_final_runner_id_and_outputs_entitlements(tmp_path, pattern, succeeds):
    source, entitlements, fingerprints = (tmp_path / name for name in ("profile", "entitlements", "fingerprints"))
    source.write_bytes(plistlib.dumps({
        "Platform": ["iOS"], "ProvisionedDevices": ["fixture"], "TeamIdentifier": ["TESTTEAM"],
        "ApplicationIdentifierPrefix": ["TESTPREFIX"],
        "ExpirationDate": (datetime.now(timezone.utc) + timedelta(days=3)).replace(tzinfo=None),
        "Entitlements": {
            "application-identifier": pattern, "com.apple.developer.team-identifier": "TESTTEAM",
            "get-task-allow": True, "keychain-access-groups": ["TESTPREFIX.*"],
        },
        "DeveloperCertificates": [b"fixture"],
    }))
    result = subprocess.run([sys.executable, str(SCRIPT), str(source), RUNNER, str(entitlements), str(fingerprints)],
                            capture_output=True, text=True, timeout=5, env=os.environ)
    if succeeds:
        assert result.returncode == 0, result.stderr
        assert plistlib.loads(entitlements.read_bytes()) == {
            "application-identifier": f"TESTPREFIX.{RUNNER}",
            "com.apple.developer.team-identifier": "TESTTEAM",
            "get-task-allow": True, "keychain-access-groups": [f"TESTPREFIX.{RUNNER}"],
        }
        assert fingerprints.read_text().strip() == "51CFF3C1F0BC59F6187E7040CC12A4E9B1ECA7AA"
    else:
        assert result.returncode != 0 and "profile does not allow" in result.stderr
