"""Synchronized channel playback.

One plugin request resolves the programme that is on air right now. From then
on the service owns the channel: at each scheduled boundary it resolves the
next entry, shows station idents / ads at their real times, and starts the next
Internet Archive file at the exact offset the website would be using.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

from . import api, proxy, schedule, ui

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_NAME = ADDON.getAddonInfo("name")


class Aborted(Exception):
    pass


def _now_ms() -> int:
    return int(time.time() * 1000)


def channel_view(channel_id: str, force: bool = False) -> api.ChannelView:
    lineup, base = api.load_lineup(force)
    api.check_engine(lineup)
    channel = next(
        (c for c in lineup.get("channels") or [] if c.get("id") == channel_id),
        None,
    )
    if channel is None:
        raise api.ApiError(f"unknown channel {channel_id}")
    return api.load_channel(channel, base, force=force)


def _base_item(view: api.ChannelView, label: str) -> xbmcgui.ListItem:
    thumb, fanart = ui.channel_art(view.channel["id"])
    li = xbmcgui.ListItem(label=label, offscreen=True)
    li.setArt({"icon": thumb, "thumb": thumb, "fanart": fanart, "poster": thumb})
    li.setContentLookup(False)
    li.setProperty("IsPlayable", "true")
    return li


def _prepare_stream(
    item: Dict[str, Any], url: str, title: str
) -> str:
    moov = item.get("moov")
    if not isinstance(moov, int) or moov <= 0:
        return url
    if not api.setting_bool("buffer_large_moov", True):
        return url
    progress = None
    cancelled = False
    try:
        xbmc.sleep(600)
        progress = xbmcgui.DialogProgress()
        progress.create("SPELUNKR", f"Buffering {title}...")

        def report(percent: int, text: str) -> bool:
            nonlocal cancelled
            if progress.iscanceled():
                cancelled = True
                return False
            progress.update(max(0, min(100, percent)), text)
            return True

        routed = proxy.prepare(url, moov, f"Buffering {title}...", report)
    finally:
        if progress:
            progress.close()
    if cancelled:
        raise Aborted()
    return routed or url


def build_media(
    view: api.ChannelView, entry: Dict[str, Any], kind: str
) -> Tuple[xbmcgui.ListItem, str, int]:
    """Build a playable ListItem for a video or ad timeline entry."""
    item = entry["item"]
    channel_name = view.channel.get("name") or view.channel["id"]
    if kind == "video":
        url = api.archive_video_url(item)
        start = item.get("inS") if isinstance(item.get("inS"), int) and item["inS"] > 0 else 0
        start += max(0, int(entry["offset"]))
        title = item.get("title") or item.get("id") or "Untitled"
        label = f"{channel_name}: {title}"
        thumb, fanart = ui.channel_art(view.channel["id"])
        detail = None
        video_index = item.get("videoIndex")
        if video_index is not None:
            items = (api.load_details(view.pointer, view.base) or {}).get("items") or []
            detail = (
                items[video_index]
                if isinstance(items, list) and 0 <= video_index < len(items)
                else None
            )
        plot = (detail or {}).get("description") or ""
        if not plot:
            plot = view.channel.get("description") or ""
        info = {
            "title": title,
            "plot": plot,
            "mediatype": "video",
            "genre": channel_name,
            "studio": "SPELUNKR",
        }
        year = item.get("year")
        if year:
            try:
                info["year"] = int(str(year)[:4])
            except ValueError:
                pass
        url = _prepare_stream(item, url, title)
        li = _base_item(view, label)
        li.setMimeType("video/mp4")
        li.setArt(
            {
                "icon": thumb,
                "thumb": api.archive_thumb(item.get("id")) or thumb,
                "fanart": fanart,
                "poster": thumb,
            }
        )
        li.setInfo("video", info)
        if item.get("mp4"):
            li.setProperty("SpelunkrSource", str(item["mp4"]))
    else:
        ad_slice = item.get("slice") or {}
        url = api.ad_url(ad_slice)
        in_ms = ad_slice.get("inMs") if isinstance(ad_slice.get("inMs"), int) else 0
        start = max(0, int(in_ms / 1000)) + max(0, int(entry["offset"]))
        label = f"{channel_name}: Commercial break"
        url = _prepare_stream(item, url, title)
        li = _base_item(view, label)
        li.setMimeType("video/mp4")
        li.setInfo(
            "video",
            {
                "title": "Commercial break",
                "plot": "A break from a real broadcast. It will end; they always do.",
                "mediatype": "video",
                "genre": channel_name,
                "studio": "SPELUNKR",
            },
        )

    li.setPath(url)
    if start > 0:
        li.setProperty("StartOffset", str(int(start)))
    li.setProperty("SpelunkrChannel", view.channel["id"])
    li.setProperty("SpelunkrEnd", str(int(entry["endMs"])))
    total = item.get("duration") if kind == "video" else entry["durMs"] / 1000
    ui.no_resume(li, float(total or 1))
    return li, url, int(start)


def write_playback_state(view: api.ChannelView, entry: Dict[str, Any], url: str, start: int) -> None:
    api.write_state(
        {
            "token": uuid.uuid4().hex,
            "channel": view.channel["id"],
            "key": entry["key"],
            "url": url,
            "start_offset": start,
            "stop_at_ms": int(entry["endMs"]),
            "resolved_at_ms": _now_ms(),
        }
    )


def slide_text(entry: Dict[str, Any], elapsed_ms: float) -> str:
    item = entry["item"]
    if item.get("type") == "up-next":
        sting = item.get("sting")
        if sting and sting.get("title"):
            return str(sting["title"])
        return "Up next"
    half = item.get("half")
    channel_bump = item.get("channelBump")
    platform_bump = item.get("platformBump")
    if half == "open":
        groups = [channel_bump]
        elapsed = elapsed_ms - schedule.XL
    elif half == "close":
        groups = [platform_bump]
        elapsed = elapsed_ms
    else:
        channel_ms = (
            schedule.XL
            + schedule.slides_ms((channel_bump or {}).get("slides") or [])
            + schedule.TI
            + schedule.CO
        )
        if elapsed_ms < channel_ms:
            groups = [channel_bump]
            elapsed = elapsed_ms - schedule.XL
        else:
            groups = [platform_bump]
            elapsed = elapsed_ms - channel_ms - schedule.KM
    for group in groups:
        if not group:
            continue
        for slide in group.get("slides") or []:
            length = schedule.slide_ms(slide.get("text", ""))
            if elapsed < length:
                return str(slide.get("text") or "")
            elapsed -= length
        if elapsed < schedule.TI + schedule.CO:
            return "spelunkr.tv"
    return "spelunkr.tv"


def _start_bump_audio(entry: Dict[str, Any], lineup: Dict[str, Any]) -> Optional[str]:
    if not api.setting_bool("bump_audio", True):
        return None
    item = entry["item"]
    if item.get("type") == "up-next":
        audio = item.get("sting")
    else:
        audio = item.get("channelAudio") or item.get("platformAudio")
    url = api.audio_url(audio, lineup)
    if not url:
        return None
    try:
        player = xbmc.Player()
        player.play(url)
        offset = audio.get("startOffset") if audio else 0
        if isinstance(offset, int) and offset > 0:
            for _ in range(20):
                if player.isPlayingAudio():
                    try:
                        player.seekTime(offset)
                    except Exception:  # noqa: BLE001
                        pass
                    break
                xbmc.sleep(100)
        return url
    except Exception as exc:  # noqa: BLE001 - bad audio must never block TV
        api.log(f"bump audio failed: {exc}", xbmc.LOGWARNING)
        return None


def _stop_bump_audio(url: Optional[str]) -> None:
    if not url:
        return
    try:
        player = xbmc.Player()
        if player.isPlayingAudio():
            playing = player.getPlayingFile()
            if playing == url:
                player.stop()
    except Exception:  # noqa: BLE001
        pass


def wait_for_entry(
    view: api.ChannelView,
    entry: Dict[str, Any],
    lineup: Dict[str, Any],
) -> None:
    """Spend a break at its real length, showing the ident text and music."""
    end_ms = entry["endMs"]
    duration_ms = max(0, end_ms - _now_ms())
    if duration_ms <= 0:
        return
    channel_name = view.channel.get("name") or view.channel["id"]
    kind = entry["item"].get("type")
    heading = f"{channel_name} · station break"
    if kind == "ad":
        heading = f"{channel_name} · commercial break"
    elif kind == "up-next":
        heading = f"{channel_name} · up next"

    show_dialog = api.setting_bool("show_bump_cards", True)
    monitor = xbmc.Monitor()
    progress: Optional[xbmcgui.DialogProgress] = None
    audio_url: Optional[str] = None
    try:
        if show_dialog:
            # Let Kodi's busy dialog for the failed/old playlist item settle,
            # then put the ident on top of it.
            xbmc.sleep(800)
            progress = xbmcgui.DialogProgress()
            progress.create(channel_name, heading)
        audio_url = _start_bump_audio(entry, lineup)
        while True:
            session = api.read_session()
            if not session or session.get("channel") != view.channel["id"]:
                raise Aborted()
            now = _now_ms()
            left_ms = end_ms - now
            if left_ms <= 0:
                break
            if monitor.abortRequested():
                raise Aborted()
            if progress:
                if progress.iscanceled():
                    raise Aborted()
                elapsed = now - entry["startMs"]
                span = max(1, end_ms - entry["startMs"])
                pct = int(max(0, min(100, elapsed * 100 / span)))
                text = slide_text(entry, elapsed)
                if kind == "ad":
                    text = "A word from our sponsors"
                countdown = f"{max(1, left_ms // 1000)}s"
                try:
                    progress.update(pct, text, countdown)
                except TypeError:
                    progress.update(pct, f"{text}  ·  {countdown}")
            xbmc.sleep(200)
    finally:
        if progress:
            progress.close()
        _stop_bump_audio(audio_url)


def _advance_through_breaks(
    view: api.ChannelView, lineup: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    monitor = xbmc.Monitor()
    for _ in range(12):
        if monitor.abortRequested():
            raise Aborted()
        if not api.read_session():
            return None
        entry = schedule.current(view.playlist, _now_ms())
        if not entry:
            raise api.ApiError("no published schedule for this channel")
        kind = entry["item"].get("type")
        if kind == "video":
            return entry
        if kind == "ad" and api.setting_bool("play_commercials", True):
            return entry
        wait_for_entry(view, entry, lineup)
    return None


def resolve(handle: int, channel_id: str) -> None:
    """Resolve the programme on air now and hand it to Kodi's player."""
    session = api.read_session()
    if not session or session.get("channel") != channel_id:
        api.log("resolver has no active channel session", xbmc.LOGINFO)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
        return
    try:
        view = channel_view(channel_id)
        lineup, _base = api.load_lineup()
        entry = _advance_through_breaks(view, lineup)
        if not entry:
            raise Aborted()
        session = api.read_session()
        if not session or session.get("channel") != channel_id:
            raise Aborted()
        kind = entry["item"].get("type")
        li, url, start = build_media(view, entry, "ad" if kind == "ad" else "video")
        write_playback_state(view, entry, url, start)
        xbmcplugin.setResolvedUrl(handle, True, li)
    except Aborted:
        api.log("channel playback cancelled", xbmc.LOGINFO)
        api.clear_session_if(channel_id)
        try:
            xbmc.Player().stop()
        except Exception:  # noqa: BLE001
            pass
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
    except api.ApiError as exc:
        api.log(f"resolve failed: {exc}", xbmc.LOGERROR)
        api.clear_session()
        xbmcgui.Dialog().notification(
            ADDON_NAME, f"Spelunkr: {exc}", xbmcgui.NOTIFICATION_ERROR, 6000
        )
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
    except Exception as exc:  # noqa: BLE001 - never leave Kodi spinning
        api.log(f"resolve crashed: {exc}", xbmc.LOGERROR)
        api.clear_session()
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))


def start(handle: int, channel_id: str) -> None:
    """Tune a channel: resolve now, then let the service run the broadcast."""
    try:
        lineup, base = api.load_lineup()
        api.check_engine(lineup)
        channel = next(
            (c for c in lineup.get("channels") or [] if c.get("id") == channel_id),
            None,
        )
        if channel is None:
            raise api.ApiError(f"unknown channel {channel_id}")
        api.write_session(channel_id)
        api.log(f"tuning channel {channel_id}", xbmc.LOGINFO)
        resolve(handle, channel_id)
    except api.ApiError as exc:
        xbmcgui.Dialog().notification(
            ADDON_NAME, f"Spelunkr: {exc}", xbmcgui.NOTIFICATION_ERROR, 6000
        )
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
