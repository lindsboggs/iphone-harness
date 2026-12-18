# iPhone Harness

Rootless Linux-to-iOS USB automation for AI agents and developers — with zero Mac required.

`iphone-harness` drives a physical, USB-connected iPhone (iOS 17+) directly from Linux using [WebDriverAgent](https://github.com/appium/WebDriverAgent) (WDA) and [pymobiledevice3](https://github.com/doronz88/pymobiledevice3). It exposes a unified CLI, an MCP server (stdio and optional loopback Streamable HTTP), a Set-of-Mark accessibility overlay and local OCR layer, a live MJPEG web screen viewer, and built-in privacy/safety guardrails.

## Capabilities

- **WebDriverAgent driver** — W3C WebDriver and WDA HTTP client with session management, normalized accessibility trees, native iOS predicate queries, and coordinate handling in iOS points.
- **Set-of-Mark (SoM) accessibility overlays** — Extracts visible, interactive controls into numbered marks (`screenshot --annotate`, `phone_marks`) and resolves them safely via `tap --id N` / `tap_id` with staleness protection.
- **Local Tesseract OCR** — Extracts visible text and bounding boxes in iOS points (`ocr`, `phone_ocr`), with optional `--ocr` fallback on `wait-for` and `scroll-find`.
- **UI interactions, waits, and scrolls** — `tap` (points, text, or mark ID), `double-tap`, `long-press`, `swipe`, `type`, `home`, hardware `button` presses, `wait-for`, `wait-gone`, and bounded `scroll-find`.
- **Device & app controls** — Friendly app launching (built-in alias map plus live USB installed-app resolution), `terminate`, `apps`, web URLs and iOS deep links (`open-url`), `alert` inspection/accept/dismiss, `clipboard` get/set, `orientation`, and `lock`/`unlock`.
- **USB diagnostics** — Live filtered USB `syslog` capture/streaming and crash report listing/pulling (`crashes list` / `crashes pull`).
- **Live web screen viewer** — Foreground loopback-only browser UI (`iphone-harness view`, default `http://127.0.0.1:8796`) with low-latency WDA MJPEG streaming (automatic PNG polling fallback), interactive Set-of-Mark overlays, tap-command copy, live action ledger, dark/light themes, and a **Privacy preview** toggle.
- **CLI, script runner, and MCP server** — Full `iphone-harness` CLI, `iphone-harness exec` for trusted local Python scripts, `phone_exec` for ordered multi-step MCP batches (up to 20 steps serialized under a single lock), and `iphone-harness mcp` over stdio or optional loopback Streamable HTTP (`--http`, default `http://127.0.0.1:8790/mcp`).

## Architecture

```
Linux Host (rootless on iOS 17.4+)
  ├── iphone-harness CLI / MCP Server / Live Viewer (loopback-only)
  ├── WDAClient ──► iproxy (127.0.0.1:8100 HTTP, 127.0.0.1:9100 MJPEG)
  └── USBManager (pymobiledevice3 == 11.65.0 over /var/run/usbmuxd)
        ├── Auto-mounts personalized Developer Disk Image (mounter auto-mount)
        ├── iOS 17.4+: rootless --userspace CoreDeviceProxy RSD
        └── iOS 17.0–17.3: privileged tunneld transport (required)
                                │
                          USB Data Cable
                                │
iPhone (Developer Mode + USB Trust)
  └── Development-signed WebDriverAgentRunner (built via private GitHub Actions)
```

### Zero-Mac WDA Build & Signing

Building and signing WebDriverAgent for a physical iPhone normally requires a local Mac running Xcode. Instead, `.github/workflows/build-wda.yml` builds `appium/WebDriverAgent` (pinned to `v16.15.3`) on an ephemeral `macos-26` GitHub Actions runner, verifies the provisioning profile and entitlements via `.github/scripts/wda_profile.py`, signs the runner in a temporary keychain, and uploads a short-lived `signed-webdriveragent` IPA artifact (3-day retention).

> **Private repository requirement:** `.github/workflows/build-wda.yml` (`if: github.event.repository.private`) refuses to run on public repositories, and the GitHub steps of `iphone-harness setup` (`github` and `download`) verify that the configured repository is private before uploading secrets or dispatching/downloading builds (local steps `host`, `csr`, `validate`, and `p12` run locally). Because GitHub does not allow private forks of a public repository, create a **private** copy/mirror (e.g., via GitHub import or a bare mirror push) and run `iphone-harness setup` from that private clone so Apple signing certificates, passwords, and provisioning profiles are never exposed on a public repo.

### Linux USB Transport

- **iOS 17.4+ (default):** Uses `pymobiledevice3` `--userspace` CoreDeviceProxy RSD over `usbmuxd` — completely rootless, no persistent privileged tunnel daemon required.
- **iOS 17.0–17.3:** Falls back to `pymobiledevice3 remote tunneld`; run `iphone-harness tunnel-command --legacy` to print the exact loopback-only `tunneld` command and start with `--transport tunneld`.
- **Developer Disk Image & forwarding:** `iphone-harness start` auto-mounts the personalized Developer Disk Image (`mounter auto-mount`), launches the installed `.xctrunner`, and starts loopback `iproxy` tunnels for WDA HTTP (`127.0.0.1:8100`) and WDA MJPEG (`127.0.0.1:9100`).

## Privacy & Safety Guardrails

- **Enforcing policy by default:** `SafetyPolicy` runs in `enforce` mode (configurable via `work/policy.json`, `--policy`, or `--policy-mode enforce|audit|off`).
- **Automatic redaction & blocking:** Built-in detectors recognize banking, wallet, payment, and password-manager bundle IDs, `SecureTextField` inputs, passcode/2FA/Face ID prompts, Apple Pay sheets, purchase/transfer confirmations, and destructive reset/deletion actions. Matching screenshots are redacted before reaching callers, and sensitive actions raise `SafetyBlockedError` unless explicitly confirmed (`--allow-sensitive` in CLI or `confirm=true` in MCP).
- **Local action ledger:** Operations and policy decisions are appended locally to `work/actions.jsonl` and surfaced in the viewer.
- **Loopback-only surfaces:** The web viewer (`127.0.0.1:8796`) and HTTP MCP server (`127.0.0.1:8790`) bind strictly to loopback addresses and validate request `Host` headers against DNS rebinding; `iproxy` binds its WDA/MJPEG TCP forwards strictly to `127.0.0.1`.
- **Isolated local state:** Keys, CSRs, `.p12` archives, provisioning profiles, `pymobiledevice3` pairing data (`work/pmd-data`), process state, screenshots, and logs are stored under gitignored `work/` with owner-only permissions (`0700` / `0600`).

## Quickstart

### 1. Prerequisites

- **Linux host** with Python 3.11+, `usbmuxd`, `libimobiledevice` (`idevice_id`), `libusbmuxd` (`iproxy`), `openssl`, and GitHub CLI (`gh`). Optional: `tesseract` (with English language data) for local OCR. (The USB stack works on Linux distributions providing these packages; built-in `setup`/`doctor` package install hints target Arch Linux `pacman`.)
- **iPhone** running iOS 17+, connected with a USB data cable, unlocked with USB Trust approved and **Developer Mode** enabled.
- **Paid Apple Developer Program membership** (for signing certificates, identifiers, and provisioning profiles on `developer.apple.com`) and a **private GitHub repository** mirror/copy of this repo for building the signed WDA runner.

### 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[usb,mcp]'
# or with uv:
# uv venv && uv pip install -e '.[usb,mcp]'
```

### 3. Build & Install WebDriverAgent (Private Repo)

From a clone whose `origin` points to your **private** GitHub repository:

```bash
# Guided zero-Mac signing setup: host check, CSR generation, Apple Developer
# portal validation, PKCS#12 export, GitHub Actions secret upload, workflow
# dispatch, and signed IPA download.
iphone-harness setup --bundle-id com.example.wda

# Install the downloaded signed WDA runner IPA over USB
iphone-harness install-wda work/WebDriverAgent.ipa
```

### 4. Verify & Start

```bash
# Check USB, usbmuxd permissions, Developer Mode, RSD, WDA installation, and HTTP
iphone-harness doctor --bundle-id com.example.wda.xctrunner

# Mount DDI, launch WDA, and forward HTTP (8100) + MJPEG (9100) to loopback
iphone-harness start --bundle-id com.example.wda.xctrunner
```

Set `IPHONE_HARNESS_RUNNER_BUNDLE_ID=com.example.wda.xctrunner` in your environment to avoid passing `--bundle-id` on every command.

### 5. Common CLI Commands

```bash
# Device summary (name, iOS version, screen geometry, battery, foreground app)
iphone-harness info

# Annotated Set-of-Mark screenshot and mark-based tap
iphone-harness screenshot --annotate
iphone-harness tap --id 3

# Launch apps by friendly name or bundle ID
iphone-harness launch Settings
iphone-harness find "Wi-Fi" --exact
iphone-harness tap --text "Wi-Fi" --exact

# Waits, bounded scrolling, and local OCR
iphone-harness wait-for "Bluetooth" --wait 10
iphone-harness scroll-find "About" --direction down --max-scrolls 6
iphone-harness ocr

# Deep links, alerts, clipboard, and USB diagnostics
iphone-harness open-url "https://example.com"
iphone-harness alert get
iphone-harness syslog --match SpringBoard --max-lines 50
iphone-harness crashes list

# Stop managed WDA runner and forwarders
iphone-harness stop
```

### 6. Live Screen Viewer

```bash
iphone-harness view --open
```

Serves the live viewer on `http://127.0.0.1:8796` (override with `--viewer-port`).

### 7. MCP Integration

Run over **stdio** (default for most MCP clients):

```bash
iphone-harness mcp
```

Or run a shared loopback **Streamable HTTP** server (`http://127.0.0.1:8790/mcp`):

```bash
iphone-harness mcp --http
```

Example MCP client configuration (see [integrations/mcp/hermes-config.yaml](integrations/mcp/hermes-config.yaml)):

```yaml
mcp_servers:
  iphone_harness:
    command: /path/to/iphone-harness/.venv/bin/iphone-harness
    args: [mcp]
```

Exposed MCP tools: `phone_info`, `phone_screenshot`, `phone_ui`, `phone_find`, `phone_marks`, `phone_wait`, `phone_scroll_find`, `phone_ocr`, `phone_open_url`, `phone_alert`, `phone_clipboard`, `phone_policy`, and `phone_exec`.

## Development & Tests

Install the test extra (`pip install -e '.[usb,mcp,test]'`) and run the offline test suite and linter:

```bash
./bin/check
```

You can cap pytest worker concurrency with `PYTEST_WORKERS=4 ./bin/check`.

## License

Released under the [MIT License](LICENSE).
