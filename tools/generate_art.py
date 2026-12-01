#!/usr/bin/env python3
"""Generate channel tiles and fanart from the lineup's pixel logomarks."""
import argparse
import colorsys
import json
import os
import textwrap
import urllib.request

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEDIA = os.path.join(ROOT, "plugin.video.spelunkr", "resources", "media")
OUT = os.path.join(MEDIA, "channels")
FONT_BOLD = "/usr/share/fonts/truetype/LiberationSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/LiberationSans-Regular.ttf"
INK = "#0b0f26"
PALETTE = {
    "k": "#0b0f26",
    "n": "#2a3580",
    "s": "#8899cc",
    "p": "#e8eaf0",
    "g": "#ffd740",
    "o": "#d2500c",
    "r": "#c8143c",
}


def hsl(hex_color):
    hex_color = hex_color.lstrip("#")
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return colorsys.rgb_to_hls(r, g, b)


def hsl_hex(h, l, s):
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def shifted(hex_color, toward_deg, step_deg, sat_mul, value_fn):
    h, l, s = hsl(hex_color)
    hue = (h * 360) % 360
    target = toward_deg
    diff = ((target - hue + 540) % 360) - 180
    hue = (hue + (1 if diff >= 0 else -1) * min(step_deg, abs(diff)) + 360) % 360
    return hsl_hex(hue / 360, value_fn(l), min(1, s * sat_mul))


def palette_for(color):
    pal = dict(PALETTE)
    pal["c"] = color
    pal["d"] = shifted(color, 255, 14, 1.1, lambda l: l * 0.6)
    pal["l"] = shifted(color, 50, 10, 0.6, lambda l: l + (1 - l) * 0.6)
    return pal


def draw_logo(draw, rows, color, x0, y0, cell):
    pal = palette_for(color)
    for y, row in enumerate(rows):
        x = 0
        while x < len(row):
            ch = row[x]
            end = x + 1
            while end < len(row) and row[end] == ch:
                end += 1
            if ch != ".":
                draw.rectangle(
                    [x0 + x * cell, y0 + y * cell,
                     x0 + end * cell - 1, y0 + (y + 1) * cell - 1],
                    fill=pal.get(ch, pal["p"]),
                )
            x = end


def tile(channel):
    size = 512
    img = Image.new("RGB", (size, size), INK)
    draw = ImageDraw.Draw(img)
    # Soft vertical wash of the channel colour.
    base = palette_for(channel["color"])["c"]
    for y in range(size):
        t = y / (size - 1)
        r1, g1, b1 = Image.new("RGB", (1, 1), base).getpixel((0, 0))
        r2, g2, b2 = Image.new("RGB", (1, 1), INK).getpixel((0, 0))
        draw.line([(0, y), (size, y)], fill=(
            int(r1 * (1 - t) + r2 * t),
            int(g1 * (1 - t) + g2 * t),
            int(b1 * (1 - t) + b2 * t),
        ))
    rows = channel["logomark"]["rows"]
    cell = 12
    side = cell * len(rows)
    draw_logo(draw, rows, channel["color"], (size - side) // 2, (size - side) // 2, cell)
    img.save(os.path.join(OUT, channel["id"] + ".jpg"), quality=92)


def fanart(channel):
    width, height = 1280, 720
    img = Image.new("RGB", (width, height), INK)
    draw = ImageDraw.Draw(img)
    base = palette_for(channel["color"])["c"]
    br, bg, bb = Image.new("RGB", (1, 1), base).getpixel((0, 0))
    for x in range(width):
        t = x / (width - 1)
        draw.line([(x, 0), (x, height)], fill=(int(br * (1 - t)), int(bg * (1 - t)), int(bb * (1 - t))))
    rows = channel["logomark"]["rows"]
    cell = 12
    side = cell * len(rows)
    # Keep the left two thirds quiet: Kodi draws plots and metadata over it.
    draw_logo(draw, rows, channel["color"], width - side - 80, (height - side) // 2, cell)
    small_font = ImageFont.truetype(FONT_BOLD, 20)
    draw.text((70, height - 80), "SPELUNKR", font=small_font, fill=channel["color"])
    draw.text((200, height - 80), "CABLE TV, BUT WEIRDER", font=small_font, fill="#8899cc")
    img.save(os.path.join(OUT, channel["id"] + "-fanart.jpg"), quality=90)


def global_art():
    icon = Image.new("RGB", (512, 512), INK)
    draw = ImageDraw.Draw(icon)
    try:
        font = ImageFont.truetype(FONT_BOLD, 460)
        draw.text((256, 256), "S", font=font, fill="#ffff00", anchor="mm")
    except Exception:
        draw.text((120, 120), "S", fill="#ffff00")
    icon.save(os.path.join(MEDIA, "icon.png"))
    icon.save(os.path.join(ROOT, "plugin.video.spelunkr", "icon.png"))
    art = Image.new("RGB", (1280, 720), INK)
    draw = ImageDraw.Draw(art)
    font = ImageFont.truetype(FONT_BOLD, 92)
    draw.text((80, 260), "SPELUNKR", font=font, fill="#ffff00")
    font2 = ImageFont.truetype(FONT_REG, 34)
    draw.text((86, 380), "24/7 synchronized channels of forgotten Internet Archive video.", font=font2, fill="#e8eaf0")
    draw.text((86, 430), "Cable TV, but weirder.", font=font2, fill="#8899cc")
    art.save(os.path.join(MEDIA, "fanart.jpg"), quality=92)
    art.save(os.path.join(ROOT, "plugin.video.spelunkr", "fanart.jpg"), quality=92)


def load_lineup(path=None):
    if path:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    request = urllib.request.Request(
        "https://spelunkr.tv/broadcast/lineup.json",
        headers={"User-Agent": "SpelunkrKodiArt/1.0"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lineup", help="cached lineup.json (default: fetch from spelunkr.tv)")
    args = parser.parse_args()
    os.makedirs(OUT, exist_ok=True)
    lineup = load_lineup(args.lineup)
    for channel in lineup["channels"]:
        if "logomark" not in channel:
            continue
        tile(channel)
        fanart(channel)
    global_art()
    print("generated", len(lineup["channels"]), "channel tiles")


if __name__ == "__main__":
    main()
