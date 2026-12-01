"""Spelunkr for Kodi."""

import sys
from urllib.parse import parse_qs

import xbmc
import xbmcgui
import xbmcplugin

from resources.lib import api, playback, ui


def _args() -> dict:
    if len(sys.argv) < 3:
        return {}
    return {key: values[-1] for key, values in parse_qs(sys.argv[2][1:]).items()}


def main() -> None:
    handle = int(sys.argv[1]) if len(sys.argv) > 1 else -1
    params = _args()
    action = params.get("action", "")
    try:
        if action == "play" and params.get("channel"):
            playback.start(handle, params["channel"])
        elif action == "resolve" and params.get("channel"):
            playback.resolve(handle, params["channel"])
        elif action == "guide" and params.get("channel"):
            ui.show_guide(handle, params["channel"])
        elif action == "refresh" and params.get("channel"):
            ui.refresh_channel(params["channel"])
        else:
            ui.show_root(handle)
    except Exception as exc:  # noqa: BLE001 - a plugin must never take Kodi down
        api.log(f"unhandled error: {exc}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            "Spelunkr", f"Something went wrong: {exc}", xbmcgui.NOTIFICATION_ERROR, 6000
        )
        if handle >= 0:
            try:
                if action in ("play", "resolve"):
                    xbmcplugin.setResolvedUrl(
                        handle, False, xbmcgui.ListItem(offscreen=True)
                    )
                else:
                    xbmcplugin.endOfDirectory(handle, succeeded=False)
            except Exception:
                pass


if __name__ == "__main__":
    main()
