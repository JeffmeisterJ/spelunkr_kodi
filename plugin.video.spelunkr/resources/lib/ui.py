"""Kodi UI: channel directory, guide and artwork."""

from __future__ import annotations

import datetime as _dt
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

from . import api, schedule, status

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_NAME = ADDON.getAddonInfo("name")
ADDON_PATH = ADDON.getAddonInfo("path")
PLUGIN_URL = sys.argv[0] if sys.argv else "plugin://" + ADDON_ID + "/"


def _media(*parts: str) -> str:
    return os.path.join(ADDON_PATH, "resources", "media", *parts)


def channel_art(channel_id: str) -> Tuple[str, str]:
    thumb = _media("channels", f"{channel_id}.jpg")
    fanart = _media("channels", f"{channel_id}-fanart.jpg")
    icon = _media("icon.png")
    return (thumb if os.path.exists(thumb) else icon,
            fanart if os.path.exists(fanart) else _media("fanart.jpg"))


def time_string(epoch_ms: int) -> str:
    stamp = _dt.datetime.fromtimestamp(epoch_ms / 1000.0)
    region = xbmc.getRegion("time") or "%H:%M"
    region = region.replace("%S", "").replace(":%p", " %p").strip()
    region = region.rstrip(":").strip()
    try:
        return stamp.strftime(region)
    except ValueError:
        return stamp.strftime("%H:%M")


def duration_string(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes} min"


