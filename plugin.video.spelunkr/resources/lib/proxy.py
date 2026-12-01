"""Loopback cache for large MP4 metadata blocks.

Kodi's ffmpeg demuxer aborts ``avformat_open_input`` after 30 seconds. Several
Spelunkr tapes are 2-13 GB and carry a 20-34 MB ``moov`` atom; archive.org's
nodes can deliver that block slower than Kodi's hard limit, so the stream fails
even though every byte range is available.

The service runs this tiny HTTP server on loopback. Before a tape is handed to
Kodi, the add-on downloads the ``moov`` block once (from the front or the tail
of the file), caches it, and points Kodi at the proxy. The demuxer gets the
metadata instantly; media data continues to stream from archive.org.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import xbmc
import xbmcaddon
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
DEFAULT_PORT = 18666
MOOV_THRESHOLD = 8 * 1024 * 1024
USER_AGENT = "SpelunkrKodi/1.0 (+https://spelunkr.tv/)"
CHUNK = 256 * 1024
PREFETCH_TIMEOUT = 180


def log(message: str, level: int = xbmc.LOGDEBUG) -> None:
    xbmc.log(f"[{ADDON_ID}:proxy] {message}", level)


def _profile() -> str:
    path = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def _cache_dir() -> str:
    path = os.path.join(_profile(), "streamcache")
    os.makedirs(path, exist_ok=True)
    return path


def _registry_path() -> str:
    return os.path.join(_profile(), "streams.json")


def _port_path() -> str:
    return os.path.join(_profile(), "streams.port")


def _read_registry() -> Dict[str, Dict[str, Any]]:
    try:
        with open(_registry_path(), encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_registry(value: Dict[str, Dict[str, Any]]) -> None:
    path = _registry_path()
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        os.replace(temp, path)
    except OSError as exc:
        log(f"registry write failed: {exc}", xbmc.LOGWARNING)


def _entry(token: str) -> Optional[Dict[str, Any]]:
    return _read_registry().get(token)


def proxy_base() -> Optional[str]:
    """Return the proxy base URL only if the service's server is alive."""
    try:
        with open(_port_path(), encoding="utf-8") as handle:
            port = int(handle.read().strip())
    except (OSError, ValueError):
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            pass
    except OSError:
        return None
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# Range parsing and serving


def _parse_range(header: Optional[str], size: int) -> Tuple[int, int, bool]:
    if not header or not header.startswith("bytes="):
        return 0, size - 1, True
    spec = header[6:].split(",", 1)[0].strip()
    if spec.startswith("-"):
        length = int(spec[1:] or "0")
        start = max(0, size - length)
        return start, size - 1, False
    parts = spec.split("-", 1)
    start = int(parts[0] or "0")
    end = int(parts[1]) if len(parts) > 1 and parts[1] else size - 1
    return max(0, start), min(end, size - 1), False


def _serve_file(handler: "StreamHandler", path: str, offset: int, length: int) -> None:
    with open(path, "rb") as handle:
        handle.seek(offset)
        left = length
        while left > 0:
            data = handle.read(min(CHUNK, left))
            if not data:
                break
            handler.wfile.write(data)
            left -= len(data)


def _upstream(
    handler: "StreamHandler", url: str, start: int, end: int
) -> Iterable[bytes]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Range": f"bytes={start}-{end}",
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=PREFETCH_TIMEOUT)
    except (urllib.error.URLError, OSError) as exc:
        log(f"upstream range failed {start}-{end}: {exc}", xbmc.LOGWARNING)
        return
    try:
        status = getattr(response, "status", 200)
        if status == 200 and start > 0:
            # Server ignored Range: discard the prefix before yielding.
            skip = start
            while skip > 0:
                data = response.read(min(CHUNK, skip))
                if not data:
                    return
                skip -= len(data)
        while True:
            data = response.read(CHUNK)
            if not data:
                break
            yield data
    finally:
        response.close()


def _segments(
    start: int, end: int, entry: Dict[str, Any]
) -> List[Tuple[str, int, int]]:
    """Split a requested byte range into cached and upstream segments."""
    size = int(entry["size"])
    head_end = int(entry.get("head_end") or 0)
    tail_start = entry.get("tail_start")
    tail_start = int(tail_start) if tail_start is not None else size
    head_path = entry.get("head_path")
    tail_path = entry.get("tail_path")
    out: List[Tuple[str, int, int]] = []
    cursor = start
    if head_path and cursor < min(end + 1, head_end):
        upto = min(end + 1, head_end)
        out.append(("head", cursor, upto))
        cursor = upto
    if cursor <= end and cursor < tail_start:
        upto = min(end + 1, tail_start)
        out.append(("upstream", cursor, upto))
        cursor = upto
    if tail_path and cursor <= end and cursor >= tail_start:
        out.append(("tail", cursor, end + 1))
    elif cursor <= end:
        out.append(("upstream", cursor, end + 1))
    return out


class StreamHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SpelunkrStream/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        log(fmt % args)

    def _lookup(self) -> Optional[Dict[str, Any]]:
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/s/"):
            return None
        return _entry(path[3:])

    def do_HEAD(self) -> None:  # noqa: N802 - http.server API
        entry = self._lookup()
        if not entry:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(int(entry["size"])))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        entry = self._lookup()
        if not entry:
            self.send_error(404)
            return
        size = int(entry["size"])
        try:
            start, end, whole = _parse_range(self.headers.get("Range"), size)
        except (ValueError, TypeError):
            self.send_error(416)
            return
        if start > end or start >= size:
            self.send_error(416)
            return
        length = end - start + 1
        status = 200 if whole else 206
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            for kind, seg_start, seg_end in _segments(start, end, entry):
                seg_len = seg_end - seg_start
                if seg_len <= 0:
                    continue
                if kind == "head":
                    _serve_file(self, entry["head_path"], seg_start, seg_len)
                elif kind == "tail":
                    path = entry["tail_path"]
                    base = int(entry["tail_start"])
                    _serve_file(self, path, seg_start - base, seg_len)
                else:
                    for data in _upstream(self, entry["url"], seg_start, seg_end - 1):
                        self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - a client may seek away
            log(f"stream failed: {exc}", xbmc.LOGWARNING)


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StreamServer:
    def __init__(self) -> None:
        self.httpd: Optional[_Server] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.httpd:
            return
        for port in (DEFAULT_PORT, 0):
            try:
                self.httpd = _Server(("127.0.0.1", port), StreamHandler)
                break
            except OSError as exc:
                log(f"bind {port} failed: {exc}", xbmc.LOGWARNING)
        if not self.httpd:
            return
        actual = self.httpd.server_address[1]
        try:
            with open(_port_path(), "w", encoding="utf-8") as handle:
                handle.write(str(actual))
        except OSError:
            pass
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        log(f"listening on 127.0.0.1:{actual}", xbmc.LOGINFO)


# ---------------------------------------------------------------------------
# Metadata prefetch


def _http_range(url: str, start: int, end: int) -> Tuple[bytes, Optional[int]]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"},
    )
    with urllib.request.urlopen(request, timeout=PREFETCH_TIMEOUT) as response:
        total = None
        content_range = response.headers.get("Content-Range") or ""
        if "/" in content_range:
            try:
                total = int(content_range.rsplit("/", 1)[1])
            except ValueError:
                total = None
        return response.read(min(end - start + 1, 65536)), total


def _atoms(blob: bytes) -> List[Tuple[str, int, int]]:
    result = []
    pos = 0
    while pos + 8 <= len(blob) and len(result) < 8:
        size = struct.unpack(">I", blob[pos : pos + 4])[0]
        kind = blob[pos + 4 : pos + 8].decode("latin1", "replace")
        if size == 1 and pos + 16 <= len(blob):
            size = struct.unpack(">Q", blob[pos + 8 : pos + 16])[0]
        elif size == 0:
            size = len(blob) - pos
        if size < 8:
            break
        result.append((kind, size, pos))
        pos += size
        if pos > len(blob):
            break
    return result


def _fetch_to(
    url: str,
    start: int,
    end: int,
    path: str,
    progress: Optional[Callable[[int, str], bool]],
    label: str,
) -> bool:
    length = end - start + 1
    temp = path + ".part"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"},
    )
    received = 0
    try:
        with urllib.request.urlopen(request, timeout=PREFETCH_TIMEOUT) as response, open(
            temp, "wb"
        ) as handle:
            while received < length:
                data = response.read(min(CHUNK, length - received))
                if not data:
                    break
                handle.write(data)
                received += len(data)
                if progress and not progress(
                    int(received * 100 / max(1, length)), label
                ):
                    return False
        if received != length:
            log(f"short prefetch {received}/{length} for {path}", xbmc.LOGWARNING)
            return False
        os.replace(temp, path)
        return True
    except (urllib.error.URLError, OSError) as exc:
        log(f"prefetch failed: {exc}", xbmc.LOGWARNING)
        return False
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass


