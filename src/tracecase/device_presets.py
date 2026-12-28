"""Device emulation presets and responsive breakpoint matrices.

Shared by the recorder, replay engine, CLI, Studio API, and UI device discovery.
"""

from __future__ import annotations

from typing import Any


class DevicePresetNotFoundError(KeyError):
    """Raised when a requested device preset does not exist."""


def get_mobile_emulation_presets() -> list[dict[str, Any]]:
    """Return responsive mobile and tablet device profiles."""
    return [
        {
            "id": "iphone_18_pro_max",
            "name": "Apple iPhone 18 Pro Max",
            "platform": "iOS",
            "category": "mobile",
            "viewport": {"width": 440, "height": 956},
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 27_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.0 "
                "Mobile/15E148 Safari/604.1"
            ),
        },
        {
            "id": "iphone_18",
            "name": "Apple iPhone 18",
            "platform": "iOS",
            "category": "mobile",
            "viewport": {"width": 402, "height": 874},
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 27_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.0 "
                "Mobile/15E148 Safari/604.1"
            ),
        },
        {
            "id": "iphone_16_pro_max",
            "name": "Apple iPhone 16 Pro Max",
            "platform": "iOS",
            "category": "mobile",
            "viewport": {"width": 430, "height": 932},
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 "
                "Mobile/15E148 Safari/604.1"
            ),
        },
        {
            "id": "iphone_15_pro",
            "name": "Apple iPhone 15 Pro",
            "platform": "iOS",
            "category": "mobile",
            "viewport": {"width": 393, "height": 852},
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 "
                "Mobile/15E148 Safari/604.1"
            ),
        },
        {
            "id": "galaxy_s26_ultra",
            "name": "Samsung Galaxy S26 Ultra",
            "platform": "Android",
            "category": "mobile",
            "viewport": {"width": 412, "height": 915},
            "deviceScaleFactor": 3.5,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (Linux; Android 16; SM-S938B) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0.0.0 Mobile Safari/537.36"
            ),
        },
        {
            "id": "samsung_galaxy_s26",
            "name": "Samsung Galaxy S26",
            "platform": "Android",
            "category": "mobile",
            "viewport": {"width": 360, "height": 780},
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (Linux; Android 16; SM-S931B) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0.0.0 Mobile Safari/537.36"
            ),
        },
        {
            "id": "pixel_8_pro",
            "name": "Google Pixel 8 Pro",
            "platform": "Android",
            "category": "mobile",
            "viewport": {"width": 412, "height": 892},
            "deviceScaleFactor": 3.5,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.6723.102 Mobile Safari/537.36"
            ),
        },
        {
            "id": "galaxy_s24_ultra",
            "name": "Samsung Galaxy S24 Ultra",
            "platform": "Android",
            "category": "mobile",
            "viewport": {"width": 412, "height": 915},
            "deviceScaleFactor": 3.5,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (Linux; Android 14; SM-S928B) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.6723.102 Mobile Safari/537.36"
            ),
        },
        {
            "id": "ipad_pro_11",
            "name": "Apple iPad Pro 11-inch",
            "platform": "iPadOS",
            "category": "tablet",
            "viewport": {"width": 834, "height": 1194},
            "deviceScaleFactor": 2.0,
            "isMobile": True,
            "hasTouch": True,
            "userAgent": (
                "Mozilla/5.0 (iPad; CPU OS 17_4 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 "
                "Mobile/15E148 Safari/604.1"
            ),
        },
    ]


