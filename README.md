# Spelunkr for Kodi

Watch [Spelunkr](https://spelunkr.tv/)'s 24/7 channels on Kodi. The add-on
rebuilds the same broadcast timeline the website uses, including station idents,
commercial breaks and the exact playback offset of every Internet Archive file.
Pick a channel and you join the programme already in progress, just like turning
on cable.

```
plugin.video.spelunkr/
├── addon.xml
├── default.py              plugin entry point
├── service.py              live channel clock / boundary advance
└── resources/
    ├── lib/
    │   ├── api.py          snapshot feeds, caching, archive.org URLs
    │   ├── schedule.py     deterministic schedule engine (website port)
    │   ├── proxy.py        loopback moov-block cache for large MP4s
    │   ├── status.py       cached now/next for the channel list
    │   ├── ui.py           channel list and guide
    │   └── playback.py     resolution, station idents, sync state
    ├── media/              generated channel tiles and fanart
    └── language/           UI strings
```

## Install

Build the installable zip:

```sh
python3 tools/build_zip.py
# dist/plugin.video.spelunkr-<version>.zip
```

In Kodi: **Add-ons → Install from zip file**, choose the zip, then open
**Add-ons → Video add-ons → Spelunkr**. A Kodi 19 or newer installation is
required.

The add-on is also usable directly from a source checkout: copy
`plugin.video.spelunkr/` into your Kodi `addons` directory and restart Kodi so
the service loads.

## Releases

Releases are produced by GitHub Actions when a `v*` tag is pushed. The workflow
runs the schedule tests, verifies that the tag matches the version in
`plugin.video.spelunkr/addon.xml`, builds the installable zip, and attaches it
to the GitHub release.

```sh
git tag v1.0.2
git push origin v1.0.2
```

## What it does

- **Channel list** with the dial number, artwork, the current programme, time
  remaining and what is next. The now/next cache stays valid until each
  programme ends, so reopening the list does not rebuild 37 timelines.
- **Synchronized playback.** The website's timeline is deterministic: each
  channel has an epoch and an ordered tape list. `resources/lib/schedule.py`
  reproduces the site's cycle builder, including bump decks, seasonal bumps,
  ad planning and marathon cards. The current programme and its offset match
  the site to the second.
- **Live transitions.** A background service owns the channel after tuning. At
  each manifest boundary it resolves the next item, plays eligible commercial
  slices, shows station idents with their music and countdown, and starts the
  next file at the right offset.
- **Cut points.** Some tapes are cut with `inS`/`outS`; the service enforces the
  scheduled end so a long tape cannot overrun the next programme.
- **No resume prompt.** Channel items and resolved streams carry a zero
  resume point, and play URLs include a per-listing nonce, so Kodi always tunes
  to the live position instead of offering "resume from MM:SS".
- **Large MP4 metadata cache.** Kodi aborts opening a stream after 30 seconds.
  Many Spelunkr tapes carry a 20–34 MB `moov` atom that archive.org sometimes
  delivers slower than that. Before playback the add-on caches that block
  (front or tail), serves it from a loopback HTTP server, and lets Kodi read
  media data from archive.org as usual.
- **Guide.** Context menu → *Channel guide* on any channel shows the next
  programmes and their start times.
- **Offline cache.** Manifests are versioned and cached; the lineup snapshot is
  refreshed every five minutes. If `data.spelunkr.tv` is unreachable the add-on
  uses `spelunkr.tv/broadcast`, which is the site's own fallback.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| Prefer the live version feed | off | Try `data.spelunkr.tv` before the `spelunkr.tv/broadcast` snapshot |
| Play commercials during ad breaks | on | Play the real ad slices scheduled by the site |
| Show station idents and countdowns | on | Display the ident text and countdown during bump breaks |
| Play bump music during station idents | on | Play the channel's bump audio while the ident is shown |
| Pre-buffer large MP4 metadata blocks | on | Cache the `moov` block locally so Kodi's 30-second demux timeout cannot fail the stream |

Turning off commercial playback waits through the ad break instead of playing
it, so the schedule stays aligned either way.

## How synchronization works

Spelunkr's lineup points at a versioned manifest per channel:

```json
{"v": 26, "manifest": "manifests/saturday-morning/v26.json",
 "epochMs": 1794983961710, "startIndex": 52}
```

The site walks cycles from `epochMs`, inserting a bump break after most tapes.
The break length comes from the bump's slide text (`max(2500, 1500 + 55×chars)`
per slide), and some channels also insert a commercial slice. `schedule.py`
ports that engine, including the JavaScript PRNG, string hash, bump deck
shuffles, seasonal bump filtering and ad planner. It was validated against the
site's exported `fn()` on all 37 channels at fixed and random timestamps; the
fixtures in `tests/` pin three representative channels (plain bumps, ads, and
marathon cards).

Playback offset is `entry offset + inS`. The service owns one live session per
channel: at `stop_at` it re-reads the manifest, resolves the current entry, and
either plays it or spends the break. If a file is buffering when it opens, the
service re-seeks to the wall-clock position once metadata is available. A user
stop ends the session, so an unrelated video watched afterwards never tunes
Spelunkr back in.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 tools/generate_art.py            # refetch lineup and rebuild artwork
python3 tools/build_zip.py               # produce dist/*.zip
```

The schedule tests run without Kodi. The UI and service were exercised on Kodi
21.3 in an isolated profile, including live boundary transitions and ident
display.

## Notes and limits

- Video is hosted by archive.org; startup depends on archive.org's range
  requests. The first tune of a tape with a large `moov` block can spend
  30–90 seconds buffering that metadata (shown as a progress dialog); it is
  cached per tape afterwards. A cold seek into a multi-gigabyte tape still
  needs a few seconds to start.
- There is no chat, reactions, submission or account integration. This add-on
  is a TV client.
- The site can change its manifest engine. On startup the add-on refuses an
  engine version newer than it understands and tells you to update, rather than
  silently drifting.
- The add-on is unofficial and hosts no media. Spelunkr, the channels and the
  scheduled programmes belong to their respective owners.