def remaining_string(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "<1 min"
    return duration_string(seconds)


def _entry_kind(entry: Dict[str, Any]) -> str:
    kind = entry.get("item", {}).get("type")
    if kind == "video":
        return "video"
    if kind == "ad":
        return "commercials"
    if kind == "up-next":
        return "marathon card"
    return "bump break"


def _status_for(
    entry: Optional[Dict[str, Any]], now_ms: int
) -> Tuple[str, str, str]:
    if not entry:
        return ("Schedule unavailable", "", "")
    return status.labels(entry, now_ms, time_string, remaining_string)


def no_resume(li: xbmcgui.ListItem, total: float = 1.0) -> None:
    """Mark an item as non-resumable so Kodi never prompts.

    A zero resume point with a positive total makes CBookmark::IsSet() true
    but IsPartWay() false: Kodi skips its database lookup and displays no
    resume dialog, while StartOffset still seeks to the live position.
    """
    try:
        li.getVideoInfoTag().setResumePoint(0.0, float(max(1.0, total)))
        return
    except Exception:  # noqa: BLE001 - older Kodi or offscreen tag
        pass
    try:
        li.setProperty("TotalTime", str(max(1.0, float(total))))
        li.setProperty("ResumeTime", "0")
    except Exception:  # noqa: BLE001
        pass


def _channel_listitem(
    channel: Dict[str, Any],
    entry: Optional[Dict[str, Any]],
    now_ms: int,
) -> xbmcgui.ListItem:
    cid = channel["id"]
    name = channel.get("name") or cid
    dial = channel.get("dial")
    label = f"CH {dial} · {name}" if dial is not None else name
    now, next_label, detail = _status_for(entry, now_ms)
    thumb, fanart = channel_art(cid)
    li = xbmcgui.ListItem(label=label, offscreen=True)
    li.setArt({"icon": thumb, "thumb": thumb, "fanart": fanart, "poster": thumb})
    plot = channel.get("description") or ""
    if now:
        plot = f"{plot}\n\n{now}"
    if next_label:
        plot += f"\n{next_label}"
    info = {
        "title": label,
        "plot": plot.strip(),
        "genre": "Live TV",
        "mediatype": "video",
        "playcount": 0,
    }
    li.setInfo("video", info)
    li.setLabel(label)
    li.setLabel2(now)
    li.setProperty("IsPlayable", "true")
    li.setProperty("SpelunkrChannel", cid)
    no_resume(li)
    li.addContextMenuItems(
        [
            (
                ADDON.getLocalizedString(32010) or "Channel guide",
                f"RunPlugin({PLUGIN_URL}?action=guide&channel={quote(cid)})",
            ),
            (
                ADDON.getLocalizedString(32011) or "Refresh this channel",
                f"RunPlugin({PLUGIN_URL}?action=refresh&channel={quote(cid)})",
            ),
        ]
    )
    return li


def _add_directory(handle: int, path: str, li: xbmcgui.ListItem, folder: bool = False) -> None:
    xbmcplugin.addDirectoryItem(handle, path, li, isFolder=folder)


def show_root(handle: int) -> None:
    try:
        lineup, base = api.load_lineup()
        api.check_engine(lineup)
    except api.ApiError as exc:
        api.log(f"root failed: {exc}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            ADDON_NAME,
            f"Could not reach Spelunkr: {exc}",
            xbmcgui.NOTIFICATION_ERROR,
            8000,
        )
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    channels = [
        c
        for c in sorted(lineup.get("channels") or [], key=lambda c: c.get("dial", 999))
        if not c.get("debugOnly") and not c.get("comingSoon") and c.get("versions")
    ]
    started = time.perf_counter()
    now_ms = int(time.time() * 1000)
    cache = status.load()
    cached = cache["channels"]
    stale = [
        channel
        for channel in channels
        if not status.fresh(cached.get(channel["id"]), channel, now_ms)
    ]

    progress = None
    try:
        if stale:
            if len(stale) > 4:
                progress = xbmcgui.DialogProgress()
                progress.create(ADDON_NAME, "Tuning the lineup...")
            views = api.load_channels(
                stale,
                base,
                progress=(
                    (lambda pct, text: progress.update(max(0, min(99, pct)), text))
                    if progress
                    else None
                ),
            )
            for view in views:
                entry = status.build(view, now_ms)
                if entry:
                    cached[view.channel["id"]] = entry
                else:
                    cached.pop(view.channel["id"], None)
            # Drop channels that no longer exist.
            live = {c["id"] for c in channels}
            for cid in list(cached):
                if cid not in live:
                    cached.pop(cid, None)
            status.save(cache)
    except api.ApiError as exc:
        api.log(f"status refresh failed: {exc}", xbmc.LOGWARNING)
    finally:
        if progress:
            progress.close()

    nonce = str(now_ms)
    for channel in channels:
        cid = channel["id"]
        entry = cached.get(cid)
        if not status.fresh(entry, channel, now_ms):
            entry = None
        url = f"{PLUGIN_URL}?action=play&channel={quote(cid)}&r={nonce}"
        li = _channel_listitem(channel, entry, now_ms)
        _add_directory(handle, url, li, folder=False)
    api.log(
        f"guide: {len(stale)} rebuilt, {len(channels)-len(stale)} cached "
        f"in {time.perf_counter()-started:.2f}s",
        xbmc.LOGINFO,
    )
    xbmcplugin.setContent(handle, "movies")
    xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def _details_item(view: api.ChannelView, video_index: Optional[int]) -> Optional[Dict[str, Any]]:
    if video_index is None:
        return None
    details = api.load_details(view.pointer, view.base)
    if not details:
        return None
    items = details.get("items") or []
    if 0 <= video_index < len(items):
        item = items[video_index]
        return item if isinstance(item, dict) else None
    return None


def show_guide(handle: int, channel_id: str) -> None:
    try:
        lineup, base = api.load_lineup()
        channel = next(
            (c for c in lineup.get("channels") or [] if c.get("id") == channel_id),
            None,
        )
        if channel is None:
            raise api.ApiError(f"unknown channel {channel_id}")
        view = api.load_channel(channel, base)
    except api.ApiError as exc:
        xbmcgui.Dialog().notification(ADDON_NAME, str(exc), xbmcgui.NOTIFICATION_ERROR, 6000)
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    now_ms = int(time.time() * 1000)
    walk = schedule.walk(view.playlist, now_ms, limit=80)
    videos = [entry for entry in walk if entry["item"].get("type") == "video"][:14]
    play_url = (
        f"{PLUGIN_URL}?action=play&channel={quote(channel_id)}"
        f"&r={int(time.time() * 1000)}"
    )
    thumb, fanart = channel_art(channel_id)
    for entry in videos:
        item = entry["item"]
        title = item.get("title") or item.get("id") or "Untitled"
        is_now = entry["startMs"] <= now_ms < entry["endMs"]
        if is_now:
            label = f"[B]NOW[/B]  {title}"
            label2 = f"{time_string(entry['startMs'])} – {time_string(entry['endMs'])}"
        else:
            label = f"{time_string(entry['startMs'])}  {title}"
            label2 = f"in {remaining_string((entry['startMs'] - now_ms) / 1000)}"
        li = xbmcgui.ListItem(label=label, offscreen=True)
        detail = _details_item(view, item.get("videoIndex"))
        plot = (detail or {}).get("description") or ""
        year = item.get("year")
        info = {"title": title, "plot": plot, "mediatype": "video"}
        if year:
            try:
                info["year"] = int(str(year)[:4])
            except ValueError:
                pass
        li.setInfo("video", info)
        li.setLabel2(label2)
        li.setArt(
            {
                "icon": thumb,
                "thumb": api.archive_thumb(item.get("id")) or thumb,
                "fanart": fanart,
            }
        )
        li.setProperty("IsPlayable", "true")
        no_resume(li)
        _add_directory(handle, play_url, li, folder=False)
    xbmcplugin.setContent(handle, "episodes")
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def refresh_channel(channel_id: str) -> None:
    try:
        lineup, base = api.load_lineup(force=True)
        channel = next(
            (c for c in lineup.get("channels") or [] if c.get("id") == channel_id),
            None,
        )
        if channel:
            api.load_channel(channel, base, force=True)
        xbmcgui.Dialog().notification(
            ADDON_NAME,
            ADDON.getLocalizedString(32012) or "Channel refreshed",
            xbmcgui.NOTIFICATION_INFO,
            3000,
        )
    except api.ApiError as exc:
        xbmcgui.Dialog().notification(ADDON_NAME, str(exc), xbmcgui.NOTIFICATION_ERROR, 5000)
    xbmc.executebuiltin("Container.Refresh")
