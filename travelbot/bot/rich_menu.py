from __future__ import annotations

from pathlib import Path

RICH_MENU_NAME = "travelbot-settings-menu-v2"
RICH_MENU_CHAT_BAR_TEXT = "選單"
RICH_MENU_WIDTH = 2500
RICH_MENU_HEIGHT = 843
RICH_MENU_MAX_IMAGE_BYTES = 1024 * 1024
RICH_MENU_QUERY_LABEL = "立即查詢"
RICH_MENU_SETTINGS_LABEL = "設定"
RICH_MENU_IMAGE_PATH = (
    Path(__file__).resolve().parent / "assets" / "line_rich_menu.png"
)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class RichMenuAssetError(RuntimeError):
    """Raised when the bundled rich menu image is missing or invalid."""


def build_rich_menu_payload() -> dict[str, object]:
    """Build the two-area LINE rich menu matching the persistent menu actions."""
    half_width = RICH_MENU_WIDTH // 2
    return {
        "size": {"width": RICH_MENU_WIDTH, "height": RICH_MENU_HEIGHT},
        "selected": True,
        "name": RICH_MENU_NAME,
        "chatBarText": RICH_MENU_CHAT_BAR_TEXT,
        "areas": [
            {
                "bounds": {
                    "x": 0,
                    "y": 0,
                    "width": half_width,
                    "height": RICH_MENU_HEIGHT,
                },
                "action": {
                    "type": "message",
                    "label": RICH_MENU_QUERY_LABEL,
                    "text": "/result",
                },
            },
            {
                "bounds": {
                    "x": half_width,
                    "y": 0,
                    "width": half_width,
                    "height": RICH_MENU_HEIGHT,
                },
                "action": {
                    "type": "message",
                    "label": RICH_MENU_SETTINGS_LABEL,
                    "text": "/settings",
                },
            },
        ],
    }


def load_rich_menu_image(path: Path = RICH_MENU_IMAGE_PATH) -> bytes:
    """Read and validate the bundled 2500x843 PNG rich menu image."""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise RichMenuAssetError(
            f"LINE rich menu image could not be read: {path}"
        ) from error
    if (
        len(data) > RICH_MENU_MAX_IMAGE_BYTES
        or not data.startswith(_PNG_SIGNATURE)
        or len(data) < 24
    ):
        raise RichMenuAssetError(
            "LINE rich menu image must be a PNG no larger than 1 MB."
        )
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    if width != RICH_MENU_WIDTH or height != RICH_MENU_HEIGHT:
        raise RichMenuAssetError(
            f"LINE rich menu image must be {RICH_MENU_WIDTH}x"
            f"{RICH_MENU_HEIGHT}, got {width}x{height}."
        )
    return data