def prepare(
    url: str,
    moov_size: Optional[int],
    label: str = "",
    progress: Optional[Callable[[int, str], bool]] = None,
) -> Optional[str]:
    """Cache the moov block and return a loopback URL, or None to go direct."""
    base = proxy_base()
    if not base:
        return None
    if not moov_size or int(moov_size) < MOOV_THRESHOLD:
        return None
    moov_size = int(moov_size)
    token = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    registry = _read_registry()
    entry = registry.get(token)
    if entry:
        if all(
            not entry.get(key) or os.path.exists(entry.get(key))
            for key in ("head_path", "tail_path")
        ):
            return f"{base}/s/{token}"

    # Read the first 64 KiB: it gives the file size and tells us whether the
    # moov atom is at the front (fast-start) or at the end.
    try:
        sample, total = _http_range(url, 0, 65535)
    except (urllib.error.URLError, OSError) as exc:
        log(f"cannot inspect {url}: {exc}", xbmc.LOGWARNING)
        return None
    if not total:
        return None
    atoms = _atoms(sample)
    front_atom = next((a for a in atoms if a[0] == "moov"), None)
    front = front_atom is not None
    head_end = 0
    tail_start: Optional[int] = None
    head_path = ""
    tail_path = ""
    if front:
        actual = front_atom[1]
        head_end = min(total, front_atom[2] + actual)
        head_path = os.path.join(_cache_dir(), token + ".head")
        if os.path.exists(head_path) and os.path.getsize(head_path) == head_end:
            pass
        elif not _fetch_to(url, 0, head_end - 1, head_path, progress, label):
            return None
    else:
        # Manifest sizes for moov-at-end files are approximate. Download a
        # window around the expected tail, locate the real atom, and keep only
        # the moov slice.
        probe_start = max(0, total - (moov_size + 2 * 1024 * 1024))
        probe_path = os.path.join(_cache_dir(), token + ".probe")
        try:
            if not _fetch_to(
                url, probe_start, total - 1, probe_path, progress, label
            ):
                return None
            with open(probe_path, "rb") as handle:
                blob = handle.read()
            found = -1
            probe = blob.rfind(b"moov")
            while probe >= 4:
                atom = struct.unpack(">I", blob[probe - 4 : probe])[0]
                if atom == 1 and probe + 12 <= len(blob):
                    atom = struct.unpack(">Q", blob[probe + 4 : probe + 12])[0]
                if atom >= 8 and probe - 4 + atom <= len(blob) + 16:
                    found = probe - 4
                    break
                probe = blob.rfind(b"moov", 0, probe)
            if found < 0:
                log(f"moov not found near tail of {url}; going direct", xbmc.LOGWARNING)
                return None
            tail_start = probe_start + found
            tail_path = os.path.join(_cache_dir(), token + ".tail")
            if not (os.path.exists(tail_path) and os.path.getsize(tail_path) == len(blob) - found):
                with open(tail_path + ".part", "wb") as handle:
                    handle.write(blob[found:])
                os.replace(tail_path + ".part", tail_path)
        finally:
            try:
                os.remove(probe_path)
            except OSError:
                pass
    registry = _read_registry()
    registry[token] = {
        "url": url,
        "size": total,
        "head_end": head_end,
        "head_path": head_path,
        "tail_start": tail_start,
        "tail_path": tail_path,
        "created": int(time.time()),
    }
    _write_registry(registry)
    _prune(registry)
    log(f"cached moov for {url} ({head_end or tail_path})", xbmc.LOGINFO)
    return f"{base}/s/{token}"


def _prune(registry: Dict[str, Dict[str, Any]]) -> None:
    total = 0
    entries = []
    for token, entry in registry.items():
        size = 0
        for key in ("head_path", "tail_path"):
            path = entry.get(key)
            if path and os.path.exists(path):
                try:
                    size += os.path.getsize(path)
                except OSError:
                    pass
        total += size
        entries.append((entry.get("created", 0), token, entry, size))
    if total <= 1536 * 1024 * 1024:
        return
    entries.sort()
    now = time.time()
    for created, token, entry, size in entries:
        if total <= 1280 * 1024 * 1024:
            break
        if now - created < 600:
            continue
        for key in ("head_path", "tail_path"):
            path = entry.get(key)
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        registry.pop(token, None)
        total -= size
    _write_registry(registry)


def cache_size() -> int:
    total = 0
    for name in os.listdir(_cache_dir()):
        try:
            total += os.path.getsize(os.path.join(_cache_dir(), name))
        except OSError:
            pass
    return total
