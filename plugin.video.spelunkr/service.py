"""Runs the live channel clock.

The plugin resolves the programme that is on air when you pick a channel. This
service then owns the session: at every scheduled boundary it resolves the next
entry, plays ad slices, shows station idents with their music, and starts each
Internet Archive file at the offset the website is using.
"""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import unquote

import xbmc
import xbmcaddon
import xbmcvfs

from resources.lib import api, playback, proxy, schedule, status

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")


def log(message, level=xbmc.LOGDEBUG):
    xbmc.log(f"[{ADDON_ID}:service] {message}", level)


def state_path():
    profile = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    return os.path.join(profile, "playback.json")


def same_url(a, b):
    if not a or not b:
        return False
    return unquote(a).rstrip("/") == unquote(b).rstrip("/")




class StatusRefresher(threading.Thread):
    """Keeps the channel-list now/next cache warm without blocking playback."""

    def __init__(self, monitor):
        super().__init__(name="spelunkr-status", daemon=True)
        self.monitor = monitor

    def run(self):
        while not self.monitor.abortRequested():
            try:
                if xbmc.Player().isPlaying():
                    if self.monitor.waitForAbort(30):
                        return
                    continue
                lineup, base = api.load_lineup()
                now = int(time.time() * 1000)
                channels = [
                    c
                    for c in sorted(
                        lineup.get("channels") or [], key=lambda c: c.get("dial", 999)
                    )
                    if not c.get("debugOnly")
                    and not c.get("comingSoon")
                    and c.get("versions")
                ]
                cache = status.load()
                stale = [
                    c
                    for c in channels
                    if not status.fresh(cache["channels"].get(c["id"]), c, now)
                ]
                if not stale:
                    if self.monitor.waitForAbort(60):
                        return
                    continue
                log(f"refreshing {len(stale)} channel status entries", xbmc.LOGINFO)
                for channel in stale:
                    if self.monitor.abortRequested():
                        return
                    if xbmc.Player().isPlaying():
                        break
                    try:
                        views = api.load_channels([channel], base)
                    except api.ApiError as exc:
                        log(f"status load {channel.get('id')} failed: {exc}", xbmc.LOGWARNING)
                        continue
                    for view in views:
                        entry = status.build(view, int(time.time() * 1000))
                        if entry:
                            cache["channels"][view.channel["id"]] = entry
                        else:
                            cache["channels"].pop(view.channel["id"], None)
                    status.save(cache)
            except Exception as exc:  # noqa: BLE001 - background maintenance
                log(f"status refresh failed: {exc}", xbmc.LOGWARNING)
            if self.monitor.waitForAbort(30):
                return


