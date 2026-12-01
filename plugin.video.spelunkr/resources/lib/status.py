"""Cached now/next information for the channel list.

Building all 37 channel timelines takes a few seconds on a TV box. The cache
stores the current and next programme for each channel; a cached entry stays
valid until its programme ends, and only channels at a boundary need rebuilding.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, Optional, Tuple

import xbmc
import xbmcaddon
import xbmcvfs

from . import schedule

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
CACHE_VERSION = 1
WALK = 12


def log(message: str, level: int = xbmc.LOGDEBUG) -> None:
    xbmc.log(f"[{ADDON_ID}:status] {message}", level)


def _profile() -> str:
    path = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def _path() -> str:
    return os.path.join(_profile(), "status.json")


def load() -> Dict[str, Any]:
    try:
        with open(_path(), encoding="utf-8") as handle:
            value = json.load(handle)
        if isinstance(value, dict) and value.get("version") == CACHE_VERSION:
            channels = value.get("channels")
            if isinstance(channels, dict):
                return value
    except (OSError, ValueError):
        pass
    return {"version": CACHE_VERSION, "channels": {}}


def save(cache: Dict[str, Any]) -> None:
    cache["version"] = CACHE_VERSION
    temp = f"{_path()}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(cache, handle, separators=(",", ":"))
        os.replace(temp, _path())
    except OSError as exc:
        log(f"cache write failed: {exc}", xbmc.LOGWARNING)


def _pointer_version(channel: Dict[str, Any]) -> Optional[int]:
    versions = channel.get("versions") or []
    return int(versions[-1].get("v")) if versions else None


def fresh(entry: Optional[Dict[str, Any]], channel: Dict[str, Any], when_ms: int) -> bool:
    if not entry:
        return False
    if entry.get("v") != _pointer_version(channel):
        return False
    start = int(entry.get("startMs", 0))
    end = int(entry.get("endMs", 0))
    return start <= when_ms < end


def _next_video(
    playlist: schedule.Playlist, start_ms: int, limit: int = WALK
) -> Optional[Dict[str, Any]]:
    when = start_ms
    for _ in range(limit):
        entry = schedule.current(playlist, when)
        if not entry:
            return None
        if entry["item"].get("type") == "video":
            return entry
        if entry["endMs"] <= when:
            return None
        when = entry["endMs"]
    return None


def build(view: Any, when_ms: int) -> Optional[Dict[str, Any]]:
    current = schedule.current(view.playlist, when_ms)
    if not current:
        return None
    item = current["item"]
    upcoming = _next_video(view.playlist, current["endMs"])
    next_info = None
    if upcoming:
        n = upcoming["item"]
        next_info = {
            "title": n.get("title") or n.get("id") or "Untitled",
            "startMs": int(upcoming["startMs"]),
            "endMs": int(upcoming["endMs"]),
        }
    return {
        "v": int(view.pointer["v"]),
        "key": current["key"],
        "type": item.get("type") or "video",
        "title": item.get("title") or item.get("id") or "Untitled",
        "id": item.get("id"),
        "startMs": int(current["startMs"]),
        "endMs": int(current["endMs"]),
        "videoIndex": item.get("videoIndex"),
        "next": next_info,
    }


def labels(entry: Dict[str, Any], when_ms: int, fmt_time, fmt_left) -> Tuple[str, str, str]:
    kind = entry.get("type")
    title = entry.get("title") or "Untitled"
    remaining = max(0, int(entry.get("endMs", when_ms)) - when_ms) / 1000
    if kind == "video":
        now = f"Now: {title}  ·  {fmt_left(remaining)} left"
        detail = f"{title}\n{fmt_time(entry['startMs'])} – {fmt_time(entry['endMs'])}"
    else:
        if kind == "ad":
            name = "Commercials"
        elif kind == "up-next":
            name = "Marathon card"
        else:
            name = "Bump break"
        now = f"{name}  ·  {fmt_left(remaining)}"
        detail = f"{name} until {fmt_time(entry['endMs'])}"
    nxt = entry.get("next")
    if nxt:
        next_label = f"Next: {nxt['title']}  ·  {fmt_time(nxt['startMs'])}"
        detail = (
            f"{detail}\nNext: {nxt['title']} at {fmt_time(nxt['startMs'])}"
            if detail
            else f"Next: {nxt['title']} at {fmt_time(nxt['startMs'])}"
        )
    else:
        next_label = ""
    return now, next_label, detail