def get_responsive_breakpoints() -> list[dict[str, Any]]:
    """Return the responsive breakpoint viewport matrix."""
    return [
        {
            "id": "mobile_xs",
            "name": "Mobile XS (360)",
            "category": "mobile",
            "width": 360,
            "height": 640,
            "deviceScaleFactor": 2.0,
            "isMobile": True,
            "hasTouch": True,
            "orientation": "portrait",
        },
        {
            "id": "mobile_sm",
            "name": "Mobile SM (375)",
            "category": "mobile",
            "width": 375,
            "height": 667,
            "deviceScaleFactor": 2.0,
            "isMobile": True,
            "hasTouch": True,
            "orientation": "portrait",
        },
        {
            "id": "mobile_md",
            "name": "Mobile MD (390)",
            "category": "mobile",
            "width": 390,
            "height": 844,
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "orientation": "portrait",
        },
        {
            "id": "mobile_landscape",
            "name": "Mobile Landscape (844)",
            "category": "mobile",
            "width": 844,
            "height": 390,
            "deviceScaleFactor": 3.0,
            "isMobile": True,
            "hasTouch": True,
            "orientation": "landscape",
        },
        {
            "id": "tablet_portrait",
            "name": "Tablet Portrait (768)",
            "category": "tablet",
            "width": 768,
            "height": 1024,
            "deviceScaleFactor": 2.0,
            "isMobile": True,
            "hasTouch": True,
            "orientation": "portrait",
        },
        {
            "id": "tablet_landscape",
            "name": "Tablet Landscape (1024)",
            "category": "tablet",
            "width": 1024,
            "height": 768,
            "deviceScaleFactor": 2.0,
            "isMobile": False,
            "hasTouch": True,
            "orientation": "landscape",
        },
        {
            "id": "laptop",
            "name": "Laptop (1280)",
            "category": "desktop",
            "width": 1280,
            "height": 800,
            "deviceScaleFactor": 1.0,
            "isMobile": False,
            "hasTouch": False,
            "orientation": "landscape",
        },
        {
            "id": "desktop",
            "name": "Desktop (1440)",
            "category": "desktop",
            "width": 1440,
            "height": 900,
            "deviceScaleFactor": 1.0,
            "isMobile": False,
            "hasTouch": False,
            "orientation": "landscape",
        },
        {
            "id": "desktop_hd",
            "name": "Desktop HD (1920)",
            "category": "desktop",
            "width": 1920,
            "height": 1080,
            "deviceScaleFactor": 1.0,
            "isMobile": False,
            "hasTouch": False,
            "orientation": "landscape",
        },
        {
            "id": "desktop_4k",
            "name": "Desktop QHD (2560)",
            "category": "desktop",
            "width": 2560,
            "height": 1440,
            "deviceScaleFactor": 1.0,
            "isMobile": False,
            "hasTouch": False,
            "orientation": "landscape",
        },
    ]


def list_device_presets() -> list[dict[str, Any]]:
    """Return all device presets including responsive breakpoint entries."""
    breakpoints = []
    for bp in get_responsive_breakpoints():
        breakpoints.append(
            {
                "id": bp["id"],
                "name": bp["name"],
                "platform": bp["category"].title(),
                "category": bp["category"],
                "viewport": {"width": bp["width"], "height": bp["height"]},
                "deviceScaleFactor": bp["deviceScaleFactor"],
                "isMobile": bp["isMobile"],
                "hasTouch": bp["hasTouch"],
                "userAgent": None,
                "is_breakpoint": True,
            }
        )
    return get_mobile_emulation_presets() + breakpoints


def get_device_preset(preset_id: str) -> dict[str, Any]:
    """Look up a device preset or responsive breakpoint by id."""
    normalized = preset_id.strip().lower()
    for preset in list_device_presets():
        if preset["id"].lower() == normalized:
            return dict(preset)
    raise DevicePresetNotFoundError(f"Unknown device preset: {preset_id}")


def expand_device_matrix(device_ids: list[str]) -> list[dict[str, Any]]:
    """Resolve a list of device ids into concrete preset definitions."""
    return [get_device_preset(device_id) for device_id in device_ids]


def get_default_device_matrix() -> list[dict[str, Any]]:
    """Return a default responsive matrix spanning mobile, tablet, and desktop."""
    return expand_device_matrix(["iphone_18", "samsung_galaxy_s26", "ipad_pro_11", "laptop", "desktop"])
