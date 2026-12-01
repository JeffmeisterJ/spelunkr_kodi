#!/usr/bin/env python3
"""Build the installable Kodi zip (one top-level addon folder)."""
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDON_DIR = os.path.join(ROOT, "plugin.video.spelunkr")
OUT_DIR = os.path.join(ROOT, "dist")
import re
with open(os.path.join(ADDON_DIR, "addon.xml"), encoding="utf-8") as handle:
    VERSION = re.search(r'<addon[^>]*\bversion="([^"]+)"', handle.read()).group(1)
OUT = os.path.join(OUT_DIR, f"plugin.video.spelunkr-{VERSION}.zip")

SKIP = {"__pycache__", ".git", ".DS_Store"}
SKIP_EXT = {".pyc", ".pyo"}


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as archive:
        for base, dirs, files in os.walk(ADDON_DIR):
            dirs[:] = [d for d in dirs if d not in SKIP]
            for name in sorted(files):
                if os.path.splitext(name)[1] in SKIP_EXT:
                    continue
                path = os.path.join(base, name)
                archive.write(
                    path,
                    "plugin.video.spelunkr/" + os.path.relpath(path, ADDON_DIR),
                )
    print(OUT, os.path.getsize(OUT), "bytes")


if __name__ == "__main__":
    main()
