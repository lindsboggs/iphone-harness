"""Validate an iOS Development profile and prepare runner signing inputs."""

import argparse
import hashlib
import plistlib
import re
from datetime import datetime, timezone
from pathlib import Path


def signing_inputs(profile: dict, runner_id: str, now: datetime) -> tuple[dict, list[str]]:
    expiration = profile["ExpirationDate"]
    if expiration.tzinfo is None:
        expiration = expiration.replace(tzinfo=timezone.utc)
    if expiration <= now:
        raise ValueError("Provisioning profile has expired")
    allowed = profile["Entitlements"]
    if not profile.get("ProvisionedDevices") or allowed.get("get-task-allow") is not True:
        raise ValueError("Use an iOS App Development profile with at least one registered device")
    if "iOS" not in profile.get("Platform", []):
        raise ValueError("Provisioning profile does not cover iOS")
    team = allowed["com.apple.developer.team-identifier"]
    if team not in profile["TeamIdentifier"]:
        raise ValueError("Inconsistent team in provisioning profile")
    pattern = allowed["application-identifier"]
    prefix, sep, _ = pattern.partition(".")
    if not sep or prefix not in profile["ApplicationIdentifierPrefix"]:
        raise ValueError("Invalid application identifier prefix in provisioning profile")
    app_id = f"{prefix}.{runner_id}"
    if pattern != app_id and not (pattern.endswith(".*") and app_id.startswith(pattern[:-1])):
        raise ValueError(f"Provisioning profile does not allow {runner_id}")

    entitlements = {
        "application-identifier": app_id,
        "com.apple.developer.team-identifier": team,
        "get-task-allow": True,
    }
    groups = allowed.get("keychain-access-groups", [])
    if app_id in groups or any(group.endswith(".*") and app_id.startswith(group[:-1]) for group in groups):
        entitlements["keychain-access-groups"] = [app_id]
    fingerprints = [hashlib.sha1(cert, usedforsecurity=False).hexdigest().upper()
                    for cert in profile["DeveloperCertificates"]]
    if not fingerprints:
        raise ValueError("Provisioning profile contains no development certificate")
    return entitlements, fingerprints


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", type=Path)
    parser.add_argument("runner_id")
    parser.add_argument("entitlements", type=Path)
    parser.add_argument("identities", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+xctrunner", args.runner_id):
        parser.error("Runner ID must be a reverse-DNS identifier ending in .xctrunner")
    with args.profile.open("rb") as source:
        profile = plistlib.load(source)
    try:
        entitlements, fingerprints = signing_inputs(profile, args.runner_id, datetime.now(timezone.utc))
    except (KeyError, ValueError) as exc:
        parser.error(str(exc))
    with args.entitlements.open("wb") as output:
        plistlib.dump(entitlements, output)
    args.identities.write_text("\n".join(fingerprints) + "\n")


if __name__ == "__main__":
    main()
