"""Network, cache and manifest loading for the Spelunkr add-on."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

import xbmc
import xbmcaddon
import xbmcvfs

from . import schedule

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
USER_AGENT = "SpelunkrKodi/1.0 (+https://spelunkr.tv/)"

SNAPSHOT_BASE = "https://spelunkr.tv/broadcast/"
LIVE_BASE = "https://data.spelunkr.tv/"

LINEUP_TTL = 300
LIVE_FAIL_TTL = 900


class ApiError(Exception):
    pass


def log(message: str, level: int = xbmc.LOGDEBUG) -> None:
    xbmc.log(f"[{ADDON_ID}] {message}", level)


def setting_bool(setting_id: str, default: bool = False) -> bool:
    """Read a boolean setting, tolerating profiles that never opened settings."""
    try:
        return ADDON.getSettingBool(setting_id)
    except Exception:  # noqa: BLE001 - old profile or setting not registered yet
        try:
            raw = str(ADDON.getSetting(setting_id)).strip().lower()
        except Exception:  # noqa: BLE001
            return default
        if raw in ("true", "false"):
            return raw == "true"
        return default


def _profile_dir() -> str:
    path = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def _cache_dir() -> str:
    path = os.path.join(_profile_dir(), "cache")
    os.makedirs(path, exist_ok=True)
    return path


def _cache_path(key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(_cache_dir(), digest + ".json")


def state_path() -> str:
    return os.path.join(_profile_dir(), "playback.json")


def session_path() -> str:
    return os.path.join(_profile_dir(), "session.json")


def write_session(channel_id: str) -> None:
    try:
        with open(session_path(), "w", encoding="utf-8") as handle:
            json.dump({"channel": channel_id, "started_ms": int(time.time() * 1000)}, handle)
    except OSError as exc:
        log(f"session write failed: {exc}", xbmc.LOGWARNING)


def read_session() -> Optional[Dict[str, Any]]:
    try:
        with open(session_path(), encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def clear_session() -> None:
    try:
        os.remove(session_path())
    except OSError:
        pass


def clear_session_if(channel_id: str) -> None:
    session = read_session()
    if session and session.get("channel") == channel_id:
        clear_session()


def _read_cache(key: str, ttl: Optional[int]) -> Optional[Any]:
    path = _cache_path(key)
    try:
        age = time.time() - os.path.getmtime(path)
        if ttl is not None and age > ttl:
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _write_cache(key: str, value: Any) -> None:
    path = _cache_path(key)
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"))
        os.replace(temp, path)
    except OSError as exc:
        log(f"cache write failed: {exc}", xbmc.LOGWARNING)


def fetch_json(url: str, timeout: int = 15) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                import gzip

                raw = gzip.decompress(raw)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ApiError(f"{url}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        # Cloudflare's challenge and the SPA fallback are both HTML.
        raise ApiError(f"{url}: not JSON") from exc


def _cached_json(url: str, ttl: Optional[int], force: bool = False) -> Any:
    if not force:
        cached = _read_cache(url, ttl)
        if cached is not None:
            return cached
    try:
        value = fetch_json(url)
    except ApiError:
        stale = _read_cache(url, None)
        if stale is not None:
            log(f"using stale cache for {url}", xbmc.LOGWARNING)
            return stale
        raise
    _write_cache(url, value)
    return value


def load_lineup(force: bool = False) -> Tuple[Dict[str, Any], str]:
    """Return (lineup, manifest base URL).

    The live host is tried only when the setting is on and a previous attempt
    did not fail recently; ``spelunkr.tv/broadcast`` is the site's own snapshot
    fallback and is always available.
    """
    prefer_live = setting_bool("prefer_live")
    if prefer_live:
        failed = _read_cache("live-failure", LIVE_FAIL_TTL)
        if not failed:
            try:
                lineup = _cached_json(LIVE_BASE + "lineup.json", 120, force)
                if isinstance(lineup, dict) and lineup.get("channels"):
                    return lineup, LIVE_BASE
            except ApiError as exc:
                log(f"live lineup unavailable: {exc}", xbmc.LOGWARNING)
                _write_cache("live-failure", True)
    lineup = _cached_json(SNAPSHOT_BASE + "lineup.json", LINEUP_TTL, force)
    if not isinstance(lineup, dict) or not lineup.get("channels"):
        raise ApiError("the Spelunkr lineup is empty")
    return lineup, SNAPSHOT_BASE


def check_engine(lineup: Dict[str, Any]) -> None:
    engine = lineup.get("engine")
    if isinstance(engine, int) and engine > schedule.OM:
        raise ApiError(
            f"Spelunkr upgraded its broadcast engine (v{engine}); "
            "update the add-on to keep watching"
        )


def _manifest_path(pointer: Dict[str, Any]) -> str:
    path = pointer.get("manifest")
    if not isinstance(path, str) or not path:
        raise ApiError("channel version has no manifest")
    return path


def _details_path(pointer: Dict[str, Any]) -> Optional[str]:
    path = pointer.get("details")
    return path if isinstance(path, str) and path else None


def load_manifest(pointer: Dict[str, Any], base: str) -> Dict[str, Any]:
    path = _manifest_path(pointer)
    return _cached_json(base + path, None)


def load_platform(path: str, base: str) -> Dict[str, Any]:
    return _cached_json(base + path, None)


def load_details(pointer: Dict[str, Any], base: str) -> Optional[Dict[str, Any]]:
    path = _details_path(pointer)
    if not path:
        return None
    try:
        return _cached_json(base + path, None)
    except ApiError as exc:
        log(f"details unavailable: {exc}", xbmc.LOGWARNING)
        return None


class ChannelView:
    __slots__ = ("channel", "playlist", "pointer", "manifest", "base")

    def __init__(
        self,
        channel: Dict[str, Any],
        pointer: Dict[str, Any],
        manifest: Dict[str, Any],
        base: str,
        playlist: schedule.Playlist,
    ) -> None:
        self.channel = channel
        self.pointer = pointer
        self.manifest = manifest
        self.base = base
        self.playlist = playlist


def _pointer(channel: Dict[str, Any]) -> Dict[str, Any]:
    versions = channel.get("versions") or []
    if not versions:
        raise ApiError(f"{channel.get('id')}: no published versions")
    return versions[-1]


def load_channel(
    channel: Dict[str, Any], base: str, force: bool = False
) -> ChannelView:
    pointer = _pointer(channel)
    path = _manifest_path(pointer)
    manifest = _cached_json(base + path, None, force)
    platform_path = manifest.get("platform")
    platforms: Dict[str, Dict[str, Any]] = {}
    if platform_path:
        platforms[platform_path] = load_platform(platform_path, base)
    playlist = schedule.build_playlist(
        channel, {int(pointer["v"]): manifest}, platforms
    )
    return ChannelView(channel, pointer, manifest, base, playlist)


def _fetch_one_manifest(
    channel: Dict[str, Any], base: str
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    try:
        pointer = _pointer(channel)
        manifest = _cached_json(base + _manifest_path(pointer), None)
        return channel["id"], manifest, None
    except (ApiError, KeyError, TypeError) as exc:
        return channel.get("id", "?"), None, str(exc)


def load_channels(
    channels: List[Dict[str, Any]],
    base: str,
    progress: Optional[Callable[[int, str], None]] = None,
) -> List[ChannelView]:
    """Load selected channels' latest manifests, downloading in parallel.

    Channels whose manifest cannot be fetched are omitted; the caller can
    still show an error notification.
    """
    wanted = []
    for channel in channels:
        if channel.get("debugOnly") or channel.get("comingSoon"):
            continue
        if not channel.get("versions"):
            continue
        wanted.append(channel)
    manifests: Dict[str, Dict[str, Any]] = {}
    errors: Dict[str, str] = {}
    total = max(1, len(wanted))
    if progress:
        progress(0, "Loading channel manifests")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_fetch_one_manifest, channel, base): channel
            for channel in wanted
        }
        done = 0
        for future in concurrent.futures.as_completed(futures):
            channel = futures[future]
            cid, manifest, error = future.result()
            if manifest is None:
                errors[cid] = error or "unknown error"
                log(f"{cid}: manifest failed: {error}", xbmc.LOGWARNING)
            else:
                manifests[cid] = manifest
            done += 1
            if progress:
                progress(
                    int(done * 45 / total),
                    f"Loading {channel.get('name') or cid}",
                )
    if progress:
        progress(45, "Building the TV schedule")

    platform_tasks: Dict[Tuple[str, str], None] = {}
    for channel in wanted:
        manifest = manifests.get(channel["id"])
        platform_path = (manifest or {}).get("platform")
        if platform_path:
            platform_tasks[(platform_path, base)] = None
    platforms: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_cached_json, base + path, None): (path, base)
            for path, base in platform_tasks
        }
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                platforms[key] = future.result()
            except ApiError as exc:
                platforms[key] = None
                log(f"platform {key[0]} failed: {exc}", xbmc.LOGWARNING)

    views: List[ChannelView] = []
    for channel in wanted:
        manifest = manifests.get(channel["id"])
        if not manifest:
            continue
        pointer = _pointer(channel)
        platform_path = manifest.get("platform")
        platform = platforms.get((platform_path, base)) if platform_path else None
        playlist = schedule.build_playlist(
            channel,
            {int(pointer["v"]): manifest},
            {platform_path: platform} if platform_path and platform else {},
        )
        views.append(ChannelView(channel, pointer, manifest, base, playlist))
    if progress:
        progress(100, "Ready")
    if not views and wanted:
        raise ApiError(
            "could not load any channel manifests"
            + (f" ({next(iter(errors.values()))})" if errors else "")
        )
    return views


def cache_clear() -> None:
    directory = _cache_dir()
    for name in os.listdir(directory):
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            pass


def archive_video_url(item: Dict[str, Any]) -> str:
    """Resolve a manifest item to an Internet Archive download URL."""
    identifier = item.get("id")
    if not identifier:
        raise ApiError("programme has no archive.org identifier")
    filename = item.get("file") or item.get("mp4")
    if not filename:
        filename = _metadata_video(identifier)
    if not filename:
        raise ApiError(f"{identifier}: no video file")
    return "https://archive.org/download/{}/{}".format(
        urllib.parse.quote(str(identifier), safe=""),
        urllib.parse.quote(str(filename), safe=""),
    )


def _metadata_video(identifier: str) -> Optional[str]:
    try:
        data = _cached_json(
            "https://archive.org/metadata/" + urllib.parse.quote(str(identifier), safe=""),
            7 * 86400,
        )
    except ApiError:
        return None
    files = data.get("files") or []
    formats = ("h.264 IA", "h.264", "512Kb MPEG4", "MPEG4")
    for wanted in formats:
        for item in files:
            if item.get("format") == wanted:
                return item.get("name")
    for item in files:
        name = item.get("name") or ""
        if name.endswith(".mp4"):
            return name
    return None


def archive_thumb(identifier: Optional[str]) -> str:
    if not identifier:
        return ""
    return "https://archive.org/services/img/" + urllib.parse.quote(str(identifier), safe="")


def ad_url(ad_slice: Dict[str, Any]) -> str:
    tape = ad_slice.get("tape")
    filename = ad_slice.get("file")
    if not tape or not filename:
        raise ApiError("commercial slice has no source")
    return "https://archive.org/download/{}/{}".format(
        urllib.parse.quote(str(tape), safe=""),
        urllib.parse.quote(str(filename), safe=""),
    )


def audio_url(entry: Optional[Dict[str, Any]], lineup: Dict[str, Any]) -> Optional[str]:
    """URL for a bump/sting audio entry."""
    if not entry:
        return None
    name = entry.get("filename") or entry.get("file")
    if not name:
        return None
    if str(name).startswith("http://") or str(name).startswith("https://"):
        return str(name)
    base = lineup.get("audioBase") or "https://audio.spelunkr.tv/bumps/"
    if not base.endswith("/"):
        base += "/"
    return base + urllib.parse.quote(str(name), safe="")


def write_state(state: Dict[str, Any]) -> None:
    path = state_path()
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temp, path)
    except OSError as exc:
        log(f"state write failed: {exc}", xbmc.LOGWARNING)


def clear_state() -> None:
    try:
        os.remove(state_path())
    except OSError:
        pass