class SpelunkrPlayer(xbmc.Player):
    def __init__(self):
        super().__init__()
        self.monitor = xbmc.Monitor()
        self.path = state_path()
        self.state = None
        self.state_mtime = None
        self.handled = set()
        self.started = set()
        self.advancing = False
        self.natural_end = False
        self.retry_at = 0
        self.last_ended = None

    # Kodi callbacks -----------------------------------------------------
    def onPlayBackEnded(self):
        if not self.advancing:
            try:
                self.last_ended = self.getPlayingFile()
            except Exception:  # noqa: BLE001
                self.last_ended = None
            self.natural_end = True

    def onPlayBackError(self):
        if not self.advancing:
            self.retry_at = time.time() + 3

    def onPlayBackStopped(self):
        if self.advancing:
            return
        # Switching channels writes the new session before Kodi stops the old
        # item, so only clear when the stopped item and the session agree.
        self.refresh_state()
        state = self.state or {}
        session = api.read_session() or {}
        now = int(time.time() * 1000)
        if now - int(session.get("started_ms", 0)) < 15000:
            # A new tune is replacing the old stream; this stop is not the
            # user leaving the channel.
            return
        try:
            stopped = self.getPlayingFile()
        except Exception:  # noqa: BLE001
            stopped = None
        if (
            state.get("channel")
            and state.get("channel") == session.get("channel")
            and same_url(stopped, state.get("url"))
        ):
            log("user stopped the channel")
            api.clear_session()

    # State --------------------------------------------------------------
    def refresh_state(self):
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            self.state = None
            self.state_mtime = None
            return
        if mtime == self.state_mtime:
            return
        try:
            with open(self.path, encoding="utf-8") as handle:
                self.state = json.load(handle)
            self.state_mtime = mtime
        except (OSError, ValueError):
            self.state = None
            self.state_mtime = mtime

    def _standby_until(self, deadline_ms, keep_key):
        """Let a file that ended early sit out the rest of its slot."""
        while not self.monitor.abortRequested():
            now = int(time.time() * 1000)
            if now >= deadline_ms:
                return True
            session = api.read_session()
            if not session:
                return False
            xbmc.sleep(min(500, max(0, deadline_ms - now)))

    def advance(self):
        if self.advancing:
            return
        self.advancing = True
        try:
            session = api.read_session()
            if not session:
                return
            channel = session.get("channel")
            if not channel:
                return
            view = playback.channel_view(channel)
            lineup, _base = api.load_lineup()
            state = self.state or {}
            now = int(time.time() * 1000)
            stop_at = int(state.get("stop_at_ms", 0))
            if (
                state.get("channel") == channel
                and stop_at > now + 2000
                and state.get("key")
            ):
                current = schedule.current(view.playlist, now)
                if current and current["key"] == state.get("key"):
                    log(f"file ended early; holding slot for {(stop_at-now)/1000:.0f}s")
                    if not self._standby_until(stop_at, state.get("key")):
                        return
            entry = playback._advance_through_breaks(view, lineup)
            if not entry:
                return
            kind = entry["item"].get("type")
            li, url, start = playback.build_media(
                view, entry, "ad" if kind == "ad" else "video"
            )
            log(
                f"next: {entry['item'].get('title') or kind} "
                f"at +{start}s (ends {entry['endMs']})"
            )
            xbmc.Player().play(url, li)
            playback.write_playback_state(view, entry, url, start)
        except playback.Aborted:
            log("station break cancelled; leaving the channel")
            api.clear_session_if(channel)
            try:
                xbmc.Player().stop()
            except Exception:  # noqa: BLE001
                pass
        except api.ApiError as exc:
            log(f"advance failed: {exc}", xbmc.LOGWARNING)
            self.retry_at = time.time() + 3
        except Exception as exc:  # noqa: BLE001
            log(f"advance crashed: {exc}", xbmc.LOGERROR)
            self.retry_at = time.time() + 3
        finally:
            self.advancing = False
            # Let the player settle before any stop callback is considered.
            self.natural_end = False

    # Tick ---------------------------------------------------------------
    def tick(self):
        self.refresh_state()
        session = api.read_session()
        if not session:
            return
        if self.retry_at and time.time() >= self.retry_at:
            self.retry_at = 0
            self.handled.clear()
            self.advance()
            return
        state = self.state
        if not state:
            # No resolved item yet (startup or a station ident): wait for the
            # plugin to hand us one.
            self.natural_end = False
            return
        token = state.get("token")
        if token and token in self.handled:
            return
        now_ms = int(time.time() * 1000)
        if now_ms > int(state.get("stop_at_ms", 0)) + 120_000:
            # Stale state from a previous run.
            if token:
                self.handled.add(token)
            return
        if not self.isPlayingVideo():
            if self.natural_end:
                self.natural_end = False
                if state.get("url") and same_url(self.last_ended, state.get("url")):
                    self.advance()
                else:
                    api.clear_session()
            return
        try:
            playing = self.getPlayingFile()
        except Exception:
            return
        if not same_url(playing, state.get("url")):
            return
        total = self.getTotalTime() or 0
        if total <= 0:
            return
        if token and token not in self.started:
            self.started.add(token)
            expected = int(state.get("start_offset", 0)) + max(
                0, (now_ms - int(state.get("resolved_at_ms", now_ms))) // 1000
            )
            try:
                current = self.getTime() or 0
            except Exception:
                current = 0
            if expected > 0 and abs(current - expected) > 8:
                log(f"re-seek token={token[:8]} now={current:.0f}s expected={expected}s")
                try:
                    self.seekTime(min(expected, max(0, total - 1)))
                except Exception:
                    pass
        if token and now_ms >= int(state.get("stop_at_ms", 0)):
            self.handled.add(token)
            log(f"boundary token={token[:8]}; advancing")
            self.advance()

    def run(self):
        server = proxy.StreamServer()
        server.start()
        StatusRefresher(self.monitor).start()
        try:
            while not self.monitor.abortRequested():
                self.tick()
                if self.monitor.waitForAbort(0.5):
                    break
        finally:
            if server.httpd:
                server.httpd.shutdown()


if __name__ == "__main__":
    SpelunkrPlayer().run()
