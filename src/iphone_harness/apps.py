"""Friendly iOS app names with a live USB lookup for other installed apps."""

import re

from .wda import WDAError

APP_ALIASES = {
    "settings": "com.apple.Preferences", "safari": "com.apple.mobilesafari",
    "camera": "com.apple.camera", "photos": "com.apple.mobileslideshow",
    "messages": "com.apple.MobileSMS", "phone": "com.apple.mobilephone",
    "facetime": "com.apple.facetime", "notes": "com.apple.mobilenotes",
    "maps": "com.apple.Maps", "mail": "com.apple.mobilemail",
    "calendar": "com.apple.mobilecal", "clock": "com.apple.mobiletimer",
    "weather": "com.apple.weather", "app store": "com.apple.AppStore",
    "shortcuts": "com.apple.shortcuts", "wallet": "com.apple.Passbook",
    "passwords": "com.apple.Passwords", "music": "com.apple.Music",
    "podcasts": "com.apple.podcasts", "files": "com.apple.DocumentsApp",
    "health": "com.apple.Health", "calculator": "com.apple.calculator",
    "compass": "com.apple.compass", "voice memos": "com.apple.VoiceMemos",
    "moblin": "com.eerimoq.Moblin", "youtube": "com.google.ios.youtube",
    "twitch": "tv.twitch", "discord": "com.hammerandchisel.discord",
    "spotify": "com.spotify.client", "slack": "com.tinyspeck.chatlyio",
    "chrome": "com.google.chrome.ios", "firefox": "org.mozilla.ios.Firefox",
    "x": "com.atebits.Tweetie2", "twitter": "com.atebits.Tweetie2",
    "instagram": "com.burbn.instagram", "tiktok": "com.zhiliaoapp.musically",
    "whatsapp": "net.whatsapp.WhatsApp", "telegram": "ph.telegra.Telegraph",
    "signal": "org.whispersystems.signal", "uber": "com.ubercab.UberClient",
    "doordash": "com.doordash.DoorDashConsumer", "amazon": "com.amazon.Amazon",
    "gmail": "com.google.Gmail", "google maps": "com.google.Maps",
    "google authenticator": "com.google.Authenticator",
    "1password": "com.1password.1password", "bitwarden": "com.8bit.bitwarden",
}


def resolve_app(name: str, usb, udid: str | None = None) -> str:
    name = name.strip()
    if not name:
        raise ValueError("App name or bundle ID is required")
    if re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", name):
        return name
    query = name.casefold()
    if query in APP_ALIASES:
        return APP_ALIASES[query]

    installed = usb.installed_apps(udid)
    exact, partial = [], []
    for bundle, info in installed.items():
        values = (bundle, info.get("CFBundleIdentifier"), info.get("CFBundleDisplayName"), info.get("CFBundleName"))
        names = [value.casefold() for value in values if isinstance(value, str)]
        if query in names:
            exact.append(bundle)
        elif any(query in value for value in names):
            partial.append(bundle)
    choices = exact or partial
    if len(choices) == 1:
        return choices[0]
    if choices:
        details = ", ".join(f"{installed[bundle].get('CFBundleDisplayName') or bundle} ({bundle})"
                            for bundle in sorted(choices))
        raise WDAError(f"App name {name!r} is ambiguous. Use a bundle ID: {details}")
    raise WDAError(f"No installed app matches {name!r}. Use its bundle ID or run iphone-harness apps.")
