---
name: iphone-harness
description: Inspect and operate an authorized USB-connected iPhone through local WebDriverAgent and iPhone Harness MCP tools.
---

# iPhone Harness

Use this skill for a task the user authorized on their USB-connected iPhone. The phone needs USB Trust, Developer Mode, a development-signed WebDriverAgent runner, and a running local forwarder. The host needs the `iphone-harness` MCP stdio server from the repo's virtual environment. Start with `phone_info` and check the active app, lock state, screen size, and scale.

## Safety

- Use the default enforcing policy. Treat a blocked or redacted result as a stop signal. Tell the user the operation and the reason. Leave any approval or manual action to them.
- Leave passcodes, credentials, one-time codes, biometrics, Apple Pay, banking, transfers, purchases, destructive resets, SIM changes, and security prompts to the user. Keep screenshots and the action ledger local. Ask before sending messages, going live, or changing account settings.
- Use only the owner's paired device and authorized apps. Open an app by exact installed name or confirmed bundle ID. Read the active app again after transitions.
- Prefer one short, reversible action followed by a fresh observation. Use the CLI's trusted Python entry point for operator scripts only.

## Inspect, act, wait

1. Get a fresh Set-of-Mark snapshot with `phone_marks` or the local viewer. Use a visible numbered control and `phone_exec` with `{"steps":[{"op":"tap_id","args":[N]}]}`. The equivalent CLI command is `iphone-harness tap --id N`. IDs are scoped to the current screen. Refresh after navigation, alerts, orientation changes, and scrolling.
2. With MCP, use `phone_ui` or `phone_find` to resolve the same control by text and iOS point coordinates. Taps and swipes use points. For a screenshot pixel, divide each coordinate by the screen scale from `phone_info`.
3. Use `phone_wait` for a specific expected label or its disappearance. Use `phone_scroll_find` with a direction and `max_scrolls` when searching beyond the viewport. Inspect the result and refresh the marks before tapping.

## MCP tools

| Tool | Use |
| --- | --- |
| `phone_info` | Device name, iOS version, battery, lock state, active app, and screen geometry |
| `phone_screenshot` | PNG of the current screen, with policy redaction when applicable |
| `phone_ui` | Accessibility hierarchy with point coordinates |
| `phone_find` | Find visible elements by text or native predicate |
| `phone_marks` | Refresh numbered controls for `tap_id` |
| `phone_wait` | Wait for visible text to appear or disappear |
| `phone_scroll_find` | Search for visible text with bounded scrolling |
| `phone_policy` | Read the active safety policy and screenshot redaction setting |
| `phone_ocr` | Read visible text in iOS points using local Tesseract |
| `phone_open_url` | Open an authorized web URL or iOS deep link |
| `phone_alert` | Read an alert and its buttons. Accept or dismiss an authorized prompt |
| `phone_clipboard` | Read or set clipboard text with authorization |
| `phone_exec` | Run a short ordered batch, such as `tap_text`, `tap`, `swipe`, `current_app`, `open_app`, `launch_app`, `app_state`, or `terminate_app` |

Example inspection of Moblin by installed display name:

```json
{"steps":[{"op":"open_app","args":["Moblin"]},{"op":"current_app"}]}
```

Follow with `phone_ui`. Confirm the foreground app and inspect the requested scene or settings. For a Settings smoke test, send `phone_exec` the step `{"op":"launch_app","args":["com.apple.Preferences"]}`, then use `phone_find` with `{"text":"Wi-Fi","exact":true}`. After a requested Wi-Fi detail check, `{"op":"tap_text","args":["Wi-Fi"],"kwargs":{"exact":true}}` opens the matching row.

## Troubleshooting

- **No MCP tools or wrong device** — check the local provider's MCP registration and WDA port, and start a fresh session. If multiple devices are attached, select the intended UDID when starting the runner.
- **WDA offline** — unlock the phone, verify the cable and Trust prompt, then run `iphone-harness doctor` and `iphone-harness status`. Inspect `work/wda-runner.log` and `work/wda-forward.log` if start fails.
- **Runner fails to install** — run `iphone-harness setup --step validate --bundle-id BASE --udid DEVICE` and verify the intended phone is registered and the provisioning profile is current.
- **Element missing** — refresh the hierarchy after any transition. Inspect the screenshot or use a short swipe and read the result before choosing coordinates.
